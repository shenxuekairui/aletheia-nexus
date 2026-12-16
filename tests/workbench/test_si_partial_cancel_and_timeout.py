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


# ---------------------------------------------------------------------------
# R3: Historical SI inventory preservation across cancel/outage/limit/discovery shifts
# ---------------------------------------------------------------------------


def test_r3_bound_inventory_preserves_verified_history_across_cancel_outage_discovery_and_limits(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    si_dir = main_pdf.parent / "SI"

    def run_seq(step: str, *, names: str = "abc", stop=None, limit: int = 5):
        fetched: list[str] = []

        def page_fetch(*_a, **_k):
            if stop == "discovery":
                raise SIWaitStopped(TaskCancelled(f"discovery_stop_{step}"))
            if stop == "offline":
                raise TimeoutError("offline_outage")
            html = _make_html(
                DOI_BOUND,
                [
                    (f"/files/{ch}.csv", f"Supplementary Data {i + 1}")
                    for i, ch in enumerate(names)
                ],
            )
            return SimpleNamespace(
                text=html, final_url=ARTICLE_URL, body_truncated=False
            )

        def file_fetch(url, output_dir, **_k):
            leaf = url.rsplit("/", 1)[-1]
            fetched.append(leaf)
            if len(fetched) == stop:
                raise SIWaitStopped(TaskCancelled(f"file_stop_{step}"))
            return _stage_file(
                output_dir, leaf, f"col,val\n{leaf[0]},1\n".encode(), url
            )

        try:
            res = acquire_supplements(
                main_pdf,
                library=lib,
                page_urls=[ARTICLE_URL],
                page_fetch=page_fetch,
                file_fetch=file_fetch,
                max_files=limit,
            )
            status = res["status"]
        except TaskCancelled:
            status = "TaskCancelled"
        inv_file = _find_inventories(si_dir)[0]
        inv = json.loads(inv_file.read_text(encoding="utf-8"))
        return status, fetched, inv

    # 1. File-2 cancel -> 1 saved
    st1, _f1, inv1 = run_seq("file2_cancel", stop=2)
    assert st1 == "TaskCancelled"
    assert inv1["counts"]["unique_delivered_files"] == 1
    assert inv1["delivery"]["status"] == "PARTIAL"
    assert inv1["delivery"]["stop_reason"] == "CANCELLED"

    # 2. Immediate discovery cancel -> MUST preserve 1 saved file & never drop to 0 or COMPLETED
    st2, _f2, inv2 = run_seq("discovery_cancel", stop="discovery")
    assert st2 == "TaskCancelled"
    assert inv2["counts"]["unique_delivered_files"] == 1
    assert inv2["delivery"]["status"] == "PARTIAL"
    assert inv2["delivery"]["stop_reason"] == "CANCELLED"
    assert inv2["delivery"]["all_selected_candidates_delivered"] is False

    # 3. Retry completes remaining 2 files (total 3)
    st3, f3, inv3 = run_seq("retry")
    assert st3 == "COMPLETED"
    assert f3 == ["b.csv", "c.csv"]
    assert inv3["counts"]["unique_delivered_files"] == 3
    assert inv3["delivery"]["status"] == "COMPLETED"

    # 4. Outage -> preserves all 3 verified files, delivery.status != COMPLETED
    st4, _f4, inv4 = run_seq("outage", stop="offline")
    assert st4 == "FAILED"
    assert inv4["counts"]["unique_delivered_files"] == 3
    assert inv4["delivery"]["status"] == "PARTIAL"
    assert inv4["delivery"]["stop_reason"] is not None
    assert inv4["delivery"]["all_selected_candidates_delivered"] is False

    # 5. Retry after outage reuses all 3 without re-download
    st5, f5, inv5 = run_seq("retry_after_outage")
    assert st5 == "COMPLETED"
    assert f5 == []
    assert inv5["counts"]["unique_delivered_files"] == 3

    # 6. Discovery cancel after full -> preserves all 3 verified files
    st6, _f6, inv6 = run_seq("discovery_cancel_full", stop="discovery")
    assert st6 == "TaskCancelled"
    assert inv6["counts"]["unique_delivered_files"] == 3
    assert inv6["delivery"]["status"] == "PARTIAL"
    assert inv6["delivery"]["stop_reason"] == "CANCELLED"

    # 7. Discovery returns 0 candidates ('none') -> preserves all 3 verified files
    st7, _f7, inv7 = run_seq("none", names="")
    assert inv7["counts"]["unique_delivered_files"] == 3
    assert st7 != "COMPLETED"

    # 8. Reordered / fewer candidates & lowered max_files=1 -> preserves all 3 verified files
    st8, f8, inv8 = run_seq("fewer_and_limit1", names="cba", limit=1)
    assert f8 == []
    assert inv8["counts"]["unique_delivered_files"] == 3
    assert len(list(si_dir.glob("*.csv"))) == 3


def test_r3_bound_excludes_deleted_tampered_and_wrong_parent_historical_files(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    si_dir = main_pdf.parent / "SI"
    html = _make_html(
        DOI_BOUND,
        [
            ("/files/a.csv", "Supplementary Data 1"),
            ("/files/b.csv", "Supplementary Data 2"),
        ],
    )
    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, url.rsplit("/", 1)[-1], f"k,v\n{url[-5]},1\n".encode(), url
        ),
    )
    assert res["status"] == "COMPLETED"
    items = res["items"]
    # 1. Delete item 0 file; 2. Tamper item 1 file -> excluded from verified history -> offline returns FAILED
    Path(items[0]["path"]).unlink()
    Path(items[1]["path"]).write_text("tampered,999\n", encoding="utf-8")

    def offline_page(*_a, **_k):
        raise TimeoutError("offline")

    out = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=offline_page,
    )
    assert out["status"] == "FAILED"
    inv = json.loads(_find_inventories(si_dir)[0].read_text(encoding="utf-8"))
    assert inv["counts"]["unique_delivered_files"] == 0
    assert inv["delivery"]["status"] != "COMPLETED"

    # 3. Wrong-parent receipt triggers P1-1 entry guard (NEEDS_REVIEW, never reused or overwritten)
    lib2, main_pdf2 = _setup_bound_main(tmp_path / "wrong_parent_case", DOI_BOUND)
    html2 = _make_html(DOI_BOUND, [("/files/c.csv", "Supplementary Data 3")])
    res2 = acquire_supplements(
        main_pdf2,
        library=lib2,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html2, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, "c.csv", b"k,v\nc,1\n", url
        ),
    )
    assert res2["status"] == "COMPLETED"
    rec2 = Path(res2["items"][0]["source_record"])
    p2 = json.loads(rec2.read_text(encoding="utf-8"))
    p2["parent"]["doi"] = "10.1000/wrong-parent-doi"
    rec2.write_text(json.dumps(p2), encoding="utf-8")

    out2 = acquire_supplements(
        main_pdf2,
        library=lib2,
        page_urls=[ARTICLE_URL],
        page_fetch=offline_page,
    )
    assert out2["status"] == "NEEDS_REVIEW"
    assert out2["needs_review"] is True
    assert out2["evidence_issue"] == "PARENT_MISMATCH"


# ---------------------------------------------------------------------------
# R4: Inventory persistence failure -> PERSISTENCE_INCOMPLETE / cancel isolation
# ---------------------------------------------------------------------------


def test_r4_bound_inventory_write_failure_reports_persistence_incomplete_and_recovers_without_redownload(
    tmp_path, monkeypatch
):
    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    html = _make_html(
        DOI_BOUND,
        [
            ("/files/a.csv", "Supplementary Data 1"),
            ("/files/b.csv", "Supplementary Data 2"),
        ],
    )
    orig_atomic = supplements.atomic_json
    dl_calls: list[str] = []

    def deny_inv(path, *args, **kwargs):
        if str(path).endswith(".si-inventory.json"):
            raise PermissionError("denied inventory write")
        return orig_atomic(path, *args, **kwargs)

    def page_fetch(*_a, **_k):
        return SimpleNamespace(text=html, final_url=ARTICLE_URL, body_truncated=False)

    def file_fetch(url, output_dir, **_k):
        dl_calls.append(url.rsplit("/", 1)[-1])
        return _stage_file(
            output_dir, url.rsplit("/", 1)[-1], f"k,v\n{url[-5]},1\n".encode(), url
        )

    monkeypatch.setattr(supplements, "atomic_json", deny_inv)
    res_fail = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert res_fail["status"] == "PERSISTENCE_INCOMPLETE"
    assert res_fail["inventory_path"] is None
    assert res_fail["inventory_persisted"] is False
    assert res_fail["inventory"]["delivery"]["persisted"] is False
    assert (
        res_fail["inventory"]["delivery"]["persistence_error"]["status"]
        == "SI_INVENTORY_WRITE_FAILED"
    )
    assert any(
        e.get("status") == "SI_INVENTORY_WRITE_FAILED" for e in res_fail["errors"]
    )
    assert len(dl_calls) == 2

    # Zero deliveries + inventory write failure -> FAILED (not PERSISTENCE_INCOMPLETE or COMPLETED)
    lib_zero, pdf_zero = _setup_bound_main(tmp_path / "zero", "10.1000/r4-zero")
    res_zero = acquire_supplements(
        pdf_zero,
        library=lib_zero,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=_make_html("10.1000/r4-zero", []),
            final_url=ARTICLE_URL,
            body_truncated=False,
        ),
    )
    assert res_zero["status"] == "FAILED"
    assert res_zero["inventory_persisted"] is False
    assert res_zero["inventory_path"] is None

    # Restore write permission -> recovers COMPLETED with 0 re-downloads
    monkeypatch.setattr(supplements, "atomic_json", orig_atomic)
    # A scanner can briefly hold a newly replaced inventory on Windows.
    # Both the atomic writer and the caller must read back the actual bytes.
    read_text = Path.read_text
    blocked = []

    def transient_inventory_read(path, *args, **kwargs):
        if path.name.endswith(".si-inventory.json") and path.is_file():
            identity = (path.stat().st_ino, path.stat().st_mtime_ns)
            if identity in blocked:
                return read_text(path, *args, **kwargs)
            blocked.append(identity)
            raise PermissionError("inventory temporarily busy after replace")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", transient_inventory_read)
    dl_calls.clear()
    res_ok = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert blocked
    assert res_ok["status"] == "COMPLETED"
    assert res_ok["inventory_persisted"] is True
    assert res_ok["inventory_path"] is not None
    assert Path(res_ok["inventory_path"]).is_file()
    assert dl_calls == []
    assert [it["status"] for it in res_ok["items"]] == [
        "REUSED",
        "SAVED" if False else "REUSED",
    ]


def test_r4_cancel_plus_inventory_write_failure_does_not_read_stale_disk_inventory(
    tmp_path, monkeypatch
):
    from an_testkit.workbench import workbench_app_context

    _stub_offline_repo_discovery(monkeypatch)
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(doi=DOI_BOUND, title="R4 Cancel Write Fail", folder="分类")
        pdf = ctx.library.root / "分类" / "r4.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        write_pdf(pdf, title="R4 Cancel Write Fail")
        register_local_pdf(
            pdf, output_dir=pdf.parent, title="R4 Cancel Write Fail", doi=DOI_BOUND
        )
        sidecar = acquisition_sidecar_path(pdf)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {
                        "doi": DOI_BOUND,
                        "expected_title": "R4 Cancel Write Fail",
                    },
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
        ctx.library.scan()
        html = _make_html(
            DOI_BOUND,
            [
                ("/files/a.csv", "Supplementary Data 1"),
                ("/files/b.csv", "Supplementary Data 2"),
            ],
        )

        # Run 1 writes a stale inventory with 1 file
        def fetch_r1(url, output_dir, **_k):
            if url.endswith("a.csv"):
                return _stage_file(output_dir, "a.csv", b"k,v\n1,1\n", url)
            raise SIWaitStopped(TaskCancelled("r1_stop"))

        with pytest.raises(TaskCancelled):
            acquire_supplements(
                pdf,
                library=ctx.library,
                page_urls=[ARTICLE_URL],
                page_fetch=lambda *_a, **_k: SimpleNamespace(
                    text=html, final_url=ARTICLE_URL, body_truncated=False
                ),
                file_fetch=fetch_r1,
            )
        stale_inv = _find_inventories(pdf.parent / "SI")[0]
        assert stale_inv.is_file()

        # Run 2: deny inventory writes AND cancel during b.csv inside real TaskManager job
        orig_atomic = supplements.atomic_json

        def deny_inv(path, *args, **kwargs):
            if str(path).endswith(".si-inventory.json"):
                raise PermissionError("denied run2 write")
            return orig_atomic(path, *args, **kwargs)

        monkeypatch.setattr(supplements, "atomic_json", deny_inv)

        def fetch_r2(url, output_dir, **_k):
            raise SIWaitStopped(TaskCancelled("r2_cancel_with_write_error"))

        orig_acquire_supplements = supplements.acquire_supplements
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda main_path, **kw: orig_acquire_supplements(
                main_path,
                **{
                    **kw,
                    "page_urls": [ARTICLE_URL],
                    "page_fetch": lambda *_a, **_k: SimpleNamespace(
                        text=html, final_url=ARTICLE_URL, body_truncated=False
                    ),
                    "file_fetch": fetch_r2,
                },
            ),
        )

        job = ctx.jobs.submit(
            "si_acquisition",
            "R4 cancel + write failure",
            [asdict(req)],
            lambda task: reacquire_supplements_for_papers(
                ctx,
                [ctx.library.scan()["items"][0]["id"]],
                context=task,
            ),
        )
        receipt = wait_job(ctx.jobs, job["id"])
        assert receipt["status"] == "CANCELLED"
        rec = receipt["records"][0]
        assert rec["inventory_persisted"] is False
        assert rec["inventory_path"] is None
        assert rec["inventory"]["delivery"]["persisted"] is False
        assert any(
            d.get("status") == "SI_INVENTORY_WRITE_FAILED"
            for d in (rec.get("diagnostics") or [])
        )


# ---------------------------------------------------------------------------
# R5: Real subprocess os._exit across all 6 crash windows + orphan isolation
# ---------------------------------------------------------------------------


_R5_BOUND_RUNNER = r"""
import hashlib, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from pypdf import PdfWriter
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.services import supplement_figshare, supplement_repositories
from aletheia_nexus.services import supplements as bound
from aletheia_nexus.workbench.library import LibraryService

supplement_repositories.discover_pmc_attachments = lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []}
supplement_figshare.discover_publisher_attachments = lambda **_k: {"status": "NOT_FOUND", "items": [], "errors": [], "diagnostics": []}

base = Path(sys.argv[1])
case = sys.argv[2]
step = sys.argv[3]
doi = "10.1000/r5-bound-crash"
lib = LibraryService(base)
pdf = base / "main.pdf"
events = []

if step == "first":
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with pdf.open("wb") as fh:
        writer.write(fh)
    sc = acquisition_sidecar_path(pdf)
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(json.dumps({
        "schema": "aletheia-nexus/acquisition-record/v1",
        "status": "VERIFIED",
        "target": {"doi": doi, "expected_title": "R5 Crash Study"},
        "retrieval": {"sha256": sha256_file(pdf)},
        "pdf_validation": {"valid_pdf": True, "page_count": 1},
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
        "candidate": {"host_type": "publisher", "url": "https://www.nature.com/articles/r5", "url_type": "landing_page"},
    }), encoding="utf-8")
    lib.scan()

def keep(stage):
    (base / f"result-{step}.json").write_text(json.dumps({"stage": stage, "events": events}), encoding="utf-8")

def crash_if(target_case, *, when_step="first"):
    if step == when_step and case == target_case:
        keep(target_case)
        os._exit(73)

def page_fetch(*_a, **_k):
    html = (
        f'<html><head><meta name="citation_doi" content="{doi}"></head>'
        f'<body><a href="/files/a.csv">Supplementary Data 1</a><a href="/files/b.csv">Supplementary Data 2</a></body></html>'
    )
    return SimpleNamespace(text=html, final_url="https://www.nature.com/articles/r5", redirects=(), body_truncated=False)

def file_fetch(url, output_dir, **_k):
    leaf = url.rsplit("/", 1)[-1]
    events.append(leaf)
    part = Path(output_dir) / f".{leaf}.{uuid4().hex[:6]}.part"
    part.write_text(f"label,n\n{leaf[0]},1\n", encoding="utf-8")
    if leaf == "a.csv":
        crash_if("during_temp")
    if leaf == "b.csv":
        crash_if("second_file")
        if case == "crash_in_recovery":
            crash_if("crash_in_recovery", when_step="retry")
    return SimpleNamespace(local_path=part, sha256=sha256_file(part), final_url=url, content_type="text/csv")

orig_write_new = bound._write_new_json
orig_atomic = bound.atomic_json
orig_register = lib.register_attachment

def wrapped_write_new(path, *a, **k):
    if str(path).endswith(".attachment.json"):
        crash_if("pre_receipt")
        out = orig_write_new(path, *a, **k)
        crash_if("post_receipt")
        return out
    return orig_write_new(path, *a, **k)

def wrapped_register(*a, **k):
    out = orig_register(*a, **k)
    crash_if("pre_progress")
    return out

def wrapped_atomic(path, data, *a, **k):
    if str(path).endswith(".si-inventory.json"):
        unique = (data.get("counts") or {}).get("unique_delivered_files")
        if unique == 1:
            crash_if("pre_progress")
        if unique == 2:
            crash_if("during_inventory")
    return orig_atomic(path, data, *a, **k)

with (
    patch.object(bound, "_write_new_json", wrapped_write_new),
    patch.object(bound, "atomic_json", wrapped_atomic),
    patch.object(lib, "register_attachment", wrapped_register),
):
    out = bound.acquire_supplements(pdf, library=lib, page_fetch=page_fetch, file_fetch=file_fetch)
keep(out["status"])
"""


@pytest.mark.parametrize(
    "window",
    [
        "during_temp",
        "pre_receipt",
        "post_receipt",
        "pre_progress",
        "second_file",
        "during_inventory",
        "crash_in_recovery",
    ],
)
def test_r5_bound_all_six_crash_windows_and_recovery_crash_converge_without_duplicates(
    tmp_path, window
):
    import os
    import subprocess
    import sys

    runner = tmp_path / "r5_bound_runner.py"
    runner.write_text(_R5_BOUND_RUNNER, encoding="utf-8")
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)

    first_case = "pre_receipt" if window == "crash_in_recovery" else window
    # Run step=first
    proc1 = subprocess.run(
        [
            sys.executable,
            str(runner),
            str(lib_dir),
            first_case if window != "crash_in_recovery" else "pre_receipt",
            "first",
        ],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc1.returncode == 73, proc1.stderr

    si_dir = lib_dir / "SI"
    if window == "during_temp":
        # Window 1: .part must reside only inside staging dir, never in SI/ root
        assert not list(si_dir.glob("*.part"))
        assert list((si_dir / "json" / ".staging").rglob("*.part"))

    if window == "crash_in_recovery":
        proc_mid = subprocess.run(
            [sys.executable, str(runner), str(lib_dir), "crash_in_recovery", "retry"],
            env=env,
            timeout=30,
            capture_output=True,
            text=True,
        )
        assert proc_mid.returncode == 73, proc_mid.stderr

    # Cold-start recovery
    proc2 = subprocess.run(
        [
            sys.executable,
            str(runner),
            str(lib_dir),
            window if window != "crash_in_recovery" else "done",
            "retry",
        ],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    info2 = json.loads((lib_dir / "result-retry.json").read_text(encoding="utf-8"))
    assert info2["stage"] == "COMPLETED"

    # Second cold-start repeat check (0 downloads)
    proc3 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), "done", "repeat"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc3.returncode == 0, proc3.stderr
    info3 = json.loads((lib_dir / "result-repeat.json").read_text(encoding="utf-8"))
    assert info3["stage"] == "COMPLETED"
    assert info3["events"] == []

    # Final invariant: files == unique_shas == valid_receipts == library_records == inventory_count; 0 leftover parts/commits
    csv_files = sorted(si_dir.glob("*.csv"))
    unique_shas = {sha256_file(p) for p in csv_files}
    receipts = sorted((si_dir / "json").glob("*.attachment.json"))
    lib_rows = LibraryService(lib_dir).scan()["items"]
    assert len(lib_rows) == 1
    inv = json.loads(
        (si_dir / "json" / "main.si-inventory.json").read_text(encoding="utf-8")
    )
    assert len(csv_files) == 2
    assert [p.name for p in csv_files] == ["main__SI-01.csv", "main__SI-02.csv"]
    assert len(unique_shas) == 2
    assert len(receipts) == 2
    assert len(lib_rows[0]["attachments"]) == 2
    assert inv["counts"]["unique_delivered_files"] == 2
    assert not list(si_dir.rglob("*.part"))
    assert (
        not list((si_dir / "json" / ".commits").glob("*.commit.json"))
        if (si_dir / "json" / ".commits").exists()
        else True
    )


def test_r5_bound_unproven_commit_artifact_preserves_file_and_flags_needs_review(
    tmp_path, monkeypatch
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements

    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    main = validate_parser_input(main_pdf)
    si_dir = main_pdf.parent / "SI"
    si_json = si_dir / "json"
    commits_dir = si_json / ".commits"
    commits_dir.mkdir(parents=True, exist_ok=True)

    # Plant an unproven file at main__SI-01.csv whose bytes DO NOT match commit's sha256
    orphan = si_dir / "main__SI-01.csv"
    orphan.write_bytes(b"user-unproven-content\n")
    commit_file = commits_dir / "conflict123.commit.json"
    commit_file.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-commit/v1",
                "commit_id": "conflict123",
                "stage": "PREPARED",
                "target_path": str(orphan),
                "receipt_path": str(si_json / "main__SI-01.csv.attachment.json"),
                "temp_path": str(si_json / ".staging" / "missing.part"),
                "sha256": "f" * 64,
                "role": "SUPPLEMENT",
                "source_url_sha256": "e" * 64,
                "parent": {
                    "article_id": main.article_id,
                    "pdf_sha256": main.pdf_sha256,
                    "sidecar_sha256": main.sidecar_sha256,
                    "doi": main.doi,
                },
                "receipt": {},
            }
        ),
        encoding="utf-8",
    )

    html = _make_html(DOI_BOUND, [("/files/a.csv", "Supplementary Data 1")])
    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, "a.csv", b"k,v\na,1\n", url
        ),
    )
    assert orphan.read_bytes() == b"user-unproven-content\n"
    assert any(
        d.get("status") == "UNPROVEN_COMMIT_ARTIFACT" for d in res["diagnostics"]
    )
    ev = verify_bound_supplements(main, res, library=lib, root=lib.root)
    assert ev["category"] == "NEEDS_REVIEW"
    assert ev["evidence_issue"] == "UNPROVEN_COMMIT_ARTIFACT"


def test_r5_concurrent_bound_tasks_isolate_staging_dirs_and_number_uniquely(
    tmp_path, monkeypatch
):
    import concurrent.futures

    _stub_offline_repo_discovery(monkeypatch)
    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    folder = lib.root / "共享"
    folder.mkdir(parents=True, exist_ok=True)
    pdfs = []
    for idx, doi in enumerate(("10.1000/conc-a", "10.1000/conc-b"), 1):
        p = folder / f"paper{idx}.pdf"
        write_pdf(p, title=f"Concurrent {idx}")
        reg = register_local_pdf(
            p, output_dir=folder, title=f"Concurrent {idx}", doi=doi
        )
        sc = acquisition_sidecar_path(reg)
        sc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": doi, "expected_title": f"Concurrent {idx}"},
                    "retrieval": {"sha256": sha256_file(reg)},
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
        pdfs.append((reg, doi))
    lib.scan()

    barrier = threading.Barrier(2, timeout=10.0)

    def run_one(item):
        pdf_path, doi = item
        html = _make_html(doi, [(f"/files/{doi[-1]}.csv", "Supplementary Data 1")])

        def file_fetch(url, output_dir, **_k):
            # Both workers hold active .owner.lock staging dirs simultaneously
            barrier.wait()
            return _stage_file(
                output_dir, f"{doi[-1]}.csv", f"k,v\n{doi[-1]},1\n".encode(), url
            )

        return acquire_supplements(
            pdf_path,
            library=lib,
            page_urls=[ARTICLE_URL],
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=html, final_url=ARTICLE_URL, body_truncated=False
            ),
            file_fetch=file_fetch,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_one, pdfs))

    assert all(r["status"] == "COMPLETED" for r in results), [
        (r["status"], r.get("inventory_error"), r.get("evidence_issue"))
        for r in results
    ]
    assert (folder / "SI" / "paper1__SI-01.csv").is_file()
    assert (folder / "SI" / "paper2__SI-01.csv").is_file()
    assert not list((folder / "SI").rglob("*.part"))
    assert (
        not list((folder / "SI" / "json" / ".staging").glob("*"))
        if (folder / "SI" / "json" / ".staging").exists()
        else True
    )


def test_r4_bound_si_wait_stopped_cancel_with_write_failure_attaches_persistence_error(
    tmp_path, monkeypatch
):
    from an_testkit.workbench import workbench_app_context

    from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError

    _stub_offline_repo_discovery(monkeypatch)
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(doi=DOI_BOUND, title="R4 Bound SIWaitStopped", folder="分类")
        pdf = ctx.library.root / "分类" / "r4_stop.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        write_pdf(pdf, title="R4 Bound SIWaitStopped")
        register_local_pdf(
            pdf, output_dir=pdf.parent, title="R4 Bound SIWaitStopped", doi=DOI_BOUND
        )
        sidecar = acquisition_sidecar_path(pdf)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {
                        "doi": DOI_BOUND,
                        "expected_title": "R4 Bound SIWaitStopped",
                    },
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
        ctx.library.scan()

        orig_atomic = supplements.atomic_json

        def deny_inv(path, *args, **kwargs):
            if str(path).endswith(".si-inventory.json"):
                raise PermissionError("bound write denied during SIWaitStopped")
            return orig_atomic(path, *args, **kwargs)

        monkeypatch.setattr(supplements, "atomic_json", deny_inv)
        html = _make_html(DOI_BOUND, [("/files/a.csv", "Supplementary Data 1")])

        def page_fetch(*_a, **_k):
            return SimpleNamespace(
                text=html, final_url=ARTICLE_URL, body_truncated=False
            )

        def stop_fetch(*_a, **_k):
            raise SIWaitStopped(AcquisitionCancelledError("bound_per_file_loop_cancel"))

        with pytest.raises(TaskCancelled) as exc_info:
            acquire_supplements(
                pdf,
                library=ctx.library,
                page_urls=[ARTICLE_URL],
                page_fetch=page_fetch,
                file_fetch=stop_fetch,
            )
        assert exc_info.value.inventory_persisted is False
        assert (
            exc_info.value.si_persistence_error["status"] == "SI_INVENTORY_WRITE_FAILED"
        )

        orig_acq = supplements.acquire_supplements
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda main_path, **kw: orig_acq(
                main_path,
                **{
                    **kw,
                    "page_urls": [ARTICLE_URL],
                    "page_fetch": page_fetch,
                    "file_fetch": stop_fetch,
                },
            ),
        )
        job = ctx.jobs.submit(
            "si_acquisition",
            "Bound SIWaitStopped(AcquisitionCancelledError) + write failure",
            [asdict(req)],
            lambda task: reacquire_supplements_for_papers(
                ctx,
                [ctx.library.scan()["items"][0]["id"]],
                context=task,
            ),
        )
        receipt = wait_job(ctx.jobs, job["id"])
        assert receipt["status"] == "CANCELLED"
        rec = receipt["records"][0]
        assert rec["inventory_persisted"] is False
        assert rec["inventory_path"] is None
        assert rec["inventory"]["delivery"]["persisted"] is False
        assert any(
            d.get("status") == "SI_INVENTORY_WRITE_FAILED"
            for d in (rec.get("diagnostics") or [])
        )


# ---------------------------------------------------------------------------
# M1: Atomic Receipt/Journal Recovery, Safe Temp Cleanup, 4-Layer Evidence Matrix
# ---------------------------------------------------------------------------


def test_p1_2_legacy_15_byte_receipt_and_corrupt_sidecar_recover_idempotently_and_reject_orphan_or_conflict(
    tmp_path, monkeypatch
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements

    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path / "case_recover", DOI_BOUND)
    lib.scan()
    main = validate_parser_input(main_pdf)
    si_dir = main_pdf.parent / "SI"
    si_json = si_dir / "json"
    commits_dir = si_json / ".commits"
    commits_dir.mkdir(parents=True, exist_ok=True)

    # Plant a valid PDF attachment target, a truncated 15-byte receipt, a truncated PDF sidecar,
    # and a complete .commit.json proving provenance (simulating legacy mid-write exit).
    target_pdf = si_dir / f"{main_pdf.stem}__SI-01.pdf"
    target_pdf.write_bytes(pdf_bytes(title="Recovered SI PDF"))
    target_sha = sha256_file(target_pdf)
    rec_path = si_json / f"{target_pdf.name}.attachment.json"
    rec_path.write_text(
        '{\n  "schema": ', encoding="utf-8"
    )  # 14/15-byte truncated prefix
    pdf_sc_path = acquisition_sidecar_path(target_pdf)
    pdf_sc_path.write_text('{\n  "schema": ', encoding="utf-8")

    url1 = "https://www.nature.com/files/si1.pdf"
    url1_sha = hashlib.sha256(url1.encode()).hexdigest()
    receipt_payload = {
        "schema": "aletheia-nexus/attachment-source/v1",
        "acquired_at": "2026-12-14T00:00:00+00:00",
        "role": "SUPPLEMENT",
        "status": "SAVED",
        "candidate_id": supplement_inventory.candidate_id(
            {"role": "SUPPLEMENT", "url": url1}
        ),
        "parent": {
            "article_id": main.article_id,
            "pdf_sha256": main.pdf_sha256,
            "sidecar_sha256": main.sidecar_sha256,
            "doi": main.doi,
        },
        "sha256": target_sha,
        "source_page": ARTICLE_URL,
        "source_url": url1,
        "source_url_sha256": url1_sha,
        "final_url": url1,
        "link_label": "Supplementary Information",
    }
    commit_id = "11112222333344445555666677778888"
    (commits_dir / f"{commit_id}.commit.json").write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-commit/v1",
                "commit_id": commit_id,
                "stage": "TARGET_PUBLISHED",
                "target_path": str(target_pdf),
                "receipt_path": str(rec_path),
                "pdf_sidecar_path": str(pdf_sc_path),
                "temp_path": str(si_json / ".staging" / "missing.part"),
                "sha256": target_sha,
                "role": "SUPPLEMENT",
                "source_url_sha256": url1_sha,
                "parent": dict(receipt_payload["parent"]),
                "receipt": receipt_payload,
            }
        ),
        encoding="utf-8",
    )

    html = _make_html(
        DOI_BOUND,
        [
            ("/files/si1.pdf", "Supplementary Information"),
            ("/files/si2.csv", "Supplementary Data 2"),
        ],
    )
    fetched: list[str] = []

    def page_fetch(*_a, **_k):
        return SimpleNamespace(text=html, final_url=ARTICLE_URL, body_truncated=False)

    def file_fetch(url, output_dir, **_k):
        fetched.append(url.rsplit("/", 1)[-1])
        if url.endswith("si1.pdf"):
            pytest.fail("si1.pdf must be recovered and reused without re-download")
        return _stage_file(output_dir, "si2.csv", b"col,val\n2,2\n", url)

    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert res["status"] == "COMPLETED"
    assert fetched == ["si2.csv"]
    assert [it["status"] for it in res["items"]] == ["REUSED", "SAVED"]
    assert not (si_dir / f"{main_pdf.stem}__SI-02.pdf").exists()
    assert (si_dir / f"{main_pdf.stem}__SI-02.csv").is_file()
    assert json.loads(rec_path.read_text(encoding="utf-8"))["sha256"] == target_sha
    assert (
        validate_parser_input(target_pdf, sidecar_path=pdf_sc_path).document_role
        == "SUPPLEMENT"
    )
    assert len(lib.scan()["items"][0]["attachments"]) == 2
    assert (
        verify_bound_supplements(main, res, library=lib, root=lib.root)["category"]
        == "COMPLETE"
    )

    # Second run is strictly idempotent with 0 downloads
    fetched.clear()
    res_repeat = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert res_repeat["status"] == "COMPLETED"
    assert fetched == []

    # Case B: Truncated 15-byte receipt WITHOUT any .commit.json -> MUST NOT overwrite or re-download -> NEEDS_REVIEW
    lib_b, pdf_b = _setup_bound_main(tmp_path / "orphan_truncated", DOI_BOUND)
    lib_b.scan()
    si_b = pdf_b.parent / "SI"
    si_b_json = si_b / "json"
    si_b_json.mkdir(parents=True, exist_ok=True)
    orphan_csv = si_b / f"{pdf_b.stem}__SI-01.csv"
    orphan_csv.write_bytes(b"col,val\n1,1\n")
    orphan_rec = si_b_json / f"{orphan_csv.name}.attachment.json"
    orphan_rec.write_text('{\n  "schema": ', encoding="utf-8")

    b_calls: list[str] = []
    res_b = acquire_supplements(
        pdf_b,
        library=lib_b,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
        file_fetch=lambda url, output_dir, **_k: (
            b_calls.append(url),
            _stage_file(output_dir, "x.csv", b"col,val\n1,1\n", url),
        )[1],
    )
    assert res_b["status"] == "NEEDS_REVIEW"
    assert res_b["evidence_issue"] == "INVALID_RECEIPT"
    assert b_calls == []
    assert not (si_b / f"{pdf_b.stem}__SI-02.csv").exists()
    assert orphan_rec.read_text(encoding="utf-8") == '{\n  "schema": '

    # Case C: Valid conflicting receipt for ANOTHER parent + .commit.json -> preserved as CONFLICT_PRESERVED
    lib_c, pdf_c = _setup_bound_main(tmp_path / "conflict_receipt", DOI_BOUND)
    lib_c.scan()
    main_c = validate_parser_input(pdf_c)
    si_c = pdf_c.parent / "SI"
    si_c_json = si_c / "json"
    c_commits = si_c_json / ".commits"
    c_commits.mkdir(parents=True, exist_ok=True)
    c_target = si_c / f"{pdf_c.stem}__SI-01.csv"
    c_target.write_bytes(b"col,val\n9,9\n")
    c_sha = sha256_file(c_target)
    c_rec = si_c_json / f"{c_target.name}.attachment.json"
    foreign_receipt = {
        "schema": "aletheia-nexus/attachment-source/v1",
        "role": "SUPPLEMENT",
        "sha256": c_sha,
        "parent": {
            "article_id": "doi:10.1000/other-paper",
            "pdf_sha256": "0" * 64,
            "sidecar_sha256": "1" * 64,
            "doi": "10.1000/other-paper",
        },
    }
    c_rec.write_text(json.dumps(foreign_receipt), encoding="utf-8")
    cid_c = "aaaabbbbccccddddeeeeffff00001111"
    (c_commits / f"{cid_c}.commit.json").write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-commit/v1",
                "commit_id": cid_c,
                "stage": "TARGET_PUBLISHED",
                "target_path": str(c_target),
                "receipt_path": str(c_rec),
                "temp_path": str(si_c_json / ".staging" / "missing.part"),
                "sha256": c_sha,
                "role": "SUPPLEMENT",
                "parent": {
                    "article_id": main_c.article_id,
                    "pdf_sha256": main_c.pdf_sha256,
                    "sidecar_sha256": main_c.sidecar_sha256,
                    "doi": main_c.doi,
                },
                "receipt": {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "sha256": c_sha,
                    "parent": {
                        "article_id": main_c.article_id,
                        "pdf_sha256": main_c.pdf_sha256,
                        "sidecar_sha256": main_c.sidecar_sha256,
                        "doi": main_c.doi,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    res_c = acquire_supplements(
        pdf_c,
        library=lib_c,
        page_urls=[ARTICLE_URL],
        page_fetch=page_fetch,
    )
    assert res_c["status"] == "NEEDS_REVIEW"
    assert json.loads(c_rec.read_text(encoding="utf-8")) == foreign_receipt
    assert (
        json.loads((c_commits / f"{cid_c}.commit.json").read_text(encoding="utf-8"))[
            "stage"
        ]
        == "CONFLICT_PRESERVED"
    )


_M1_ATOMIC_CRASH_RUNNER = r"""
import json, os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from pypdf import PdfWriter
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.services import supplement_figshare, supplement_repositories
from aletheia_nexus.services import supplements as bound
from aletheia_nexus.workbench.library import LibraryService

supplement_repositories.discover_pmc_attachments = lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []}
supplement_figshare.discover_publisher_attachments = lambda **_k: {"status": "NOT_FOUND", "items": [], "errors": [], "diagnostics": []}

base = Path(sys.argv[1])
case = sys.argv[2]
step = sys.argv[3]
doi = "10.1000/m1-atomic-crash"
lib = LibraryService(base)
pdf = base / "main.pdf"
events = []

if step == "first":
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with pdf.open("wb") as fh:
        writer.write(fh)
    sc = acquisition_sidecar_path(pdf)
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(json.dumps({
        "schema": "aletheia-nexus/acquisition-record/v1",
        "status": "VERIFIED",
        "target": {"doi": doi, "expected_title": "M1 Atomic Crash"},
        "retrieval": {"sha256": sha256_file(pdf)},
        "pdf_validation": {"valid_pdf": True, "page_count": 1},
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
        "candidate": {"host_type": "publisher", "url": "https://www.nature.com/articles/m1", "url_type": "landing_page"},
    }), encoding="utf-8")
    lib.scan()

def keep(stage):
    (base / f"result-{step}.json").write_text(json.dumps({"stage": stage, "events": events}), encoding="utf-8")

def page_fetch(*_a, **_k):
    html = (
        f'<html><head><meta name="citation_doi" content="{doi}"></head>'
        f'<body><a href="/files/a.pdf">Supplementary Information</a><a href="/files/b.csv">Supplementary Data 2</a></body></html>'
    )
    return SimpleNamespace(text=html, final_url="https://www.nature.com/articles/m1", redirects=(), body_truncated=False)

def file_fetch(url, output_dir, **_k):
    leaf = url.rsplit("/", 1)[-1]
    events.append(leaf)
    part = Path(output_dir) / f".{leaf}.{uuid4().hex[:6]}.part"
    if leaf.endswith(".pdf"):
        w = PdfWriter()
        w.add_blank_page(width=140, height=140)
        with part.open("wb") as fh:
            w.write(fh)
    else:
        part.write_text(f"label,n\n{leaf[0]},1\n", encoding="utf-8")
    return SimpleNamespace(local_path=part, sha256=sha256_file(part), final_url=url, content_type="application/octet-stream")

real_dump = json.dump
real_replace = os.replace

def interrupt_dump(data, fh, *args, **kwargs):
    fname = str(getattr(fh, "name", ""))
    if step == "first" and case == "mid_receipt_part" and ".attachment.json." in fname and fname.endswith(".part"):
        fh.write('{\n  "schema": ')
        fh.flush()
        os.fsync(fh.fileno())
        keep(case)
        os._exit(73)
    return real_dump(data, fh, *args, **kwargs)

def interrupt_replace(tmp, dst, *args, **kwargs):
    dst_s = str(dst)
    if Path(dst).resolve().is_relative_to(base.resolve()) and Path(tmp).is_file():
        if step == "first":
            if case == "commit_part" and dst_s.endswith(".commit.json"):
                keep(case)
                os._exit(73)
            if case == "registry_part" and dst_s.endswith(".si-temps.json"):
                keep(case)
                os._exit(73)
            if case == "sidecar_part" and dst_s.endswith(".acquisition.json"):
                keep(case)
                os._exit(73)
            if case == "inventory_part" and dst_s.endswith(".si-inventory.json") and list(base.rglob("*.attachment.json")):
                keep(case)
                os._exit(73)
        elif step == "mid_recovery" and case == "reexit_in_recovery" and dst_s.endswith(".si-inventory.json"):
            keep(case)
            os._exit(73)
    return real_replace(tmp, dst, *args, **kwargs)

with patch.object(json, "dump", interrupt_dump), patch.object(os, "replace", interrupt_replace):
    out = bound.acquire_supplements(pdf, library=lib, page_fetch=page_fetch, file_fetch=file_fetch)
keep(out["status"])
"""


@pytest.mark.slow
@pytest.mark.parametrize(
    "window",
    [
        "mid_receipt_part",
        "commit_part",
        "registry_part",
        "sidecar_part",
        "inventory_part",
        "reexit_in_recovery",
    ],
)
def test_p1_2_new_atomic_part_windows_and_recovery_reexit_converge_with_zero_duplicates(
    tmp_path, window
):
    import os
    import subprocess
    import sys

    runner = tmp_path / "m1_atomic_runner.py"
    runner.write_text(_M1_ATOMIC_CRASH_RUNNER, encoding="utf-8")
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)

    first_case = "mid_receipt_part" if window == "reexit_in_recovery" else window
    proc1 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), first_case, "first"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc1.returncode == 73, proc1.stderr

    if window == "reexit_in_recovery":
        proc_mid = subprocess.run(
            [
                sys.executable,
                str(runner),
                str(lib_dir),
                "reexit_in_recovery",
                "mid_recovery",
            ],
            env=env,
            timeout=30,
            capture_output=True,
            text=True,
        )
        assert proc_mid.returncode == 73, proc_mid.stderr

    proc2 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), window, "retry"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert (
        json.loads((lib_dir / "result-retry.json").read_text(encoding="utf-8"))["stage"]
        == "COMPLETED"
    )

    proc3 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), window, "repeat"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc3.returncode == 0, proc3.stderr
    rep3 = json.loads((lib_dir / "result-repeat.json").read_text(encoding="utf-8"))
    assert rep3["stage"] == "COMPLETED"
    assert rep3["events"] == []

    si_dir = lib_dir / "SI"
    assert (si_dir / "main__SI-01.pdf").is_file()
    assert (si_dir / "main__SI-02.csv").is_file()
    assert len(list(si_dir.glob("main__SI-*.*"))) == 2
    assert len(list((si_dir / "json").glob("*.attachment.json"))) == 2
    assert not list(si_dir.rglob("*.part"))
    assert not list(si_dir.rglob("*.lock"))
    assert not (si_dir / "json" / ".staging").exists()
    assert not (si_dir / "json" / ".commits").exists()


def test_p2_cleanup_stale_temps_preserves_concurrent_active_and_user_files_and_defers_windows_lock(
    tmp_path, monkeypatch
):
    si_dir = tmp_path / "SI"
    records_dir = si_dir / "json"
    commits_dir = records_dir / ".commits"
    staging_root = records_dir / ".staging"
    commits_dir.mkdir(parents=True, exist_ok=True)
    staging_root.mkdir(parents=True, exist_ok=True)

    # User / unknown files that MUST NEVER be deleted
    user_txt = records_dir / "user_notes.txt"
    user_txt.write_text("do not delete", encoding="utf-8")
    user_part = records_dir / f"main.si-inventory.json.{'a' * 32}.part"
    user_part.write_text('{"custom_user_json": true}', encoding="utf-8")
    user_prefix_part = records_dir / f"main__SI-01.csv.attachment.json.{'b' * 32}.part"
    user_prefix_part.write_text("plain user text not json", encoding="utf-8")
    sibling_part = records_dir / f"other_paper.si-inventory.json.{'c' * 32}.part"
    sibling_part.write_text(
        '{"schema": "aletheia-nexus/supplement-inventory/v1"}', encoding="utf-8"
    )

    # Stale AN .part files that SHOULD be cleaned when no active owner lock exists
    stale_inv_part = records_dir / f"main.si-inventory.json.{'d' * 32}.part"
    stale_inv_part.write_text('{\n  "schema": "aletheia-nexus/', encoding="utf-8")
    stale_commit_part = commits_dir / f"{'e' * 32}.commit.json.{'f' * 32}.part"
    stale_commit_part.write_text(
        '{"schema": "aletheia-nexus/attachment-commit/v1"}', encoding="utf-8"
    )
    stale_temps_part = records_dir / f".si-temps.json.{'1' * 32}.part"
    stale_temps_part.write_text(
        '{"schema": "aletheia-nexus/si-temp-registry/v1"}', encoding="utf-8"
    )

    # Case 1: Active concurrent .owner.lock held -> skip unbound .part cleanup & keep active staging
    active_token = "a" * 32
    active_sdir = staging_root / active_token
    active_sdir.mkdir(parents=True, exist_ok=True)
    active_lock = active_sdir / ".owner.lock"
    handle = supplements._acquire_owner_lock(active_lock)
    try:
        supplements._cleanup_stale_temps(si_dir, records_dir, inventory_stem="main")
        assert stale_inv_part.is_file()
        assert stale_commit_part.is_file()
        assert stale_temps_part.is_file()
        assert active_sdir.is_dir()
    finally:
        supplements._release_owner_lock(handle, active_lock)

    # Case 2: Owner lock released -> cleans ONLY stale AN artifacts, preserves user & sibling files
    diags: list[dict] = []
    supplements._cleanup_stale_temps(
        si_dir, records_dir, inventory_stem="main", diagnostics=diags
    )
    assert not stale_inv_part.exists()
    assert not stale_commit_part.exists()
    assert not stale_temps_part.exists()
    assert not active_sdir.exists()
    assert user_txt.read_text(encoding="utf-8") == "do not delete"
    assert user_part.is_file()
    assert user_prefix_part.is_file()
    assert sibling_part.is_file()

    # Case 3: Windows sharing violation (WinError 32) during cleanup records TEMP_CLEANUP_DEFERRED without raising
    locked_part = records_dir / f"main.si-inventory.json.{'9' * 32}.part"
    locked_part.write_text('{\n  "schema": "aletheia-nexus/', encoding="utf-8")
    orig_unlink = Path.unlink

    def deny_unlink(self, *a, **kw):
        if self == locked_part:
            err = PermissionError("sharing violation")
            err.winerror = 32
            raise err
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    diags_err: list[dict] = []
    supplements._cleanup_stale_temps(
        si_dir, records_dir, inventory_stem="main", diagnostics=diags_err
    )
    assert any(d.get("status") == "TEMP_CLEANUP_DEFERRED" for d in diags_err)


def test_p1_2_cross_device_link_fallback_writes_atomic_part_with_fsync(
    tmp_path, monkeypatch
):
    import errno
    import os

    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path, DOI_BOUND)
    html = _make_html(DOI_BOUND, [("/files/a.csv", "Supplementary Data 1")])
    orig_link = os.link

    def fake_exdev(src, dst):
        if Path(dst).parent == main_pdf.parent / "SI":
            raise OSError(errno.EXDEV, "cross-device link")
        return orig_link(src, dst)

    monkeypatch.setattr(os, "link", fake_exdev)
    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, "a.csv", b"k,v\na,1\n", url
        ),
    )
    assert res["status"] == "COMPLETED"
    assert (main_pdf.parent / "SI" / f"{main_pdf.stem}__SI-01.csv").is_file()
    assert not list((main_pdf.parent / "SI").rglob("*.part"))


def test_p1_4_four_layer_evidence_matrix_and_rename_and_local_attachment(
    tmp_path, monkeypatch
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.supplement_evidence import (
        verify_attachment_receipt_file,
        verify_bound_supplements,
        verify_standalone_supplements,
    )

    _stub_offline_repo_discovery(monkeypatch)
    lib, main_pdf = _setup_bound_main(tmp_path / "matrix", DOI_BOUND)
    lib.scan()
    html = _make_html(DOI_BOUND, [("/files/a.csv", "Supplementary Data 1")])
    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, "a.csv", b"k,v\na,1\n", url
        ),
    )
    assert res["status"] == "COMPLETED"

    # Also create a second paper in library for other_parent conflict test
    other_pdf = lib.root / "分类" / "other.pdf"
    write_pdf(other_pdf, title="Other Paper")
    register_local_pdf(
        other_pdf,
        output_dir=other_pdf.parent,
        title="Other Paper",
        doi="10.1000/other-paper",
    )
    acquisition_sidecar_path(other_pdf).write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {
                    "doi": "10.1000/other-paper",
                    "expected_title": "Other Paper",
                },
                "retrieval": {"sha256": sha256_file(other_pdf)},
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
            }
        ),
        encoding="utf-8",
    )
    other_row = next(r for r in lib.scan()["items"] if Path(r["pdf_path"]) == other_pdf)

    inv_path = Path(res["inventory_path"])
    src_path = Path(res["items"][0]["source_record"])
    idx_path = lib.state_path
    orig_inv = inv_path.read_bytes()
    orig_src = src_path.read_bytes()
    orig_idx = idx_path.read_bytes()
    main = validate_parser_input(main_pdf)

    expectations = {
        "baseline": ("COMPLETE", None),
        "drop_binding": ("SI_INCOMPLETE", "MISSING_LIBRARY_BINDING"),
        "no_library": ("SI_INCOMPLETE", "MISSING_LIBRARY_BINDING"),
        "invalid_digest": ("NEEDS_REVIEW", "LIBRARY_CONFLICT"),
        "wrong_role": ("NEEDS_REVIEW", "LIBRARY_CONFLICT"),
        "parent_not_found": ("NEEDS_REVIEW", "LIBRARY_CONFLICT"),
        "other_parent": ("NEEDS_REVIEW", "LIBRARY_CONFLICT"),
        "library_unavailable": ("NEEDS_REVIEW", "LIBRARY_UNAVAILABLE"),
        "inventory_empty": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "wrong_digest_inside": ("NEEDS_REVIEW", "INVENTORY_MISMATCH"),
        "counts": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "counts_type": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "delivery_type": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "entries_type": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "failed_entry": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "partial_delivery": ("SI_INCOMPLETE", "INCOMPLETE_INVENTORY"),
        "no_coverage": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "bad_parent": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "broken_json": ("SI_INCOMPLETE", "INVALID_INVENTORY"),
        "no_receipt": ("NEEDS_REVIEW", "MISSING_RECEIPT"),
        "receipt_hash": ("NEEDS_REVIEW", "RECEIPT_MISMATCH"),
        "receipt_doi_type": ("NEEDS_REVIEW", "INVALID_RECEIPT"),
        "missing_source": ("NEEDS_REVIEW", "PARENT_MISMATCH"),
    }

    for mode, (exp_cat, exp_issue) in expectations.items():
        try:
            d = json.loads(orig_inv)
            db = json.loads(orig_idx)
            sr = json.loads(orig_src)
            att = next(iter(db["attachments"].values()))
            if mode == "drop_binding":
                db["attachments"] = {}
            elif mode == "no_library":
                idx_path.unlink()
            elif mode == "invalid_digest":
                att["sha256"] = "c" * 64
            elif mode == "wrong_role":
                att["role"] = "SOURCE_DATA"
            elif mode == "parent_not_found":
                att["parent_id"] = "paper_missing"
            elif mode == "other_parent":
                att["parent_id"] = other_row["id"]
                att["parent_sha256"] = other_row["pdf_sha256"]
            elif mode == "library_unavailable":
                idx_path.write_text("{", encoding="utf-8")
            elif mode == "inventory_empty":
                d["entries"] = []
                d["counts"]["discovered_candidates"] = 0
                d["counts"]["selected_candidates"] = 0
                d["counts"]["delivered_candidates"] = 0
                d["counts"]["unique_delivered_files"] = 0
                d["counts"]["by_status"] = {}
            elif mode == "wrong_digest_inside":
                d["entries"][0]["delivery"]["sha256"] = "b" * 64
            elif mode == "counts":
                d["counts"]["unique_delivered_files"] = 50
            elif mode == "counts_type":
                d["counts"] = ["bad"]
            elif mode == "delivery_type":
                d["delivery"] = ["FAILED"]
            elif mode == "entries_type":
                d["entries"] = 2
            elif mode == "failed_entry":
                d["entries"][0]["delivery"]["status"] = "FAILED"
            elif mode == "partial_delivery":
                d["delivery"]["status"] = "PARTIAL"
                d["delivery"]["all_selected_candidates_delivered"] = False
            elif mode == "no_coverage":
                d["delivery"]["all_selected_candidates_delivered"] = False
            elif mode == "bad_parent":
                d["doi"] = "10.1000/unrelated"
            elif mode == "receipt_hash":
                sr["sha256"] = "f" * 64
            elif mode == "receipt_doi_type":
                sr["parent"]["doi"] = ["bad"]
            elif mode == "missing_source":
                sr["parent"]["doi"] = "10.1000/wrong"

            if sr != json.loads(orig_src):
                src_path.write_text(json.dumps(sr), encoding="utf-8")
            if mode not in {"no_library", "library_unavailable"} and db != json.loads(
                orig_idx
            ):
                idx_path.write_text(json.dumps(db), encoding="utf-8")
            if mode == "no_receipt":
                src_path.unlink()
            inv_path.write_text(
                "{" if mode == "broken_json" else json.dumps(d), encoding="utf-8"
            )

            ev = verify_bound_supplements(main, res, library=lib, root=lib.root)
            assert ev["category"] == exp_cat, (mode, ev)
            assert ev["evidence_issue"] == exp_issue, (mode, ev)
        finally:
            inv_path.write_bytes(orig_inv)
            src_path.write_bytes(orig_src)
            idx_path.write_bytes(orig_idx)

    # Legal execute_rename relocation preserves COMPLETE and sets resolved_path != historical_path
    paper_row = next(r for r in lib.scan()["items"] if Path(r["pdf_path"]) == main_pdf)
    preview = lib.preview_rename([paper_row["id"]], "renamed_study", folder="已整理")
    assert preview["executable"] == 1
    rename_res = lib.execute_rename(preview)
    assert rename_res["status"] == "COMPLETED"
    moved_pdf = Path(preview["items"][0]["new_path"])
    moved_main = validate_parser_input(moved_pdf)
    ev_moved = verify_bound_supplements(moved_main, res, library=lib, root=lib.root)
    assert ev_moved["category"] == "COMPLETE"
    assert (
        ev_moved["resolved_items"][0]["resolved_path"]
        != ev_moved["resolved_items"][0]["historical_path"]
    )
    assert Path(ev_moved["resolved_items"][0]["resolved_path"]).is_file()

    # local-attachment/v1 without parent.doi passes verify_attachment_receipt_file
    local_att = tmp_path / "local.csv"
    local_att.write_text("a,b\n1,2\n", encoding="utf-8")
    imported = lib.import_attachment(
        paper_row["id"], local_att, role="SOURCE_DATA", title="Local Data"
    )
    rc_local = verify_attachment_receipt_file(
        Path(imported["source"]),
        expected_parent=moved_main,
        file_path=Path(imported["path"]),
        roots=(lib.root,),
        standalone=False,
    )
    assert rc_local["valid"] is True

    # verify_standalone_supplements (DOI_ONLY): PERSISTENCE_INCOMPLETE -> local_repair_only when prior_inventory covers all
    svc = StandaloneSupplementService(lib)
    st_doi = "10.1000/m1-standalone-ev"
    st_html = _make_html(st_doi, [("/files/s1.csv", "Supplementary Data 1")])
    orig_st_atomic = standalone_supplements.atomic_json
    monkeypatch.setattr(
        standalone_supplements,
        "atomic_json",
        lambda p, *a, **k: (
            (_ for _ in ()).throw(PermissionError("denied"))
            if str(p).endswith(".si-inventory.json")
            else orig_st_atomic(p, *a, **k)
        ),
    )
    st_res = svc.acquire(
        st_doi,
        title="Standalone EV",
        metadata_lookup=lambda d: SimpleNamespace(
            doi=d,
            title="Standalone EV",
            url=ARTICLE_URL,
            authors=(),
            journal="Nature",
            year=2025,
            publisher="Nature",
        ),
        pmc_lookup=lambda *_a: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=st_html, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, "s1.csv", b"a,b\n1,1\n", url
        ),
    )
    assert st_res["status"] == "PERSISTENCE_INCOMPLETE"
    ev_st = verify_standalone_supplements(
        st_doi,
        library=lib,
        supplements_data=st_res,
        prior_inventory=st_res["inventory"],
    )
    assert ev_st["category"] == "SI_INCOMPLETE"
    assert ev_st["evidence_issue"] == "PERSISTENCE_INCOMPLETE"
    assert ev_st["local_repair_only"] is True
    assert ev_st["needs_network"] is False
    assert ev_st["verified_local_count"] == 1

    # Corrupt standalone receipt -> NEEDS_REVIEW
    st_rec = Path(st_res["items"][0]["source_record"])
    st_rec.write_text('{\n  "schema": ', encoding="utf-8")
    ev_st_bad = verify_standalone_supplements(
        st_doi, library=lib, supplements_data=st_res
    )
    assert ev_st_bad["category"] == "NEEDS_REVIEW"
    assert ev_st_bad["evidence_issue"] == "INVALID_RECEIPT"


def test_m1_gate2_regressions_exdev_journal_lock_orphan_and_evidence_boundaries(
    tmp_path, monkeypatch
):
    import errno
    import os
    import subprocess
    import sys

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.supplement_evidence import (
        verify_attachment_receipt_file,
        verify_bound_supplements,
        verify_standalone_supplements,
    )
    from aletheia_nexus.services.supplements import (
        _ACTIVE_STAGING_TOKENS,
        _cleanup_stale_temps,
        _register_staging_dir,
        _unregister_staging_dir,
    )

    _stub_offline_repo_discovery(monkeypatch)

    # 1. Legacy attachment-source/v1 without parent.doi & SimpleNamespace without .doi
    leg_dir = tmp_path / "legacy_ns"
    lib_leg, mp_leg = _setup_bound_main(leg_dir, DOI_BOUND)
    lib_leg.scan()
    main_leg = validate_parser_input(mp_leg)
    si_leg = mp_leg.parent / "SI"
    si_leg_json = si_leg / "json"
    si_leg_json.mkdir(parents=True, exist_ok=True)
    f_leg = si_leg / f"{mp_leg.stem}__SI-01.csv"
    f_leg.write_text("k,v\n1,2\n", encoding="utf-8")
    r_leg = si_leg_json / f"{f_leg.name}.attachment.json"
    r_leg_payload = {
        "schema": "aletheia-nexus/attachment-source/v1",
        "role": "SUPPLEMENT",
        "sha256": sha256_file(f_leg),
        "parent": {
            "article_id": main_leg.article_id,
            "pdf_sha256": main_leg.pdf_sha256,
            "sidecar_sha256": main_leg.sidecar_sha256,
        },
    }
    r_leg.write_text(json.dumps(r_leg_payload), encoding="utf-8")
    ns_parent = SimpleNamespace(
        article_id=main_leg.article_id,
        pdf_sha256=main_leg.pdf_sha256,
        sidecar_sha256=main_leg.sidecar_sha256,
    )
    ok_ns = verify_attachment_receipt_file(
        r_leg,
        expected_parent=ns_parent,
        file_path=f_leg,
        roots=(lib_leg.root,),
        standalone=False,
    )
    assert ok_ns["valid"] is True
    # Explicit empty or wrong parent.doi must still fail
    r_leg.write_text(
        json.dumps({**r_leg_payload, "parent": {**r_leg_payload["parent"], "doi": ""}}),
        encoding="utf-8",
    )
    assert (
        verify_attachment_receipt_file(
            r_leg,
            expected_parent=main_leg,
            file_path=f_leg,
            roots=(lib_leg.root,),
            standalone=False,
        )["issue"]
        == "INVALID_RECEIPT"
    )
    r_leg.write_text(
        json.dumps(
            {
                **r_leg_payload,
                "parent": {**r_leg_payload["parent"], "doi": "10.1000/wrong"},
            }
        ),
        encoding="utf-8",
    )
    assert (
        verify_attachment_receipt_file(
            r_leg,
            expected_parent=main_leg,
            file_path=f_leg,
            roots=(lib_leg.root,),
            standalone=False,
        )["issue"]
        == "PARENT_MISMATCH"
    )

    # 2. EXDEV fallback records target_part in .si-temps.json and cleans up after crash before os.replace
    exdev_dir = tmp_path / "exdev"
    lib_ex, mp_ex = _setup_bound_main(exdev_dir, DOI_BOUND)
    lib_ex.scan()
    html_ex = _make_html(DOI_BOUND, [("/files/ex.csv", "Supplementary Data 1")])
    orig_link = os.link
    orig_replace = os.replace

    def fake_exdev_link(src, dst):
        raise OSError(errno.EXDEV, "cross-device link not permitted")

    def crash_on_target_replace(src, dst):
        if "__SI-01.csv" in str(dst) and str(src).endswith(".part"):
            raise RuntimeError("simulated_crash_before_target_replace")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "link", fake_exdev_link)
        mp.setattr(os, "replace", crash_on_target_replace)
        res_crash = acquire_supplements(
            mp_ex,
            library=lib_ex,
            page_urls=[ARTICLE_URL],
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=html_ex, final_url=ARTICLE_URL, body_truncated=False
            ),
            file_fetch=lambda url, output_dir, **_k: _stage_file(
                output_dir, "ex.csv", b"a,b\n1,1\n", url
            ),
        )
        assert res_crash["status"] != "COMPLETED"
    assert orig_link is not None
    # Note: on in-process RuntimeError, target_part cleanup runs in finally; simulate dead-process leftover target_part too
    ex_records = mp_ex.parent / "SI" / "json"
    leftover_tp = mp_ex.parent / "SI" / f"{mp_ex.stem}__SI-01.csv.{'a' * 32}.part"
    leftover_tp.write_bytes(b"a,b\n1,1\n")
    _register_staging_dir(
        ex_records,
        "b" * 32,
        ex_records / ".staging" / ("b" * 32),
        ex_records / ".staging" / ("b" * 32) / ".owner.lock",
    )
    from aletheia_nexus.services.supplements import _record_staging_temp_path

    _record_staging_temp_path(ex_records, "b" * 32, leftover_tp)
    with monkeypatch.context() as mp:
        # Remove in-process token so _cleanup_stale_temps treats token b*32 as a dead crash residue
        _ACTIVE_STAGING_TOKENS.clear()
        res_ok = acquire_supplements(
            mp_ex,
            library=lib_ex,
            page_urls=[ARTICLE_URL],
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=html_ex, final_url=ARTICLE_URL, body_truncated=False
            ),
            file_fetch=lambda url, output_dir, **_k: _stage_file(
                output_dir, "ex.csv", b"a,b\n1,1\n", url
            ),
        )
    assert res_ok["status"] == "COMPLETED"
    assert not leftover_tp.exists()

    # 3. Per-directory _ACTIVE_STAGING_TOKENS isolation
    dir_a = tmp_path / "iso_a" / "SI"
    rec_a = dir_a / "json"
    dir_b = tmp_path / "iso_b" / "SI"
    rec_b = dir_b / "json"
    rec_a.mkdir(parents=True, exist_ok=True)
    rec_b.mkdir(parents=True, exist_ok=True)
    stale_b_part = rec_b / f"main.si-inventory.json.{'c' * 32}.part"
    stale_b_part.write_text('{"schema": "aletheia-nexus/', encoding="utf-8")
    tok_a = "d" * 32
    sdir_a = rec_a / ".staging" / tok_a
    sdir_a.mkdir(parents=True, exist_ok=True)
    _register_staging_dir(rec_a, tok_a, sdir_a, sdir_a / ".owner.lock")
    try:
        _cleanup_stale_temps(dir_b, rec_b)
        assert not stale_b_part.exists()
    finally:
        _unregister_staging_dir(rec_a, tok_a, sdir_a, None, sdir_a / ".owner.lock")

    # 4. Cross-process .journal.lock contention -> _cleanup_stale_temps records TEMP_CLEANUP_DEFERRED cleanly
    contend_dir = tmp_path / "contend" / "SI"
    contend_rec = contend_dir / "json"
    contend_rec.mkdir(parents=True, exist_ok=True)
    protected_inv_part = contend_rec / f"paper.si-inventory.json.{'e' * 32}.part"
    protected_inv_part.write_text('{"schema": "aletheia-nexus/', encoding="utf-8")
    lock_file = contend_rec / ".journal.lock"
    ready_file = tmp_path / "lock_ready.txt"
    release_file = tmp_path / "lock_release.txt"
    holder_code = "\n".join(
        [
            "import os, sys, time",
            "from pathlib import Path",
            "lp = Path(sys.argv[1]); rf = Path(sys.argv[2]); rel = Path(sys.argv[3])",
            "h = lp.open('a+b')",
            "if h.seek(0, 2) == 0:",
            "    h.write(b'0'); h.flush()",
            "h.seek(0)",
            "if os.name == 'nt':",
            "    import msvcrt",
            "    msvcrt.locking(h.fileno(), msvcrt.LK_NBLCK, 1)",
            "else:",
            "    import fcntl",
            "    fcntl.flock(h.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)",
            "rf.write_text('ready', encoding='utf-8')",
            "while not rel.exists():",
            "    time.sleep(0.02)",
            "if os.name == 'nt':",
            "    msvcrt.locking(h.fileno(), msvcrt.LK_UNLCK, 1)",
            "else:",
            "    fcntl.flock(h.fileno(), fcntl.LOCK_UN)",
            "h.close()",
        ]
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            holder_code,
            str(lock_file),
            str(ready_file),
            str(release_file),
        ]
    )
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()
        defer_diags: list[dict] = []
        _cleanup_stale_temps(contend_dir, contend_rec, diagnostics=defer_diags)
        assert any(d.get("status") == "TEMP_CLEANUP_DEFERRED" for d in defer_diags)
        assert protected_inv_part.exists()
    finally:
        release_file.write_text("go", encoding="utf-8")
        proc.wait(timeout=10)

    # 5. Orphan AN-named files (including Other & .tar.gz) when SI/json/ is missing -> MISSING_RECEIPT -> NEEDS_REVIEW
    orphan_dir = tmp_path / "orphan_no_json"
    lib_orp, mp_orp = _setup_bound_main(orphan_dir, DOI_BOUND)
    lib_orp.scan()
    si_orp = mp_orp.parent / "SI"
    si_orp.mkdir(parents=True, exist_ok=True)
    (si_orp / f"{mp_orp.stem}__Other-01.tar.gz").write_bytes(b"\x1f\x8b\x08\x00")
    ev_orp = verify_bound_supplements(
        validate_parser_input(mp_orp),
        None,
        library=lib_orp,
        root=lib_orp.root,
        include_si=True,
    )
    assert ev_orp["category"] == "NEEDS_REVIEW"
    assert ev_orp["evidence_issue"] == "MISSING_RECEIPT"

    # 6. Corrupt .commit.json blocks both verify_bound_supplements and acquire_supplements -> NEEDS_REVIEW
    corrupt_commit_dir = tmp_path / "corrupt_commit"
    lib_cc, mp_cc = _setup_bound_main(corrupt_commit_dir, DOI_BOUND)
    lib_cc.scan()
    cc_commits = mp_cc.parent / "SI" / "json" / ".commits"
    cc_commits.mkdir(parents=True, exist_ok=True)
    (cc_commits / f"{'1' * 32}.commit.json").write_text("{broken", encoding="utf-8")
    ev_cc = verify_bound_supplements(
        validate_parser_input(mp_cc),
        None,
        library=lib_cc,
        root=lib_cc.root,
        include_si=True,
    )
    assert ev_cc["category"] == "NEEDS_REVIEW"
    assert ev_cc["evidence_issue"] == "UNPROVEN_COMMIT_ARTIFACT"
    acq_cc = acquire_supplements(
        mp_cc,
        library=lib_cc,
        page_urls=[ARTICLE_URL],
        page_fetch=lambda *_a, **_k: pytest.fail(
            "must not fetch when unproven commit exists"
        ),
    )
    assert acq_cc["status"] == "NEEDS_REVIEW"

    # 7. verify_standalone_supplements: reverse valid_items check, missing commit fields, include_peer_review EXCLUDED
    svc = StandaloneSupplementService(lib_leg)
    st_doi = "10.1000/m1-gate2-standalone"
    st_html = _make_html(
        st_doi,
        [
            ("/files/d1.csv", "Supplementary Data 1"),
            ("/files/pr1.pdf", "Peer Review File 1"),
        ],
    )
    st_res = svc.acquire(
        st_doi,
        title="Standalone Gate2",
        include_peer_review=False,
        metadata_lookup=lambda d: SimpleNamespace(
            doi=d,
            title="Standalone Gate2",
            url=ARTICLE_URL,
            authors=(),
            journal="Nature",
            year=2025,
            publisher="Nature",
        ),
        pmc_lookup=lambda *_a: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=st_html, final_url=ARTICLE_URL, body_truncated=False
        ),
        file_fetch=lambda url, output_dir, **_k: _stage_file(
            output_dir, "d1.csv", b"x,y\n1,2\n", url
        ),
    )
    st_inv_path = Path(st_res["inventory_path"])
    # include_peer_review=True with EXCLUDED PEER_REVIEW entry must set local_repair_only=False when prior_inventory is checked
    st_inv_data = json.loads(st_inv_path.read_text(encoding="utf-8"))
    st_inv_data["discovery"] = {"status": "CHECKED", "issues": []}
    ev_pr = verify_standalone_supplements(
        st_doi,
        library=lib_leg,
        supplements_data={**st_res, "status": "PARTIAL", "inventory_persisted": False},
        prior_inventory=st_inv_data,
        include_peer_review=True,
    )
    assert ev_pr["local_repair_only"] is False
    assert ev_pr["needs_network"] is True

    # Corrupt standalone .commit.json missing target_path -> NEEDS_REVIEW
    doi_hash = hashlib.sha256(st_doi.encode()).hexdigest()[:16]
    st_commits = lib_leg.root / "SI" / "independent" / doi_hash / "json" / ".commits"
    st_commits.mkdir(parents=True, exist_ok=True)
    bad_st_commit = st_commits / f"{'9' * 32}.commit.json"
    bad_st_commit.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-commit/v1",
                "doi": 123,
                "stage": "PREPARED",
            }
        ),
        encoding="utf-8",
    )
    ev_st_cc = verify_standalone_supplements(
        st_doi, library=lib_leg, supplements_data=st_res
    )
    assert ev_st_cc["category"] == "NEEDS_REVIEW"
    assert ev_st_cc["evidence_issue"] == "UNPROVEN_COMMIT_ARTIFACT"


def test_p1_04_temp_ownership_utf8_truncation_and_foreign_retention(
    tmp_path, monkeypatch
):
    """Verify P1-04: registered mid-UTF8 truncations clean up, unregistered fallbacks require schema marker, and foreign .part artifacts are retained."""
    si_dir = tmp_path / "SI"
    records_dir = si_dir / "json"
    records_dir.mkdir(parents=True, exist_ok=True)
    stem = "paper"

    # 1. Registered in orphaned .si-temps.json: 0-byte, non-JSON, and mid-UTF-8 truncated .part must all be cleaned
    empty_reg = records_dir / f"{stem}__SI-01.pdf.attachment.json.{'1' * 32}.part"
    empty_reg.write_bytes(b"")
    utf8_trunc_reg = records_dir / f"{stem}__SI-02.pdf.attachment.json.{'2' * 32}.part"
    utf8_trunc_reg.write_bytes(
        b'{"schema":"aletheia-nexus/attachment-record/v1","title":"\xe4\xb8'
    )
    inv_trunc_reg = records_dir / f"{stem}.si-inventory.json.{'3' * 32}.part"
    inv_trunc_reg.write_bytes(
        b'{"schema":"aletheia-nexus/supplement-inventory/v1","note":"\xe4'
    )

    dead_token = "deadbeef" * 4
    (records_dir / ".si-temps.json").write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/si-temp-registry/v1",
                "entries": {
                    dead_token: {
                        "run_token": dead_token,
                        "temp_paths": [
                            str(empty_reg),
                            str(utf8_trunc_reg),
                            str(inv_trunc_reg),
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # 2. Unregistered AN mid-UTF-8 truncated .part WITH schema marker is cleaned via errors='ignore' fallback
    unreg_an_utf8 = records_dir / f"{stem}.si-inventory.json.{'4' * 32}.part"
    unreg_an_utf8.write_bytes(
        b'{"schema": "aletheia-nexus/supplement-inventory/v1", "title": "\xe4\xb8'
    )

    # 3. Foreign / unknown .part files (empty, '{'-prefix non-AN, external partial JSON, foreign .acquisition.json) are RETAINED
    unreg_empty = records_dir / f"{stem}__SI-03.pdf.attachment.json.{'5' * 32}.part"
    unreg_empty.write_bytes(b"")
    unreg_brace = records_dir / f"{stem}.si-inventory.json.{'6' * 32}.part"
    unreg_brace.write_bytes(b'{"external": "broken')
    foreign_acq = si_dir / f"external.acquisition.json.{'7' * 32}.part"
    foreign_acq.write_text('{"schema": "third-party/v1"}', encoding="utf-8")
    foreign_bin = si_dir / "user_download.pdf.part"
    foreign_bin.write_bytes(b"%PDF-1.4\n")

    diags: list[dict] = []
    supplements._cleanup_stale_temps(
        si_dir, records_dir, inventory_stem=stem, diagnostics=diags
    )

    assert not empty_reg.exists()
    assert not utf8_trunc_reg.exists()
    assert not inv_trunc_reg.exists()
    assert not unreg_an_utf8.exists()

    assert unreg_empty.exists()
    assert unreg_brace.exists()
    assert foreign_acq.exists()
    assert foreign_bin.exists()
    retained = {
        d.get("filename") for d in diags if d.get("status") == "FOREIGN_PART_RETAINED"
    }
    assert {
        unreg_empty.name,
        unreg_brace.name,
        foreign_acq.name,
        foreign_bin.name,
    }.issubset(retained)

    # 4. Pre-write registration in _write_verified_atomic_json records .si-temps.json BEFORE os.replace
    import os

    target = records_dir / "main.si-inventory.json"
    observed_during_write: list[bool] = []
    orig_replace = os.replace

    def spy_replace(src, dst):
        src_p = Path(src)
        if src_p.name.startswith("main.si-inventory.json.") and src_p.name.endswith(
            ".part"
        ):
            reg = json.loads(
                (records_dir / ".si-temps.json").read_text(encoding="utf-8")
            )
            all_paths = [
                tp
                for info in (reg.get("entries") or {}).values()
                if isinstance(info, dict)
                for tp in (info.get("temp_paths") or ())
            ]
            observed_during_write.append(str(src_p) in all_paths)
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    payload_obj = {"ok": True, "schema": "aletheia-nexus/supplement-inventory/v1"}
    supplements._write_verified_atomic_json(target, payload_obj)
    assert observed_during_write == [True]
    # Also verify schema-first key ordering
    assert (
        target.read_text(encoding="utf-8")
        .lstrip()
        .startswith('{\n  "schema": "aletheia-nexus/supplement-inventory/v1"')
    )
    # After completion, entry is unregistered cleanly
    temps_file = records_dir / ".si-temps.json"
    assert (
        not temps_file.exists()
        or json.loads(temps_file.read_text(encoding="utf-8")).get("entries") == {}
    )

    # 5. Concurrent local_active_tokens check isolates sibling active token in .staging
    active_stage = records_dir / f"main.si-inventory.json.{'8' * 32}.part"
    active_stage.write_bytes(b"123")
    token, handle, lock_path, owns = supplements.register_temp_artifact(
        records_dir, active_stage
    )
    try:
        assert len(token) == 32 and owns is True
        diags_active: list[dict] = []
        supplements._cleanup_stale_temps(
            si_dir, records_dir, inventory_stem=stem, diagnostics=diags_active
        )
        assert active_stage.exists()
        assert (records_dir / ".staging" / token).is_dir()
    finally:
        supplements.unregister_temp_artifact(
            records_dir, active_stage, token, handle, lock_path, owns_token=owns
        )
        active_stage.unlink(missing_ok=True)


def test_p1_04_unregistered_token_fallback_and_deferred_winerror32_retention(
    tmp_path, monkeypatch
):
    """Gate 2 P1-04 regressions: unregistered run_token allocates owned .staging/.si-temps.json; WinError 32 preserves .si-temps.json ownership."""
    # 1. Passing an unregistered run_token (like standalone Boundary 1 before _ensure_staging_dir)
    #    must create .si-temps.json + .staging/<op_token>/.owner.lock BEFORE write, and clean up 0-byte crash .part on restart.
    cold_si = tmp_path / "cold" / "SI"
    cold_rec = cold_si / "json"
    cold_rec.mkdir(parents=True, exist_ok=True)
    cold_target = cold_rec / "paper.si-inventory.json"
    unregistered_tok = "1234abcd" * 4

    observed_prewrite: list[tuple[bool, bool]] = []
    orig_write_verified_open = Path.open

    def spy_open(self, mode="r", *a, **kw):
        if (
            self.name.startswith("paper.si-inventory.json.")
            and self.name.endswith(".part")
            and "x" in str(mode)
        ):
            reg = json.loads((cold_rec / ".si-temps.json").read_text(encoding="utf-8"))
            all_paths = [
                tp
                for info in (reg.get("entries") or {}).values()
                if isinstance(info, dict)
                for tp in (info.get("temp_paths") or ())
            ]
            has_lock = any(
                (cold_rec / ".staging" / tok / ".owner.lock").exists()
                for tok in (reg.get("entries") or {})
            )
            observed_prewrite.append((str(self) in all_paths, has_lock))
        return orig_write_verified_open(self, mode, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", spy_open)
        supplements._write_verified_atomic_json(
            cold_target,
            {"schema": "aletheia-nexus/supplement-inventory/v1", "ok": True},
            records_dir=cold_rec,
            run_token=unregistered_tok,
        )
    assert observed_prewrite == [(True, True)]

    # Simulate abrupt crash leaving a 0-byte .part registered under an owned fallback token after lock release
    crash_part = cold_rec / f"paper.si-inventory.json.{'a' * 32}.part"
    crash_part.write_bytes(b"")
    tok, h, lp, owns = supplements.register_temp_artifact(
        cold_rec, crash_part, run_token=unregistered_tok
    )
    assert owns is True and tok != unregistered_tok
    assert (cold_rec / ".si-temps.json").is_file()
    assert (cold_rec / ".staging" / tok / ".owner.lock").is_file()
    # Release lock & in-process tracking (simulating dead worker process), leaving .si-temps.json entry behind
    supplements._release_owner_lock(h, lp)
    with supplements._TEMP_REGISTRY_LOCK:
        supplements._ACTIVE_STAGING_TOKENS.pop(
            supplements._records_dir_key(cold_rec), None
        )
    supplements._cleanup_stale_temps(cold_si, cold_rec, inventory_stem="paper")
    assert not crash_part.exists()
    assert not (cold_rec / ".si-temps.json").exists()

    # 2. Registered 0-byte .part hitting WinError 32 keeps Rule A ownership in .si-temps.json across retries
    win_si = tmp_path / "win32" / "SI"
    win_rec = win_si / "json"
    win_rec.mkdir(parents=True, exist_ok=True)
    zero_part = win_rec / f"paper.si-inventory.json.{'b' * 32}.part"
    zero_part.write_bytes(b"")
    dead_tok = "deadc0de" * 4
    (win_rec / ".si-temps.json").write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/si-temp-registry/v1",
                "entries": {
                    dead_tok: {
                        "run_token": dead_tok,
                        "temp_paths": [str(zero_part)],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    orig_unlink = Path.unlink
    locked_active = {"held": True}

    def sharing_violation(self, *a, **kw):
        if self == zero_part and locked_active["held"]:
            err = PermissionError("sharing violation")
            err.winerror = 32
            raise err
        return orig_unlink(self, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", sharing_violation)
        diags1: list[dict] = []
        supplements._cleanup_stale_temps(
            win_si, win_rec, inventory_stem="paper", diagnostics=diags1
        )
        assert any(d.get("status") == "TEMP_CLEANUP_DEFERRED" for d in diags1)
        assert zero_part.exists()
        # .si-temps.json MUST retain dead_tok -> zero_part until deletion actually succeeds
        retained_reg = json.loads(
            (win_rec / ".si-temps.json").read_text(encoding="utf-8")
        )
        assert str(zero_part) in retained_reg["entries"][dead_tok]["temp_paths"]

    locked_active["held"] = False
    diags2: list[dict] = []
    supplements._cleanup_stale_temps(
        win_si, win_rec, inventory_stem="paper", diagnostics=diags2
    )
    assert not zero_part.exists()
    assert not (win_rec / ".si-temps.json").exists()
    assert not any(d.get("status") == "FOREIGN_PART_RETAINED" for d in diags2)

    # 3. Transient PermissionError on .journal.lock open("a+b") retries inside _journal_lock instead of failing on attempt 0
    jdir = tmp_path / "jlock_retry"
    jdir.mkdir(parents=True, exist_ok=True)
    orig_open = Path.open
    open_calls = {"count": 0}

    def flaky_journal_open(self, mode="r", *a, **kw):
        if self.name == ".journal.lock" and "a" in str(mode):
            open_calls["count"] += 1
            if open_calls["count"] <= 2:
                raise PermissionError(13, "Permission denied", str(self))
        return orig_open(self, mode, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", flaky_journal_open)
        with supplements._journal_lock(jdir, create=True) as locked:
            assert locked is True
    assert open_calls["count"] == 3


@pytest.mark.parametrize("mode", ["writer", "cleanup", "stuck"])
def test_journal_lock_waits_for_live_writers_but_bounds_cleanup_and_failure(
    tmp_path, monkeypatch, mode
):
    # Six concurrent writers can keep re-acquiring the journal for longer
    # than the old 40-attempt loop, even though each individual write is short.
    records = tmp_path / "records"
    records.mkdir()
    now = 0.0
    real_open = Path.open

    def advance(delay):
        nonlocal now
        assert 0 < delay <= 0.025
        now += delay
        assert now <= 10.0, "unbounded journal retry"

    def contended(path, *args, **kwargs):
        if path.name == ".journal.lock" and (mode == "stuck" or now < 1.25):
            raise PermissionError(13, "temporarily busy")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(
        supplements, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    monkeypatch.setattr(Path, "open", contended)
    diagnostics = []
    if mode == "stuck":
        with pytest.raises(PermissionError):
            with supplements._journal_lock(records, diagnostics=diagnostics):
                pytest.fail("must not write without a lock")
        assert 1.25 < now <= 10
    elif mode == "cleanup":
        with supplements._journal_lock(
            records, diagnostics=diagnostics, defer_on_busy=True
        ) as acquired:
            assert not acquired
        assert now < 1.25
        assert [x["status"] for x in diagnostics] == ["TEMP_CLEANUP_DEFERRED"]
    else:
        with supplements._journal_lock(records, diagnostics=diagnostics) as acquired:
            assert acquired and (records / ".journal.lock").is_file()
        assert now >= 1.25 and not diagnostics
    assert not (records / ".journal.lock").exists()
