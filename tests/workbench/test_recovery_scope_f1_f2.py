"""Black-box regression tests for F1 (recovery_scope execution contract) and F2 (si_only main binding & re-verification)."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from an_testkit.pdf import pdf_bytes
from an_testkit.workbench import wait_job, workbench_app_context
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import batch
from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.acquisition import AcquisitionService
from aletheia_nexus.workbench.acquisition_recovery import (
    recovery_checkpoint,
    recovery_requests,
)
from aletheia_nexus.workbench.acquisition_workflow import acquisition_worker
from aletheia_nexus.workbench.labels import STATUS_LABELS
from aletheia_nexus.workbench.task_view import task_counts
from aletheia_nexus.workbench.web.presenters.acquire_presenter import AcquirePresenter
from aletheia_nexus.workbench.web.presenters.tasks_presenter import TasksPresenter
from aletheia_nexus.workbench.web.status_registry import status_spec


def _make_verified_main(
    service: AcquisitionService, request: PaperRequest, *, filename: str | None = None
):
    folder_dir = service.root / (request.folder or "")
    folder_dir.mkdir(parents=True, exist_ok=True)
    name = filename or (request.doi.rsplit("/", 1)[1] + ".pdf")
    pdf = folder_dir / name
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": request.title or request.doi})
    with pdf.open("wb") as handle:
        writer.write(handle)
    sidecar = acquisition_sidecar_path(pdf)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {"doi": request.doi, "expected_title": request.title},
                "retrieval": {"sha256": sha256_file(pdf)},
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
            }
        ),
        encoding="utf-8",
    )
    source = validate_parser_input(pdf, requested_doi=request.doi)
    record = {
        "doi": request.doi,
        "status": "VERIFIED",
        "verified_path": str(pdf),
        "sha256": source.pdf_sha256,
        "sidecar_sha256": source.sidecar_sha256,
    }
    return pdf, sidecar, record


def _seed_parent_job(
    ctx,
    requests: list[PaperRequest],
    records: dict[str, dict],
    items: list[dict],
    *,
    include_si: bool = True,
    status: str = "PARTIAL",
    checkpoint_name: str = "parent.checkpoint.json",
):
    ckpt = ctx.acquisition.state_dir / "checkpoints" / checkpoint_name
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    ckpt.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                "records": records,
            }
        ),
        encoding="utf-8",
    )
    params = {
        "library": str(ctx.acquisition.root),
        "requests": [asdict(r) for r in requests],
        "options": {"include_si": include_si, "bulk_interval": 0},
        "include_si": include_si,
        "public_only": True,
        "browser_enabled": False,
        "auto_official_api": False,
        "bulk_interval": 0,
        "checkpoint": str(ckpt),
    }
    job = ctx.jobs.submit(
        "acquisition",
        "Seeded parent acquisition",
        [asdict(r) for r in requests],
        lambda _task: {
            "status": status,
            "items": items,
            "checkpoint": str(ckpt),
        },
        parameters=params,
    )
    return wait_job(ctx.jobs, job["id"]), ckpt


def _save_real_dummy_si(
    source_pdf: Path, *, filename: str = "SI-01.csv", body: bytes = b"a,b\n1,2\n"
) -> dict:
    si_dir = Path(source_pdf).parent / "SI"
    si_dir.mkdir(parents=True, exist_ok=True)
    dest = si_dir / filename
    dest.write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    return {
        "status": "COMPLETED",
        "items": [
            {
                "status": "SAVED",
                "role": "SUPPLEMENT",
                "path": str(dest),
                "sha256": digest,
            }
        ],
        "truncated": False,
        "errors": [],
        "inventory": {"discovery": {"status": "CHECKED", "issues": []}},
    }


def _fake_acquire_item_factory(
    fetched_dois: list[str], *, fail_dois: set[str] | None = None
):
    fail_dois = fail_dois or set()

    def _fake_acquire_item(value, *, output_dir, **kwargs):
        req = value if isinstance(value, PaperRequest) else PaperRequest(doi=str(value))
        fetched_dois.append(req.doi)
        if req.doi in fail_dois:
            return SimpleNamespace(
                status=MaximizedAcquisitionStatus.EXHAUSTED,
                doi=req.doi,
                verified_path=None,
                verified_result=None,
                message="exhausted",
                base_result=None,
                elsevier_attempt=None,
                browser_attempts=(),
            )
        dest_dir = Path(output_dir) / (req.folder or "")
        dest_dir.mkdir(parents=True, exist_ok=True)
        slug = req.doi.rsplit("/", 1)[1]
        pdf_path = dest_dir / f"{slug}.pdf"
        pdf_path.write_bytes(pdf_bytes(title=req.title or slug))
        sidecar = acquisition_sidecar_path(pdf_path)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": req.doi, "expected_title": req.title or slug},
                    "retrieval": {"sha256": sha256_file(pdf_path)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(
            status=MaximizedAcquisitionStatus.VERIFIED,
            doi=req.doi,
            verified_path=pdf_path,
            verified_result=None,
            message="verified",
            base_result=None,
            elsevier_attempt=None,
            browser_attempts=(),
        )

    return _fake_acquire_item


# ---------------------------------------------------------------------------
# F1: recovery_scope execution contract & incompatibility rejection
# ---------------------------------------------------------------------------


def test_f1_si_only_rejects_include_si_false_and_refresh_true_at_all_layers(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/f1-reject", title="F1 Reject Paper", folder="分类"
        )
        pdf, _sidecar, record = _make_verified_main(ctx.acquisition, req)
        parent, ckpt = _seed_parent_job(
            ctx,
            [req],
            {req.batch_key: record},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf),
                }
            ],
            include_si=True,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])
        row_id = preview["rows"][0]["id"]
        assert preview["rows"][0]["category"] == "SI_INCOMPLETE"

        wf = {**presenter.default_workflow(), "auto_parse": False}
        params_si_off = {
            **presenter.default_parameters(),
            "include_si": False,
            "public_only": True,
            "browser_enabled": False,
        }
        params_si_on = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
        }

        jobs_before = len(ctx.jobs.list())

        # 1. AcquirePresenter.submit_retry must reject si_only when include_si=False
        with pytest.raises(ValueError, match="SI|si_only"):
            presenter.submit_retry(
                preview,
                [row_id],
                parameters=params_si_off,
                workflow=wf,
                recovery_scope="si_only",
            )
        # Also reject invalid recovery_scope
        with pytest.raises(ValueError):
            presenter.submit_retry(
                preview,
                [row_id],
                parameters=params_si_on,
                workflow=wf,
                recovery_scope="unknown_scope",
            )
        # Also reject "all" / "selected_subset" containing SI_INCOMPLETE with include_si=False
        for scope in ("all", "selected_subset"):
            with pytest.raises(ValueError):
                presenter.submit_retry(
                    preview,
                    [row_id],
                    parameters=params_si_off,
                    workflow=wf,
                    recovery_scope=scope,
                )
        assert len(ctx.jobs.list()) == jobs_before

        # 2. acquisition_worker must reject si_only + include_si=False and si_only + refresh=True
        reqs = recovery_requests(preview, [row_id])
        copied_ckpt = recovery_checkpoint(preview, ctx.acquisition)
        with pytest.raises(ValueError):
            worker = acquisition_worker(
                ctx,
                reqs,
                {**params_si_off, "include_si": False},
                wf,
                checkpoint_path=copied_ckpt,
                recovery_scope="si_only",
            )
            worker(None)

        with pytest.raises(ValueError):
            worker = acquisition_worker(
                ctx,
                reqs,
                params_si_on,
                wf,
                checkpoint_path=copied_ckpt,
                refresh=True,
                recovery_scope="si_only",
            )
            worker(None)

        # 3. Direct AcquisitionService.run must reject si_only + include_si=False and si_only + refresh=True
        with pytest.raises(ValueError):
            ctx.acquisition.run(
                reqs,
                {**preview["options"], "include_si": False},
                checkpoint_path=copied_ckpt,
                recovery_scope="si_only",
            )

        with pytest.raises(ValueError):
            ctx.acquisition.run(
                reqs,
                {**preview["options"], "include_si": True},
                checkpoint_path=copied_ckpt,
                refresh=True,
                recovery_scope="si_only",
            )


def test_f1_si_only_never_marks_completed_when_si_status_not_requested_or_not_attempted(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/f1-no-noop", title="No Noop Completed", folder="分类"
        )
        pdf, _sidecar, record = _make_verified_main(ctx.acquisition, req)
        ckpt = ctx.acquisition.state_dir / "checkpoints" / "direct-noop.checkpoint.json"
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req.batch_key: record},
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr(
            batch,
            "_acquire_item",
            lambda *a, **k: pytest.fail("si_only must never enter main acquisition"),
        )
        for bad_si_status in ("NOT_REQUESTED", "NOT_ATTEMPTED"):
            monkeypatch.setattr(
                supplements,
                "acquire_supplements",
                lambda *a, st=bad_si_status, **k: {"status": st, "items": []},
            )
            report = ctx.acquisition.run(
                [req],
                {
                    "include_si": True,
                    "public_only": True,
                    "browser_enabled": False,
                    "bulk_interval": 0,
                },
                checkpoint_path=ckpt,
                recovery_scope="si_only",
            )
            assert report["status"] != "COMPLETED"
            assert report["items"][0]["status"] != "VERIFIED"


def test_f1_direct_service_run_si_only_with_main_bindings_none_uses_checkpoint(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/f1-direct", title="Direct SI Only", folder="分类"
        )
        pdf, sidecar, record = _make_verified_main(
            ctx.acquisition, req, filename="CustomDirectName.pdf"
        )
        before_pdf = pdf.read_bytes()
        before_sidecar = sidecar.read_bytes()

        ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / "direct-valid.checkpoint.json"
        )
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req.batch_key: record},
                }
            ),
            encoding="utf-8",
        )

        main_calls = []
        si_calls = []
        monkeypatch.setattr(
            batch, "_acquire_item", lambda *a, **k: main_calls.append(a)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src)),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        report = ctx.acquisition.run(
            [req],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=ckpt,
            recovery_scope="si_only",
        )
        assert main_calls == []
        assert [p.resolve() for p in si_calls] == [pdf.resolve()]
        assert report["status"] == "COMPLETED"
        assert report["items"][0]["resumed"] is True
        assert report["items"][0]["attempts"] == 0
        assert report["items"][0]["si_status"] == "COMPLETED"
        assert pdf.read_bytes() == before_pdf
        assert sidecar.read_bytes() == before_sidecar

        # Missing checkpoint record in direct si_only must fail closed as NEEDS_REVIEW (not main fetch)
        empty_ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / "direct-empty.checkpoint.json"
        )
        empty_ckpt.write_text(
            json.dumps(
                {"schema": "aletheia-nexus/access-batch-checkpoint/v1", "records": {}}
            ),
            encoding="utf-8",
        )
        si_calls.clear()
        missing_report = ctx.acquisition.run(
            [req],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=empty_ckpt,
            recovery_scope="si_only",
        )
        assert main_calls == []
        assert si_calls == []
        assert missing_report["status"] == "FAILED"
        assert missing_report["items"][0]["status"] == "NEEDS_REVIEW"
        assert missing_report["items"][0]["si_status"] == "NOT_ATTEMPTED"


@pytest.mark.parametrize("orig_include_si", [True, False])
@pytest.mark.parametrize("current_include_si", [True, False])
@pytest.mark.parametrize("scope", ["si_only", "main_failed", "all", "selected_subset"])
def test_f1_option_matrix_single_and_multi_paper_scopes(
    tmp_path, monkeypatch, orig_include_si, current_include_si, scope
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        si_req = PaperRequest(
            doi="10.1000/matrix-si", title="Matrix SI Paper", folder="分类"
        )
        fail_req = PaperRequest(
            doi="10.1000/matrix-main", title="Matrix Main Fail", folder="分类"
        )
        pdf_si, _sc_si, rec_si = _make_verified_main(ctx.acquisition, si_req)

        # Note: if orig_include_si=False, recovery_preview marks verified main with COMPLETE unless si_status/options indicate SI needed;
        # use force_recheck_si=True when orig_include_si=False so SI_INCOMPLETE / recheck matrix is testable, OR test with SI_INCOMPLETE when orig_include_si=True.
        parent, _ckpt = _seed_parent_job(
            ctx,
            [si_req, fail_req],
            {
                si_req.batch_key: rec_si,
                fail_req.batch_key: {
                    "status": "EXHAUSTED",
                    "doi": fail_req.doi,
                    "attempts": 1,
                },
            },
            [
                {
                    "request": asdict(si_req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED" if orig_include_si else "NOT_REQUESTED",
                    "pdf": str(pdf_si),
                },
                {
                    "request": asdict(fail_req),
                    "status": "EXHAUSTED",
                    "main_status": "EXHAUSTED",
                    "si_status": "NOT_ATTEMPTED",
                },
            ],
            include_si=orig_include_si,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])
        rows = {r["request"]["doi"]: r for r in preview["rows"]}

        wf = {**presenter.default_workflow(), "auto_parse": False}
        params = {
            **presenter.default_parameters(),
            "include_si": current_include_si,
            "public_only": True,
            "browser_enabled": False,
            "auto_official_api": False,
            "bulk_interval": 0,
        }

        main_fetched: list[str] = []
        si_fetched: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_fetched)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_fetched.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        if scope == "si_only":
            selected_ids = [rows[si_req.doi]["id"]]
        elif scope == "main_failed":
            selected_ids = [rows[fail_req.doi]["id"]]
        elif scope == "all":
            selected_ids = [r["id"] for r in preview["rows"] if r["can_retry"]]
        else:
            selected_ids = (
                [rows[si_req.doi]["id"]]
                if rows[si_req.doi]["can_retry"]
                else [rows[fail_req.doi]["id"]]
            )

        selected_rows = [r for r in preview["rows"] if r["id"] in set(selected_ids)]
        selected_categories = {r["category"] for r in selected_rows}
        expect_reject = (
            any(not r["can_retry"] for r in selected_rows)
            or (scope == "si_only" and not current_include_si)
            or (
                scope in {"all", "selected_subset"}
                and "SI_INCOMPLETE" in selected_categories
                and not current_include_si
            )
        )
        if expect_reject:
            with pytest.raises(ValueError):
                presenter.submit_retry(
                    preview,
                    selected_ids,
                    parameters=params,
                    workflow=wf,
                    recovery_scope=scope,
                )
            assert main_fetched == []
            assert si_fetched == []
            return

        # Cross-scope mismatch must also be rejected (e.g., passing main_failed with SI_INCOMPLETE)
        if scope == "si_only" and rows[si_req.doi]["category"] == "SI_INCOMPLETE":
            with pytest.raises(ValueError):
                presenter.submit_retry(
                    preview,
                    [rows[fail_req.doi]["id"]],
                    parameters=params,
                    workflow=wf,
                    recovery_scope="si_only",
                )
        if scope == "main_failed" and rows[si_req.doi]["category"] == "SI_INCOMPLETE":
            with pytest.raises(ValueError):
                presenter.submit_retry(
                    preview,
                    [rows[si_req.doi]["id"]],
                    parameters=params,
                    workflow=wf,
                    recovery_scope="main_failed",
                )

        child = presenter.submit_retry(
            preview,
            selected_ids,
            parameters=params,
            workflow=wf,
            recovery_scope=scope,
        )
        stored = wait_job(ctx.jobs, child["id"])
        assert stored["parameters"]["recovery_scope"] == scope
        assert stored["status"] == "COMPLETED"
        if scope == "si_only":
            assert main_fetched == []
            assert len(si_fetched) == 1
        elif scope == "main_failed":
            assert main_fetched == [fail_req.doi]
            assert len(si_fetched) == (1 if current_include_si else 0)
        elif scope == "all":
            assert main_fetched == [fail_req.doi]
            expected_si = (1 if rows[si_req.doi]["can_retry"] else 0) + (
                1 if current_include_si else 0
            )
            assert len(si_fetched) == expected_si


# ---------------------------------------------------------------------------
# F2: Post-preview mutations & queue-time mutations behind _materials lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutation",
    [
        "pdf_modified",
        "sidecar_modified",
        "pdf_deleted",
        "sidecar_deleted",
        "moved_renamed",
    ],
)
def test_f2_post_preview_mutation_stops_submit_retry_without_main_or_si_fetch(
    tmp_path, monkeypatch, mutation
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi=f"10.1000/f2-post-{mutation}", title="F2 Post Preview", folder="原分类"
        )
        pdf, sidecar, record = _make_verified_main(
            ctx.acquisition, req, filename="OriginalMain.pdf"
        )
        parent, _ckpt = _seed_parent_job(
            ctx,
            [req],
            {req.batch_key: record},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf),
                }
            ],
            include_si=True,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])
        assert preview["rows"][0]["category"] == "SI_INCOMPLETE"

        main_calls = []
        si_calls = []
        monkeypatch.setattr(
            batch, "_acquire_item", lambda *a, **k: main_calls.append(a)
        )
        monkeypatch.setattr(
            supplements, "acquire_supplements", lambda *a, **k: si_calls.append(a)
        )

        if mutation == "pdf_modified":
            pdf.write_bytes(pdf.read_bytes() + b"\n%tamper")
        elif mutation == "sidecar_modified":
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            payload["target"]["expected_title"] = "Tampered Title"
            sidecar.write_text(json.dumps(payload), encoding="utf-8")
        elif mutation == "pdf_deleted":
            pdf.unlink()
        elif mutation == "sidecar_deleted":
            sidecar.unlink()
        elif mutation == "moved_renamed":
            lib_item = ctx.library.scan()["items"][0]
            ren_prev = ctx.library.preview_rename(
                [lib_item["id"]], "RenamedAfterPreview", folder="新分类"
            )
            ctx.library.execute_rename(ren_prev)

        wf = {**presenter.default_workflow(), "auto_parse": False}
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
        }
        jobs_before = len(ctx.jobs.list())
        with pytest.raises(ValueError, match="核对|变化|停止"):
            presenter.submit_retry(
                preview,
                [preview["rows"][0]["id"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
        assert len(ctx.jobs.list()) == jobs_before
        assert main_calls == []
        assert si_calls == []


@pytest.mark.parametrize(
    "queue_mutation",
    [
        "pdf_modified",
        "sidecar_modified",
        "pdf_deleted",
        "sidecar_deleted",
        "moved_renamed",
    ],
)
def test_f2_queue_time_mutation_behind_materials_lock_stops_as_needs_review(
    tmp_path, monkeypatch, queue_mutation
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi=f"10.1000/f2-queue-{queue_mutation}",
            title="Queue Mutation",
            folder="分类",
        )
        pdf, sidecar, record = _make_verified_main(
            ctx.acquisition, req, filename="QueueBound.pdf"
        )
        parent, _ckpt = _seed_parent_job(
            ctx,
            [req],
            {req.batch_key: record},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf),
                }
            ],
            include_si=True,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])

        main_calls = []
        si_calls = []
        monkeypatch.setattr(
            batch, "_acquire_item", lambda *a, **k: main_calls.append(a)
        )
        monkeypatch.setattr(
            supplements, "acquire_supplements", lambda *a, **k: si_calls.append(a)
        )

        entered_blocker = threading.Event()
        release_blocker = threading.Event()

        def blocker_worker(_task):
            entered_blocker.set()
            release_blocker.wait(timeout=10.0)
            return {"status": "COMPLETED"}

        blocker = ctx.jobs.submit("acquisition", "Lock Holder", [], blocker_worker)
        assert entered_blocker.wait(timeout=5.0)

        try:
            wf = {**presenter.default_workflow(), "auto_parse": False}
            params = {
                **presenter.default_parameters(),
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
            }
            child = presenter.submit_retry(
                preview,
                [preview["rows"][0]["id"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
            assert ctx.jobs.get(child["id"])["status"] == "QUEUED"

            # Mutate the verified main behind the _materials lock while queued
            if queue_mutation == "pdf_modified":
                pdf.write_bytes(pdf.read_bytes() + b"\n%queued-tamper")
            elif queue_mutation == "sidecar_modified":
                payload = json.loads(sidecar.read_text(encoding="utf-8"))
                payload["target"]["expected_title"] = "Queued Tampered Title"
                sidecar.write_text(json.dumps(payload), encoding="utf-8")
            elif queue_mutation == "pdf_deleted":
                pdf.unlink()
            elif queue_mutation == "sidecar_deleted":
                sidecar.unlink()
            elif queue_mutation == "moved_renamed":
                lib_item = ctx.library.scan()["items"][0]
                ren_prev = ctx.library.preview_rename(
                    [lib_item["id"]], "RenamedInQueue", folder="新分类"
                )
                ctx.library.execute_rename(ren_prev)
        finally:
            release_blocker.set()

        wait_job(ctx.jobs, blocker["id"])
        final = wait_job(ctx.jobs, child["id"])

        assert main_calls == []
        assert si_calls == []
        assert final["status"] == "FAILED"
        assert final["resume_of"] == parent["id"]
        assert final["parameters"]["lineage_root_id"] == parent["id"]
        assert final["parameters"]["recovery_scope"] == "si_only"
        assert final["result"]["needs_review"] is True
        item = final["result"]["items"][0]
        assert item["status"] == "NEEDS_REVIEW"
        assert item["main_status"] == "NEEDS_REVIEW"
        assert item["si_status"] == "NOT_ATTEMPTED"

        # UI/presenter vocabulary check for NEEDS_REVIEW ("需要重新核对")
        assert STATUS_LABELS["NEEDS_REVIEW"] == "需要重新核对"
        assert status_spec("acquisition", "NEEDS_REVIEW").label == "需要重新核对"
        details = TasksPresenter(ctx).job_details(final)
        assert details["rows"][0]["status"] == "NEEDS_REVIEW"
        assert task_counts(details["rows"])["failed"] == 1


def test_f2_multipaper_si_only_partial_when_one_succeeds_and_second_mutates_in_queue(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req1 = PaperRequest(
            doi="10.1000/f2-multi-1", title="Valid Paper 1", folder="分类1"
        )
        req2 = PaperRequest(
            doi="10.1000/f2-multi-2", title="Mutating Paper 2", folder="分类2"
        )
        pdf1, sc1, rec1 = _make_verified_main(
            ctx.acquisition, req1, filename="Paper1.pdf"
        )
        pdf2, sc2, rec2 = _make_verified_main(
            ctx.acquisition, req2, filename="Paper2.pdf"
        )
        before1 = (pdf1.read_bytes(), sc1.read_bytes())

        parent, _ckpt = _seed_parent_job(
            ctx,
            [req1, req2],
            {req1.batch_key: rec1, req2.batch_key: rec2},
            [
                {
                    "request": asdict(req1),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf1),
                },
                {
                    "request": asdict(req2),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf2),
                },
            ],
            include_si=True,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])

        main_calls = []
        si_calls = []
        monkeypatch.setattr(
            batch, "_acquire_item", lambda *a, **k: main_calls.append(a)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src)),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        entered_blocker = threading.Event()
        release_blocker = threading.Event()

        def blocker(_task):
            entered_blocker.set()
            release_blocker.wait(timeout=10.0)
            return {"status": "COMPLETED"}

        blocker_job = ctx.jobs.submit("acquisition", "Hold lock", [], blocker)
        assert entered_blocker.wait(timeout=5.0)
        try:
            wf = {**presenter.default_workflow(), "auto_parse": False}
            params = {
                **presenter.default_parameters(),
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
            }
            child = presenter.submit_retry(
                preview,
                [r["id"] for r in preview["rows"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
            # Mutate only Paper 2 while child waits behind _materials lock
            pdf2.write_bytes(pdf2.read_bytes() + b"\n%mutated-paper-2")
        finally:
            release_blocker.set()

        wait_job(ctx.jobs, blocker_job["id"])
        final = wait_job(ctx.jobs, child["id"])

        assert main_calls == []
        assert [p.resolve() for p in si_calls] == [pdf1.resolve()]
        assert final["status"] == "PARTIAL"
        assert final["result"]["needs_review"] is True
        by_doi = {it["request"]["doi"]: it for it in final["result"]["items"]}
        assert by_doi[req1.doi]["status"] == "VERIFIED"
        assert by_doi[req1.doi]["si_status"] == "COMPLETED"
        assert (pdf1.parent / "SI" / "SI-01.csv").is_file()
        assert (pdf1.read_bytes(), sc1.read_bytes()) == before1
        assert by_doi[req2.doi]["status"] == "NEEDS_REVIEW"
        assert by_doi[req2.doi]["main_status"] == "NEEDS_REVIEW"
        assert by_doi[req2.doi]["si_status"] == "NOT_ATTEMPTED"


def test_f2_valid_main_runs_only_si_and_preserves_custom_filename_and_bytes(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/f2-preserve", title="Preserve Bytes Paper", folder="自定义目录"
        )
        pdf, sidecar, record = _make_verified_main(
            ctx.acquisition, req, filename="人工自定义命名正文.pdf"
        )
        before_pdf = pdf.read_bytes()
        before_sidecar = sidecar.read_bytes()

        parent, _ckpt = _seed_parent_job(
            ctx,
            [req],
            {req.batch_key: record},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf),
                }
            ],
            include_si=True,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])

        main_calls = []
        si_calls = []
        monkeypatch.setattr(
            batch, "_acquire_item", lambda *a, **k: main_calls.append(a)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src)),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        wf = {
            **presenter.default_workflow(),
            "auto_parse": False,
            "template": "{title_original}-MUST_NOT_RENAME",
        }
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
        }
        child = presenter.submit_retry(
            preview,
            [preview["rows"][0]["id"]],
            parameters=params,
            workflow=wf,
            recovery_scope="si_only",
        )
        final = wait_job(ctx.jobs, child["id"])
        assert final["status"] == "COMPLETED"
        assert main_calls == []
        assert [p.resolve() for p in si_calls] == [pdf.resolve()]
        assert pdf.is_file()
        assert pdf.name == "人工自定义命名正文.pdf"
        assert pdf.read_bytes() == before_pdf
        assert sidecar.read_bytes() == before_sidecar


def test_f1_f2_compute_task_stages_shows_main_verified_for_si_only_failed_and_cancelled():
    from aletheia_nexus.workbench.web.components.stage_progress import (
        compute_task_stages,
    )

    for job_status, si_status in (("FAILED", "FAILED"), ("CANCELLED", "CANCELLED")):
        job = {
            "id": f"job-{job_status.lower()}",
            "kind": "acquisition",
            "status": job_status,
            "total": 1,
            "current_index": 1,
            "parameters": {"include_si": True, "recovery_scope": "si_only"},
            "result": {
                "items": [
                    {
                        "id": "doi:10.1000/stage-main-ok",
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": si_status,
                    }
                ]
            },
        }
        stages = compute_task_stages(job)
        main_stage = next(s for s in stages if s["name"] == "正文")
        assert main_stage["state"] == "已核验"
        assert main_stage["tone"] == "primary"
        assert main_stage["pct"] == 100

    # When main itself hit NEEDS_REVIEW, main stage must NOT falsely claim "已核验"
    nr_job = {
        "id": "job-needs-review",
        "kind": "acquisition",
        "status": "FAILED",
        "total": 1,
        "current_index": 1,
        "parameters": {"include_si": True, "recovery_scope": "si_only"},
        "result": {
            "needs_review": True,
            "items": [
                {
                    "id": "doi:10.1000/stage-needs-review",
                    "status": "NEEDS_REVIEW",
                    "main_status": "NEEDS_REVIEW",
                    "si_status": "NOT_ATTEMPTED",
                }
            ],
        },
    }
    nr_main = next(s for s in compute_task_stages(nr_job) if s["name"] == "正文")
    assert nr_main["state"] != "已核验"
    assert nr_main["tone"] == "warn"


# ---------------------------------------------------------------------------
# R1: Multi-generation recovery_scope contract & NEEDS_REVIEW protection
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
def test_r1_multi_generation_needs_review_never_downgrades_and_blocks_main_refetch(
    tmp_path, monkeypatch, mode
):
    lib_dir = tmp_path / "lib"
    ws_dir = tmp_path / "ws"
    main_calls: list[str] = []
    si_calls: list[str] = []

    with workbench_app_context(
        tmp_path, library_dir=lib_dir, workspace_dir=ws_dir
    ) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(doi=f"10.1000/r1-{mode}", title=f"R1 {mode}", folder="分类")
        pdf, sidecar, record = _make_verified_main(
            ctx.acquisition, req, filename="r1_kept.pdf"
        )
        orig_pdf_bytes = pdf.read_bytes()
        orig_sidecar_bytes = sidecar.read_bytes()

        parent, parent_ckpt = _seed_parent_job(
            ctx,
            [req],
            {req.batch_key: record},
            [
                {
                    "request": asdict(req),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf),
                }
            ],
            include_si=True,
        )
        parent_ckpt_sha = sha256_file(parent_ckpt)
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])
        assert preview["rows"][0]["category"] == "SI_INCOMPLETE"

        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        entered = threading.Event()
        release = threading.Event()
        blocker = ctx.jobs.submit(
            "acquisition",
            "R1 lock holder",
            [],
            lambda _t: (entered.set(), release.wait(10.0), {"status": "COMPLETED"})[2],
        )
        assert entered.wait(timeout=5.0)
        wf = {**presenter.default_workflow(), "auto_parse": False}
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
            "auto_official_api": False,
            "bulk_interval": 0,
        }
        try:
            child = presenter.submit_retry(
                preview,
                [preview["rows"][0]["id"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
            assert ctx.jobs.get(child["id"])["status"] == "QUEUED"
            if mode == "pdf_changed":
                pdf.write_bytes(orig_pdf_bytes + b"\n% mutated")
            elif mode == "sidecar_changed":
                sidecar.write_bytes(orig_sidecar_bytes + b"\n")
            elif mode == "sidecar_removed":
                sidecar.unlink()
            elif mode == "pdf_removed":
                pdf.unlink()
            elif mode == "cancel_and_change":
                ctx.jobs.control(child["id"], "cancel")
                pdf.unlink()
        finally:
            release.set()

        wait_job(ctx.jobs, blocker["id"])
        child_final = wait_job(ctx.jobs, child["id"])
        assert main_calls == []
        assert si_calls == []
        assert child_final["parameters"]["recovery_scope"] == "si_only"
        assert child_final["resume_of"] == parent["id"]
        assert child_final["parameters"]["lineage_root_id"] == parent["id"]
        assert sha256_file(parent_ckpt) == parent_ckpt_sha

    # Simulate cold process restart with fresh workbench_app_context
    with workbench_app_context(
        tmp_path, library_dir=lib_dir, workspace_dir=ws_dir
    ) as restarted_ctx:
        r_ctx = restarted_ctx.raw_context
        r_presenter = AcquirePresenter(restarted_ctx.lease)
        preview2 = r_presenter.retry_preview(child["id"])
        row2 = preview2["rows"][0]
        assert row2["category"] == "NEEDS_REVIEW"
        assert row2["main_status"] == "NEEDS_REVIEW"
        assert row2["can_retry"] is False
        assert row2["selected"] is False
        assert preview2["lineage_root_id"] == parent["id"]

        for scope in (None, "si_only", "main_failed", "all"):
            with pytest.raises(ValueError):
                r_presenter.submit_retry(
                    preview2,
                    [row2["id"]],
                    parameters=params,
                    workflow=wf,
                    recovery_scope=scope,
                )
        assert main_calls == []
        assert si_calls == []

        # Restoring exact original PDF + sidecar recovers preview to SI_INCOMPLETE and runs SI only
        pdf.write_bytes(orig_pdf_bytes)
        sidecar.write_bytes(orig_sidecar_bytes)
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )
        recovered_preview = r_presenter.retry_preview(child["id"])
        r_row = recovered_preview["rows"][0]
        assert r_row["category"] == "SI_INCOMPLETE"
        assert r_row["can_retry"] is True
        assert r_row["selected"] is True
        grandchild = r_presenter.submit_retry(
            recovered_preview,
            [r_row["id"]],
            parameters=params,
            workflow=wf,
            recovery_scope="si_only",
        )
        grandchild_final = wait_job(r_ctx.jobs, grandchild["id"])
        assert grandchild_final["status"] == "COMPLETED"
        assert grandchild_final["resume_of"] == child["id"]
        assert grandchild_final["parameters"]["lineage_root_id"] == parent["id"]
        assert grandchild_final["parameters"]["recovery_scope"] == "si_only"
        assert main_calls == []
        assert si_calls == ["r1_kept.pdf"]

        # Explicit refresh=True remains available as the intentional re-fetch path
        monkeypatch.setattr(
            r_ctx.acquisition,
            "run",
            lambda *a, refresh=False, **k: {
                "status": "COMPLETED",
                "items": [],
                "refresh": refresh,
            },
        )
        refreshed = r_presenter.submit_refresh_acquisition(child["id"])
        refreshed_final = wait_job(r_ctx.jobs, refreshed["id"])
        assert refreshed_final["parameters"]["refresh"] is True
        assert refreshed_final["result"]["refresh"] is True


def test_r1_legal_rename_reuses_and_mixed_batch_preserves_scope(tmp_path, monkeypatch):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req_ok = PaperRequest(
            doi="10.1000/r1-mix-ok", title="R1 Mix OK", folder="原目录"
        )
        req_nr = PaperRequest(
            doi="10.1000/r1-mix-nr", title="R1 Mix NR", folder="原目录"
        )
        pdf_ok, sc_ok, rec_ok = _make_verified_main(
            ctx.acquisition, req_ok, filename="mix_ok.pdf"
        )
        pdf_nr, sc_nr, rec_nr = _make_verified_main(
            ctx.acquisition, req_nr, filename="mix_nr.pdf"
        )

        # Legal library rename on req_ok before preview
        ok_lib_item = next(
            it
            for it in ctx.library.scan()["items"]
            if Path(it["pdf_path"]).resolve() == pdf_ok.resolve()
        )
        ctx.library.execute_rename(
            ctx.library.preview_rename(
                [ok_lib_item["id"]], "合法改名论文", folder="新目录"
            )
        )
        renamed_ok_pdf = ctx.library.root / "新目录" / "合法改名论文.pdf"
        assert renamed_ok_pdf.is_file()

        parent, _ = _seed_parent_job(
            ctx,
            [req_ok, req_nr],
            {req_ok.batch_key: rec_ok, req_nr.batch_key: rec_nr},
            [
                {
                    "request": asdict(req_ok),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf_ok),
                },
                {
                    "request": asdict(req_nr),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf_nr),
                },
            ],
            include_si=True,
        )
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])
        by_doi = {r["request"]["doi"]: r for r in preview["rows"]}
        assert by_doi[req_ok.doi]["category"] == "SI_INCOMPLETE"
        assert by_doi[req_nr.doi]["category"] == "SI_INCOMPLETE"

        main_calls: list[str] = []
        si_calls: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        entered = threading.Event()
        release = threading.Event()
        blocker = ctx.jobs.submit(
            "acquisition",
            "Hold lock",
            [],
            lambda _t: (entered.set(), release.wait(10.0), {"status": "COMPLETED"})[2],
        )
        assert entered.wait(timeout=5.0)
        wf = {**presenter.default_workflow(), "auto_parse": False}
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
            "bulk_interval": 0,
        }
        try:
            child = presenter.submit_retry(
                preview,
                [by_doi[req_ok.doi]["id"], by_doi[req_nr.doi]["id"]],
                parameters=params,
                workflow=wf,
                recovery_scope="si_only",
            )
            pdf_nr.write_bytes(pdf_nr.read_bytes() + b"\n% tampered")
        finally:
            release.set()

        wait_job(ctx.jobs, blocker["id"])
        child_final = wait_job(ctx.jobs, child["id"])
        assert child_final["status"] == "PARTIAL"
        assert main_calls == []
        assert si_calls == ["合法改名论文.pdf"]

        preview2 = presenter.retry_preview(child["id"])
        by_doi2 = {r["request"]["doi"]: r for r in preview2["rows"]}
        assert by_doi2[req_nr.doi]["category"] == "NEEDS_REVIEW"
        assert by_doi2[req_nr.doi]["can_retry"] is False
        assert by_doi2[req_nr.doi]["selected"] is False


# ---------------------------------------------------------------------------
# R2: Order-independent upfront checkpoint resolution & safe reconstruction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "order",
    [
        ("unavailable", "valid", "change"),
        ("unavailable", "change", "valid"),
        ("valid", "unavailable", "change"),
        ("valid", "change", "unavailable"),
        ("change", "unavailable", "valid"),
        ("change", "valid", "unavailable"),
    ],
)
def test_r2_all_six_permutations_order_independent_with_missing_child_checkpoint(
    tmp_path, monkeypatch, order
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req_done = PaperRequest(doi="10.1000/done", title="Done Paper", folder="分类")
        req_unavail = PaperRequest(
            doi="10.1000/unavailable", title="Unavail Paper", folder="分类"
        )
        req_valid = PaperRequest(
            doi="10.1000/valid", title="Valid Paper", folder="分类"
        )
        req_change = PaperRequest(
            doi="10.1000/change", title="Change Paper", folder="分类"
        )

        pdf_done, _sc_done, rec_done = _make_verified_main(
            ctx.acquisition, req_done, filename="done.pdf"
        )
        done_si = _save_real_dummy_si(pdf_done, filename="done__SI-01.csv")
        # Write valid receipt + inventory so R6 verifies done as COMPLETE
        si_json = pdf_done.parent / "SI" / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        done_file = Path(done_si["items"][0]["path"])
        done_sha = done_si["items"][0]["sha256"]
        done_gate = validate_parser_input(pdf_done, requested_doi=req_done.doi)
        done_receipt_path = si_json / f"{done_file.name}.attachment.json"
        done_receipt_path.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "status": "SAVED",
                    "sha256": done_sha,
                    "source_url": "https://www.nature.com/files/done.csv",
                    "source_url_sha256": hashlib.sha256(
                        b"https://www.nature.com/files/done.csv"
                    ).hexdigest(),
                    "parent": {
                        "article_id": done_gate.article_id,
                        "pdf_sha256": done_gate.pdf_sha256,
                        "sidecar_sha256": done_gate.sidecar_sha256,
                        "doi": req_done.doi,
                    },
                }
            ),
            encoding="utf-8",
        )
        done_si["items"][0]["source_record"] = str(done_receipt_path)
        done_inv_path = si_json / f"{pdf_done.stem}.si-inventory.json"
        done_inv_path.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/supplement-inventory/v1",
                    "doi": req_done.doi,
                    "discovery": {"status": "CHECKED", "issues": []},
                    "delivery": {
                        "status": "COMPLETED",
                        "all_selected_candidates_delivered": True,
                    },
                    "counts": {"unique_delivered_files": 1, "discovered_candidates": 1},
                    "sources": [],
                    "manifests": [],
                    "entries": [
                        {
                            "id": "cand-done",
                            "role": "SUPPLEMENT",
                            "source_url": "https://www.nature.com/files/done.csv",
                            "delivery": {
                                "status": "SAVED",
                                "sha256": done_sha,
                                "path": str(done_file),
                                "source_record": str(done_receipt_path),
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        done_si["inventory_path"] = str(done_inv_path)
        ctx.library.scan()
        ctx.library.register_attachment(
            pdf_done,
            done_file,
            role="SUPPLEMENT",
            source_record=done_receipt_path,
        )

        pdf_valid, _sc_valid, rec_valid = _make_verified_main(
            ctx.acquisition, req_valid, filename="valid.pdf"
        )
        pdf_change, _sc_change, rec_change = _make_verified_main(
            ctx.acquisition, req_change, filename="change.pdf"
        )

        by_key = {
            "done": (
                req_done,
                rec_done,
                {
                    "request": asdict(req_done),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "pdf": str(pdf_done),
                    "supplements": done_si,
                },
            ),
            "unavailable": (
                req_unavail,
                None,
                {
                    "request": asdict(req_unavail),
                    "status": "EXHAUSTED",
                    "main_status": "EXHAUSTED",
                    "si_status": "NOT_ATTEMPTED",
                },
            ),
            "valid": (
                req_valid,
                rec_valid,
                {
                    "request": asdict(req_valid),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf_valid),
                },
            ),
            "change": (
                req_change,
                rec_change,
                {
                    "request": asdict(req_change),
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "pdf": str(pdf_change),
                },
            ),
        }
        full_order = ("done", *order)
        requests = [by_key[k][0] for k in full_order]
        records = {
            by_key[k][0].batch_key: by_key[k][1]
            for k in full_order
            if by_key[k][1] is not None
        }
        items = [by_key[k][2] for k in full_order]

        parent, parent_ckpt = _seed_parent_job(
            ctx, requests, records, items, include_si=True
        )
        parent_ckpt_sha = sha256_file(parent_ckpt)
        presenter = AcquirePresenter(app_ctx.lease)
        preview = presenter.retry_preview(parent["id"])

        real_acquire_si = supplements.acquire_supplements
        main_calls: list[str] = []
        si_calls: list[str] = []

        def controlled_si(pdf_path, *a, **k):
            gate = validate_parser_input(Path(pdf_path))
            doi = gate.doi or "10.1000/unknown"
            si_calls.append(Path(pdf_path).name)
            html = (
                f'<html><head><meta name="citation_doi" content="{doi}"></head>'
                f'<body><a href="/files/{doi.rsplit("/", 1)[-1]}.csv">Supplementary Data 1</a></body></html>'
            )

            def _page(*_pa, **_pk):
                return SimpleNamespace(
                    text=html,
                    final_url="https://www.nature.com/articles/r2-orders",
                    redirects=(),
                    body_truncated=False,
                )

            def _file(url, output_dir, **_fk):
                p = Path(output_dir) / f".{doi.rsplit('/', 1)[-1]}.part"
                p.write_text(f"k,v\n{doi},1\n", encoding="utf-8")
                return SimpleNamespace(
                    local_path=p,
                    sha256=sha256_file(p),
                    final_url=url,
                    content_type="text/csv",
                )

            return real_acquire_si(
                pdf_path,
                page_fetch=_page,
                file_fetch=_file,
                library=k.get("library"),
            )

        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(supplements, "acquire_supplements", controlled_si)

        entered = threading.Event()
        release = threading.Event()
        blocker = ctx.jobs.submit(
            "acquisition",
            "Lock holder",
            [],
            lambda _t: (entered.set(), release.wait(10.0), {"status": "COMPLETED"})[2],
        )
        assert entered.wait(timeout=5.0)
        wf = {**presenter.default_workflow(), "auto_parse": False}
        params = {
            **presenter.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
            "auto_official_api": False,
            "bulk_interval": 0,
            "max_item_attempts": 1,
        }
        try:
            selected_ids = [r["id"] for r in preview["rows"] if r["selected"]]
            child = presenter.submit_retry(
                preview,
                selected_ids,
                parameters=params,
                workflow=wf,
                recovery_scope="all",
            )
            child_ckpt = Path(ctx.jobs.get(child["id"])["parameters"]["checkpoint"])
            if child_ckpt.exists():
                child_ckpt.unlink()
        finally:
            release.set()

        wait_job(ctx.jobs, blocker["id"])
        final = wait_job(ctx.jobs, child["id"])
        assert final["status"] == "COMPLETED"
        assert final["result"].get("needs_review") is False
        assert sha256_file(parent_ckpt) == parent_ckpt_sha
        assert main_calls == [req_unavail.doi]
        assert set(si_calls) == {"unavailable.pdf", "valid.pdf", "change.pdf"}
        assert child_ckpt.is_file()
        child_records = json.loads(child_ckpt.read_text(encoding="utf-8"))["records"]
        assert {
            req_unavail.batch_key,
            req_valid.batch_key,
            req_change.batch_key,
        } <= set(child_records)
        assert all(
            child_records[k]["status"] == "VERIFIED"
            for k in (req_unavail.batch_key, req_valid.batch_key, req_change.batch_key)
        )

        # Re-opening retry_preview on child must classify all rows COMPLETE (never NEEDS_REVIEW)
        next_preview = presenter.retry_preview(child["id"])
        for row in next_preview["rows"]:
            if row["request"]["doi"] in {req_valid.doi, req_change.doi}:
                assert row["main_verified"] is True
                assert row["category"] != "NEEDS_REVIEW"


def test_r2_missing_parent_corrupt_child_and_non_verified_conflict_fail_closed(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req_valid = PaperRequest(
            doi="10.1000/r2-valid", title="R2 Valid", folder="分类"
        )
        req_conflict = PaperRequest(
            doi="10.1000/r2-conflict", title="R2 Conflict", folder="分类"
        )
        req_unavail = PaperRequest(
            doi="10.1000/r2-unavail", title="R2 Unavail", folder="分类"
        )
        pdf_v, _sc_v, rec_v = _make_verified_main(
            ctx.acquisition, req_valid, filename="r2v.pdf"
        )
        pdf_c, _sc_c, rec_c = _make_verified_main(
            ctx.acquisition, req_conflict, filename="r2c.pdf"
        )

        main_calls: list[str] = []
        si_calls: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        # 1. Corrupt child checkpoint in mixed batch must NOT crash _resume_locations
        corrupt_ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / "corrupt.checkpoint.json"
        )
        corrupt_ckpt.parent.mkdir(parents=True, exist_ok=True)
        corrupt_ckpt.write_text("{broken-json", encoding="utf-8")
        parent_ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / "parent_valid.checkpoint.json"
        )
        parent_ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req_valid.batch_key: rec_v},
                }
            ),
            encoding="utf-8",
        )
        corrupt_report = ctx.acquisition.run(
            [req_valid, req_unavail],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=corrupt_ckpt,
            checkpoint_source=parent_ckpt,
            main_bindings={
                req_valid.batch_key: {**rec_v, "checkpoint_path": str(parent_ckpt)}
            },
            recovery_scope="all",
        )
        by_doi_corrupt = {it["request"]["doi"]: it for it in corrupt_report["items"]}
        assert by_doi_corrupt[req_valid.doi]["status"] == "NEEDS_REVIEW"
        assert by_doi_corrupt[req_valid.doi]["si_status"] == "NOT_ATTEMPTED"
        assert main_calls == [req_unavail.doi]
        assert "r2v.pdf" not in si_calls

        # 2. Existing non-VERIFIED record in child checkpoint must NEVER be overwritten by parent VERIFIED record
        main_calls.clear()
        si_calls.clear()
        conflict_child_ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / "conflict_child.checkpoint.json"
        )
        conflict_child_ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {
                        req_conflict.batch_key: {
                            "doi": req_conflict.doi,
                            "status": "EXHAUSTED",
                            "attempts": 1,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        conflict_parent_ckpt = (
            ctx.acquisition.state_dir
            / "checkpoints"
            / "conflict_parent.checkpoint.json"
        )
        conflict_parent_ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req_conflict.batch_key: rec_c},
                }
            ),
            encoding="utf-8",
        )
        conflict_report = ctx.acquisition.run(
            [req_conflict],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=conflict_child_ckpt,
            checkpoint_source=conflict_parent_ckpt,
            main_bindings={
                req_conflict.batch_key: {
                    **rec_c,
                    "checkpoint_path": str(conflict_parent_ckpt),
                }
            },
            recovery_scope="si_only",
        )
        assert conflict_report["status"] == "FAILED"
        assert conflict_report["items"][0]["status"] == "NEEDS_REVIEW"
        assert main_calls == []
        assert si_calls == []
        persisted_conflict = json.loads(
            conflict_child_ckpt.read_text(encoding="utf-8")
        )["records"]
        assert persisted_conflict[req_conflict.batch_key]["status"] == "EXHAUSTED"

        # 3. Missing both child & parent checkpoints fails closed as NEEDS_REVIEW
        missing_child = (
            ctx.acquisition.state_dir / "checkpoints" / "missing_child.checkpoint.json"
        )
        missing_parent = (
            ctx.acquisition.state_dir / "checkpoints" / "missing_parent.checkpoint.json"
        )
        missing_report = ctx.acquisition.run(
            [req_valid],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=missing_child,
            checkpoint_source=missing_parent,
            main_bindings={
                req_valid.batch_key: {**rec_v, "checkpoint_path": str(missing_parent)}
            },
            recovery_scope="si_only",
        )
        assert missing_report["status"] == "FAILED"
        assert missing_report["items"][0]["status"] == "NEEDS_REVIEW"
        assert main_calls == []
        assert si_calls == []


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "queued_no_receipt",
        "queued_wrong_parent",
        "queued_library_conflict",
        "queued_bad_inventory_type",
    ],
)
def test_m2_bound_si_only_queued_tampering_isolated_zero_main_and_zero_si(
    tmp_path, monkeypatch, tamper_kind
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.library import sha256_file
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench.acquisition_recovery import recovery_preview

    with workbench_app_context(tmp_path / tamper_kind) as app_ctx:
        ctx = app_ctx.raw_context
        req_bad = PaperRequest(
            doi=f"10.1000/bad-{tamper_kind}", title="Tampered SI", folder="分类"
        )
        req_ok = PaperRequest(
            doi=f"10.1000/ok-{tamper_kind}", title="Healthy SI", folder="分类"
        )
        req_other = PaperRequest(
            doi=f"10.1000/other-{tamper_kind}", title="Other Paper", folder="分类"
        )

        pdf_bad, _sc_bad, rec_bad = _make_verified_main(
            ctx.acquisition, req_bad, filename="bad.pdf"
        )
        pdf_ok, _sc_ok, rec_ok = _make_verified_main(
            ctx.acquisition, req_ok, filename="ok.pdf"
        )
        pdf_other, _sc_other, _rec_other = _make_verified_main(
            ctx.acquisition, req_other, filename="other.pdf"
        )
        src_bad = validate_parser_input(pdf_bad)
        src_other = validate_parser_input(pdf_other)

        # Create real SI attachment + receipt + inventory for req_bad in parent category SI dir
        si_bad_dir = pdf_bad.parent / "SI"
        si_bad_dir.mkdir(parents=True, exist_ok=True)
        si_bad_file = si_bad_dir / f"{pdf_bad.stem}__SI-01.csv"
        si_bad_file.write_text("k,v\nbad,1\n", encoding="utf-8")
        ctx.library.scan()
        bad_receipt_path = _receipt_path(si_bad_file)
        bad_receipt_path.parent.mkdir(parents=True, exist_ok=True)
        bad_receipt_payload = {
            "schema": "aletheia-nexus/attachment-source/v1",
            "role": "SUPPLEMENT",
            "label": "Supplementary Data 1",
            "sha256": sha256_file(si_bad_file),
            "parent": {
                "doi": req_bad.doi,
                "pdf_sha256": src_bad.pdf_sha256,
                "article_id": src_bad.article_id,
                "sidecar_sha256": src_bad.sidecar_sha256,
            },
        }
        bad_receipt_path.write_text(json.dumps(bad_receipt_payload), encoding="utf-8")
        if tamper_kind == "queued_library_conflict":
            # Register the SI attachment under pdf_other in library while receipt/snapshot claim req_bad
            other_receipt_path = _receipt_path(si_bad_dir / "other_ref.csv")
            other_receipt_path.write_text(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/attachment-source/v1",
                        "role": "SUPPLEMENT",
                        "sha256": sha256_file(si_bad_file),
                        "parent": {
                            "doi": req_other.doi,
                            "pdf_sha256": src_other.pdf_sha256,
                            "article_id": src_other.article_id,
                            "sidecar_sha256": src_other.sidecar_sha256,
                        },
                    }
                ),
                encoding="utf-8",
            )
            ctx.library.register_attachment(
                pdf_other,
                si_bad_file,
                role="SUPPLEMENT",
                source_record=other_receipt_path,
            )
        else:
            ctx.library.register_attachment(
                pdf_bad, si_bad_file, role="SUPPLEMENT", source_record=bad_receipt_path
            )

        bad_inv_path = si_bad_dir / "json" / f"{pdf_bad.stem}.si-inventory.json"
        bad_inv_path.parent.mkdir(parents=True, exist_ok=True)
        bad_inv_data = {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": req_bad.doi,
            "parent_sha256": src_bad.pdf_sha256,
            "delivery": {"status": "COMPLETED", "persisted": True},
            "counts": {"unique_delivered_files": 1},
            "entries": [
                {
                    "id": "cand-1",
                    "role": "SUPPLEMENT",
                    "label": "Supplementary Data 1",
                    "delivery": {
                        "status": "SAVED",
                        "path": str(si_bad_file),
                        "sha256": sha256_file(si_bad_file),
                        "source_record": str(bad_receipt_path),
                    },
                }
            ],
        }
        bad_inv_path.write_text(json.dumps(bad_inv_data), encoding="utf-8")

        if tamper_kind == "queued_no_receipt":
            bad_receipt_path.unlink()
            bad_inv_path.unlink()
        elif tamper_kind == "queued_wrong_parent":
            tampered_rec = dict(bad_receipt_payload)
            tampered_rec["parent"] = {
                "doi": req_other.doi,
                "pdf_sha256": src_other.pdf_sha256,
                "article_id": src_other.article_id,
                "sidecar_sha256": src_other.sidecar_sha256,
            }
            bad_receipt_path.write_text(json.dumps(tampered_rec), encoding="utf-8")
        elif tamper_kind == "queued_library_conflict":
            # Library index owns si_bad_file for pdf_other while req_bad receipt/snapshot claims it
            pass
        elif tamper_kind == "queued_bad_inventory_type":
            bad_inv_path.write_text(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/supplement-inventory/v1",
                        "doi": req_other.doi,
                        "counts": "bad-counts-type",
                        "entries": "bad-entries-type",
                    }
                ),
                encoding="utf-8",
            )
            bad_receipt_path.unlink()

        si_snap = {
            "supplements_status": "COMPLETED",
            "resolved_inventory_path": str(bad_inv_path)
            if bad_inv_path.exists()
            else None,
            "items": [
                {
                    "path": str(si_bad_file),
                    "sha256": sha256_file(si_bad_file),
                    "role": "SUPPLEMENT",
                    "source_record": str(bad_receipt_path),
                }
            ],
        }

        prior_ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / f"{tamper_kind}_prior.json"
        )
        prior_ckpt.parent.mkdir(parents=True, exist_ok=True)
        prior_ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req_bad.batch_key: rec_bad, req_ok.batch_key: rec_ok},
                }
            ),
            encoding="utf-8",
        )

        # Preview isolates tampered paper without crashing sibling healthy paper
        preview = recovery_preview(
            {
                "id": f"job-{tamper_kind}",
                "kind": "acquisition",
                "status": "PARTIAL",
                "parameters": {
                    "library": str(ctx.library.root),
                    "requests": [
                        {
                            "doi": req_bad.doi,
                            "title": req_bad.title,
                            "folder": req_bad.folder,
                        },
                        {
                            "doi": req_ok.doi,
                            "title": req_ok.title,
                            "folder": req_ok.folder,
                        },
                    ],
                    "options": {
                        "include_si": True,
                        "public_only": True,
                        "browser_enabled": False,
                    },
                    "checkpoint": str(prior_ckpt),
                },
                "result": {
                    "items": [
                        {
                            "id": req_bad.batch_key,
                            "request": {
                                "doi": req_bad.doi,
                                "title": req_bad.title,
                                "folder": req_bad.folder,
                            },
                            "status": "VERIFIED",
                            "main_status": "VERIFIED",
                            "si_status": "COMPLETED",
                            "path": str(pdf_bad),
                            "supplements": {
                                "status": "COMPLETED",
                                "inventory_path": str(bad_inv_path)
                                if bad_inv_path.exists()
                                else None,
                                "items": [
                                    {
                                        "status": "SAVED",
                                        "path": str(si_bad_file),
                                        "sha256": sha256_file(si_bad_file),
                                        "role": "SUPPLEMENT",
                                        "source_record": str(bad_receipt_path),
                                    }
                                ],
                            },
                        },
                        {
                            "id": req_ok.batch_key,
                            "request": {
                                "doi": req_ok.doi,
                                "title": req_ok.title,
                                "folder": req_ok.folder,
                            },
                            "status": "VERIFIED",
                            "main_status": "VERIFIED",
                            "si_status": "NOT_ATTEMPTED",
                            "path": str(pdf_ok),
                        },
                    ]
                },
            },
            ctx.acquisition,
        )
        p_by_doi = {r["request"]["doi"]: r for r in preview["rows"]}
        assert p_by_doi[req_bad.doi]["category"] == "NEEDS_REVIEW"
        assert p_by_doi[req_bad.doi]["can_retry"] is False
        assert p_by_doi[req_bad.doi]["selected"] is False
        assert p_by_doi[req_ok.doi]["main_verified"] is True
        assert p_by_doi[req_ok.doi]["category"] != "NEEDS_REVIEW"

        # Queued execution with si_evidence_snapshot must stop tampered paper BEFORE acquire_supplements
        main_calls: list[str] = []
        si_calls: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )

        # Build real main_bindings via recovery_preview output + si_evidence_snapshot
        child_ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / f"{tamper_kind}_child.json"
        )
        report = ctx.acquisition.run(
            [req_bad, req_ok],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=child_ckpt,
            checkpoint_source=prior_ckpt,
            main_bindings={
                req_bad.batch_key: {
                    **(p_by_doi[req_bad.doi]["main_binding"] or {}),
                    "si_evidence_snapshot": si_snap,
                },
                req_ok.batch_key: p_by_doi[req_ok.doi]["main_binding"],
            },
            recovery_scope="si_only",
        )
        by_doi = {it["request"]["doi"]: it for it in report["items"]}
        assert by_doi[req_bad.doi]["status"] == "NEEDS_REVIEW"
        assert by_doi[req_bad.doi]["main_status"] == "VERIFIED"
        assert by_doi[req_bad.doi]["si_status"] == "NEEDS_REVIEW"
        assert by_doi[req_bad.doi]["needs_review"] is True
        assert by_doi[req_ok.doi]["status"] == "VERIFIED"
        assert by_doi[req_ok.doi]["si_status"] == "COMPLETED"
        assert report["status"] == "PARTIAL"
        assert report["needs_review"] is True
        assert main_calls == []
        assert si_calls == [pdf_ok.name]


def test_m2_bound_si_only_repair_normal_no_network_and_reject_inventory_repair(
    tmp_path, monkeypatch
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.library import sha256_file
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench.acquisition_workflow import acquisition_worker

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/repair-bound", title="Repair Bound", folder="分类"
        )
        pdf, _sc, rec = _make_verified_main(ctx.acquisition, req, filename="repair.pdf")
        src_rep = validate_parser_input(pdf)

        # Existing saved SI file with valid receipt & PERSISTENCE_INCOMPLETE (missing inventory)
        si_dir = pdf.parent / "SI"
        si_dir.mkdir(parents=True, exist_ok=True)
        si_01 = si_dir / f"{pdf.stem}__SI-01.csv"
        si_01.write_text("a,b\n1,2\n", encoding="utf-8")
        ctx.library.scan()
        si_receipt = _receipt_path(si_01)
        si_receipt.parent.mkdir(parents=True, exist_ok=True)
        si_receipt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "label": "Supplementary Data 1",
                    "sha256": sha256_file(si_01),
                    "parent": {
                        "doi": req.doi,
                        "pdf_sha256": src_rep.pdf_sha256,
                        "article_id": src_rep.article_id,
                        "sidecar_sha256": src_rep.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        ctx.library.register_attachment(
            pdf, si_01, role="SUPPLEMENT", source_record=si_receipt
        )

        ckpt = ctx.acquisition.state_dir / "checkpoints" / "repair.checkpoint.json"
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req.batch_key: rec},
                }
            ),
            encoding="utf-8",
        )

        main_calls: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        repair_binding = {
            "pdf_path": str(pdf),
            "sidecar_path": str(_sc),
            "pdf_sha256": src_rep.pdf_sha256,
            "sidecar_sha256": src_rep.sidecar_sha256,
            "article_id": src_rep.article_id,
            "doi": req.doi,
            "library_root": str(ctx.library.root),
            "checkpoint_path": str(ckpt),
        }

        # 1. repair_no_network: network error preserves verified main and returns PARTIAL with existing file
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: {
                "status": "PARTIAL",
                "items": [
                    {
                        "status": "REUSED",
                        "path": str(si_01),
                        "sha256": sha256_file(si_01),
                        "role": "SUPPLEMENT",
                    }
                ],
                "errors": [{"status": "NETWORK_ERROR", "reason": "offline"}],
            },
        )
        no_net = ctx.acquisition.run(
            [req],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=ctx.acquisition.state_dir
            / "checkpoints"
            / "repair_off.json",
            checkpoint_source=ckpt,
            main_bindings={req.batch_key: repair_binding},
            recovery_scope="si_only",
        )
        assert main_calls == []
        assert no_net["status"] == "PARTIAL"
        assert no_net["items"][0]["status"] == "VERIFIED"
        assert no_net["items"][0]["main_status"] == "VERIFIED"

        # 2. repair_normal: network succeeds -> COMPLETED with zero main fetches
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: _save_real_dummy_si(Path(src)),
        )
        ok_rep = ctx.acquisition.run(
            [req],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=ctx.acquisition.state_dir
            / "checkpoints"
            / "repair_ok.json",
            checkpoint_source=ckpt,
            main_bindings={req.batch_key: repair_binding},
            recovery_scope="si_only",
        )
        assert main_calls == []
        assert ok_rep["status"] == "COMPLETED"
        assert ok_rep["items"][0]["si_status"] == "COMPLETED"

        # 3. Bound AcquisitionService.run & acquisition_worker explicitly reject recovery_scope="inventory_repair"
        with pytest.raises(ValueError, match="inventory_repair"):
            ctx.acquisition.run(
                [req],
                {"include_si": True, "public_only": True, "browser_enabled": False},
                recovery_scope="inventory_repair",
            )
        with pytest.raises(ValueError, match="inventory_repair"):
            acquisition_worker(
                ctx,
                [req],
                {"include_si": True, "public_only": True, "browser_enabled": False},
                None,
                recovery_scope="inventory_repair",
            )


def test_m2_si_acquisition_paper_ids_end_to_end_and_reject_local_document(
    tmp_path, monkeypatch
):
    from an_testkit.workbench import register_local_pdf, write_pdf

    from aletheia_nexus.workbench.acquisition_recovery import (
        recovery_checkpoint,
        recovery_preview,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req_verified = PaperRequest(
            doi="10.1000/lib-verified-si", title="Library Verified", folder="分类"
        )
        pdf_v, _sc_v, _rec_v = _make_verified_main(
            ctx.acquisition, req_verified, filename="lib_verified.pdf"
        )
        # Also register a user-declared local-document/v1 PDF (unverified identity_basis)
        staging = tmp_path / "staging_local.pdf"
        write_pdf(staging, "Local declared paper content")
        pdf_local = register_local_pdf(
            staging,
            output_dir=ctx.library.root / "分类",
            title="Local Declared Paper",
            doi="10.1000/lib-local-declared",
        )
        scan = ctx.library.scan()
        by_path = {Path(it["pdf_path"]).resolve(): it["id"] for it in scan["items"]}
        pid_verified = by_path[pdf_v.resolve()]
        pid_local = by_path[pdf_local.resolve()]

        hist_job = {
            "id": "job-si-paper-ids",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(ctx.library.root),
                "paper_ids": [pid_verified, pid_local],
                "options": {"include_peer_review": False, "max_files": 20},
            },
            "result": {"items": []},
        }
        preview = recovery_preview(hist_job, ctx.acquisition)
        by_pid = {r["id"]: r for r in preview["rows"]}
        assert by_pid[pid_verified]["main_verified"] is True
        assert (
            by_pid[pid_verified]["main_binding"]["binding_mode"] == "library_paper_id"
        )
        assert by_pid[pid_verified]["main_binding"]["paper_id"] == pid_verified
        assert "si_evidence_snapshot" in by_pid[pid_verified]["main_binding"]
        assert "resolved_items" in by_pid[pid_verified]
        # local-document/v1 must NOT be promoted as main_verified=True
        assert by_pid[pid_local]["main_verified"] is False
        assert by_pid[pid_local]["category"] == "NEEDS_REVIEW"
        assert by_pid[pid_local]["main_binding"] is None
        assert by_pid[pid_local]["reason_code"] == "main_unverified_local_document"

        # End-to-end execution of verified paper_id using recovery_checkpoint + main_bindings
        ckpt_path = recovery_checkpoint(preview, ctx.acquisition)
        assert ckpt_path is not None
        main_calls: list[str] = []
        si_calls: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src, *a, **k: (
                si_calls.append(Path(src).name),
                _save_real_dummy_si(Path(src)),
            )[1],
        )
        run_res = ctx.acquisition.run(
            [by_pid[pid_verified]["request"]],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=ckpt_path,
            main_bindings={
                by_pid[pid_verified]["main_binding"]["batch_key"]: by_pid[pid_verified][
                    "main_binding"
                ]
            },
            recovery_scope="si_only",
        )
        assert run_res["status"] == "COMPLETED"
        assert run_res["items"][0]["si_status"] == "COMPLETED"
        assert main_calls == []
        assert si_calls == [pdf_v.name]

        # Ordinary missing-checkpoint acquisition job binding (no binding_mode="library_paper_id") MUST still fail closed
        ordinary_binding = {
            **by_pid[pid_verified]["main_binding"],
            "binding_mode": "checkpoint_bound",
        }
        ordinary_binding.pop("paper_id", None)
        fail_closed = ctx.acquisition.run(
            [by_pid[pid_verified]["request"]],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=ctx.acquisition.state_dir
            / "checkpoints"
            / "empty_ord.json",
            main_bindings={ordinary_binding["batch_key"]: ordinary_binding},
            recovery_scope="si_only",
        )
        assert fail_closed["status"] == "FAILED"
        assert fail_closed["items"][0]["status"] == "NEEDS_REVIEW"
        assert main_calls == []


def test_m2_bound_si_only_post_preview_corrupt_file_stops_needs_review(
    tmp_path, monkeypatch
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.library import sha256_file
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench.acquisition_recovery import (
        recovery_checkpoint,
        recovery_preview,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/post-preview-corrupt",
            title="Post Preview Corrupt",
            folder="分类",
        )
        pdf, _sc, rec = _make_verified_main(
            ctx.acquisition, req, filename="pp_corrupt.pdf"
        )
        src = validate_parser_input(pdf)

        # Create valid SI-01.csv + valid receipt, but partial inventory (so preview marks SI_INCOMPLETE + valid=True)
        si_dir = pdf.parent / "SI"
        si_dir.mkdir(parents=True, exist_ok=True)
        si_01 = si_dir / f"{pdf.stem}__SI-01.csv"
        si_01.write_text("k,v\nvalid_at_preview,1\n", encoding="utf-8")
        ctx.library.scan()
        rc_01 = _receipt_path(si_01)
        rc_01.parent.mkdir(parents=True, exist_ok=True)
        rc_01.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "label": "SI 1",
                    "sha256": sha256_file(si_01),
                    "parent": {
                        "doi": req.doi,
                        "pdf_sha256": src.pdf_sha256,
                        "article_id": src.article_id,
                        "sidecar_sha256": src.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        ctx.library.register_attachment(
            pdf, si_01, role="SUPPLEMENT", source_record=rc_01
        )

        prior_ckpt = ctx.acquisition.state_dir / "checkpoints" / "pp_prior.json"
        prior_ckpt.parent.mkdir(parents=True, exist_ok=True)
        prior_ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {req.batch_key: rec},
                }
            ),
            encoding="utf-8",
        )
        preview = recovery_preview(
            {
                "id": "job-pp-corrupt",
                "kind": "acquisition",
                "status": "PARTIAL",
                "parameters": {
                    "library": str(ctx.library.root),
                    "requests": [
                        {"doi": req.doi, "title": req.title, "folder": req.folder}
                    ],
                    "options": {
                        "include_si": True,
                        "public_only": True,
                        "browser_enabled": False,
                    },
                    "checkpoint": str(prior_ckpt),
                },
                "result": {
                    "items": [
                        {
                            "id": req.batch_key,
                            "request": {
                                "doi": req.doi,
                                "title": req.title,
                                "folder": req.folder,
                            },
                            "status": "VERIFIED",
                            "main_status": "VERIFIED",
                            "si_status": "PARTIAL",
                            "path": str(pdf),
                            "supplements": {
                                "status": "PARTIAL",
                                "items": [
                                    {
                                        "status": "SAVED",
                                        "path": str(si_01),
                                        "sha256": sha256_file(si_01),
                                        "role": "SUPPLEMENT",
                                        "source_record": str(rc_01),
                                    }
                                ],
                            },
                        }
                    ]
                },
            },
            ctx.acquisition,
        )
        row = preview["rows"][0]
        assert row["main_binding"]["si_evidence_snapshot"]["items"][0]["valid"] is True
        child_ckpt = recovery_checkpoint(preview, ctx.acquisition)

        # Tamper physical SI-01.csv AFTER preview and BEFORE queued execution
        si_01.write_text("k,v\ntampered_after_preview,999\n", encoding="utf-8")

        main_calls: list[str] = []
        si_calls: list[str] = []
        monkeypatch.setattr(
            batch, "_acquire_item", _fake_acquire_item_factory(main_calls)
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda src_p, *a, **k: (
                si_calls.append(Path(src_p).name),
                _save_real_dummy_si(Path(src_p)),
            )[1],
        )

        res = ctx.acquisition.run(
            [row["request"]],
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            },
            checkpoint_path=child_ckpt,
            checkpoint_source=prior_ckpt,
            main_bindings={row["main_binding"]["batch_key"]: row["main_binding"]},
            recovery_scope="si_only",
        )
        assert res["status"] == "FAILED"
        assert res["needs_review"] is True
        assert res["items"][0]["status"] == "NEEDS_REVIEW"
        assert res["items"][0]["main_status"] == "VERIFIED"
        assert res["items"][0]["si_status"] == "NEEDS_REVIEW"
        assert res["items"][0]["reason_code"] == "si_file_changed_after_preview"
        assert main_calls == []
        assert si_calls == []
        assert not (si_dir / f"{pdf.stem}__SI-02.csv").exists()


def test_r4_si_acquisition_paper_ids_empty_requests_routes_bound_mode(tmp_path):
    from aletheia_nexus.workbench.acquisition_recovery import (
        recovery_checkpoint,
        recovery_preview,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        req = PaperRequest(
            doi="10.1000/r4-f1-empty-reqs", title="Empty Reqs Paper", folder="分类"
        )
        pdf, _sc, _rec = _make_verified_main(ctx.acquisition, req)
        pid = next(
            it["id"]
            for it in ctx.library.scan()["items"]
            if Path(it["pdf_path"]).resolve() == pdf.resolve()
        )
        job = {
            "id": "job-r4-empty-reqs-pids",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(ctx.library.root),
                "requests": [],
                "paper_ids": [pid],
                "options": {"include_peer_review": False, "max_files": 20},
            },
            "records": [],
            "result": {"items": []},
        }
        preview = recovery_preview(job, ctx.acquisition)
        assert "recovery_mode" not in preview
        assert len(preview["rows"]) == 1
        assert preview["rows"][0]["id"] == pid
        assert preview["rows"][0]["main_binding"]["binding_mode"] == "library_paper_id"
        ckpt = recovery_checkpoint(preview, ctx.acquisition)
        assert ckpt is not None and Path(ckpt).is_file()
