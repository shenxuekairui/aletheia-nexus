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
    ctx = SimpleNamespace(library=library)
    result = reacquire_supplements_for_papers(
        ctx, [p1["id"], p2["id"]], context=Context()
    )
    assert result["status"] == "COMPLETED"
    assert any(
        s.get("current_index") == 1 and s.get("stage") == "独立 SI 获取"
        for s in snapshots
    )
    assert snapshots[-1]["current_index"] == 2
    mid_stages = {s["name"]: s for s in compute_task_stages(snapshots[-2])}
    assert mid_stages["正文"]["pct"] == 0 and mid_stages["SI"]["pct"] == 50
