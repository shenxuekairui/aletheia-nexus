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
