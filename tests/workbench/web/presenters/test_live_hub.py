"""Tests for the single-timer ClientSnapshotHub broadcaster."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aletheia_nexus.workbench.web.live import ClientSnapshotHub, compute_job_counts


def test_snapshot_hub_diffs_digests_and_clears_page_subscribers():
    jobs_state = [
        {
            "id": "job-1",
            "status": "RUNNING",
            "stage": "正在下载正文",
            "progress": 0.4,
            "current_index": 1,
            "total": 3,
            "current_item": "10.1000/a",
            "interaction": None,
            "records": [],
            "updated_at": "2026-12-02T10:00:00Z",
        }
    ]
    ctx = SimpleNamespace(jobs=SimpleNamespace(list=lambda: list(jobs_state)))
    hub = ClientSnapshotHub(ctx, client=SimpleNamespace(is_deleted=False))

    shell_calls = []
    page_calls = []
    hub.subscribe_shell("shell", shell_calls.append)
    hub.subscribe_page("page", page_calls.append)

    assert asyncio.run(hub.poll_once()) is True
    assert len(shell_calls) == 1
    assert len(page_calls) == 1
    assert shell_calls[-1]["active_count"] == 1

    # Same job payload -> no redundant fan-out
    assert asyncio.run(hub.poll_once()) is False
    assert len(shell_calls) == 1

    # Route change clears page subscribers but preserves shell subscriber
    hub.clear_page_subscribers()
    jobs_state[0]["status"] = "INTERACTION_REQUIRED"
    jobs_state[0]["updated_at"] = "2026-12-02T10:00:05Z"
    assert asyncio.run(hub.poll_once()) is True
    assert len(shell_calls) == 2
    assert shell_calls[-1]["interaction_count"] == 1
    assert len(page_calls) == 1


def test_compute_job_counts_excludes_terminal():
    counts = compute_job_counts(
        [
            {"status": "COMPLETED"},
            {"status": "FAILED"},
            {"status": "RUNNING"},
            {"status": "INTERACTION_REQUIRED"},
        ]
    )
    assert counts == {"total": 4, "active_count": 2, "interaction_count": 1}
