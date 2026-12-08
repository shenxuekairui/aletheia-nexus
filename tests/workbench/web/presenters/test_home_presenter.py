"""Pure unit tests for HomePresenter metrics, task cards, and result summaries."""

from __future__ import annotations

from types import SimpleNamespace

from aletheia_nexus.workbench.web.presenters.home_presenter import (
    HomePresenter,
    format_result_summary,
    summarize_tasks_for_home,
)


def _fake_ctx(items, jobs=None, results=None, selection=None):
    return SimpleNamespace(
        library=SimpleNamespace(
            scan=lambda: {"items": list(items)},
            selection=lambda: list(selection or []),
        ),
        jobs=SimpleNamespace(list=lambda: list(jobs or [])),
        research=SimpleNamespace(results=lambda: list(results or [])),
    )


def test_home_presenter_empty_and_populated_metrics():
    empty_snap = HomePresenter(_fake_ctx([])).snapshot()
    assert empty_snap["is_empty"] is True
    assert empty_snap["stats"]["papers"] == 0

    same_sha = "a" * 64
    items = [
        {
            "id": "d1",
            "title": "Paper One",
            "title_zh": "论文一",
            "title_original": "Paper One",
            "doi": "10.1000/one",
            "document_role": "ARTICLE",
            "pdf_sha256": same_sha,
            "folder": "alloys",
            "integrity": "verified",
            "identity_basis": "acquisition_verified",
            "parse_status": "PARSED",
            "si_count": 2,
            "download_time": "2026-12-02T10:00:00Z",
        },
        {
            "id": "d2",
            "title": "Paper One Copy",
            "title_original": "Paper One",
            "doi": "10.1000/one",
            "document_role": "ARTICLE",
            "pdf_sha256": same_sha,
            "folder": "backup",
            "integrity": "verified",
            "identity_basis": "acquisition_verified",
            "parse_status": "UNPARSED",
            "si_count": 0,
            "download_time": "2026-12-01T10:00:00Z",
        },
        {
            "id": "d3",
            "title": "Paper Two",
            "title_original": "Paper Two",
            "doi": "10.1000/two",
            "document_role": "ARTICLE",
            "pdf_sha256": "b" * 64,
            "folder": "alloys",
            "integrity": "verified",
            "identity_basis": "local_declared",
            "parse_status": "PARTIAL",
            "si_count": 1,
            "download_time": "2026-12-02T12:00:00Z",
        },
    ]
    jobs = [
        {
            "id": "j1",
            "kind": "acquire",
            "label": "批量获取",
            "status": "INTERACTION_REQUIRED",
        },
        {"id": "j2", "kind": "parse", "label": "全文解析", "status": "COMPLETED"},
    ]
    results = [
        {
            "id": "r1",
            "label": "高温对比",
            "comparison": True,
            "paper_count": 2,
            "records": 5,
            "claims": 3,
            "revisions": 2,
        }
    ]
    snap = HomePresenter(
        _fake_ctx(items, jobs=jobs, results=results, selection=["d1"])
    ).snapshot()
    assert snap["is_empty"] is False
    assert snap["stats"]["papers"] == 2
    assert snap["stats"]["sources"] == 3
    assert snap["stats"]["supplements"] == 3
    assert snap["stats"]["parsed"] == 2
    assert snap["stats"]["active_jobs"] == 1
    assert snap["stats"]["selected_papers"] == 1
    assert snap["tasks"]["interaction_count"] == 1
    assert "跨论文比较 · 2 篇" in format_result_summary(results[0])


def test_summarize_tasks_for_home_limits_to_four():
    jobs = [{"id": f"j{i}", "status": "RUNNING", "kind": "acquire"} for i in range(6)]
    summary = summarize_tasks_for_home(jobs)
    assert summary["active_count"] == 6
    assert len(summary["cards"]) == 4
