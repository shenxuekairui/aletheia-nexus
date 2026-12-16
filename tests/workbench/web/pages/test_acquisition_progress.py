"""Acquisition progress across real worker and task-context event boundaries."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from aletheia_nexus.workbench.acquisition_workflow import acquisition_worker
from aletheia_nexus.workbench.jobs import TaskContext
from aletheia_nexus.workbench.web.components.stage_progress import compute_task_stages


@pytest.mark.parametrize("paper_count", [1, 10])
def test_nested_progress_preserves_batch_position_and_stage(paper_count):
    papers = [
        {
            "id": str(index),
            "pdf_path": f"fixture/paper-{index}.pdf",
            "sidecar_path": f"fixture/paper-{index}.json",
            "title": f"夹具 {index}",
            "attachments": [],
        }
        for index in range(1, paper_count + 1)
    ]
    job = {
        "kind": "acquisition",
        "status": "RUNNING",
        "total": paper_count,
        "current_index": 0,
        "parameters": {
            "include_si": True,
            "workflow": {"auto_parse": True, "template": "{title_original}"},
        },
    }
    snapshots = []
    current_paper = 0

    class Manager:
        def _update(self, job_id, **values):
            job.update(values)
            snapshots.append((current_paper, deepcopy(job)))

    class Context:
        # Use production index/total update semantics, including omitted indices.
        progress = TaskContext.progress
        manager = Manager()
        job_id = "progress-fixture"

        def checkpoint(self):
            pass

        def record(self, *args, **kwargs):
            pass

        def should_skip(self, *args):
            return False

    class Acquisition:
        def run(self, requests, options, *, context, on_item, **kwargs):
            nonlocal current_paper
            rows = []
            context.progress(0, paper_count, stage="acquisition_prepared")
            for index, paper in enumerate(papers, 1):
                current_paper = index
                context.progress(
                    index - 1,
                    paper_count,
                    stage="acquisition",
                    task_phase="acquisition",
                )
                rows.append(
                    on_item(
                        {
                            "id": paper["id"],
                            "status": "VERIFIED",
                            "si_status": "COMPLETED",
                            "pdf": paper["pdf_path"],
                            "request": {},
                        }
                    )
                )
                context.progress(index, paper_count, stage="acquisition")
            return {"status": "COMPLETED", "items": rows}

    def parse(ids, *, options, context, include_si):
        # One paper can contain multiple parseable files (main PDF and SI).
        context.progress(0, 2, stage="parse")
        context.progress(1, 2, stage="parse")
        context.progress(2, 2, stage="PDF 解析结束")
        return {"status": "COMPLETED", "items": []}

    library = SimpleNamespace(
        scan=lambda: {"items": papers},
        get=lambda paper_id: next(p for p in papers if p["id"] == paper_id),
        preview_rename=lambda *args, **kwargs: {"skipped": []},
        execute_rename=lambda *args: {"status": "COMPLETED"},
    )
    ctx = SimpleNamespace(
        library=library,
        acquisition=Acquisition(),
        research=SimpleNamespace(parse=parse),
    )
    report = acquisition_worker(
        ctx,
        [{"doi": f"10.9999/progress.{i}"} for i in range(paper_count)],
        {"include_si": True},
        {"auto_parse": True, "parse_options": {}, "template": "{title_original}"},
    )(Context())
    assert report["status"] == "COMPLETED"

    postprocess = [
        (number, snapshot)
        for number, snapshot in snapshots
        if snapshot.get("task_phase") == "postprocess"
    ]
    assert {number for number, _ in postprocess} == set(range(1, paper_count + 1))
    for number, snapshot in postprocess:
        assert snapshot["total"] == paper_count
        assert snapshot["current_index"] == number - 1
        stages = {s["name"]: s for s in compute_task_stages(snapshot)}
        assert stages["正文"]["pct"] == int(100 * number / paper_count)
        assert stages["SI"]["pct"] == int(100 * number / paper_count)
        if snapshot["stage"] == "parse":
            assert snapshot["postprocess_stage"] == "parsing"
            assert "待解析" not in stages["解析"]["state"]
            assert snapshot["postprocess_progress"]["total"] == 2

    acquisition = [
        (number, snapshot)
        for number, snapshot in snapshots
        if snapshot.get("stage") == "acquisition"
    ]
    assert acquisition[-1][1]["current_index"] == paper_count
    assert acquisition[-1][1]["task_phase"] == "acquisition"
    assert not acquisition[-1][1].get("postprocess_stage")


def test_reacquire_supplements_emits_si_acquisition_4_stage_progress(
    tmp_path, monkeypatch
):
    from pathlib import Path

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.library import LibraryService

    library = LibraryService(tmp_path / "library")
    p1 = make_verified_paper(library, doi="10.1000/prog-1", title="Paper 1")
    p2 = make_verified_paper(library, doi="10.1000/prog-2", title="Paper 2")
    job = {
        "kind": "si_acquisition",
        "status": "RUNNING",
        "total": 2,
        "current_index": 0,
    }
    snapshots = []

    class Manager:
        def _update(self, job_id, **values):
            job.update(values)
            snapshots.append(deepcopy(job))

    class Context:
        progress = TaskContext.progress
        manager = Manager()
        job_id = "si-progress-fixture"

        def checkpoint(self):
            pass

        def record(self, *args, **kwargs):
            pass

        def should_skip(self, *args):
            return False

    monkeypatch.setattr(
        sup_mod,
        "acquire_supplements",
        lambda main_pdf, **kw: {
            "status": "COMPLETED",
            "items": [
                {"status": "SAVED", "path": str(Path(main_pdf).parent / "SI" / "s.pdf")}
            ],
            "main_status_unchanged": True,
        },
    )
    job["parameters"] = {"paper_ids": [p1["id"], p2["id"]]}
    ctx = SimpleNamespace(library=library)
    result = reacquire_supplements_for_papers(
        ctx, [p1["id"], p2["id"]], context=Context()
    )
    assert result["status"] == "COMPLETED"
    assert any(
        s.get("current_index") == 1 and s.get("stage") == "库内关联 SI 核对 / 补取"
        for s in snapshots
    )
    assert snapshots[-1]["current_index"] == 2
    assert all(
        s["stage"] == "库内关联 SI 核对 / 补取" for s in snapshots if s.get("stage")
    )
    mid_stages = {s["name"]: s for s in compute_task_stages(snapshots[-2])}
    assert mid_stages["正文"]["pct"] == 0 and mid_stages["SI"]["pct"] == 50


def _assert_no_raw_urls_or_internal_symbols(text: str) -> None:
    for forbidden in (
        "https://",
        "http://",
        "ws://",
        "wss://",
        "/devtools/",
        "StandaloneSupplementService",
        "TasksPresenter",
    ):
        assert forbidden not in text, (
            f"Unexpected raw token {forbidden!r} in UI text: {text!r}"
        )


# Main and paper-ID jobs share bound evidence. Independent SI has its own receipts.
@pytest.mark.parametrize(
    "degradation,mode",
    [
        ("missing_file", "bound_acquisition"),
        ("corrupt_sha", "bound_paper_ids"),
        ("missing_receipt", "bound_acquisition"),
        ("missing_file", "standalone_si"),
        ("corrupt_sha", "standalone_si"),
        ("missing_receipt", "standalone_si"),
    ],
)
def test_completed_jobs_surface_live_evidence_controls_after_disk_degradation(
    tmp_path, monkeypatch, mode: str, degradation: str
):
    """P1-02 UI presenter contract: COMPLETED jobs detect disk degradation via TasksPresenter.job_details."""
    import json
    from pathlib import Path
    from unittest.mock import patch

    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import (
        MaximizedAcquisitionResult,
        MaximizedAcquisitionStatus,
    )
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
        TasksPresenter,
        allowed_job_controls,
    )

    doi = "10.1000/ui-post-check"
    html = (
        f'<html><head><meta name="citation_doi" content="{doi}"></head>'
        '<body><a href="/files/a.csv">Supplementary Data 1</a></body></html>'
    )

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/ui-post-check",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        out = Path(output_dir) / "dl_a.part"
        out.write_text("col,val\na,1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_bound_acquire = sup_mod.acquire_supplements
    real_standalone_acquire = st_mod.StandaloneSupplementService.acquire

    with workbench_app_context(tmp_path / f"{mode}_{degradation}") as app_ctx:
        ctx = app_ctx.raw_context
        acquire_presenter = AcquirePresenter(app_ctx.lease)
        tasks_presenter = TasksPresenter(app_ctx.lease)

        if mode in {"bound_acquisition", "bound_paper_ids"}:
            paper = make_verified_paper(ctx.library, doi=doi, title="Post Check Bound")

            def controlled_bound(main_pdf, **kw):
                kw.pop("page_fetch", None)
                kw.pop("file_fetch", None)
                return real_bound_acquire(
                    main_pdf, page_fetch=fake_page, file_fetch=fake_file, **kw
                )

            monkeypatch.setattr(sup_mod, "acquire_supplements", controlled_bound)
            if mode == "bound_acquisition":

                def fake_main(req, *, output_dir, **_kw):
                    return MaximizedAcquisitionResult(
                        request=req,
                        status=MaximizedAcquisitionStatus.VERIFIED,
                        verified_path=Path(paper["pdf_path"]),
                        sidecar_path=Path(paper["sidecar_path"]),
                        pdf_sha256=paper["pdf_sha256"],
                        sidecar_sha256=paper["sidecar_sha256"],
                    )

                monkeypatch.setattr(batch, "_acquire_item", fake_main)
                prev = acquire_presenter.build_preview(doi)
                job = wait_job(
                    ctx.jobs,
                    acquire_presenter.submit_paper_acquisition(
                        prev["rows"],
                        prev["request_map"],
                        parameters={
                            **acquire_presenter.default_parameters(),
                            "include_si": True,
                            "public_only": True,
                            "browser_enabled": False,
                            "bulk_interval": 0,
                        },
                        workflow={
                            **acquire_presenter.default_workflow(),
                            "auto_parse": False,
                        },
                    )["id"],
                    timeout=30.0,
                )
                supp_item = job["result"]["items"][0]["supplements"]["items"][0]
            else:
                job = wait_job(
                    ctx.jobs,
                    ctx.jobs.submit(
                        "si_acquisition",
                        "Bound paper_ids post check",
                        [paper["id"]],
                        lambda task: reacquire_supplements_for_papers(
                            ctx, [paper["id"]], context=task
                        ),
                        parameters={
                            "paper_ids": [paper["id"]],
                            "requests": [],
                            "library": str(ctx.library.root),
                        },
                    )["id"],
                    timeout=30.0,
                )
                supp_item = job["result"]["items"][0]["items"][0]
        else:

            def fake_meta(d, title="Post Check Standalone"):
                return PaperMetadata(
                    d,
                    title,
                    (),
                    None,
                    (),
                    None,
                    None,
                    None,
                    "journal-article",
                    None,
                    None,
                    None,
                    "https://www.nature.com/articles/ui-post-check",
                )

            def controlled_standalone(self, *a, **kw):
                return real_standalone_acquire(
                    self,
                    *a,
                    metadata_lookup=fake_meta,
                    pmc_lookup=lambda *_: None,
                    page_fetch=fake_page,
                    file_fetch=fake_file,
                    **kw,
                )

            with patch.object(
                st_mod.StandaloneSupplementService, "acquire", controlled_standalone
            ):
                job = wait_job(
                    ctx.jobs,
                    acquire_presenter.submit_standalone_si(
                        json.dumps([{"doi": doi, "title": "Post Check Standalone"}])
                    )["id"],
                    timeout=30.0,
                )
            supp_item = job["result"]["items"][0]["items"][0]

        assert job["status"] == "COMPLETED"
        # Stateless contract remains unchanged for COMPLETED
        assert allowed_job_controls(job)["retry_acq"] is False

        # Healthy COMPLETED baseline
        healthy_details = tasks_presenter.job_details(ctx.jobs.get(job["id"]))
        assert healthy_details["needs_review"] is False

        # Degrade evidence on disk after job COMPLETED
        si_file = Path(supp_item["path"])
        si_receipt = Path(supp_item["source_record"])
        if degradation == "missing_file":
            si_file.unlink()
        elif degradation == "corrupt_sha":
            si_file.write_bytes(b"corrupted,after,completion\n")
        else:
            si_receipt.unlink()

        degraded_details = tasks_presenter.job_details(ctx.jobs.get(job["id"]))
        assert degraded_details["needs_review"] is True
        assert degraded_details["controls"]["retry_acq"] is True
        assert degraded_details["live_evidence"]["checked"] is True
        assert degraded_details["live_evidence"]["needs_review"] is True
        assert degraded_details["live_evidence"]["issues"]
        _assert_no_raw_urls_or_internal_symbols(
            str(degraded_details["live_evidence"].get("guidance") or "")
        )
        _assert_no_raw_urls_or_internal_symbols(
            str(degraded_details.get("needs_review_notice") or "")
        )


def test_paper_ids_si_acquisition_job_lifecycle_progress_and_recovery(
    tmp_path, monkeypatch
):
    """Real TaskManager + wait_job lifecycle for paper_ids si_acquisition: progress, reopen, and si_only recovery."""
    from pathlib import Path

    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import TasksPresenter

    doi = "10.1000/progress-paper-ids"
    html = (
        f'<html><head><meta name="citation_doi" content="{doi}"></head>'
        '<body><a href="/files/a.csv">Supplementary Data 1</a>'
        '<a href="/files/b.csv">Supplementary Data 2</a></body></html>'
    )

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/progress-paper-ids",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        leaf = url.rsplit("/", 1)[-1]
        out = Path(output_dir) / f"dl_{leaf}.part"
        out.write_text(f"col,val\n{leaf},1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_acquire = sup_mod.acquire_supplements

    def controlled(main_pdf, **kw):
        kw.pop("page_fetch", None)
        kw.pop("file_fetch", None)
        return real_acquire(main_pdf, page_fetch=fake_page, file_fetch=fake_file, **kw)

    monkeypatch.setattr(sup_mod, "acquire_supplements", controlled)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library, doi=doi, title="Paper IDs Progress Lifecycle"
        )
        main_sha = sha256_file(Path(paper["pdf_path"]))

        job1 = wait_job(
            ctx.jobs,
            ctx.jobs.submit(
                "si_acquisition",
                "paper_ids progress lifecycle",
                [paper["id"]],
                lambda task: reacquire_supplements_for_papers(
                    ctx, [paper["id"]], max_files=1, timeout=15.0, context=task
                ),
                parameters={
                    "paper_ids": [paper["id"]],
                    "requests": [],
                    "library": str(ctx.library.root),
                    "max_files": 1,
                },
            )["id"],
            timeout=30.0,
        )
        assert job1["status"] == "PARTIAL"
        stages1 = {s["name"]: s for s in compute_task_stages(job1)}
        assert stages1["正文"]["pct"] == 0
        assert stages1["SI"]["pct"] == 100

        tasks_presenter = TasksPresenter(app_ctx.lease)
        acquire_presenter = AcquirePresenter(app_ctx.lease)
        details1 = tasks_presenter.job_details(ctx.jobs.get(job1["id"]))
        assert details1["controls"]["retry_acq"] is True

        preview = acquire_presenter.retry_preview(job1["id"])
        assert all(r.get("reason_code") != "si_invalid_doi" for r in preview["rows"])
        assert preview["rows"][0]["category"] == "SI_INCOMPLETE"

        job2 = wait_job(
            ctx.jobs,
            acquire_presenter.submit_retry(
                preview,
                [preview["rows"][0]["id"]],
                parameters={
                    **acquire_presenter.default_parameters(),
                    "include_si": True,
                    "public_only": True,
                    "browser_enabled": False,
                    "max_si_files": 2,
                },
                workflow={**acquire_presenter.default_workflow(), "auto_parse": False},
                recovery_scope="si_only",
            )["id"],
            timeout=30.0,
        )
        assert job2["status"] == "COMPLETED"
        assert sha256_file(Path(paper["pdf_path"])) == main_sha
