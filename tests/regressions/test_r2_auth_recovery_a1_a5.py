"""Comprehensive regressions for Track P4: A1-A5, II.1/II.3/II.4, mirror trust & PDF viewer capability."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import wait_job, workbench_app_context
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import batch
from aletheia_nexus.acquire.access.browser_engine import runtime, viewer
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.models import PaperMetadata
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.services import (
    standalone_supplements,
    supplement_figshare,
    supplement_repositories,
    supplements,
)
from aletheia_nexus.services.standalone_supplements import (
    StandaloneSupplementService,
    is_doi_pseudo_title,
    normalize_requested_si_title,
)
from aletheia_nexus.services.supplement_interaction import SIWaitStopped
from aletheia_nexus.services.supplements import (
    acquire_supplements,
    rebuild_supplement_inventory,
)
from aletheia_nexus.workbench import supplements as wb_supplements
from aletheia_nexus.workbench.acquisition_recovery import recovery_preview
from aletheia_nexus.workbench.jobs import TaskCancelled
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.task_view import task_rows
from aletheia_nexus.workbench.web.presenters.acquire_presenter import AcquirePresenter
from aletheia_nexus.workbench.web.presenters.si_inventory_presenter import (
    resolve_inventory_current_paths,
    summarize_si_inventory,
)
from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    allowed_job_controls,
    compute_job_progress,
)


def _paper_meta(doi: str, title: str, url: str) -> PaperMetadata:
    return PaperMetadata(
        doi=doi,
        title=title,
        authors=(),
        journal="Nature",
        issn=None,
        published_date=None,
        year=2025,
        publisher="Nature",
        work_type="journal-article",
        volume=None,
        issue=None,
        pages=None,
        url=url,
    )


def _stub_offline_repos(monkeypatch) -> None:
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


def _make_verified_article(
    acq_service, req: PaperRequest, *, filename: str = "paper.pdf"
):
    folder = acq_service.root / req.folder if req.folder else acq_service.root
    folder.mkdir(parents=True, exist_ok=True)
    pdf = folder / filename
    write_pdf(pdf, title=req.title or "Verified Fixture")
    pdf_sha = sha256_file(pdf)
    sidecar = acquisition_sidecar_path(pdf)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {"doi": req.doi, "expected_title": req.title},
                "retrieval": {
                    "sha256": pdf_sha,
                    "final_url": f"https://doi.org/{req.doi}",
                },
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
                "candidate": {
                    "host_type": "publisher",
                    "url": f"https://www.nature.com/articles/{req.doi.rsplit('/', 1)[-1]}",
                    "url_type": "landing_page",
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    sidecar_sha = sha256_file(sidecar)
    record = {
        "status": "VERIFIED",
        "verified_path": str(pdf),
        "sha256": pdf_sha,
        "sidecar_sha256": sidecar_sha,
        "doi": req.doi,
        "title": req.title,
        "article_id": f"doi:{req.doi}",
    }
    return pdf, sidecar, record


def _seed_parent_acq_job(ctx, reqs, ckpt_records, result_items, *, status="PARTIAL"):
    ckpt = ctx.acquisition.state_dir / "checkpoints" / "parent.checkpoint.json"
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    ckpt.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                "records": ckpt_records,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    params = {
        "library": str(ctx.library.root),
        "requests": [asdict(r) for r in reqs],
        "checkpoint": str(ckpt),
        "include_si": True,
        "public_only": True,
        "browser_enabled": False,
    }
    job = ctx.jobs.submit(
        "acquisition",
        "Seed parent",
        [asdict(r) for r in reqs],
        lambda _c: {"status": status, "items": result_items, "checkpoint": str(ckpt)},
        parameters=params,
    )
    done = wait_job(ctx.jobs, job["id"])
    return done, ckpt


def _make_si_fixture(root: Path, doi: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    main = root / "main.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with main.open("wb") as handle:
        writer.write(handle)
    register_local_pdf(main, output_dir=root, title="SI Regression Fixture", doi=doi)
    return main


def _si_html(doi: str) -> str:
    return (
        f'<html><head><meta name="citation_doi" content="{doi}">'
        f'<meta name="citation_title" content="SI Regression Fixture"></head>'
        f'<body><a href="/files/a.csv">Supplementary Data 1</a>'
        f'<a href="/files/b.csv">Supplementary Data 2</a></body></html>'
    )


# ---------------------------------------------------------------------------
# A1: Standalone SI UI never copies bare DOI / DOI URL into title
# ---------------------------------------------------------------------------


def test_a1_standalone_si_bare_doi_and_url_keep_title_none_and_reject_real_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi1 = "10.1371/journal.pone.0293734"
    doi2 = "10.1063/5.0345451"
    real_titles = {
        doi1: "Real PLOS Paper Title",
        doi2: "Real AIP Paper Title",
    }
    assert is_doi_pseudo_title(doi1, doi1) is True
    assert is_doi_pseudo_title(f"https://doi.org/{doi2}", doi2) is True
    assert normalize_requested_si_title(doi1, doi1) is None
    assert (
        normalize_requested_si_title("Wrong Explicit Title", doi1)
        == "Wrong Explicit Title"
    )

    seen_titles: list[tuple[str, str | None]] = []
    entered_discovery: list[str] = []

    def fake_meta(doi: str) -> PaperMetadata:
        return _paper_meta(
            doi,
            real_titles[doi],
            f"https://publisher.example/articles/{doi}",
        )

    def fake_discovery(*, doi: str, title: str | None = None, **_kw):
        entered_discovery.append(doi)
        return {
            "items": [],
            "errors": [],
            "diagnostics": [],
            "truncated": False,
            "repository_provenance": [],
            "inventory": {
                "schema": "aletheia-nexus/supplement-inventory/v1",
                "doi": doi,
                "sources": [
                    {
                        "id": "article",
                        "kind": "official_article",
                        "status": "NOT_FOUND",
                        "truncated": False,
                        "attempts": [
                            {
                                "status": "NOT_FOUND",
                                "transport": "http",
                                "page": f"https://publisher.example/articles/{doi}",
                                "reason": None,
                                "candidate_ids": [],
                                "errors": [],
                                "excluded": [],
                                "truncated": False,
                                "manifests": [],
                            }
                        ],
                    }
                ],
                "entries": [],
                "manifests": [],
                "discovery": {"status": "CHECKED", "issues": []},
            },
        }

    orig_acquire = StandaloneSupplementService._acquire

    def spy_acquire(self, doi, *args, **kwargs):
        seen_titles.append((doi, kwargs.get("title")))
        return orig_acquire(self, doi, *args, **kwargs)

    with (
        workbench_app_context(tmp_path) as app,
        patch.object(standalone_supplements, "get_metadata", fake_meta),
        patch.object(StandaloneSupplementService, "_acquire", spy_acquire),
        patch.object(StandaloneSupplementService, "_pmc_prefix", lambda *a: None),
        patch.object(
            standalone_supplements, "discover_supplement_candidates", fake_discovery
        ),
    ):
        presenter = AcquirePresenter(app.lease)
        # Bare DOI + DOI URL + duplicate DOI
        job = presenter.submit_standalone_si(
            f"{doi1}\nhttps://doi.org/{doi2}\n{doi1}\n",
            public_only=True,
            browser_enabled=False,
        )
        done = wait_job(app.raw_context.jobs, job["id"])
        assert done["result"]["status"] == "SI_NOT_FOUND"
        assert done["parameters"]["requests"] == [
            {"doi": doi1, "title": None},
            {"doi": doi2, "title": None},
        ]
        assert seen_titles == [(doi1, None), (doi2, None)]
        assert entered_discovery == [doi1, doi2]

        # Explicit WRONG title MUST still be rejected with clear human-readable reason & next step!
        svc = StandaloneSupplementService(app.lease.library)
        bad_job = app.raw_context.jobs.submit(
            "si_acquisition",
            "Explicit wrong title",
            [{"doi": doi1, "title": "Completely Different Wrong Title"}],
            lambda _ctx: svc.acquire_many(
                [
                    {"doi": doi1, "title": "Completely Different Wrong Title"},
                    {"doi": doi2, "title": "Another Wrong Title"},
                ],
                context=_ctx,
                public_only=True,
                browser_enabled=False,
            ),
            parameters={
                "requests": [
                    {"doi": doi1, "title": "Completely Different Wrong Title"},
                    {"doi": doi2, "title": "Another Wrong Title"},
                ]
            },
        )
        bad_done = wait_job(app.raw_context.jobs, bad_job["id"])
        assert bad_done["status"] == "FAILED"
        res_items = bad_done["result"]["items"]
        assert len(res_items) == 2
        for row in res_items:
            assert row["status"] == "FAILED"
            assert row["reason_code"] == "title_metadata_mismatch"
            assert "标题" in row["reason"] and "DOI" in row["reason"]
            assert row["next_step"]
            assert row["error"] != "ValueError"
        prog = compute_job_progress(bad_done)
        assert "成功 0/2" in prog["summary_label"]
        ui_rows = task_rows(bad_done)
        assert any("标题" in r["reason"] for r in ui_rows)


# ---------------------------------------------------------------------------
# A2: Standalone si_acquisition failed / cancelled / partial retry preserves DOI & NOT_REQUESTED
# ---------------------------------------------------------------------------


def test_a2_standalone_si_recovery_preview_and_retry_preserves_lineage_policy_and_reuses_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi1 = "10.1000/standalone-retry-one"
    doi2 = "10.1000/standalone-retry-two"
    file_calls: list[str] = []

    def fake_meta(doi: str) -> PaperMetadata:
        return _paper_meta(
            doi,
            f"Title for {doi}",
            f"https://www.nature.com/articles/{doi.rsplit('/', 1)[-1]}",
        )

    def fake_page_fetch(url, **_kw):
        doi = doi1 if "one" in url else doi2
        slug = doi.rsplit("/", 1)[-1]
        html = (
            f'<html><head><meta name="citation_doi" content="{doi}">'
            f'<meta name="citation_title" content="Title for {doi}"></head>'
            f'<body><a href="/files/{slug}.csv">Supplementary Data 1</a></body></html>'
        )
        return SimpleNamespace(
            text=html,
            final_url=f"https://www.nature.com/articles/{slug}",
            body_truncated=False,
        )

    def fake_file_fetch(url, output_dir, **_kw):
        file_calls.append(url)
        body = f"col,val\n{url},1\n".encode("utf-8")
        out = Path(output_dir) / ".tmp.csv.part"
        out.write_bytes(body)
        return SimpleNamespace(
            local_path=out,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    with (
        workbench_app_context(tmp_path) as app,
        patch.object(standalone_supplements, "get_metadata", fake_meta),
        patch.object(StandaloneSupplementService, "_pmc_prefix", lambda *a: None),
    ):
        presenter = AcquirePresenter(app.lease)
        # 1. Seed a FAILED historical standalone SI task with legacy buggy title == doi!
        failed_parent = app.raw_context.jobs.submit(
            "si_acquisition",
            "Legacy failed standalone SI",
            [{"doi": doi1, "title": doi1}, {"doi": doi2, "title": doi2}],
            lambda _ctx: {
                "status": "FAILED",
                "main_status": "NOT_REQUESTED",
                "items": [
                    {
                        "status": "FAILED",
                        "doi": doi1,
                        "items": [],
                        "error": "ValueError",
                    },
                    {
                        "status": "FAILED",
                        "doi": doi2,
                        "items": [],
                        "error": "ValueError",
                    },
                ],
            },
            parameters={
                "library": str(app.lease.library.root),
                "requests": [
                    {"doi": doi1, "title": doi1},
                    {"doi": doi2, "title": doi2},
                ],
                "max_files": 5,
                "max_bytes": 10 * 1024 * 1024,
                "public_only": True,
                "browser_enabled": False,
            },
        )
        failed_done = wait_job(app.raw_context.jobs, failed_parent["id"])
        assert allowed_job_controls(failed_done)["retry_acq"] is True

        # Pre-seed doi1 into standalone pool via service so retry preview detects saved pool item
        svc = StandaloneSupplementService(app.lease.library)
        svc.acquire(
            doi1,
            metadata_lookup=fake_meta,
            pmc_lookup=lambda *a: None,
            page_fetch=fake_page_fetch,
            file_fetch=fake_file_fetch,
        )
        assert len(file_calls) == 1

        preview = presenter.retry_preview(failed_done["id"])
        assert preview["kind"] == "si_acquisition"
        assert preview["recovery_scope"] == "standalone_si"
        assert preview["source_job_id"] == failed_done["id"]
        assert preview["lineage_root_id"] == failed_done["id"]
        by_doi = {r["doi"]: r for r in preview["rows"]}
        # doi1 already has complete verified pool + inventory -> COMPLETE, not selected
        assert by_doi[doi1]["category"] == "COMPLETE"
        assert by_doi[doi1]["can_retry"] is False
        assert by_doi[doi1]["main_status"] == "NOT_REQUESTED"
        # doi2 is incomplete, legacy pseudo-title stripped to None!
        assert by_doi[doi2]["category"] == "SI_INCOMPLETE"
        assert by_doi[doi2]["can_retry"] is True
        assert by_doi[doi2]["selected"] is True
        assert by_doi[doi2]["request"] == {"doi": doi2, "title": None}
        assert by_doi[doi2]["main_status"] == "NOT_REQUESTED"
        assert any("伪标题" in w for w in preview["warnings"])

        # Reject converting standalone SI retry to main_failed
        with pytest.raises(ValueError, match="main_failed"):
            presenter.submit_retry(
                preview,
                [by_doi[doi2]["id"]],
                parameters={"public_only": True, "browser_enabled": False},
                workflow={},
                recovery_scope="main_failed",
            )

        # Submit standalone SI retry -> creates si_acquisition child, enforces public_only, preserves lineage
        with patch.object(
            standalone_supplements,
            "discover_supplement_candidates",
            lambda **kw: {
                "items": [],
                "errors": [],
                "diagnostics": [],
                "truncated": False,
                "repository_provenance": [],
                "inventory": {
                    "schema": "aletheia-nexus/supplement-inventory/v1",
                    "doi": kw["doi"],
                    "sources": [
                        {
                            "id": "article",
                            "kind": "official_article",
                            "status": "NOT_FOUND",
                            "truncated": False,
                            "attempts": [
                                {
                                    "status": "NOT_FOUND",
                                    "transport": "http",
                                    "page": None,
                                    "reason": None,
                                    "candidate_ids": [],
                                    "errors": [],
                                    "excluded": [],
                                    "truncated": False,
                                    "manifests": [],
                                }
                            ],
                        }
                    ],
                    "entries": [],
                    "manifests": [],
                    "discovery": {"status": "CHECKED", "issues": []},
                },
            },
        ):
            child = presenter.submit_retry(
                preview,
                [by_doi[doi2]["id"]],
                parameters={
                    "max_files": 7,
                    "public_only": True,
                    "browser_enabled": False,
                },
                workflow={},
            )
            child_done = wait_job(app.raw_context.jobs, child["id"])
        assert child_done["kind"] == "si_acquisition"
        assert child_done["resume_of"] == failed_done["id"]
        assert child_done["parameters"]["lineage_root_id"] == failed_done["id"]
        assert child_done["parameters"]["max_files"] == 7
        assert child_done["parameters"]["browser_allowed"] is False
        assert child_done["parameters"]["browser_profile"] is None
        assert child_done["result"]["main_status"] == "NOT_REQUESTED"
        assert child_done["result"]["browser_used"] is False

        # Also test cancelled-while-queued standalone SI job recovery preview!
        entered = threading.Event()
        release = threading.Event()
        blocker = app.raw_context.jobs.submit(
            "acquisition",
            "blocker",
            [],
            lambda _c: (
                entered.set(),
                release.wait(timeout=15),
                {"status": "COMPLETED"},
            )[2],
        )
        assert entered.wait(timeout=10)
        try:
            queued_si = presenter.submit_standalone_si(
                doi2, public_only=True, browser_enabled=False
            )
            app.raw_context.jobs.control(queued_si["id"], "cancel")
        finally:
            release.set()
        wait_job(app.raw_context.jobs, blocker["id"])
        cancelled_si = wait_job(app.raw_context.jobs, queued_si["id"])
        assert cancelled_si["status"] == "CANCELLED"
        cancel_preview = presenter.retry_preview(cancelled_si["id"])
        assert cancel_preview["kind"] == "si_acquisition"
        assert cancel_preview["rows"][0]["can_retry"] is True
        assert cancel_preview["rows"][0]["main_status"] == "NOT_REQUESTED"


# ---------------------------------------------------------------------------
# A3: NEEDS_REVIEW after si_only stop NEVER defaults to MAIN_FAILED / main retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode",
    [
        "pdf_changed",
        "sidecar_changed",
        "sidecar_removed",
        "pdf_removed",
        "cancel_and_change",
    ],
)
def test_a3_needs_review_never_escalates_to_main_failed_across_retries_and_restart(
    tmp_path: Path, mode: str
) -> None:
    calls: list[str] = []

    def count_main(*_a, **_kw):
        calls.append("main")
        raise RuntimeError("must never invoke main acquisition")

    def count_si(*_a, **_kw):
        calls.append("si")
        return {"status": "COMPLETED", "items": []}

    req = PaperRequest(
        doi="10.1000/a3-needs-review",
        title="A3 Protected Paper",
        folder="classification",
    )

    with (
        workbench_app_context(tmp_path) as app,
        patch.object(batch, "_acquire_item", count_main),
        patch.object(wb_supplements, "acquire_supplements", count_si),
    ):
        ctx = app.raw_context
        pdf, sidecar, rec = _make_verified_article(
            ctx.acquisition, req, filename="kept.pdf"
        )
        orig_pdf_bytes = pdf.read_bytes()
        orig_sidecar_bytes = sidecar.read_bytes()

        parent, _ = _seed_parent_acq_job(
            ctx,
            [req],
            {req.batch_key: rec},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf),
                }
            ],
        )
        presenter = AcquirePresenter(app.lease)
        pr1 = presenter.retry_preview(parent["id"])
        assert pr1["rows"][0]["category"] == "SI_INCOMPLETE"

        entered = threading.Event()
        release = threading.Event()
        blocker = ctx.jobs.submit(
            "acquisition",
            "blocker",
            [],
            lambda _c: (
                entered.set(),
                release.wait(timeout=20),
                {"status": "COMPLETED"},
            )[2],
        )
        assert entered.wait(timeout=10)
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
            "auto_official_api": False,
            "bulk_interval": 0,
        }
        wf = {**presenter.default_workflow(), "auto_parse": False}
        try:
            child_job = presenter.submit_retry(
                pr1,
                [pr1["rows"][0]["id"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
            assert ctx.jobs.get(child_job["id"])["status"] == "QUEUED"
            if mode == "pdf_changed":
                pdf.write_bytes(orig_pdf_bytes + b"\n% mutated in queue")
            elif mode == "sidecar_changed":
                sidecar.write_bytes(orig_sidecar_bytes + b"\n")
            elif mode == "sidecar_removed":
                sidecar.rename(sidecar.with_suffix(".saved"))
            elif mode == "pdf_removed":
                pdf.rename(pdf.with_suffix(".saved"))
            elif mode == "cancel_and_change":
                ctx.jobs.control(child_job["id"], "cancel")
                pdf.rename(pdf.with_suffix(".saved"))
        finally:
            release.set()

        wait_job(ctx.jobs, blocker["id"])
        child = wait_job(ctx.jobs, child_job["id"])
        child_id = child["id"]
        assert calls == []

        # 2nd recovery preview MUST stay NEEDS_REVIEW, can_retry=False, selected=False!
        pr2 = presenter.retry_preview(child_id)
        row2 = pr2["rows"][0]
        assert row2["category"] == "NEEDS_REVIEW"
        assert row2["main_status"] == "NEEDS_REVIEW"
        assert row2["can_retry"] is False
        assert row2["selected"] is False

        # Direct submit attempt on NEEDS_REVIEW row MUST be rejected
        with pytest.raises(ValueError):
            presenter.submit_retry(pr2, [row2["id"]], parameters=params, workflow=wf)

        # 3rd recovery preview ALSO stays NEEDS_REVIEW
        pr3 = presenter.retry_preview(child_id)
        assert pr3["rows"][0]["category"] == "NEEDS_REVIEW"
        assert pr3["rows"][0]["can_retry"] is False
        assert pr3["rows"][0]["selected"] is False
        assert calls == []

    # After full restart (new workbench_app_context on same directory): STILL NEEDS_REVIEW!
    with (
        workbench_app_context(tmp_path) as app2,
        patch.object(batch, "_acquire_item", count_main),
        patch.object(wb_supplements, "acquire_supplements", count_si),
    ):
        p2 = AcquirePresenter(app2.lease)
        pr_restart = p2.retry_preview(child_id)
        assert pr_restart["rows"][0]["category"] == "NEEDS_REVIEW"
        assert pr_restart["rows"][0]["can_retry"] is False
        assert pr_restart["rows"][0]["selected"] is False

        # Now restore original valid PDF & sidecar -> allows continuing si_only!
        if mode == "pdf_changed":
            pdf.write_bytes(orig_pdf_bytes)
        elif mode == "sidecar_changed":
            sidecar.write_bytes(orig_sidecar_bytes)
        elif mode == "sidecar_removed":
            sidecar.with_suffix(".saved").rename(sidecar)
        elif mode in {"pdf_removed", "cancel_and_change"}:
            pdf.with_suffix(".saved").rename(pdf)

        pr_restored = p2.retry_preview(child_id)
        restored_row = pr_restored["rows"][0]
        assert restored_row["category"] == "SI_INCOMPLETE"
        assert restored_row["can_retry"] is True
        assert restored_row["selected"] is True
        assert restored_row["main_status"] == "VERIFIED"
        j_ok = p2.submit_retry(
            pr_restored,
            [restored_row["id"]],
            parameters=params,
            workflow=wf,
            recovery_scope="si_only",
        )
        done_ok = wait_job(app2.raw_context.jobs, j_ok["id"])
        assert done_ok["parameters"]["recovery_scope"] == "si_only"
        assert calls == ["si"]


def test_a3_mixed_batch_keeps_mutated_paper_needs_review_while_valid_paper_retries_si_only(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    req_a = PaperRequest(doi="10.1000/a3-mix-a", title="Mix Paper A", folder="mix")
    req_b = PaperRequest(doi="10.1000/a3-mix-b", title="Mix Paper B", folder="mix")

    with (
        workbench_app_context(tmp_path) as app,
        patch.object(batch, "_acquire_item", lambda *a, **k: calls.append("main")),
        patch.object(
            wb_supplements,
            "acquire_supplements",
            lambda pdf_path, **_kw: (
                calls.append(f"si:{Path(pdf_path).name}"),
                {"status": "PARTIAL", "items": []},
            )[1],
        ),
    ):
        ctx = app.raw_context
        pdf_a, _, rec_a = _make_verified_article(
            ctx.acquisition, req_a, filename="a.pdf"
        )
        pdf_b, _, rec_b = _make_verified_article(
            ctx.acquisition, req_b, filename="b.pdf"
        )
        parent, _ = _seed_parent_acq_job(
            ctx,
            [req_a, req_b],
            {req_a.batch_key: rec_a, req_b.batch_key: rec_b},
            [
                {
                    "request": asdict(req_a),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf_a),
                },
                {
                    "request": asdict(req_b),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf_b),
                },
            ],
        )
        presenter = AcquirePresenter(app.lease)
        pr1 = presenter.retry_preview(parent["id"])
        entered = threading.Event()
        release = threading.Event()
        blocker = ctx.jobs.submit(
            "acquisition",
            "blocker",
            [],
            lambda _c: (
                entered.set(),
                release.wait(timeout=20),
                {"status": "COMPLETED"},
            )[2],
        )
        assert entered.wait(timeout=10)
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
            "auto_official_api": False,
            "bulk_interval": 0,
        }
        wf = {**presenter.default_workflow(), "auto_parse": False}
        try:
            child = presenter.submit_retry(
                pr1,
                [r["id"] for r in pr1["rows"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
            # Mutate ONLY Paper B in queue; Paper A stays valid
            pdf_b.write_bytes(pdf_b.read_bytes() + b"\n% tampered B")
        finally:
            release.set()
        wait_job(ctx.jobs, blocker["id"])
        done = wait_job(ctx.jobs, child["id"])
        assert calls == ["si:a.pdf"]

        pr2 = presenter.retry_preview(done["id"])
        rows_by_doi = {r["request"]["doi"]: r for r in pr2["rows"]}
        assert rows_by_doi[req_a.doi]["category"] == "SI_INCOMPLETE"
        assert rows_by_doi[req_a.doi]["can_retry"] is True
        assert rows_by_doi[req_a.doi]["selected"] is True
        assert rows_by_doi[req_b.doi]["category"] == "NEEDS_REVIEW"
        assert rows_by_doi[req_b.doi]["can_retry"] is False
        assert rows_by_doi[req_b.doi]["selected"] is False


# ---------------------------------------------------------------------------
# A4: Re-discovery cancel NEVER overwrites valid .si-inventory.json with entries=[]
# ---------------------------------------------------------------------------


def test_a4_rediscovery_cancel_preserves_verified_deliveries_and_detects_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi = "10.1000/a4-rediscovery-preserve"
    main = _make_si_fixture(tmp_path / "bound", doi)
    html = _si_html(doi)

    def page_fetch(*_a, **_kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/a4-test",
            body_truncated=False,
        )

    def stop_discovery(*_a, **_kw):
        raise SIWaitStopped(TaskCancelled("cancelled_in_rediscovery"))

    stop_on = {"count": 2}
    calls: list[str] = []

    def file_fetch(url, output_dir, **_kw):
        calls.append(url)
        if stop_on["count"] is not None and len(calls) == stop_on["count"]:
            raise SIWaitStopped(TaskCancelled("stop_second"))
        body = b"k,v\n" + (b"a,1\n" if "a.csv" in url else b"b,2\n")
        out = Path(output_dir) / ".probe.csv.part"
        out.write_bytes(body)
        return SimpleNamespace(
            local_path=out,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    # 1. Cancel on 2nd file -> 1 SAVED + 1 CANCELLED
    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main, page_fetch=page_fetch, file_fetch=file_fetch, max_files=5
        )
    inv_path = main.parent / "SI" / "json" / "main.si-inventory.json"
    inv1 = json.loads(inv_path.read_text(encoding="utf-8"))
    assert inv1["delivery"]["status"] == "PARTIAL"
    assert inv1["counts"]["unique_delivered_files"] == 1

    # 2. Cancel during rediscovery -> MUST preserve verified 1st delivery!
    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main, page_fetch=stop_discovery, file_fetch=file_fetch, max_files=5
        )
    inv2 = json.loads(inv_path.read_text(encoding="utf-8"))
    assert len(inv2["entries"]) == 2
    assert inv2["delivery"]["status"] == "PARTIAL"
    assert inv2["delivery"]["attempt_status"] == "CANCELLED"
    assert inv2["delivery"]["cancelled"] is True
    assert inv2["counts"]["unique_delivered_files"] == 1

    # 3. Resume normally -> completes 2/2
    calls.clear()
    stop_on["count"] = None
    res3 = acquire_supplements(
        main, page_fetch=page_fetch, file_fetch=file_fetch, max_files=5
    )
    assert res3["status"] == "COMPLETED"
    assert len(calls) == 1  # a.csv reused, only b.csv fetched

    # 4. Cancel during rediscovery after complete -> BOTH verified deliveries preserved!
    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main, page_fetch=stop_discovery, file_fetch=file_fetch, max_files=5
        )
    inv4 = json.loads(inv_path.read_text(encoding="utf-8"))
    assert len(inv4["entries"]) == 2
    assert inv4["delivery"]["status"] == "PARTIAL"
    assert inv4["delivery"]["all_selected_candidates_delivered"] is False
    assert inv4["delivery"]["verified_history_status"] == "COMPLETED"
    assert inv4["delivery"]["attempt_status"] == "CANCELLED"
    assert inv4["delivery"]["cancelled"] is True
    assert inv4["counts"]["unique_delivered_files"] == 2

    # 5. Tamper with 1 delivered file + delete the other before rediscovery cancel -> honest non-reuse!
    csv_files = sorted((main.parent / "SI").glob("*.csv"))
    assert len(csv_files) == 2
    csv_files[0].write_bytes(b"corrupted,data\n9,9\n")
    csv_files[1].unlink()
    with pytest.raises(TaskCancelled):
        acquire_supplements(
            main, page_fetch=stop_discovery, file_fetch=file_fetch, max_files=5
        )
    inv5 = json.loads(inv_path.read_text(encoding="utf-8"))
    statuses5 = {e["delivery"]["status"] for e in inv5["entries"]}
    assert statuses5 == {"TAMPERED_ON_DISK", "MISSING_ON_DISK"}
    assert inv5["counts"]["unique_delivered_files"] == 0
    assert inv5["delivery"]["status"] == "CANCELLED"


# ---------------------------------------------------------------------------
# A5: Persistent .si-inventory.json write failure -> PERSISTENCE_INCOMPLETE + TaskCancelled preserved + rebuild
# ---------------------------------------------------------------------------


def test_a5_inventory_write_failure_downgrades_completed_preserves_cancel_and_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi = "10.1000/a5-write-failure"
    main = _make_si_fixture(tmp_path / "bound", doi)
    html = _si_html(doi)

    def page_fetch(*_a, **_kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/a5-test",
            body_truncated=False,
        )

    def file_fetch(url, output_dir, **_kw):
        body = b"k,v\n" + (b"a,1\n" if "a.csv" in url else b"b,2\n")
        out = Path(output_dir) / ".probe.csv.part"
        out.write_bytes(body)
        return SimpleNamespace(
            local_path=out,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    orig_atomic = supplements.atomic_json

    def always_fail_inv(path, *args, **kwargs):
        if str(path).endswith(".si-inventory.json"):
            raise PermissionError("injected inventory write denial")
        return orig_atomic(path, *args, **kwargs)

    # 1. Persistent write failure -> status MUST be PARTIAL, NOT COMPLETED; files + receipts kept!
    with patch.object(supplements, "atomic_json", always_fail_inv):
        res = acquire_supplements(
            main, page_fetch=page_fetch, file_fetch=file_fetch, max_files=5
        )
    assert res["status"] == "PERSISTENCE_INCOMPLETE"
    assert res["inventory_persisted"] is False
    assert res["inventory_path"] is None
    assert res["inventory_reconciled"] is False
    assert res["inventory_write_failed"] is True
    assert res["reason_code"] == "si_inventory_write_failed"
    assert any(
        d.get("status") == "SI_INVENTORY_WRITE_FAILED" for d in res["diagnostics"]
    )
    assert len(list((main.parent / "SI").glob("*.csv"))) == 2
    assert len(list((main.parent / "SI" / "json").glob("*.attachment.json"))) == 2
    ui_sum = summarize_si_inventory(res["inventory"])
    assert ui_sum is not None and ui_sum["inventory_write_failed"] is True

    # 2. Rebuild inventory from on-disk receipts with ZERO network calls!
    rebuilt = rebuild_supplement_inventory(main)
    assert rebuilt["rebuilt"] is True
    assert rebuilt["verified_count"] == 2
    assert rebuilt["inventory_reconciled"] is True
    assert Path(rebuilt["inventory_path"]).is_file()
    rebuilt_disk = json.loads(
        Path(rebuilt["inventory_path"]).read_text(encoding="utf-8")
    )
    assert rebuilt_disk["counts"]["unique_delivered_files"] == 2
    assert rebuilt_disk["delivery"]["rebuilt_from_receipts"] is True

    # 3. Transient failure that recovers on final write -> COMPLETED + inventory_write_recovered=True
    main2 = _make_si_fixture(tmp_path / "transient", "10.1000/a5-transient")
    write_attempts = {"n": 0}

    def fail_first_only(path, *args, **kwargs):
        if str(path).endswith(".si-inventory.json"):
            write_attempts["n"] += 1
            if write_attempts["n"] == 1:
                raise PermissionError("transient 1st boundary failure")
        return orig_atomic(path, *args, **kwargs)

    with patch.object(supplements, "atomic_json", fail_first_only):
        res2 = acquire_supplements(
            main2,
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=_si_html("10.1000/a5-transient"),
                final_url="https://www.nature.com/articles/a5-t",
                body_truncated=False,
            ),
            file_fetch=file_fetch,
            max_files=5,
        )
    assert res2["status"] == "COMPLETED"
    assert res2["inventory_reconciled"] is True
    assert res2["inventory_write_recovered"] is True
    assert res2["inventory_path"] is not None

    # 4. TaskCancelled MUST NOT be masked by inventory write PermissionError!
    main3 = _make_si_fixture(tmp_path / "cancel_write", "10.1000/a5-cancel-write")
    with (
        patch.object(supplements, "atomic_json", always_fail_inv),
        pytest.raises(TaskCancelled),
    ):
        acquire_supplements(
            main3,
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=_si_html("10.1000/a5-cancel-write"),
                final_url="https://www.nature.com/articles/a5-c",
                body_truncated=False,
            ),
            file_fetch=lambda *_a, **_k: (_ for _ in ()).throw(
                SIWaitStopped(TaskCancelled("must_not_be_masked"))
            ),
            max_files=5,
        )


def test_a4_a5_standalone_service_preserves_inventory_on_cancel_and_handles_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi = "10.1000/a4-a5-standalone"
    lib = LibraryService(tmp_path / "lib", reference_roots=[tmp_path])
    svc = StandaloneSupplementService(lib)
    html = _si_html(doi)

    def meta(d: str) -> PaperMetadata:
        return _paper_meta(
            d,
            "SI Regression Fixture",
            "https://www.nature.com/articles/a4-a5-st",
        )

    def pf(*_a, **_k):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/a4-a5-st",
            body_truncated=False,
        )

    def ff(url, output_dir, **_k):
        body = b"k,v\n" + (b"a,1\n" if "a.csv" in url else b"b,2\n")
        out = Path(output_dir) / ".st.csv.part"
        out.write_bytes(body)
        return SimpleNamespace(
            local_path=out,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    orig_atomic = standalone_supplements.atomic_json

    def fail_inv(path, *args, **kwargs):
        if str(path).endswith(".si-inventory.json"):
            raise PermissionError("standalone write denied")
        return orig_atomic(path, *args, **kwargs)

    # A5 standalone: persistent write failure -> PARTIAL (never COMPLETED)
    with patch.object(standalone_supplements, "atomic_json", fail_inv):
        res = svc.acquire(
            doi,
            metadata_lookup=meta,
            pmc_lookup=lambda *a: None,
            page_fetch=pf,
            file_fetch=ff,
        )
    assert res["status"] == "PERSISTENCE_INCOMPLETE"
    assert res["inventory_persisted"] is False
    assert res["inventory_path"] is None
    assert res["inventory_reconciled"] is False
    assert res["inventory_write_failed"] is True

    # Rebuild standalone inventory from verified pool receipts without network
    rebuilt = svc.rebuild_inventory(doi)
    assert rebuilt["rebuilt"] is True
    assert rebuilt["verified_count"] == 2
    inv_path = Path(rebuilt["inventory_path"])
    assert inv_path.is_file()

    # A4 standalone: rediscovery cancel preserves both verified deliveries
    with pytest.raises(TaskCancelled):
        svc.acquire(
            doi,
            metadata_lookup=meta,
            pmc_lookup=lambda *a: None,
            page_fetch=lambda *_a, **_k: (_ for _ in ()).throw(
                SIWaitStopped(TaskCancelled("standalone_rediscovery_cancel"))
            ),
            file_fetch=ff,
        )
    inv_after = json.loads(inv_path.read_text(encoding="utf-8"))
    assert len(inv_after["entries"]) == 2
    assert inv_after["delivery"]["status"] == "PARTIAL"
    assert inv_after["delivery"]["all_selected_candidates_delivered"] is False
    assert inv_after["delivery"]["verified_history_status"] == "COMPLETED"
    assert inv_after["delivery"]["attempt_status"] == "CANCELLED"
    assert inv_after["delivery"]["cancelled"] is True
    assert inv_after["counts"]["unique_delivered_files"] == 2

    skipped = svc.acquire(
        doi,
        metadata_lookup=meta,
        pmc_lookup=lambda *a: None,
        page_fetch=lambda *_a, **_k: (_ for _ in ()).throw(SIWaitStopped()),
        file_fetch=ff,
    )
    assert skipped["status"] == "SKIPPED" and skipped["interaction_skipped"]
    current = skipped["inventory"]
    assert current["delivery"]["attempt_status"] == "INTERACTION_SKIPPED"
    assert current["counts"]["unique_delivered_files"] == 2
    assert current["delivery"]["status"] == "PARTIAL"
    assert current["delivery"]["all_selected_candidates_delivered"] is False
    assert current["delivery"]["verified_history_status"] == "COMPLETED"
    assert not current["delivery"].get("cancelled")
    assert current == json.loads(inv_path.read_text("utf-8"))


# ---------------------------------------------------------------------------
# II.1, II.3, II.4: Browser forwarding, FILE_LIMIT hint, relocated path resolution
# ---------------------------------------------------------------------------


def test_ii1_standalone_si_forwards_browser_timeout_when_allowed_and_disables_in_public_only(
    tmp_path: Path,
) -> None:
    captured_calls: list[dict] = []

    def fake_acquire_many(self, requests, **kwargs):
        captured_calls.append({"requests": requests, **kwargs})
        return {"status": "SI_NOT_FOUND", "items": [], "main_status": "NOT_REQUESTED"}

    with (
        workbench_app_context(tmp_path) as app,
        patch.object(StandaloneSupplementService, "acquire_many", fake_acquire_many),
    ):
        presenter = AcquirePresenter(app.lease)
        # Browser allowed (default UI settings: public_only=False, browser_enabled=True)
        j1 = presenter.submit_standalone_si(
            "10.1000/ii1-browser",
            auto_resume_interaction=True,
            interaction_timeout=15,
        )
        wait_job(app.raw_context.jobs, j1["id"])
        assert captured_calls[0]["browser_config"] is not None
        assert captured_calls[0]["browser_config"].interaction_timeout == 15.0
        assert captured_calls[0]["auto_resume_interaction"] is True
        assert captured_calls[0]["interaction_timeout"] == 15

        # Explicit public_only=True -> browser disabled & auto_resume_interaction forced False
        j2 = presenter.submit_standalone_si(
            "10.1000/ii1-public",
            public_only=True,
            browser_enabled=False,
            auto_resume_interaction=True,
            interaction_timeout=15,
        )
        wait_job(app.raw_context.jobs, j2["id"])
        assert "browser_config" not in captured_calls[1]
        assert captured_calls[1]["browser_profile"] is None
        assert captured_calls[1]["auto_resume_interaction"] is False
        assert captured_calls[1]["interaction_timeout"] == 0


def test_ii3_file_limit_surfaces_clear_per_paper_total_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi = "10.1000/ii3-file-limit"
    main = _make_si_fixture(tmp_path / "cap", doi)
    html = _si_html(doi)

    def page_fetch(*_a, **_kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/ii3-cap",
            body_truncated=False,
        )

    def file_fetch(url, output_dir, **_kw):
        body = b"k,v\n" + (b"a,1\n" if "a.csv" in url else b"b,2\n")
        out = Path(output_dir) / ".cap.csv.part"
        out.write_bytes(body)
        return SimpleNamespace(
            local_path=out,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    res = acquire_supplements(
        main, page_fetch=page_fetch, file_fetch=file_fetch, max_files=1
    )
    assert res["truncated"] is True
    limit_diags = [
        d for d in res["diagnostics"] if d.get("status") == "SI_FILE_LIMIT_REACHED"
    ]
    assert len(limit_diags) == 1
    assert limit_diags[0]["limit_scope"] == "per_paper_total"
    assert limit_diags[0]["suggested_min_max_files"] == 2
    assert "FILE_LIMIT" in limit_diags[0]["hint"]
    ui_sum = summarize_si_inventory(res["inventory"])
    assert ui_sum is not None
    assert ui_sum["file_limit_count"] == 1
    assert ui_sum["file_limit_hint"] is not None
    assert "2" in ui_sum["file_limit_hint"]


def test_ii4_relocated_attachment_resolves_without_mutating_immutable_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_offline_repos(monkeypatch)
    doi = "10.1000/ii4-relocated"
    with workbench_app_context(tmp_path) as app:
        ctx = app.raw_context
        req = PaperRequest(doi=doi, title="Relocated Fixture", folder="sub")
        pdf, _sidecar, rec = _make_verified_article(
            ctx.acquisition, req, filename="orig.pdf"
        )
        res = acquire_supplements(
            pdf,
            library=ctx.library,
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=_si_html(doi),
                final_url="https://www.nature.com/articles/ii4",
                body_truncated=False,
            ),
            file_fetch=lambda url, output_dir, **_k: (
                (p := Path(output_dir) / ".reloc.csv.part").write_bytes(
                    b"k,v\n" + (b"a,1\n" if "a.csv" in url else b"b,2\n")
                ),
                SimpleNamespace(
                    local_path=p,
                    sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                    final_url=url,
                ),
            )[1],
            max_files=5,
        )
        assert res["status"] == "COMPLETED"
        receipt_before = {
            rp.name: rp.read_bytes()
            for rp in (pdf.parent / "SI" / "json").glob("*.attachment.json")
        }
        assert len(receipt_before) == 2

        # Rename paper + attachments via library service
        paper = next(
            p for p in ctx.library.scan()["items"] if p["pdf_path"] == str(pdf)
        )
        preview_ren = ctx.library.preview_rename([paper["id"]], "{title_original}")
        rename = ctx.library.execute_rename(preview_ren)
        assert rename["status"] == "COMPLETED"

        # Immutable .attachment.json receipt bytes MUST NOT be mutated!
        receipt_after_bytes = sorted(
            rp.read_bytes()
            for rp in (pdf.parent / "SI" / "json").glob("*.attachment.json")
        )
        receipt_copies = [
            m for m in rename["moves"] if m["role"] == "ATTACHMENT_RECORD"
        ]
        assert len(receipt_copies) == 2
        for move in receipt_copies:
            original = Path(move["source"])
            assert original.read_bytes() == receipt_before[original.name]
            assert Path(move["target"]).read_bytes() == receipt_before[original.name]
        assert receipt_after_bytes == sorted(list(receipt_before.values()) * 2)

        # Live inventory path resolution resolves current_path via library SHA-256!
        resolved_inv = resolve_inventory_current_paths(
            res["inventory"],
            library=ctx.library,
            main_pdf_sha256=rec["sha256"],
        )
        assert resolved_inv is not None
        for entry in resolved_inv["entries"]:
            cur_p = entry["delivery"].get("current_path")
            assert cur_p and Path(cur_p).is_file()

        # Recovery preview recognizes relocated attachments as COMPLETE!
        parent, _ = _seed_parent_acq_job(
            ctx,
            [req],
            {req.batch_key: rec},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "pdf": str(pdf),
                    "supplements": res,
                }
            ],
            status="COMPLETED",
        )
        rec_prev = recovery_preview(parent, ctx.acquisition)
        assert rec_prev["rows"][0]["category"] == "COMPLETE"


# ---------------------------------------------------------------------------
# Mirror Cache Provenance Trust Hardening & Native PDF Viewer Capability
# ---------------------------------------------------------------------------


def test_runtime_mirror_cache_trust_rejects_self_reported_checksum_accepts_explicit_or_authenticode(
    tmp_path: Path,
) -> None:
    version = "155.0.2.3"
    rdir = tmp_path / f"chrome-{version}"
    exe = rdir / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fake-chrome-binary")
    exe_sha = sha256_file(exe)
    archive_sha = "a" * 64

    def write_prov(**overrides):
        base = runtime.build_runtime_provenance(
            version=version,
            platform_name="win64",
            executable_relpath="chrome-win64/chrome.exe",
            executable_sha256=exe_sha,
            archive_sha256=archive_sha,
            verification_mode="mirror_sha256_file",
            source_type="mirror",
            manifest_url="https://mirror.example.edu/manifest.json",
            archive_url="https://mirror.example.edu/chrome-win64.zip",
            proxy_used=False,
            allow_fake_ip=False,
            authenticode_verified=False,
        )
        base.update(overrides)
        (rdir / runtime.PROVENANCE_FILENAME).write_text(
            json.dumps(base), encoding="utf-8"
        )

    # 1. Cached mirror with self-reported mirror_sha256_file & authenticode=False -> REJECTED!
    write_prov(verification_mode="mirror_sha256_file", authenticode_verified=False)
    assert (
        runtime.verify_portable_runtime_dir(
            rdir, platform_name="win64", major_probe=lambda _p: 155
        )
        is None
    )

    # 2. Cached mirror with manifest_sha256 & authenticode=False -> REJECTED!
    write_prov(verification_mode="manifest_sha256", authenticode_verified=False)
    assert (
        runtime.verify_portable_runtime_dir(
            rdir, platform_name="win64", major_probe=lambda _p: 155
        )
        is None
    )

    # 3. Cached mirror with explicit_sha256 -> ACCEPTED!
    write_prov(verification_mode="explicit_sha256", authenticode_verified=False)
    assert (
        runtime.verify_portable_runtime_dir(
            rdir, platform_name="win64", major_probe=lambda _p: 155
        )
        == exe
    )

    # 4. Cached mirror on win64 with authenticode_verified=True -> ACCEPTED!
    write_prov(
        verification_mode="windows_authenticode_and_pe_version",
        authenticode_verified=True,
    )
    assert (
        runtime.verify_portable_runtime_dir(
            rdir, platform_name="win64", major_probe=lambda _p: 155
        )
        == exe
    )

    # 5. Missing/unknown source_type -> REJECTED!
    write_prov(source_type="custom", verification_mode="explicit_sha256")
    assert (
        runtime.verify_portable_runtime_dir(
            rdir, platform_name="win64", major_probe=lambda _p: 155
        )
        is None
    )

    # 6. linux64 mirror with forged authenticode_verified=True and no explicit_sha256 -> REJECTED!
    linux_dir = tmp_path / "linux" / f"chrome-{version}"
    linux_exe = linux_dir / "chrome-linux64" / "chrome"
    linux_exe.parent.mkdir(parents=True)
    linux_exe.write_bytes(b"fake-linux-chrome")
    linux_prov = runtime.build_runtime_provenance(
        version=version,
        platform_name="linux64",
        executable_relpath="chrome-linux64/chrome",
        executable_sha256=sha256_file(linux_exe),
        archive_sha256=archive_sha,
        verification_mode="mirror_sha256_file",
        source_type="mirror",
        manifest_url="https://mirror.example.edu/manifest.json",
        archive_url="https://mirror.example.edu/chrome-linux64.zip",
        proxy_used=False,
        allow_fake_ip=False,
        authenticode_verified=True,
    )
    (linux_dir / runtime.PROVENANCE_FILENAME).write_text(
        json.dumps(linux_prov), encoding="utf-8"
    )
    assert (
        runtime.verify_portable_runtime_dir(linux_dir, platform_name="linux64") is None
    )


def test_native_pdf_viewer_capability_distinguishes_headless_shell_and_full_chromium(
    tmp_path: Path,
) -> None:
    class _FakeCdp:
        def __init__(self, product: str):
            self.product = product

        def send(self, method: str, _params=None):
            if method == "Browser.getVersion":
                return {"product": self.product}
            return {}

    hs_cap = viewer.detect_native_pdf_viewer_capability(
        _FakeCdp("HeadlessChrome/159.0.8154.6")
    )
    assert hs_cap["supported"] is False
    assert hs_cap["reason"] == "NativePdfViewerUnsupportedInHeadlessShell"

    full_cap = viewer.detect_native_pdf_viewer_capability(
        _FakeCdp("Chrome/159.0.8154.6")
    )
    assert full_cap["supported"] is True
    assert full_cap["reason"] is None

    edge_cap = viewer.detect_native_pdf_viewer_capability(_FakeCdp("Edg/158.0.4370.61"))
    assert edge_cap["supported"] is True

    # resolve_managed_browser_launch selects channel="chromium" when full Chromium exists on disk
    fake_full_chrome = tmp_path / "chromium-1255" / "chrome-win64" / "chrome.exe"
    fake_full_chrome.parent.mkdir(parents=True)
    fake_full_chrome.write_bytes(b"bin")
    launch_kw, meta = runtime.resolve_managed_browser_launch(
        SimpleNamespace(executable_path=str(fake_full_chrome)),
        headless=True,
        portable_browser_fn=lambda: None,
        default_channel_fn=lambda: "msedge",
    )
    assert launch_kw == {"headless": True, "channel": "chromium"}
    assert meta["pdf_viewer_capable"] is True
    assert meta["source"] == "playwright_full_chromium"

    # When only headless_shell exists, pdf_viewer_capable is honestly False
    fake_hs = tmp_path / "chromium_headless_shell-1255" / "chrome-headless-shell.exe"
    fake_hs.parent.mkdir(parents=True)
    fake_hs.write_bytes(b"bin")
    launch_kw2, meta2 = runtime.resolve_managed_browser_launch(
        SimpleNamespace(executable_path=str(fake_hs)),
        headless=True,
        portable_browser_fn=lambda: None,
        default_channel_fn=lambda: "msedge",
    )
    assert "channel" not in launch_kw2
    assert meta2["pdf_viewer_capable"] is False
