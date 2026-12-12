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


def test_home_presenter_reconciles_si_states_and_guards_missing_jobs(tmp_path):
    import json
    from pathlib import Path

    from an_testkit.pdf import write_pdf
    from an_testkit.workbench import workbench_app_context

    from aletheia_nexus.workbench.supplement_inventory import (
        candidate_id,
        reconcile_delivery,
        reconcile_inventory,
        record_source,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        p1 = tmp_path / "home_unreq.pdf"
        p2 = tmp_path / "home_checked.pdf"
        p3 = tmp_path / "home_partial.pdf"
        for idx, p in enumerate((p1, p2, p3)):
            write_pdf(p, width=200 + idx, height=280)

        r1 = app_ctx.raw_context.library.import_pdf(
            p1, title="Home Unreq", doi="10.1000/h1"
        )
        r2 = app_ctx.raw_context.library.import_pdf(
            p2, title="Home Checked", doi="10.1000/h2"
        )
        r3 = app_ctx.raw_context.library.import_pdf(
            p3, title="Home Partial", doi="10.1000/h3"
        )

        # r2: checked route found 0 -> SI · 已查路线未见
        src2 = []
        record_source(src2, "pub", "publisher_html", {"status": "NOT_FOUND"}, items=[])
        inv2 = reconcile_delivery(
            reconcile_inventory("10.1000/h2", src2, []), deliveries=[]
        )
        pdf2 = Path(r2["pdf_path"])
        (pdf2.parent / "SI" / "json").mkdir(parents=True, exist_ok=True)
        (pdf2.parent / "SI" / "json" / f"{pdf2.stem}.si-inventory.json").write_text(
            json.dumps(inv2, ensure_ascii=False), encoding="utf-8"
        )

        # r3: 1 local SI + 1 failed candidate -> SI · 部分交付 (1 份)
        c_ok = {"role": "SUPPLEMENT", "url": "https://example.org/ok.pdf"}
        c_bad = {"role": "SUPPLEMENT", "url": "https://example.org/bad.pdf"}
        src3 = []
        record_source(
            src3, "pub", "publisher_html", {"status": "DISCOVERED"}, items=[c_ok, c_bad]
        )
        inv3 = reconcile_delivery(
            reconcile_inventory("10.1000/h3", src3, [c_ok, c_bad]),
            deliveries=[
                {
                    "candidate_id": candidate_id(c_ok),
                    "status": "SAVED",
                    "sha256": "a" * 64,
                },
                {"candidate_id": candidate_id(c_bad), "status": "FAILED"},
            ],
        )
        pdf3 = Path(r3["pdf_path"])
        (pdf3.parent / "SI" / "json").mkdir(parents=True, exist_ok=True)
        (pdf3.parent / "SI" / "json" / f"{pdf3.stem}.si-inventory.json").write_text(
            json.dumps(inv3, ensure_ascii=False), encoding="utf-8"
        )
        si_local = tmp_path / "h3_si.pdf"
        write_pdf(si_local, width=110, height=110)
        app_ctx.raw_context.library.import_attachment(
            r3["id"], si_local, role="SUPPLEMENT"
        )

        snap = HomePresenter(app_ctx.lease).snapshot()
        by_id = {p["id"]: p for p in snap["recent_papers"]}
        assert by_id[r1["id"]]["si_label"] == "SI · 未请求"
        assert by_id[r2["id"]]["si_label"] == "SI · 已查路线未见"
        assert by_id[r3["id"]]["si_label"] == "SI · 部分交付 (1 份)"

        # Guard without .jobs attribute
        no_jobs_ctx = SimpleNamespace(
            library=app_ctx.lease.library,
            research=app_ctx.lease.research,
        )
        no_jobs_snap = HomePresenter(no_jobs_ctx).snapshot()
        assert len(no_jobs_snap["recent_papers"]) == 3
