"""Black-box regression tests for F3 (durable incremental SI inventory) & Nature-02 (cancel/timeout/cleanup)."""

from __future__ import annotations

import hashlib
import http.server
import json
import socketserver
import threading
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from an_testkit.pdf import pdf_bytes, write_pdf
from an_testkit.workbench import wait_job

from aletheia_nexus.acquire.access import batch
from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    MaximizedAcquisitionStatus,
)
from aletheia_nexus.acquire.fulltext import transport
from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionCancelledError,
    AcquisitionError,
    AcquisitionNetworkError,
)
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.services import (
    standalone_supplements,
    supplement_figshare,
    supplement_inventory,
    supplement_repositories,
    supplements,
)
from aletheia_nexus.services.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.services.supplement_interaction import SIWaitStopped
from aletheia_nexus.services.supplements import acquire_supplements
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench import supplements_browser
from aletheia_nexus.workbench.acquisition_workflow import (
    reacquire_supplements_for_papers,
)
from aletheia_nexus.workbench.jobs import TaskCancelled
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.task_view import attachment_rows
from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    TasksPresenter,
    extract_job_inventories,
)

DOI_BOUND = "10.1000/f3-bound-si"
DOI_STANDALONE = "10.1000/f3-standalone-si"
ARTICLE_URL = "https://www.nature.com/articles/f3-test"


def _make_html(doi: str, links: list[tuple[str, str]]) -> str:
    anchors = "".join(f'<a href="{href}">{label}</a>' for href, label in links)
    return (
        f'<html><head><meta name="citation_doi" content="{doi}">'
        f'<meta name="citation_title" content="F3 Fixture"></head>'
        f"<body>{anchors}</body></html>"
    )


def _setup_bound_main(
    tmp_path: Path, doi: str = DOI_BOUND
) -> tuple[LibraryService, Path]:
    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    main_pdf = tmp_path / "incoming.pdf"
    write_pdf(main_pdf, title="F3 Fixture")
    dest = lib.root / "分类" / "main.pdf"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(main_pdf.read_bytes())
    registered = register_local_pdf(
        dest, output_dir=dest.parent, title="F3 Fixture", doi=doi
    )
    # Upgrade to acquisition_verified sidecar so recovery / acquisition service treats it as verified
    sidecar = acquisition_sidecar_path(registered)
    sidecar.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {"doi": doi, "expected_title": "F3 Fixture"},
                "retrieval": {"sha256": sha256_file(registered)},
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
                "candidate": {
                    "host_type": "publisher",
                    "url": ARTICLE_URL,
                    "url_type": "landing_page",
                },
            }
        ),
        encoding="utf-8",
    )
    return lib, registered


def _stub_offline_repo_discovery(monkeypatch):
    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )


def _find_inventories(root: Path) -> list[Path]:
    return sorted(root.rglob("*.si-inventory.json"))


def _stage_file(
    output_dir: Path, name: str, body: bytes, final_url: str
) -> SimpleNamespace:
    out = Path(output_dir) / f".probe-{name}"
    out.write_bytes(body)
    return SimpleNamespace(
        local_path=out,
        sha256=hashlib.sha256(body).hexdigest(),
        final_url=final_url,
    )


# ---------------------------------------------------------------------------
# F3: Durable incremental .si-inventory.json for acquire_supplements & Standalone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["bound", "standalone"])
@pytest.mark.parametrize(
    "scenario",
    [
        "cancel_before_first",
        "cancel_on_second",
        "exception_on_second",
        "crash_after_first",
    ],
)
def test_f3_si_inventory_persisted_at_discovery_per_file_and_cancel_exception_boundaries(
    tmp_path, monkeypatch, mode, scenario
):
    _stub_offline_repo_discovery(monkeypatch)
    doi = DOI_BOUND if mode == "bound" else DOI_STANDALONE
    links = [
        ("/files/s1.csv", "Supplementary Data 1"),
        ("/files/s2.csv", "Supplementary Data 2"),
        ("/files/s3.csv", "Supplementary Data 3"),
    ]
    html = _make_html(doi, links)

    if mode == "bound":
        lib, main_pdf = _setup_bound_main(tmp_path, doi)
        inv_search_root = main_pdf.parent / "SI"
    else:
        lib = LibraryService(
            tmp_path / "library", reference_roots=[tmp_path / "workspace"]
        )
        inv_search_root = lib.root / "SI" / "independent"

    snapshots: list[dict] = []

    def page_fetch(*_a, **_k):
        return SimpleNamespace(text=html, final_url=ARTICLE_URL, body_truncated=False)

    calls: list[str] = []

    def file_fetch(url, output_dir, **_k):
        # Capture any inventory already persisted on disk before each download!
        existing_invs = (
            _find_inventories(inv_search_root) if inv_search_root.exists() else []
        )
        if existing_invs:
            snapshots.append(json.loads(existing_invs[0].read_text(encoding="utf-8")))
        calls.append(url)
        if len(calls) == 1:
            if scenario == "cancel_before_first":
                raise SIWaitStopped(TaskCancelled("cancelled_before_first"))
            return _stage_file(output_dir, "s1.csv", b"col\nval1\n", url)
        if len(calls) == 2:
            if scenario == "cancel_on_second":
                raise SIWaitStopped(TaskCancelled("cancelled_on_second"))
            if scenario == "exception_on_second":
                raise RuntimeError("simulated download failure")
            if scenario == "crash_after_first":
                raise BaseException("simulated hard process exit")
        return _stage_file(output_dir, "s3.csv", b"col\nval3\n", url)

    def run_target():
        if mode == "bound":
            return acquire_supplements(
                main_pdf,
                library=lib,
                page_urls=[ARTICLE_URL],
                page_fetch=page_fetch,
                file_fetch=file_fetch,
                max_files=5,
            )
        svc = StandaloneSupplementService(lib)
        return svc.acquire(
            doi,
            title="F3 Fixture",
            metadata_lookup=lambda d: SimpleNamespace(
                doi=d,
                title="F3 Fixture",
                url=ARTICLE_URL,
                authors=(),
                journal="Nature",
                year=2025,
                publisher="Nature",
            ),
            pmc_lookup=lambda *_a: None,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
            max_files=5,
        )

    if scenario in {"cancel_before_first", "cancel_on_second"}:
        with pytest.raises(TaskCancelled):
            run_target()
    elif scenario == "crash_after_first":
        with pytest.raises(BaseException, match="simulated hard process exit"):
            run_target()
    else:
        res = run_target()
        assert res["status"] in {"PARTIAL", "FAILED"}

    inv_files = _find_inventories(inv_search_root)
    assert len(inv_files) == 1, f"Missing .si-inventory.json for {mode}/{scenario}"
    inv = json.loads(inv_files[0].read_text(encoding="utf-8"))
    by_url = {e["source_url"]: e["delivery"]["status"] for e in inv["entries"]}

    if scenario == "cancel_before_first":
        assert len(snapshots) >= 1, (
            "Inventory must be written at discovery before 1st file"
        )
        assert inv["delivery"]["stop_reason"] == "CANCELLED"
        assert inv["delivery"]["cancelled"] is True
        assert inv["delivery"]["status"] == "CANCELLED"
        assert by_url["https://www.nature.com/files/s1.csv"] == "CANCELLED"
        assert by_url["https://www.nature.com/files/s2.csv"] == "NOT_ATTEMPTED"
        assert by_url["https://www.nature.com/files/s3.csv"] == "NOT_ATTEMPTED"
    elif scenario == "cancel_on_second":
        # Must have persisted at discovery AND after 1st file AND on cancel
        assert len(snapshots) >= 2, (
            "Inventory must be updated per-file before 2nd download"
        )
        assert snapshots[1]["counts"]["by_status"].get("SAVED") == 1
        assert inv["delivery"]["stop_reason"] == "CANCELLED"
        assert inv["delivery"]["cancelled"] is True
        assert inv["delivery"]["status"] == "PARTIAL"
        assert by_url["https://www.nature.com/files/s1.csv"] == "SAVED"
        assert by_url["https://www.nature.com/files/s2.csv"] == "CANCELLED"
        assert by_url["https://www.nature.com/files/s3.csv"] == "NOT_ATTEMPTED"
        assert inv["counts"]["by_status"]["SAVED"] == 1
        assert inv["counts"]["by_status"]["CANCELLED"] == 1
        assert inv["counts"]["by_status"]["NOT_ATTEMPTED"] == 1
    elif scenario == "exception_on_second":
        assert len(snapshots) >= 2
        assert by_url["https://www.nature.com/files/s1.csv"] == "SAVED"
        assert by_url["https://www.nature.com/files/s2.csv"] == "FAILED"
    elif scenario == "crash_after_first":
        assert len(snapshots) >= 2
        assert by_url["https://www.nature.com/files/s1.csv"] == "SAVED"
        assert by_url["https://www.nature.com/files/s2.csv"] in {
            "FAILED",
            "NOT_ATTEMPTED",
        }


def test_f3_inventory_tracks_saved_reused_failed_not_attempted_interaction_required_and_cancelled(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    links = [
        ("/files/s1.csv", "Supplementary Data 1"),
        ("/files/s2.csv", "Supplementary Data 2"),
        ("/files/s3.csv", "Supplementary Data 3"),
        ("/files/s4.csv", "Supplementary Data 4"),
        ("/files/s5.csv", "Supplementary Data 5"),
    ]
    html = _make_html(DOI_BOUND, links)

    def page_fetch(*_a, **_k):
        return SimpleNamespace(text=html, final_url=ARTICLE_URL, body_truncated=False)

    # Run 1: deliver s1 only, then cancel on s2 so s1 is SAVED
    calls_r1 = []

    def fetch_r1(url, output_dir, **_k):
        calls_r1.append(url)
        if len(calls_r1) == 1:
            return _stage_file(output_dir, "s1.csv", b"a,b\n1,1\n", url)
        raise SIWaitStopped(TaskCancelled("stop"))

    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main_pdf,
            library=lib,
            page_urls=[ARTICLE_URL],
            page_fetch=page_fetch,
            file_fetch=fetch_r1,
        )

    # Run 2: s1 -> REUSED, s2 -> SAVED, s3 -> FAILED, s4 -> INTERACTION_REQUIRED, s5 -> CANCELLED
    def fetch_r2(url, output_dir, **_k):
        if url.endswith("s1.csv"):
            pytest.fail("s1.csv must be REUSED without re-downloading")
        if url.endswith("s2.csv"):
            return _stage_file(output_dir, "s2.csv", b"a,b\n2,2\n", url)
        if url.endswith("s3.csv"):
            raise RuntimeError("boom")
        if url.endswith("s4.csv"):
            raise ValueError("attachment_interaction_required")
        raise SIWaitStopped(TaskCancelled("cancel_s5"))

    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main_pdf,
            library=lib,
            page_urls=[ARTICLE_URL],
            page_fetch=page_fetch,
            file_fetch=fetch_r2,
        )

    inv_files = _find_inventories(main_pdf.parent / "SI")
    assert len(inv_files) == 1
    inv = json.loads(inv_files[0].read_text(encoding="utf-8"))
    statuses = {
        Path(e["source_url"]).name: e["delivery"]["status"] for e in inv["entries"]
    }
    assert statuses == {
        "s1.csv": "REUSED",
        "s2.csv": "SAVED",
        "s3.csv": "FAILED",
        "s4.csv": "INTERACTION_REQUIRED",
        "s5.csv": "CANCELLED",
    }


def test_f3_inventory_write_oserror_never_masks_task_cancelled(tmp_path, monkeypatch):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    html = _make_html(DOI_BOUND, [("/files/s1.csv", "Supplementary Data 1")])

    monkeypatch.setattr(
        supplements,
        "atomic_json",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(TaskCancelled, match="original_cancel"):
        acquire_supplements(
            main_pdf,
            library=lib,
            page_urls=[ARTICLE_URL],
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=html, final_url=ARTICLE_URL, body_truncated=False
            ),
            file_fetch=lambda *_a, **_k: (_ for _ in ()).throw(
                SIWaitStopped(TaskCancelled("original_cancel"))
            ),
        )


def test_f3_resume_after_partial_cancel_reuses_si01_and_does_not_renumber_cross_extension(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    html = _make_html(
        DOI_BOUND,
        [
            ("/files/data.csv", "Supplementary Data 1"),
            ("/files/guide.pdf", "Supplementary Information"),
        ],
    )

    def page_fetch(*_a, **_k):
        return SimpleNamespace(text=html, final_url=ARTICLE_URL, body_truncated=False)

    # Run 1: s1 (.csv) saves as ...__SI-01.csv, s2 (.pdf) cancels
    calls_1 = []

    def fetch_1(url, output_dir, **_k):
        calls_1.append(url)
        if url.endswith("data.csv"):
            return _stage_file(output_dir, "data.csv", b"x,y\n1,2\n", url)
        raise SIWaitStopped(TaskCancelled("cancel_before_pdf"))

    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main_pdf,
            library=lib,
            page_urls=[ARTICLE_URL],
            page_fetch=page_fetch,
            file_fetch=fetch_1,
        )

    si_dir = main_pdf.parent / "SI"
    si01_csv = si_dir / f"{main_pdf.stem}__SI-01.csv"
    assert si01_csv.is_file()
    si01_bytes = si01_csv.read_bytes()
    si01_receipt = si_dir / "json" / f"{si01_csv.name}.attachment.json"
    assert si01_receipt.is_file()
    si01_receipt_bytes = si01_receipt.read_bytes()

    # Run 2: resume; data.csv must NOT be re-downloaded, guide.pdf must become __SI-02.pdf (not __SI-01.pdf!)
    calls_2 = []

    def fetch_2(url, output_dir, **_k):
        calls_2.append(url)
        if url.endswith("data.csv"):
            pytest.fail("SI-01.csv must be reused without re-downloading")
        return _stage_file(output_dir, "guide.pdf", pdf_bytes(title="SI 2"), url)

    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
        file_fetch=fetch_2,
    )
    assert res["status"] == "COMPLETED"
    assert calls_2 == ["https://www.nature.com/files/guide.pdf"]
    si02_pdf = si_dir / f"{main_pdf.stem}__SI-02.pdf"
    assert si02_pdf.is_file()
    assert not (si_dir / f"{main_pdf.stem}__SI-01.pdf").exists()
    assert si01_csv.read_bytes() == si01_bytes
    assert si01_receipt.read_bytes() == si01_receipt_bytes
    assert [it["status"] for it in res["items"]] == ["REUSED", "SAVED"]


def test_f3_cancelled_task_receipts_project_partial_inventory_and_preserve_main_verified(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib_dir = tmp_path / "lib"
    ws_dir = tmp_path / "ws"
    lib_dir.mkdir()
    ctx = create_context(lib_dir, ws_dir)
    try:
        req = PaperRequest(doi=DOI_BOUND, title="F3 Fixture", folder="分类")
        pdf = lib_dir / "分类" / "f3-bound-si.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        write_pdf(pdf, title="F3 Fixture")
        register_local_pdf(
            pdf, output_dir=pdf.parent, title="F3 Fixture", doi=DOI_BOUND
        )
        sidecar = acquisition_sidecar_path(pdf)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": DOI_BOUND, "expected_title": "F3 Fixture"},
                    "retrieval": {"sha256": sha256_file(pdf)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                    "candidate": {
                        "host_type": "publisher",
                        "url": ARTICLE_URL,
                        "url_type": "landing_page",
                    },
                }
            ),
            encoding="utf-8",
        )
        paper_row = ctx.library.scan()["items"][0]

        def fake_acquire_item(value, *, output_dir, **kwargs):
            return SimpleNamespace(
                status=MaximizedAcquisitionStatus.VERIFIED,
                doi=DOI_BOUND,
                verified_path=pdf,
                verified_result=None,
                message="verified",
                base_result=None,
                elsevier_attempt=None,
                browser_attempts=(),
            )

        monkeypatch.setattr(batch, "_acquire_item", fake_acquire_item)
        html = _make_html(
            DOI_BOUND,
            [
                ("/files/s1.csv", "Supplementary Data 1"),
                ("/files/s2.csv", "Supplementary Data 2"),
            ],
        )
        monkeypatch.setattr(
            supplements,
            "retrieve_page",
            lambda *_a, **_k: SimpleNamespace(
                text=html, final_url=ARTICLE_URL, body_truncated=False
            ),
        )

        # 1. Acquisition job cancelled during 2nd SI attachment
        seen_urls_1 = []

        def fake_retrieve_1(url, *, output_dir, **kwargs):
            seen_urls_1.append(url)
            if len(seen_urls_1) == 1:
                return _stage_file(output_dir, "s1.csv", b"a,b\n1,1\n", url)
            ctx.jobs.control(acq_job["id"], "cancel")
            raise SIWaitStopped(TaskCancelled("cancelled_on_s2"))

        monkeypatch.setattr(supplements, "_retrieve_official_file", fake_retrieve_1)
        acq_job = ctx.jobs.submit(
            "acquisition",
            "Acq cancel SI",
            [asdict(req)],
            lambda task: ctx.acquisition.run(
                [req],
                {
                    "include_si": True,
                    "public_only": True,
                    "browser_enabled": False,
                    "bulk_interval": 0,
                },
                context=task,
            ),
            parameters={
                "library": str(ctx.root),
                "requests": [asdict(req)],
                "include_si": True,
            },
        )
        acq_receipt = wait_job(ctx.jobs, acq_job["id"])
        assert acq_receipt["status"] == "CANCELLED"
        assert acq_receipt["finished_at"] is not None
        # Main verified status must be preserved in records (never overwritten to CANCELLED)
        assert any(
            rec.get("main_status") == "VERIFIED" and rec.get("si_status") == "CANCELLED"
            for rec in acq_receipt["records"]
        )
        invs = extract_job_inventories(acq_receipt)
        assert len(invs) >= 1
        assert invs[0]["counts"]["by_status"].get("SAVED") == 1
        atts = attachment_rows(acq_receipt)
        assert len(atts) >= 1
        assert any(a["status"] == "SAVED" for a in atts)

        # 2. Standalone si_acquisition job reuses s1.csv and cancels on s2.csv
        seen_urls_2 = []

        def fake_retrieve_2(url, *, output_dir, **kwargs):
            seen_urls_2.append(url)
            if url.endswith("/s1.csv"):
                pytest.fail("s1.csv must be REUSED without re-downloading")
            ctx.jobs.control(si_job["id"], "cancel")
            raise SIWaitStopped(TaskCancelled("cancelled_reacquire"))

        monkeypatch.setattr(supplements, "_retrieve_official_file", fake_retrieve_2)
        si_job = ctx.jobs.submit(
            "si_acquisition",
            "Reacquire cancel SI",
            [{"id": paper_row["id"]}],
            lambda task: reacquire_supplements_for_papers(
                ctx, [paper_row["id"]], context=task
            ),
        )
        si_receipt = wait_job(ctx.jobs, si_job["id"])
        assert si_receipt["status"] == "CANCELLED"
        assert si_receipt["finished_at"] is not None
        assert seen_urls_2 == ["https://www.nature.com/files/s2.csv"]
        details = TasksPresenter(ctx).job_details(si_receipt)
        assert len(details["inventories"]) >= 1
        assert details["inventories"][0]["counts"]["by_status"].get("REUSED") == 1
        assert details["inventories"][0]["counts"]["by_status"].get("CANCELLED") == 1
        assert len(details["attachment_rows"]) >= 1
        assert any(a["status"] == "REUSED" for a in details["attachment_rows"])
    finally:
        ctx.jobs.close(wait=True)
        ctx.research.close()


# ---------------------------------------------------------------------------
# Nature-02: Local slow/stalled/trickle HTTP server, prompt cancel, timeouts, cleanup
# ---------------------------------------------------------------------------


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_local_si_server(state: dict):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/article":
                body = _make_html(
                    DOI_BOUND,
                    [
                        ("/files/fast.csv", "Supplementary Data 1"),
                        ("/files/stall.csv", "Supplementary Data 2"),
                    ],
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/files/fast.csv":
                body = b"gene,fold\nTP53,2.5\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/files/stall.csv":
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Length", "1048576")
                self.end_headers()
                try:
                    self.wfile.write(b"header,val\n")
                    self.wfile.flush()
                    state["stalled_started"].set()
                    state["release_stall"].wait(timeout=15.0)
                except OSError:
                    pass
                return

            if self.path == "/files/trickle.csv":
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Length", "1048576")
                self.end_headers()
                try:
                    for _ in range(80):
                        if state["stop_trickle"].is_set():
                            break
                        self.wfile.write(b"x" * 16)
                        self.wfile.flush()
                        time.sleep(0.1)
                except OSError:
                    pass
                return

            self.send_response(404)
            self.end_headers()

    server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def test_nature02_local_stalled_http_server_prompt_cancel_and_cleanup(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    monkeypatch.setattr(transport, "validate_safe_url", lambda url, **_k: url)
    from aletheia_nexus.acquire.fulltext.resolution import transport as res_transport

    monkeypatch.setattr(res_transport, "validate_safe_url", lambda url, **_k: url)

    state = {
        "stalled_started": threading.Event(),
        "release_stall": threading.Event(),
        "stop_trickle": threading.Event(),
    }
    server, port = _start_local_si_server(state)
    base_url = f"http://127.0.0.1:{port}"
    article_url = f"{base_url}/article"

    ctx = create_context(tmp_path / "lib", tmp_path / "ws")
    try:
        pdf = ctx.library.root / "分类" / "nature-stall.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        write_pdf(pdf, title="F3 Fixture")
        register_local_pdf(
            pdf, output_dir=pdf.parent, title="F3 Fixture", doi=DOI_BOUND
        )
        sidecar = acquisition_sidecar_path(pdf)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": DOI_BOUND, "expected_title": "F3 Fixture"},
                    "retrieval": {"sha256": sha256_file(pdf)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                    "candidate": {
                        "host_type": "publisher",
                        "url": article_url,
                        "url_type": "landing_page",
                    },
                }
            ),
            encoding="utf-8",
        )

        job = ctx.jobs.submit(
            "si_acquisition",
            "Stalled HTTP Cancel Test",
            [{"doi": DOI_BOUND}],
            lambda task: acquire_supplements(
                pdf,
                library=ctx.library,
                page_urls=[article_url],
                timeout=20.0,
                context=task,
            ),
        )
        assert state["stalled_started"].wait(timeout=15.0)
        cancel_t0 = time.monotonic()
        ctx.jobs.control(job["id"], "cancel")

        receipt = wait_job(ctx.jobs, job["id"], timeout=4.0)
        elapsed = time.monotonic() - cancel_t0
        assert elapsed < 3.5, (
            f"Cancel took too long ({elapsed:.2f}s); blocked in HTTP read"
        )
        assert receipt["status"] == "CANCELLED"
        assert receipt["finished_at"] is not None

        si_dir = pdf.parent / "SI"
        # Delivered attachment #1 preserved, .aletheia-*.part cleaned up, .si-inventory.json written
        assert (si_dir / f"{pdf.stem}__SI-01.csv").is_file()
        assert list(si_dir.glob(".aletheia-*.part")) == []
        inv_files = _find_inventories(si_dir)
        assert len(inv_files) == 1
        inv = json.loads(inv_files[0].read_text(encoding="utf-8"))
        assert inv["delivery"]["stop_reason"] == "CANCELLED"
        assert inv["counts"]["by_status"].get("SAVED") == 1
        assert inv["counts"]["by_status"].get("CANCELLED") == 1
    finally:
        state["release_stall"].set()
        state["stop_trickle"].set()
        server.shutdown()
        server.server_close()
        ctx.jobs.close(wait=True)
        ctx.research.close()


@pytest.mark.slow
def test_nature02_retrieve_to_temp_file_timeout_stall_min_speed_and_fast_small_transfer(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(transport, "validate_safe_url", lambda url, **_k: url)
    state = {
        "stalled_started": threading.Event(),
        "release_stall": threading.Event(),
        "stop_trickle": threading.Event(),
    }
    server, port = _start_local_si_server(state)
    base_url = f"http://127.0.0.1:{port}"
    try:
        # 1. Fast small transfer with small timeout must succeed without flaking on min-speed check
        out_fast = tmp_path / "fast"
        res = transport.retrieve_to_temp(
            f"{base_url}/files/fast.csv",
            output_dir=out_fast,
            timeout=0.5,
            file_timeout=5.0,
            stall_timeout=0.5,
        )
        assert res.local_path.read_bytes() == b"gene,fold\nTP53,2.5\n"

        # 2. Trickle transfer exceeds hard per-file total timeout (even though packets arrive every 0.1s)
        out_file_to = tmp_path / "file_timeout"
        t0 = time.monotonic()
        with pytest.raises(AcquisitionNetworkError):
            transport.retrieve_to_temp(
                f"{base_url}/files/trickle.csv",
                output_dir=out_file_to,
                timeout=5.0,
                file_timeout=0.4,
                stall_timeout=5.0,
            )
        assert time.monotonic() - t0 < 2.5
        assert list(out_file_to.glob(".aletheia-*.part")) == []

        # 3. Trickle transfer below min_speed_bytes_per_sec triggers stall/min-speed timeout
        out_speed = tmp_path / "min_speed"
        t1 = time.monotonic()
        with pytest.raises(AcquisitionNetworkError):
            transport.retrieve_to_temp(
                f"{base_url}/files/trickle.csv",
                output_dir=out_speed,
                timeout=5.0,
                file_timeout=15.0,
                stall_timeout=2.2,
                min_speed_bytes_per_sec=4096.0,
            )
        assert time.monotonic() - t1 < 5.0
        assert list(out_speed.glob(".aletheia-*.part")) == []

        # 4. cancel_event aborts stalled read promptly and raises non-network AcquisitionError
        out_cancel = tmp_path / "cancel_ev"
        cancel_ev = threading.Event()
        state["stalled_started"].clear()

        def trigger():
            if state["stalled_started"].wait(timeout=4.0):
                time.sleep(0.1)
                cancel_ev.set()

        t_trig = threading.Thread(target=trigger, daemon=True)
        t_trig.start()
        t2 = time.monotonic()
        with pytest.raises(AcquisitionError) as exc_info:
            transport.retrieve_to_temp(
                f"{base_url}/files/stall.csv",
                output_dir=out_cancel,
                timeout=20.0,
                cancel_event=cancel_ev,
            )
        assert not isinstance(exc_info.value, AcquisitionNetworkError)
        assert time.monotonic() - t2 < 3.0
        assert list(out_cancel.glob(".aletheia-*.part")) == []
    finally:
        state["release_stall"].set()
        state["stop_trickle"].set()
        server.shutdown()
        server.server_close()


def test_nature02_browser_native_cancel_cleans_crdownload_and_listeners_safely(
    tmp_path, monkeypatch
):
    si_dir = tmp_path / "SI"
    si_dir.mkdir()
    delivered_si = si_dir / "paper__SI-01.pdf"
    delivered_si.write_bytes(pdf_bytes(title="Already Saved SI"))

    staging = si_dir / "_browser-downloads"
    staging.mkdir()
    owned_crdownload = staging / "owned-guid.crdownload"
    owned_crdownload.write_bytes(b"partial-bytes")
    unrelated_file = staging / "unrelated-other-tab.pdf"
    unrelated_file.write_bytes(b"other-tab-bytes")

    removed_listeners = []
    unrouted = []

    class Capture:
        active = True
        uses_browser_download_behavior = False
        _context_params = {}

        def __init__(self, _context, _directory):
            self.handlers = {}
            self.session = SimpleNamespace(
                on=self.handlers.__setitem__, send=lambda *_: None
            )
            self.staging_dir = staging

        def has_unclaimed_downloads(self, *_a, **_k):
            return True

        def wait(self, *_a, **_k):
            return None

        def close(self, **_k):
            pass

    class Page:
        main_frame = object()
        url = "https://www.nature.com/s2.docx"
        handlers = {}

        def route(self, pattern, *_a):
            pass

        def unroute(self, pattern, *_a):
            unrouted.append(pattern)

        def on(self, name, handler):
            self.handlers[name] = handler

        def remove_listener(self, name, _handler):
            removed_listeners.append(name)

        def goto(self, *_a, **_k):
            pass

        def is_closed(self):
            return False

        def close(self):
            pass

        def wait_for_timeout(self, _):
            pass

    context = SimpleNamespace(
        new_page=Page,
        new_cdp_session=lambda _: SimpleNamespace(
            send=lambda _: {"frameTree": {"frame": {"id": "f1"}}},
            on=lambda *_: None,
            remove_listener=lambda *_: None,
            detach=lambda: None,
        ),
    )
    adapter = supplements_browser.SupplementBrowserTransport(
        SimpleNamespace(_context=context, config=BrowserAccessConfig()),
        doi=DOI_BOUND,
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", Capture)

    # Cancel immediately during native download loop
    with pytest.raises((TaskCancelled, SIWaitStopped)):
        adapter._native_file(
            "https://www.nature.com/s2.docx",
            source_page=ARTICLE_URL,
            output_dir=si_dir,
            max_bytes=1024 * 1024,
            timeout=10,
            cancel_check=lambda: True,
        )

    # Existing verified SI and unrelated tab download must remain intact; listeners cleaned
    assert delivered_si.read_bytes() == pdf_bytes(title="Already Saved SI")
    assert unrelated_file.read_bytes() == b"other-tab-bytes"
    assert len(removed_listeners) >= 1 or len(unrouted) >= 1


@pytest.mark.parametrize("exc_cls", [TaskCancelled, AcquisitionCancelledError])
def test_f3_expand_supplement_pages_and_figshare_propagate_cancellation(exc_cls):
    from aletheia_nexus.services.supplement_pages import expand_supplement_pages

    discovery = {
        "items": [
            {
                "kind": "page",
                "url": "https://www.nature.com/articles/s123/suppl",
                "page": "https://www.nature.com/articles/s123",
                "role": "SUPPLEMENT",
            }
        ],
        "excluded": [],
        "truncated": False,
    }

    def cancel_fetch(*_a, **_k):
        raise exc_cls("cancelled_in_page_expand")

    with pytest.raises(exc_cls):
        expand_supplement_pages(
            discovery,
            fetch=cancel_fetch,
            doi="10.1038/s41467-025-63844-x",
            title="Nature Cancel",
            timeout=5.0,
        )

    def cancel_json(*_a, **_k):
        raise exc_cls("cancelled_in_figshare")

    with pytest.raises(exc_cls):
        supplement_figshare.discover_publisher_attachments(
            doi="10.1063/figshare-cancel",
            title="AIP Figshare Cancel",
            allow_publisher_title=True,
            json_fetch=cancel_json,
        )


def test_f3_browser_page_fetch_and_read_pmc_evidence_propagate_cancellation(tmp_path):
    from aletheia_nexus.services.supplement_browser_repository import read_pmc_evidence

    checks = []

    def cancel_after_tab_scan():
        checks.append(1)
        return len(checks) >= 2

    class _FakeTab:
        url = "https://www.nature.com/articles/other"

        def is_closed(self):
            return False

    fake_context = SimpleNamespace(pages=[_FakeTab()])
    fake_session = SimpleNamespace(
        _ensure_started=lambda: fake_context,
        pump_events=lambda *_a: None,
        config=BrowserAccessConfig(),
    )
    adapter = supplements_browser.SupplementBrowserTransport(
        fake_session,
        doi=DOI_BOUND,
        cancel_check=cancel_after_tab_scan,
    )
    with pytest.raises(TaskCancelled):
        adapter.page_fetch(ARTICLE_URL, timeout=5.0, max_bytes=1024 * 1024)

    # read_pmc_evidence must propagate TaskCancelled immediately when cancel_check is True
    browser_stub = SimpleNamespace(
        session=fake_session,
        doi=DOI_BOUND,
        cancel_check=lambda: True,
        diagnostics=[],
    )
    with pytest.raises(TaskCancelled):
        read_pmc_evidence(
            browser_stub,
            "PMC12345.1",
            "https://pmc-oa-opendata.s3.amazonaws.com/metadata/PMC12345.1.json",
            tmp_path,
            1024 * 1024,
            5.0,
        )


def test_f3_standalone_acquire_many_cancelled_receipt_projects_partial_inventory(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    ctx = create_context(tmp_path / "lib", tmp_path / "ws")
    try:
        doi = "10.1000/standalone-many-cancel"
        html = _make_html(
            doi,
            [
                ("/files/s1.csv", "Supplementary Data 1"),
                ("/files/s2.csv", "Supplementary Data 2"),
            ],
        )
        svc = StandaloneSupplementService(ctx.library)

        def fake_page_fetch(*_a, **_k):
            return SimpleNamespace(
                text=html, final_url=ARTICLE_URL, body_truncated=False
            )

        seen_urls = []

        def fake_file_fetch(url, *, output_dir, **kwargs):
            seen_urls.append(url)
            if len(seen_urls) == 1:
                return _stage_file(output_dir, "s1.csv", b"a,b\n1,1\n", url)
            ctx.jobs.control(job["id"], "cancel")
            raise SIWaitStopped(TaskCancelled("cancelled_standalone_many"))

        req = PaperRequest(doi=doi, title="Standalone Many Cancel")
        job = ctx.jobs.submit(
            "si_acquisition",
            "Standalone many cancel",
            [asdict(req)],
            lambda task: svc.acquire_many(
                [req],
                context=task,
                metadata_lookup=lambda d: SimpleNamespace(
                    doi=d,
                    title="Standalone Many Cancel",
                    url=ARTICLE_URL,
                    authors=(),
                    journal="Nature",
                    year=2025,
                    publisher="Nature",
                ),
                pmc_lookup=lambda *_a: None,
                page_fetch=fake_page_fetch,
                file_fetch=fake_file_fetch,
            ),
        )
        receipt = wait_job(ctx.jobs, job["id"])
        assert receipt["status"] == "CANCELLED"
        assert receipt["finished_at"] is not None
        invs = extract_job_inventories(receipt)
        assert len(invs) == 1
        assert invs[0]["counts"]["by_status"].get("SAVED") == 1
        assert invs[0]["counts"]["by_status"].get("CANCELLED") == 1
        details = TasksPresenter(ctx).job_details(receipt)
        assert len(details["inventories"]) == 1
        assert any(a["status"] == "SAVED" for a in details["attachment_rows"])
    finally:
        ctx.jobs.close(wait=True)
        ctx.research.close()


def test_wiley01_standalone_acquire_many_cancelled_during_si_article_page_interaction_wait(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    ctx = create_context(tmp_path / "lib", tmp_path / "ws")
    try:
        doi = "10.1002/wiley-01-cancel"
        doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]

        sources = []
        supplement_inventory.record_source(
            sources,
            "article",
            "official_article",
            {"status": "INTERACTION_REQUIRED"},
            transport="browser",
        )
        discovery_inventory = supplement_inventory.reconcile_inventory(doi, sources, [])

        monkeypatch.setattr(
            standalone_supplements,
            "discover_supplement_candidates",
            lambda **_k: {
                "items": [],
                "inventory": discovery_inventory,
                "title": "Wiley Discovery Cancel Fixture",
                "errors": [
                    {
                        "status": "INTERACTION_REQUIRED",
                        "error": "attachment_interaction_required",
                    }
                ],
                "diagnostics": [],
                "truncated": False,
                "repository_provenance": None,
            },
        )

        fake_browser_session = SimpleNamespace(
            config=BrowserAccessConfig(),
            pump_events=lambda *_a: None,
        )
        svc = StandaloneSupplementService(ctx.library)
        req = PaperRequest(doi=doi, title="Wiley Discovery Cancel Fixture")
        raised: list[BaseException] = []

        def run_job(task):
            try:
                return svc.acquire_many(
                    [req],
                    context=task,
                    browser_session=fake_browser_session,
                    interaction_timeout=10.0,
                    metadata_lookup=lambda d: SimpleNamespace(
                        doi=d,
                        title="Wiley Discovery Cancel Fixture",
                        url="https://onlinelibrary.wiley.com/doi/10.1002/wiley-01-cancel",
                        authors=(),
                        journal="Wiley",
                        year=2025,
                        publisher="Wiley",
                    ),
                    pmc_lookup=lambda *_a: None,
                )
            except BaseException as exc:
                raised.append(exc)
                raise

        job = ctx.jobs.submit(
            "si_acquisition",
            "Wiley-01 discovery interaction cancel",
            [asdict(req)],
            run_job,
        )

        deadline = time.monotonic() + 5.0
        interaction_stage = None
        while time.monotonic() < deadline:
            snap = ctx.jobs.get(job["id"])
            if snap and snap.get("status") == "INTERACTION_REQUIRED":
                interaction_stage = (snap.get("interaction") or {}).get("stage")
                break
            time.sleep(0.02)
        assert interaction_stage == "si_article_page"

        ctx.jobs.control(job["id"], "cancel")
        receipt = wait_job(ctx.jobs, job["id"], timeout=5.0)

        assert len(raised) == 1 and isinstance(raised[0], TaskCancelled)
        assert receipt["status"] == "CANCELLED"
        assert receipt["finished_at"] is not None
        assert len(receipt["records"]) == 1

        rec = receipt["records"][0]
        assert rec["status"] == "CANCELLED"
        assert rec["inventory_path"] is not None
        assert rec["inventory"] is not None

        inv_path = (
            ctx.library.root
            / "SI"
            / "independent"
            / doi_hash
            / "json"
            / f"{doi_hash}.si-inventory.json"
        )
        assert inv_path.is_file()
        assert Path(rec["inventory_path"]) == inv_path
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        assert inv["delivery"]["stop_reason"] == "CANCELLED"
        assert inv["delivery"]["cancelled"] is True
        assert rec["inventory"]["delivery"]["stop_reason"] == "CANCELLED"
        assert rec["inventory"]["delivery"]["cancelled"] is True
    finally:
        ctx.jobs.close(wait=True)
        ctx.research.close()


def test_acquire_supplements_cancelled_during_discovery_persists_inventory_and_raises(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)

    def cancel_during_discovery(*_a, **_k):
        raise TaskCancelled("cancelled_during_article_discovery")

    with pytest.raises(TaskCancelled, match="cancelled_during_article_discovery"):
        acquire_supplements(
            main_pdf,
            library=lib,
            page_urls=[ARTICLE_URL],
            page_fetch=cancel_during_discovery,
        )

    inv_files = _find_inventories(main_pdf.parent / "SI")
    assert len(inv_files) == 1
    inv = json.loads(inv_files[0].read_text(encoding="utf-8"))
    assert inv["delivery"]["stop_reason"] == "CANCELLED"
    assert inv["delivery"]["cancelled"] is True
    assert inv["delivery"]["status"] == "CANCELLED"

    def skip_during_discovery(*_a, **_k):
        raise SIWaitStopped()

    skipped = acquire_supplements(
        main_pdf, library=lib, page_urls=[ARTICLE_URL], page_fetch=skip_during_discovery
    )
    assert skipped["status"] == "SKIPPED" and skipped["main_status_unchanged"]
    assert skipped["inventory"]["delivery"]["stop_reason"] == "INTERACTION_SKIPPED"
    assert not skipped["inventory"]["delivery"].get("cancelled")
    assert json.loads(inv_files[0].read_text("utf-8")) == skipped["inventory"]


@pytest.mark.parametrize("uses_browser_download_behavior", [False, True])
def test_native_file_removes_empty_browser_downloads_staging_when_no_unclaimed(
    tmp_path, monkeypatch, uses_browser_download_behavior
):
    si_dir = tmp_path / "SI"
    si_dir.mkdir()
    delivered_si = si_dir / "paper__SI-01.pdf"
    delivered_si.write_bytes(pdf_bytes(title="Already Saved SI"))
    si_json = si_dir / "json"
    si_json.mkdir()
    delivered_receipt = si_json / "paper__SI-01.pdf.attachment.json"
    delivered_receipt.write_text('{"status": "SAVED"}\n', encoding="utf-8")

    browser_downloads = si_dir / "_browser-downloads"
    staging = browser_downloads / "11111111222233334444555566667777"
    staging.mkdir(parents=True)
    # 32-hex GUID file written by CDP Fetch / download staging (not in owned_guids)
    guid_hex_file = staging / "0123456789abcdef0123456789abcdef"
    guid_hex_file.write_bytes(b"staged-binary-payload")

    class Capture:
        active = True
        _context_params = {}

        def __init__(self, _context, _directory):
            self.uses_browser_download_behavior = uses_browser_download_behavior
            self.handlers = {}
            self.session = SimpleNamespace(
                on=self.handlers.__setitem__,
                send=lambda *_: None,
                remove_listener=lambda *_: None,
            )
            self.staging_dir = staging

        def has_unclaimed_downloads(self, *_a, **_k):
            return False

        def wait(self, *_a, **_k):
            return None

        def close(self, **_k):
            pass

    class Page:
        main_frame = object()
        url = "https://www.nature.com/s2.docx"
        handlers = {}

        def route(self, pattern, *_a):
            pass

        def unroute(self, pattern, *_a):
            pass

        def on(self, name, handler):
            self.handlers[name] = handler

        def remove_listener(self, name, _handler):
            pass

        def goto(self, *_a, **_k):
            pass

        def is_closed(self):
            return False

        def close(self):
            pass

        def wait_for_timeout(self, _):
            pass

    context = SimpleNamespace(
        new_page=Page,
        new_cdp_session=lambda _: SimpleNamespace(
            send=lambda *_: {"frameTree": {"frame": {"id": "f1"}}},
            on=lambda *_: None,
            remove_listener=lambda *_: None,
            detach=lambda: None,
        ),
    )
    adapter = supplements_browser.SupplementBrowserTransport(
        SimpleNamespace(_context=context, config=BrowserAccessConfig()),
        doi=DOI_BOUND,
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", Capture)

    with pytest.raises((TaskCancelled, SIWaitStopped)):
        adapter._native_file(
            "https://www.nature.com/s2.docx",
            source_page=ARTICLE_URL,
            output_dir=si_dir,
            max_bytes=1024 * 1024,
            timeout=10,
            cancel_check=lambda: True,
        )

    assert not staging.exists()
    assert not browser_downloads.exists()
    assert delivered_si.read_bytes() == pdf_bytes(title="Already Saved SI")
    assert delivered_receipt.read_text(encoding="utf-8") == '{"status": "SAVED"}\n'
