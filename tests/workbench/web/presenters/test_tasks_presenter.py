"""Layer 1 tests for TasksPresenter filters and strict job control state machine."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    TasksPresenter,
    allowed_job_controls,
)


def test_allowed_job_controls_atomic_postprocess_and_paper_boundary():
    rename_running = {"id": "r1", "kind": "rename", "status": "RUNNING"}
    ctrl = allowed_job_controls(rename_running)
    assert ctrl["pause"] is False
    assert ctrl["cancel"] is False
    assert ctrl["is_atomic_rename"] is True

    postprocess_wait = {
        "id": "a1",
        "kind": "acquisition",
        "status": "INTERACTION_REQUIRED",
        "task_phase": "postprocess",
        "interaction": {"kind": "CAPTCHA", "doi": "10.1000/x"},
    }
    ctrl_pp = allowed_job_controls(postprocess_wait)
    assert ctrl_pp["continue"] is True
    assert ctrl_pp["skip"] is False

    boundary = {
        "id": "a2",
        "kind": "acquisition",
        "status": "INTERACTION_REQUIRED",
        "interaction": {"stage": "paper_boundary"},
    }
    ctrl_b = allowed_job_controls(boundary)
    assert ctrl_b["continue"] is True
    assert ctrl_b["skip"] is False

    partial = {"id": "a3", "kind": "acquisition", "status": "PARTIAL"}
    assert allowed_job_controls(partial)["retry_acq"] is True
    assert (
        allowed_job_controls(
            {"id": "c1", "kind": "acquisition", "status": "COMPLETED"}
        )["retry_acq"]
        is False
    )

    completed_with_reqs = {
        "id": "c2",
        "kind": "acquisition",
        "status": "COMPLETED",
        "parameters": {"requests": [{"doi": "10.1000/a"}]},
    }
    ctrl_done = allowed_job_controls(completed_with_reqs)
    assert ctrl_done["retry_acq"] is False
    assert ctrl_done["refresh_acq"] is True
    assert (
        allowed_job_controls(
            {
                "id": "r2",
                "kind": "acquisition",
                "status": "RUNNING",
                "parameters": {"requests": [{"doi": "10.1000/a"}]},
            }
        )["refresh_acq"]
        is False
    )
    assert (
        allowed_job_controls(
            {"id": "c3", "kind": "acquisition", "status": "COMPLETED"}
        )["refresh_acq"]
        is False
    )


def test_tasks_presenter_filter_and_stale_control_validation():
    jobs = [
        {
            "id": "j1",
            "label": "高熵获取",
            "kind": "acquisition",
            "status": "INTERACTION_REQUIRED",
            "current_item": "10.1/a",
        },
        {
            "id": "j2",
            "label": "全文解析",
            "kind": "parse",
            "status": "RUNNING",
            "current_item": "",
        },
        {
            "id": "j3",
            "label": "批量改名",
            "kind": "rename",
            "status": "COMPLETED",
            "current_item": "",
        },
    ]
    ctx = SimpleNamespace(
        jobs=SimpleNamespace(
            get=lambda jid: {"id": jid, "kind": "rename", "status": "RUNNING"},
            control=lambda jid, act: {"id": jid, "action": act},
        ),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    p = TasksPresenter(ctx)
    assert [j["id"] for j in p.filter_jobs(jobs, status_filter="attention")] == ["j1"]
    assert [j["id"] for j in p.filter_jobs(jobs, status_filter="done")] == ["j3"]
    assert [j["id"] for j in p.filter_jobs(jobs, query="高熵")] == ["j1"]

    with pytest.raises(ValueError, match="不支持此操作"):
        p.validate_and_control("j3", "cancel")
