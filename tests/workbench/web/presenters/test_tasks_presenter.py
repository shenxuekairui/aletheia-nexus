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


def test_tasks_presenter_dynamic_dimension_pagination_and_item_diagnostics():
    ctx = SimpleNamespace(
        jobs=SimpleNamespace(get=lambda jid: {}, control=lambda jid, act: {}),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    p = TasksPresenter(ctx)

    # Parse job with 35 items (>30 pagination threshold), legacy unpaged warning, and reused flag
    items = [
        {
            "id": f"paper_{i:024x}",
            "paper_id": f"paper_{i:024x}",
            "title": f"Paper {i}",
            "status": "PARTIAL" if i == 1 else "PARSED",
            "reused": i == 2,
            "quality": {
                "page_coverage": {"parsed": 10, "total": 10, "ratio": 1.0},
                "anchor_coverage": {"anchored": 20, "total": 20, "ratio": 1.0},
                "text_characters": 38420,
                "manual_review_required": i in {1, 3},
                "ocr_supplemented_blocks": 0,
            },
            "warnings": (
                [
                    {"code": "PAGE_WITHOUT_TEXT", "detail": "page 4 empty", "page": 4},
                    {
                        "code": "VECTOR_TEXT_UNVERIFIED",
                        "detail": "legacy notice without page",
                    },
                ]
                if i == 1
                else (
                    [{"code": "VECTOR_TEXT_UNVERIFIED", "detail": "fig 1", "page": 2}]
                    if i == 3
                    else []
                )
            ),
            "errors": [],
        }
        for i in range(1, 36)
    ]
    job = {
        "id": "j-parse",
        "kind": "parse",
        "status": "PARTIAL",
        "result": {"items": items},
    }
    card = p.job_summary_card(job)
    assert card["status_spec"].dimension == "parse"
    assert card["status_spec"].badge_text == "解析 · 部分完成"

    details = p.job_details(job)
    assert details["status_spec"].dimension == "parse"
    assert details["reused_summary"] == "其中 1 份复用解析工件"

    # Item 1: accurate coverage wording, never guesses missing page number
    row1 = details["rows"][0]
    assert "处理 10/10 页（其中 1 页无可提取文本）" in row1["reason"]
    assert "已解析 9/10" not in row1["reason"]
    assert row1["paper_id"] == f"paper_{1:024x}"
    diag1 = p.summarize_item_diagnostics(row1)
    assert diag1["coverage"]["no_text_pages"] == 1
    assert any(
        b["page_label"] == "页码未单独记录（见原始说明）" for b in diag1["by_page"]
    )
    assert any(b["page_label"] == "第 4 页" for b in diag1["by_page"])

    # Item 2: reused label isolated to parse
    row2 = details["rows"][1]
    assert row2["reused_label"] == "复用解析工件"
    assert "已验证正文" not in row2["reused_label"]

    # Item 3: PARSED + review warning -> display_status PARSED_REVIEW while status remains PARSED
    row3 = details["rows"][2]
    assert row3["status"] == "PARSED"
    assert row3["display_status"] == "PARSED_REVIEW"

    # Pagination reaches items 31..35 cleanly
    page1 = p.paginate_rows(details["rows"], page=1, page_size=30)
    page2 = p.paginate_rows(details["rows"], page=2, page_size=30)
    all_view = p.paginate_rows(details["rows"], page=1, page_size=30, show_all=True)
    assert len(page1["items"]) == 30 and page1["end"] == 30
    assert len(page2["items"]) == 5 and page2["items"][-1]["title"] == "Paper 35"
    assert len(all_view["items"]) == 35


def test_ordinary_item_diagnostics_never_leak_raw_browser_or_sdk_errors():
    import json

    ctx = SimpleNamespace(
        jobs=SimpleNamespace(get=lambda jid: {}, control=lambda jid, act: {}),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    p = TasksPresenter(ctx)
    job = {
        "id": "j-acq",
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "a",
                    "request": {"doi": "10.1000/a", "title": "论文 A"},
                    "status": "BROWSER_UNAVAILABLE",
                    "main_status": "BROWSER_UNAVAILABLE",
                    "si_status": "NOT_ATTEMPTED",
                    "error": "browser_cdp_attach_timeout",
                    "detail": "原始 SDK 消息 ws://127.0.0.1:1234/devtools/browser/private-uuid",
                    "reason": "原始 SDK 消息 ws://127.0.0.1:1234/devtools/browser/private-uuid",
                    "errors": [
                        {
                            "code": "browser_cdp_attach_timeout",
                            "message": "PrivateInternalSDKClass https://publisher.test/paper?token=private-secret ws://127.0.0.1:1234/devtools/browser/private-uuid",
                        }
                    ],
                    "browser_connection": {
                        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
                        "code": "browser_cdp_attach_timeout",
                        "stage": "cdp_attach",
                        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid",
                        "endpoint": "http://127.0.0.1:1234/",
                    },
                },
                {
                    "id": "b",
                    "request": {"doi": "10.1000/b", "title": "论文 B"},
                    "status": "FAILED",
                    "main_status": "FAILED",
                    "detail": "ws://127.0.0.1:9222/devtools/browser/private-uuid",
                    "errors": [
                        {
                            "code": "RAW_UNKNOWN",
                            "detail": "原始错误 ws://127.0.0.1:9222/devtools/browser/private-uuid PrivateInternalSDKClass",
                        }
                    ],
                },
            ]
        },
    }
    details = p.job_details(job)
    diags = [p.summarize_item_diagnostics(r) for r in details["rows"]]
    ordinary_blob = json.dumps([details["rows"], diags], ensure_ascii=False)
    for forbidden in (
        "private-uuid",
        "private-secret",
        "PrivateInternalSDKClass",
        "ws://",
        "http://",
        "https://",
    ):
        assert forbidden not in ordinary_blob, (
            f"Leaked {forbidden!r} into ordinary diagnostics"
        )
    assert diags[0]["errors"][0]["label"] == "浏览器连接超时"


def test_tasks_presenter_legacy_reason_sanitization_and_historical_vs_coexisting_errors():
    import json

    ctx = SimpleNamespace(
        jobs=SimpleNamespace(get=lambda jid: {}, control=lambda jid, act: {}),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    p = TasksPresenter(ctx)
    old_import = {
        "kind": "import",
        "status": "PARTIAL",
        "result": {"items": [{"status": "FAILED", "path": "uploads/stale/bad.pdf"}]},
    }
    assert "没有文件导入成功" in p.job_summary_card(old_import)["stage_text"]
    assert "没有文件导入成功" in p.job_details(old_import)["stage_text"]
    assert old_import["status"] == "PARTIAL"
    old_import["result"]["items"].append({"status": "REGISTERED"})
    mixed = p.job_details(old_import)
    assert "没有文件导入成功" not in mixed["stage_text"]
    failed, saved = mixed["rows"]
    assert not failed["folder"] and failed["title"] == "bad.pdf"
    assert failed["raw_item"]["path"] == "uploads/stale/bad.pdf"
    assert saved["status_dimension"] == "source"

    existing = {
        "status": "REGISTERED",
        "paper": {"id": "paper_a", "import_status": "ALREADY_PRESENT"},
    }
    duplicate = {
        "kind": "import",
        "status": "COMPLETED",
        "result": {"items": [existing]},
    }
    details = p.job_details(duplicate)
    assert "文库已有 1 份" in p.job_summary_card(duplicate)["stage_text"]
    assert details["stages"][0]["state"] == "文库已有"
    row = details["rows"][0]
    assert row["display_status"] == "ALREADY_PRESENT" and row["paper_id"] == "paper_a"
    assert row["raw_item"]["status"] == existing["status"] == "REGISTERED"

    conn_diag = {
        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
        "code": "browser_cdp_attach_timeout",
        "stage": "cdp_attach",
        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid PrivateInternalSDKClass",
    }
    job = {
        "id": "j-acq-audit",
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "legacy",
                    "request": {"doi": "10.1000/legacy", "title": "旧回执论文"},
                    "status": "FAILED",
                    "main_status": "FAILED",
                    "reason": "原始错误 ws://127.0.0.1:9222/devtools/browser/private-uuid PrivateInternalSDKClass https://pub.test/p?token=private-secret",
                },
                {
                    "id": "recovered",
                    "request": {"doi": "10.1000/recovered", "title": "已恢复论文"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "browser_connection": dict(conn_diag),
                },
                {
                    "id": "coexist",
                    "request": {"doi": "10.1000/coexist", "title": "多错误论文"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "supplements": {
                        "diagnostics": [dict(conn_diag)],
                        "errors": [{"code": "AcquisitionAccessBlockedError"}],
                    },
                },
            ]
        },
    }
    details = p.job_details(job)
    diags = [p.summarize_item_diagnostics(r) for r in details["rows"]]

    # Legacy receipt has zero leaked URL/token/SDK strings
    blob = json.dumps([details["rows"], diags], ensure_ascii=False)
    for forbidden in (
        "ws://",
        "https://",
        "/devtools/",
        "private-uuid",
        "private-secret",
        "PrivateInternalSDKClass",
        "token=",
    ):
        assert forbidden not in blob

    # Recovered paper shows no current error, only safe historical note
    assert diags[1]["errors"] == []
    assert len(diags[1]["historical_notes"]) == 1
    assert "历史连接提示" in diags[1]["historical_notes"][0]["detail"]

    # Coexisting SI errors preserve stage and both error entries through presenter re-projection
    coexist_pairs = [(e["code"], e.get("stage")) for e in diags[2]["errors"]]
    assert ("browser_cdp_attach_timeout", "si") in coexist_pairs
    assert ("AcquisitionAccessBlockedError", "si") in coexist_pairs


def test_tasks_presenter_keeps_main_historical_timeout_out_of_si_access_failure():
    ctx = SimpleNamespace(
        jobs=SimpleNamespace(get=lambda jid: {}, control=lambda jid, act: {}),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    p = TasksPresenter(ctx)
    job = {
        "id": "j-stage-sep",
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "p1",
                    "request": {"doi": "10.1000/stage", "title": "阶段隔离测试"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "browser_connection": {
                        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
                        "code": "browser_cdp_attach_timeout",
                        "stage": "cdp_attach",
                        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid",
                    },
                    "supplements": {
                        "errors": [{"code": "AcquisitionAccessBlockedError"}],
                    },
                }
            ]
        },
    }
    details = p.job_details(job)
    assert details["browser_cards"] == []
    row = details["rows"][0]
    assert "SI 浏览器连接未完成" not in row["reason"]
    diag = p.summarize_item_diagnostics(row)
    assert [(e["code"], e.get("stage")) for e in diag["errors"]] == [
        ("AcquisitionAccessBlockedError", "si")
    ]
    assert len(diag["historical_notes"]) == 1
    assert diag["historical_notes"][0]["stage"] == "main"
    assert "正文阶段" in diag["historical_notes"][0]["detail"]

    # Same code in main history AND active SI: both active SI error and main historical note survive
    same_code_job = {
        "id": "j-same-code-stages",
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "p2",
                    "request": {"doi": "10.1000/same", "title": "跨阶段同码测试"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "browser_connection": {
                        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
                        "code": "browser_cdp_attach_timeout",
                        "stage": "cdp_attach",
                        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid",
                    },
                    "supplements": {
                        "diagnostics": [
                            {
                                "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
                                "code": "browser_cdp_attach_timeout",
                                "stage": "cdp_attach",
                                "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid",
                            }
                        ]
                    },
                }
            ]
        },
    }
    same_details = p.job_details(same_code_job)
    same_diag = p.summarize_item_diagnostics(same_details["rows"][0])
    assert [(e["code"], e.get("stage")) for e in same_diag["errors"]] == [
        ("browser_cdp_attach_timeout", "si")
    ]
    assert [(n["code"], n.get("stage")) for n in same_diag["historical_notes"]] == [
        ("browser_cdp_attach_timeout", "main")
    ]


def test_lifecycle_controls_filtering_grouping_progress_and_lineage(tmp_path):
    from an_testkit.workbench import workbench_app_context

    from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
        compute_job_progress,
        group_tasks_for_queue,
    )
    from aletheia_nexus.workbench.web.shell import format_shell_task_indicator

    # 1. Exact control key contract across lifecycle states
    expected_keys = {
        "pause",
        "resume",
        "continue",
        "skip",
        "cancel",
        "retry_acq",
        "refresh_acq",
        "is_atomic_rename",
    }
    assert set(allowed_job_controls(None)) == expected_keys

    inter_ctrl = allowed_job_controls(
        {"id": "j-int", "kind": "acquisition", "status": "INTERACTION_REQUIRED"}
    )
    assert inter_ctrl["pause"] is True
    assert inter_ctrl["resume"] is False
    assert inter_ctrl["continue"] is True
    assert inter_ctrl["skip"] is True
    assert inter_ctrl["retry_acq"] is False

    rename_inter = allowed_job_controls(
        {"id": "j-ren-int", "kind": "rename", "status": "INTERACTION_REQUIRED"}
    )
    assert rename_inter["pause"] is False

    paused_ctrl = allowed_job_controls(
        {"id": "j-paused", "kind": "acquisition", "status": "PAUSED"}
    )
    assert paused_ctrl["pause"] is False
    assert paused_ctrl["resume"] is True
    assert paused_ctrl["cancel"] is True
    assert paused_ctrl["retry_acq"] is False

    pause_req_ctrl = allowed_job_controls(
        {"id": "j-preq", "kind": "acquisition", "status": "PAUSE_REQUESTED"}
    )
    assert pause_req_ctrl["pause"] is False
    assert pause_req_ctrl["resume"] is False
    assert pause_req_ctrl["retry_acq"] is False

    cancel_req_ctrl = allowed_job_controls(
        {"id": "j-creq", "kind": "acquisition", "status": "CANCEL_REQUESTED"}
    )
    assert cancel_req_ctrl["pause"] is False
    assert cancel_req_ctrl["cancel"] is False
    assert cancel_req_ctrl["retry_acq"] is False

    cancelled_ctrl = allowed_job_controls(
        {"id": "j-can", "kind": "acquisition", "status": "CANCELLED"}
    )
    assert cancelled_ctrl["retry_acq"] is True
    assert cancelled_ctrl["resume"] is False

    # 2. Progress computation from progress dict vs current_index/total
    assert compute_job_progress(
        {"status": "RUNNING", "current_index": 2, "total": 4}
    ) == {
        "current": 2,
        "total": 4,
        "pct": 50,
        "text": "2/4",
        "summary_label": "进度 2/4（50%）",
    }
    assert compute_job_progress(
        {"status": "QUEUED", "current_index": 0, "total": 0}
    ) == {
        "current": 0,
        "total": 0,
        "pct": 0,
        "text": "0/0",
        "summary_label": "进度 0/0（0%）",
    }
    assert compute_job_progress(
        {"status": "PAUSED", "progress": {"index": 3, "total": 5}}
    ) == {
        "current": 3,
        "total": 5,
        "pct": 60,
        "text": "3/5",
        "summary_label": "进度 3/5（60%）",
    }
    assert compute_job_progress(
        {"status": "PAUSED", "current_index": 9, "total": 4}
    ) == {
        "current": 4,
        "total": 4,
        "pct": 100,
        "text": "4/4",
        "summary_label": "进度 4/4（100%）",
    }

    # 3. Grouping & filtering never put PAUSED/PAUSE_REQUESTED/CANCEL_REQUESTED/CANCELLED under 已完成
    sample_jobs = [
        {"id": "q1", "kind": "acquisition", "status": "QUEUED"},
        {"id": "r1", "kind": "acquisition", "status": "RUNNING"},
        {"id": "p1", "kind": "acquisition", "status": "PAUSED"},
        {"id": "pr1", "kind": "acquisition", "status": "PAUSE_REQUESTED"},
        {"id": "cr1", "kind": "acquisition", "status": "CANCEL_REQUESTED"},
        {"id": "i1", "kind": "acquisition", "status": "INTERACTION_REQUIRED"},
        {"id": "c1", "kind": "acquisition", "status": "CANCELLED"},
        {"id": "ok1", "kind": "acquisition", "status": "COMPLETED"},
    ]
    grouped = dict(group_tasks_for_queue(sample_jobs))
    done_ids = {j["id"] for j in grouped.get("已完成", [])}
    cancelled_ids = {j["id"] for j in grouped.get("已取消", [])}
    assert done_ids == {"ok1"}
    assert cancelled_ids == {"c1"}
    assert {"p1", "pr1", "cr1"} <= {j["id"] for j in grouped["已暂停 / 过渡中"]}

    # Shell topbar indicator counts all non-terminal states
    ind = format_shell_task_indicator({"jobs": sample_jobs})
    assert ind["active_count"] == 6
    assert ind["interaction_count"] == 1
    assert ind["paused_count"] == 2

    # 4. Real workbench_app_context integration for filtering & lineage display
    with workbench_app_context(tmp_path) as app_ctx:
        p = TasksPresenter(app_ctx.lease)
        assert [
            j["id"] for j in p.filter_jobs(sample_jobs, status_filter="paused")
        ] == [
            "p1",
            "pr1",
        ]
        assert [
            j["id"] for j in p.filter_jobs(sample_jobs, status_filter="completed")
        ] == ["ok1"]
        assert [
            j["id"] for j in p.filter_jobs(sample_jobs, status_filter="cancelled")
        ] == ["c1"]
        assert {
            j["id"] for j in p.filter_jobs(sample_jobs, status_filter="attention")
        } == {
            "p1",
            "pr1",
            "cr1",
            "i1",
        }
        assert {
            j["id"] for j in p.filter_jobs(sample_jobs, status_filter="running")
        } == {
            "q1",
            "r1",
            "p1",
            "pr1",
            "cr1",
            "i1",
        }
        assert {j["id"] for j in p.filter_jobs(sample_jobs, status_filter="done")} == {
            "c1",
            "ok1",
        }

        parent = app_ctx.lease.jobs.submit(
            "acquisition",
            "Parent Job",
            [{"doi": "10.1000/p"}],
            lambda _ctx: {"status": "FAILED"},
        )
        child = app_ctx.lease.jobs.submit(
            "acquisition",
            "Child Recovery",
            [{"doi": "10.1000/p"}],
            lambda _ctx: {"status": "COMPLETED"},
            resume_of=parent["id"],
            parameters={
                "lineage_root_id": parent["id"],
                "recovery_scope": "selected_subset",
                "checkpoint_source": str(tmp_path / "parent.checkpoint.json"),
            },
        )
        card = p.job_summary_card(child)
        assert card["resume_of"] == parent["id"]
        assert card["lineage_root_id"] == parent["id"]
        assert card["recovery_scope"] == "selected_subset"
        assert card["checkpoint_source"].endswith("parent.checkpoint.json")

        det = p.job_details(child)
        assert det["lineage"]["resume_of"] == parent["id"]
        assert det["lineage"]["recovery_scope_label"] == "所选子集恢复"
        assert det["progress"]["total"] == 1


def test_tasks_presenter_handles_persistence_incomplete_and_needs_review_attention_and_inventories():
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
        ATTENTION_STATUSES,
        extract_job_inventories,
        group_tasks_for_queue,
    )

    assert "PERSISTENCE_INCOMPLETE" in ATTENTION_STATUSES
    assert "NEEDS_REVIEW" in ATTENTION_STATUSES

    for st in ("PERSISTENCE_INCOMPLETE", "NEEDS_REVIEW"):
        ctrl = allowed_job_controls(
            {"id": f"j-{st}", "kind": "acquisition", "status": st}
        )
        assert ctrl["retry_acq"] is True

    pi_job = {
        "id": "j-pi",
        "kind": "acquisition",
        "status": "PERSISTENCE_INCOMPLETE",
        "result": {
            "items": [
                {
                    "id": "p1",
                    "request": {"doi": "10.1000/pi"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "PERSISTENCE_INCOMPLETE",
                    "supplements": {
                        "status": "PERSISTENCE_INCOMPLETE",
                        "inventory_persisted": False,
                        "inventory_error": {
                            "status": "SI_INVENTORY_WRITE_FAILED",
                            "error": "PermissionError",
                        },
                        "inventory": {
                            "doi": "10.1000/pi",
                            "counts": {"unique_delivered_files": 1},
                            "delivery": {
                                "status": "COMPLETED",
                                "persisted": False,
                                "persistence_error": {
                                    "status": "SI_INVENTORY_WRITE_FAILED",
                                    "error": "PermissionError",
                                },
                            },
                            "entries": [],
                        },
                    },
                }
            ]
        },
    }
    nr_job = {"id": "j-nr", "kind": "acquisition", "status": "NEEDS_REVIEW"}
    grouped = dict(group_tasks_for_queue([pi_job, nr_job]))
    attention_ids = {j["id"] for j in grouped.get("需人工处理", [])}
    assert {"j-pi", "j-nr"} <= attention_ids

    ctx = SimpleNamespace(
        jobs=SimpleNamespace(get=lambda jid: {}, control=lambda jid, act: {}),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    presenter = TasksPresenter(ctx)
    assert {
        j["id"]
        for j in presenter.filter_jobs([pi_job, nr_job], status_filter="attention")
    } == {"j-pi", "j-nr"}
    invs = extract_job_inventories(pi_job)
    assert len(invs) == 1
    assert invs[0]["delivery"]["persisted"] is False
    assert invs[0]["delivery"]["persistence_error"]["error"] == "PermissionError"


def test_tasks_presenter_si_acquisition_controls_details_notices_and_malformed_inventory_resilience(
    tmp_path,
):
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
        extract_job_inventories,
    )

    ctx = SimpleNamespace(
        jobs=SimpleNamespace(get=lambda jid: {}, control=lambda jid, act: {}),
        library=SimpleNamespace(operations=lambda: []),
        research=SimpleNamespace(history=lambda: []),
    )
    p = TasksPresenter(ctx)

    # 1. si_acquisition retry_acq allowed on all recoverable terminal/interrupted states
    for st in (
        "FAILED",
        "PARTIAL",
        "CANCELLED",
        "INTERRUPTED",
        "PERSISTENCE_INCOMPLETE",
        "NEEDS_REVIEW",
    ):
        ctrl = allowed_job_controls(
            {"id": f"si-{st}", "kind": "si_acquisition", "status": st}
        )
        assert ctrl["retry_acq"] is True
        assert ctrl["refresh_acq"] is False
    assert (
        allowed_job_controls(
            {"id": "si-ok", "kind": "si_acquisition", "status": "COMPLETED"}
        )["retry_acq"]
        is False
    )

    # 2. si_acquisition NEEDS_REVIEW notice must never mention "正文依据"
    nr_job = {
        "id": "si-nr",
        "kind": "si_acquisition",
        "status": "NEEDS_REVIEW",
        "result": {
            "needs_review": True,
            "items": [
                {
                    "id": "10.1000/nr-si",
                    "doi": "10.1000/nr-si",
                    "status": "NEEDS_REVIEW",
                    "reused_count": 1,
                    "reason": "独立 SI 回执缺失，请人工核对。",
                }
            ],
        },
    }
    nr_details = p.job_details(nr_job)
    assert nr_details["needs_review"] is True
    assert nr_details["needs_review_notice"] is not None
    assert "正文依据" not in nr_details["needs_review_notice"]
    assert "独立 SI" in nr_details["needs_review_notice"]

    # 3. si_acquisition detail projection: inventory_rebuilt, needs_network, reused_count, resolved vs historical path
    live_si_file = tmp_path / "si_live.csv"
    live_si_file.write_text("k,v\n1,2\n", encoding="utf-8")
    rebuilt_job = {
        "id": "si-rebuilt",
        "kind": "si_acquisition",
        "status": "PARTIAL",
        "parameters": {"recovery_scope": "inventory_repair"},
        "result": {
            "inventory_rebuilt": True,
            "needs_network": True,
            "reused_count": 2,
            "saved_count": 0,
            "items": [
                {
                    "id": "10.1000/rebuilt-si",
                    "doi": "10.1000/rebuilt-si",
                    "status": "PARTIAL",
                    "inventory_rebuilt": True,
                    "needs_network": True,
                    "reused_count": 2,
                    "saved_count": 0,
                    "items": [
                        {
                            "status": "REUSED",
                            "role": "SUPPLEMENT",
                            "path": str(live_si_file),
                            "historical_path": str(
                                tmp_path / "old_dir" / "si_live.csv"
                            ),
                        }
                    ],
                }
            ],
        },
    }
    det = p.job_details(rebuilt_job)
    assert det["inventory_rebuilt"] is True
    assert det["needs_network"] is True
    assert det["reused_count"] == 2
    assert det["saved_count"] == 0
    assert det["reused_summary"] == "其中 2 份复用已验证 SI"
    assert det["rows"][0]["inventory_rebuilt"] is True
    assert det["rows"][0]["needs_network"] is True
    assert det["rows"][0]["reused_count"] == 2
    att0 = det["attachment_rows"][0]
    assert att0["resolved_path"] == str(live_si_file)
    assert att0["historical_path"] == str(tmp_path / "old_dir" / "si_live.csv")

    # 4. Malformed nested inventory types in extract_job_inventories never crash
    malformed_job = {
        "id": "si-bad-inv",
        "kind": "si_acquisition",
        "status": "FAILED",
        "result": {
            "items": [
                {
                    "doi": "10.1000/bad-inv",
                    "status": "FAILED",
                    "inventory": {
                        "doi": ["bad"],
                        "counts": ["bad"],
                        "delivery": ["FAILED"],
                        "entries": 2,
                    },
                },
                {
                    "doi": "10.1000/bad-entry-deliv",
                    "status": "FAILED",
                    "inventory": {
                        "doi": "10.1000/bad-entry-deliv",
                        "counts": {
                            "discovered_candidates": "bad",
                            "unique_delivered_files": ["x"],
                        },
                        "delivery": {"status": "FAILED"},
                        "entries": [{"id": "e1", "delivery": ["FAILED"]}],
                    },
                },
            ]
        },
    }
    extracted = extract_job_inventories(malformed_job)
    assert len(extracted) == 2

    # 5. Non-list outer result.items / job.records / rec.result.items never crash
    assert (
        extract_job_inventories(
            {"id": "bad-outer-1", "result": {"items": "not-a-list"}, "records": 123}
        )
        == []
    )
    assert extract_job_inventories(
        {
            "id": "bad-outer-2",
            "result": None,
            "records": [
                {
                    "item_id": "x",
                    "result": {"items": {"bad": 1}, "inventory": {"doi": "10.1000/x"}},
                }
            ],
        }
    ) == [{"doi": "10.1000/x"}]


def test_job_details_forwards_library_and_resolves_relocated_path(
    monkeypatch, tmp_path
):
    """TasksPresenter.job_details passes ctx.library to attachment_rows and tolerates missing ctx.library."""
    import inspect
    from types import SimpleNamespace

    from an_testkit.pdf import write_pdf
    from an_testkit.workbench import workbench_app_context

    import aletheia_nexus.workbench.web.presenters.tasks_presenter as tp_mod
    from aletheia_nexus.workbench import task_view

    # 1. Stub ctx without .library never raises AttributeError
    presenter_no_lib = tp_mod.TasksPresenter(object())
    det_no_lib = presenter_no_lib.job_details(
        {"id": "job-no-lib", "kind": "si_acquisition", "status": "COMPLETED"}
    )
    assert det_no_lib["attachment_rows"] == []

    # 2. Verify forwarding of ctx.library to attachment_rows(..., library=...)
    captured: list[object] = []

    def _fake_attachment_rows(job, *, library=None):
        captured.append(library)
        return [
            {
                "role": "SUPPLEMENT",
                "filename": "relocated_si.pdf",
                "historical_path": str(tmp_path / "old" / "relocated_si.pdf"),
                "resolved_path": str(tmp_path / "new" / "relocated_si.pdf"),
                "status_label": "已迁移至新路径",
                "exists": True,
            }
        ]

    sentinel_library = object()
    monkeypatch.setattr(tp_mod, "attachment_rows", _fake_attachment_rows)
    det_forwarded = tp_mod.TasksPresenter(
        SimpleNamespace(library=sentinel_library)
    ).job_details({"id": "job-fwd", "kind": "si_acquisition", "status": "COMPLETED"})
    assert captured == [sentinel_library]
    assert det_forwarded["attachment_rows"][0]["resolved_path"].endswith(
        "relocated_si.pdf"
    )

    # 3. Real execute_rename integration when task_view.attachment_rows supports `library`
    monkeypatch.undo()
    if "library" in inspect.signature(task_view.attachment_rows).parameters:
        with workbench_app_context(tmp_path / "real_reloc") as app_ctx:
            ctx = app_ctx.raw_context
            pdf_p = tmp_path / "paper.pdf"
            si_p = tmp_path / "si_doc.pdf"
            write_pdf(pdf_p, width=210, height=297)
            write_pdf(si_p, width=105, height=105)
            paper = ctx.library.import_pdf(
                pdf_p, title="Reloc Paper", doi="10.1000/reloc"
            )
            ctx.library.import_attachment(paper["id"], si_p, role="SUPPLEMENT")
            paper_after = ctx.library.get(paper["id"])
            old_att = next(
                att
                for att in paper_after["attachments"]
                if att.get("role") == "SUPPLEMENT"
            )
            old_si = old_att["path"]
            preview = ctx.library.preview_rename(
                [paper["id"]],
                "{title_original}",
                folder="relocated_folder",
            )
            ctx.library.execute_rename(preview)
            job = {
                "id": "job-reloc",
                "kind": "si_acquisition",
                "status": "COMPLETED",
                "result": {
                    "items": [
                        {
                            "doi": "10.1000/reloc",
                            "paper_id": paper["id"],
                            "items": [
                                {
                                    "status": "SAVED",
                                    "role": "SUPPLEMENT",
                                    "path": old_si,
                                    "sha256": old_att.get("sha256"),
                                }
                            ],
                        }
                    ]
                },
            }
            det_real = tp_mod.TasksPresenter(app_ctx.lease).job_details(job)
            assert det_real["attachment_rows"]
            assert "relocated_folder" in str(
                det_real["attachment_rows"][0].get("resolved_path") or ""
            )


def test_tasks_presenter_job_details_live_evidence_on_completed_jobs_and_minimal_mock(
    tmp_path,
    monkeypatch,
):
    import hashlib
    import json
    from dataclasses import asdict
    from pathlib import Path
    from types import SimpleNamespace

    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services.supplement_inventory import (
        reconcile_delivery,
        reconcile_inventory,
        record_delivery,
        record_source,
    )
    from aletheia_nexus.services.supplements import _receipt_path

    # 1. Minimal mock context with library=object() safely no-ops
    stub_presenter = TasksPresenter(SimpleNamespace(library=object()))
    stub_job = {"id": "stub-ok", "kind": "acquisition", "status": "COMPLETED"}
    stub_det = stub_presenter.job_details(stub_job)
    assert stub_det["controls"]["retry_acq"] is False
    assert stub_det["needs_review"] is False
    assert stub_det["live_evidence"]["checked"] is False
    assert allowed_job_controls(stub_job)["retry_acq"] is False

    # 2. Real standalone COMPLETED job: healthy -> post_missing -> post_sha -> post_receipt
    with workbench_app_context(tmp_path / "standalone_live") as app_ctx:
        ctx = app_ctx.raw_context
        doi = "10.1000/live-recheck-standalone"
        doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]
        doi_dir = ctx.library.root / "SI" / "independent" / doi_hash
        json_dir = doi_dir / "json"
        json_dir.mkdir(parents=True, exist_ok=True)
        si_file = doi_dir / "a.csv"
        orig_bytes = b"col,val\na,1\n"
        si_file.write_bytes(orig_bytes)
        fsha = sha256_file(si_file)
        url = "https://example.org/files/a.csv?token=secret-token"
        url_sha = hashlib.sha256(url.encode()).hexdigest()
        rec_id = (
            "si_"
            + hashlib.sha256(f"{doi}:SUPPLEMENT:{url_sha}:{fsha}".encode()).hexdigest()[
                :24
            ]
        )
        rec_path = doi_dir / f"{rec_id}.standalone.json"
        rec_payload = {
            "schema": "aletheia-nexus/standalone-attachment-source/v1",
            "id": rec_id,
            "doi": doi,
            "title": "Live Standalone",
            "association_status": "DOI_ONLY",
            "main_pdf": None,
            "role": "SUPPLEMENT",
            "sha256": fsha,
            "file_name": "a.csv",
            "source_url_sha256": url_sha,
            "source_url": url,
        }
        rec_path.write_text(json.dumps(rec_payload), encoding="utf-8")

        cand = {"role": "SUPPLEMENT", "url": url, "label": "a.csv"}
        sources: list[dict] = []
        record_source(
            sources,
            "article",
            "official_article",
            {"status": "DISCOVERED"},
            items=[cand],
        )
        inv = reconcile_inventory(doi, sources, [cand])
        delivs: list[dict] = []
        record_delivery(
            delivs,
            cand,
            {
                "status": "SAVED",
                "sha256": fsha,
                "path": str(si_file),
                "source_record": str(rec_path),
            },
        )
        inv_payload = reconcile_delivery(inv, delivs)
        inv_path = json_dir / f"{doi_hash}.si-inventory.json"
        inv_path.write_text(json.dumps(inv_payload), encoding="utf-8")

        job = ctx.jobs.submit(
            "si_acquisition",
            "Completed Standalone SI",
            [{"doi": doi}],
            lambda _t: {
                "status": "COMPLETED",
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
                "saved_count": 1,
                "reused_count": 0,
                "items": [
                    {
                        "doi": doi,
                        "status": "COMPLETED",
                        "main_status": "NOT_REQUESTED",
                        "association_status": "DOI_ONLY",
                        "saved_count": 1,
                        "reused_count": 0,
                        "inventory_path": str(inv_path),
                        "inventory": inv_payload,
                        "items": [
                            {
                                "status": "SAVED",
                                "role": "SUPPLEMENT",
                                "path": str(si_file),
                                "sha256": fsha,
                                "source_record": str(rec_path),
                            }
                        ],
                    }
                ],
            },
            parameters={"library": str(ctx.library.root), "requests": [{"doi": doi}]},
        )
        done = wait_job(ctx.jobs, job["id"])
        tp = TasksPresenter(app_ctx.lease)

        # Healthy state
        healthy = tp.job_details(done)
        assert healthy["live_evidence"]["checked"] is True
        assert healthy["live_evidence"]["degraded"] is False
        assert not healthy["coverage_update"]
        with monkeypatch.context() as patch:
            from aletheia_nexus.services import supplement_evidence

            previous = json.dumps(done, sort_keys=True)
            patch.setattr(
                supplement_evidence,
                "inspect_job_evidence",
                lambda *a, **kw: {
                    "checked": True,
                    "status": "VERIFIED",
                    "coverage_warning_count": 1,
                    "guidance": "所选附件均已核验，部分来源未核完。",
                },
            )
            notice = tp.job_details(done)
            assert "部分来源未核完" in notice["coverage_update"]
            assert not notice["needs_review"]
            assert json.dumps(done, sort_keys=True) == previous
        assert healthy["needs_review"] is False
        assert healthy["controls"]["retry_acq"] is False

        # A recorded source-only warning must yield to later, actual disk damage.
        covered = json.loads(json.dumps(done))
        selection = covered["result"]["items"][0]
        selection.update(
            status="PARTIAL",
            task_status="COMPLETED",
            delivery_status="VERIFIED",
            discovery_status="INCOMPLETE",
            coverage_notice="所选附件已核验，部分来源未核完。",
            inventory_persisted=True,
            errors=[{"status": "PAGE_FAILED"}],
        )
        selection["inventory"]["discovery"] = {
            "status": "INCOMPLETE",
            "issues": [{"source": "article", "reason": "SOURCE_ERRORS"}],
        }
        inv_path.write_text(json.dumps(selection["inventory"]), encoding="utf-8")
        before = json.dumps(covered, sort_keys=True)
        from aletheia_nexus.workbench.acquisition import AcquisitionService
        from aletheia_nexus.workbench.acquisition_recovery import recovery_preview

        service = AcquisitionService(ctx.library.root, library=ctx.library)
        selected = tp.job_details(covered)
        optional = recovery_preview(covered, service)["rows"][0]
        assert optional["can_retry"] and not optional["selected"]
        assert optional["remaining_count"] == 0
        assert optional["reused_count"] == 1
        assert selected["rows"][0]["coverage_notice"]
        assert not selected["needs_review"]
        assert not selected["needs_network"]

        # No attachment may be marked as damaged when only the listing is missing.
        saved_inventory = inv_path.read_bytes()
        inv_path.unlink()
        no_inventory = tp.job_details(covered)
        assert no_inventory["rows"][0]["si_status"] == "NEEDS_REVIEW"
        assert not no_inventory["rows"][0]["coverage_notice"]
        assert no_inventory["attachment_rows"][-1]["status"] == "NEEDS_REVIEW"
        assert "清单" in no_inventory["rows"][0]["reason"]
        inv_path.write_bytes(saved_inventory)

        # Post-completion missing SI file
        held_file = tmp_path / "held_a.csv"
        si_file.rename(held_file)
        failed_selection = tp.job_details(covered)
        assert failed_selection["live_evidence"]["degraded"]
        missing = recovery_preview(covered, service)["rows"][0]
        assert missing["can_retry"] and missing["selected"]
        assert missing["remaining_count"] == 1
        assert missing["reused_count"] == 0
        assert failed_selection["rows"][0]["si_status"] == "NEEDS_REVIEW"
        assert not failed_selection["rows"][0]["coverage_notice"]
        assert failed_selection["attachment_rows"][-1]["status"] == "NEEDS_REVIEW"
        assert failed_selection["counts"]["success"] == 0
        assert json.dumps(covered, sort_keys=True) == before
        inv_path.write_text(json.dumps(inv_payload), encoding="utf-8")
        det_missing = tp.job_details(done)
        assert done["status"] == "COMPLETED"
        assert det_missing["live_evidence"]["degraded"] is True
        assert not det_missing["coverage_update"]
        assert det_missing["needs_review"] is True
        assert det_missing["controls"]["retry_acq"] is True
        assert det_missing["needs_network"] is True
        assert "正文依据" not in (det_missing["needs_review_notice"] or "")
        assert "https://" not in json.dumps(
            det_missing["live_evidence"], ensure_ascii=False
        )
        assert "secret-token" not in json.dumps(
            det_missing["live_evidence"], ensure_ascii=False
        )
        assert det_missing["attachment_rows"][0]["exists"] is False
        assert det_missing["attachment_rows"][0]["file_issue"] == "MISSING_FILE"

        # Restore file, then modify bytes (FILE_CONFLICT)
        held_file.rename(si_file)
        si_file.write_bytes(b"col,val\nuser_edited,99\n")
        det_sha = tp.job_details(done)
        assert det_sha["live_evidence"]["degraded"] is True
        assert det_sha["needs_review"] is True
        assert det_sha["rows"][0]["si_status"] == "NEEDS_REVIEW"
        assert det_sha["controls"]["retry_acq"] is True
        assert det_sha["attachment_rows"][0]["evidence_issue"] in {
            "FILE_CONFLICT",
            "CORRUPT_FILE",
        }

        # Restore bytes, then delete receipt (MISSING_RECEIPT)
        si_file.write_bytes(orig_bytes)
        rec_path.unlink()
        det_rc = tp.job_details(done)
        assert det_rc["live_evidence"]["degraded"] is True
        assert det_rc["needs_review"] is True
        assert det_rc["rows"][0]["si_status"] == "NEEDS_REVIEW"
        assert not recovery_preview(done, service)["rows"][0]["selected"]
        assert det_rc["controls"]["retry_acq"] is True

    # 3. Real bound COMPLETED job: healthy -> post_missing SI -> tampered main PDF
    with workbench_app_context(tmp_path / "bound_live") as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/live-recheck-bound",
            title="Live Bound Paper",
            folder="催化",
        )
        pdf = Path(paper["pdf_path"])
        gate = validate_parser_input(pdf)
        req = PaperRequest(
            doi="10.1000/live-recheck-bound", title="Live Bound Paper", folder="催化"
        )

        si_dir = pdf.parent / "SI"
        si_json = si_dir / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        bound_si = si_dir / f"{pdf.stem}__SI-01.csv"
        bound_si.write_bytes(b"k,v\n1,2\n")
        bound_sha = sha256_file(bound_si)
        bound_rp = _receipt_path(bound_si)
        bound_rp.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "status": "SAVED",
                    "sha256": bound_sha,
                    "parent": {
                        "article_id": gate.article_id,
                        "pdf_sha256": gate.pdf_sha256,
                        "sidecar_sha256": gate.sidecar_sha256,
                        "doi": req.doi,
                    },
                }
            ),
            encoding="utf-8",
        )
        ctx.library.register_attachment(
            pdf, bound_si, role="SUPPLEMENT", source_record=bound_rp
        )

        bcand = {
            "role": "SUPPLEMENT",
            "url": "https://example.org/si_1.csv",
            "label": "SI-01.csv",
        }
        bsources: list[dict] = []
        record_source(
            bsources,
            "article",
            "official_article",
            {"status": "DISCOVERED"},
            items=[bcand],
        )
        binv = reconcile_inventory(req.doi, bsources, [bcand])
        bdelivs: list[dict] = []
        record_delivery(
            bdelivs,
            bcand,
            {
                "status": "SAVED",
                "sha256": bound_sha,
                "path": str(bound_si),
                "source_record": str(bound_rp),
            },
        )
        binv_payload = reconcile_delivery(binv, bdelivs)
        binv_path = si_json / f"{pdf.stem}.si-inventory.json"
        binv_path.write_text(json.dumps(binv_payload), encoding="utf-8")

        bound_job = ctx.jobs.submit(
            "acquisition",
            "Completed Bound Job",
            [asdict(req)],
            lambda _t: {
                "status": "COMPLETED",
                "items": [
                    {
                        "request": asdict(req),
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": "COMPLETED",
                        "pdf": str(pdf),
                        "supplements": {
                            "status": "COMPLETED",
                            "inventory_path": str(binv_path),
                            "inventory": binv_payload,
                            "items": [
                                {
                                    "status": "SAVED",
                                    "role": "SUPPLEMENT",
                                    "path": str(bound_si),
                                    "sha256": bound_sha,
                                    "source_record": str(bound_rp),
                                }
                            ],
                        },
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [asdict(req)],
                "include_si": True,
            },
        )
        bound_done = wait_job(ctx.jobs, bound_job["id"])
        tp = TasksPresenter(app_ctx.lease)

        b_healthy = tp.job_details(bound_done)
        assert b_healthy["live_evidence"]["checked"] is True
        assert b_healthy["live_evidence"]["degraded"] is False
        assert b_healthy["needs_review"] is False
        assert b_healthy["controls"]["retry_acq"] is False

        # Parent verification can fail before attachment rows are inspected.
        main_bytes = pdf.read_bytes()
        pdf.write_bytes(main_bytes + b"changed")
        changed_main = tp.job_details(bound_done)
        assert changed_main["rows"][0]["status"] == "NEEDS_REVIEW"
        assert changed_main["rows"][0]["si_status"] == "NEEDS_REVIEW"
        assert "正文" in changed_main["rows"][0]["reason"]
        pdf.write_bytes(main_bytes)
        assert tp.job_details(bound_done)["rows"][0]["status"] == "VERIFIED"

        # Delete SI file after completion -> degraded + retry_acq enabled
        bound_si.unlink()
        b_missing = tp.job_details(bound_done)
        assert b_missing["live_evidence"]["degraded"] is True
        assert b_missing["rows"][0]["status"] == "VERIFIED"
        assert b_missing["rows"][0]["si_status"] == "NEEDS_REVIEW"
        assert b_missing["needs_review"] is True
        assert b_missing["controls"]["retry_acq"] is True


def test_extract_job_inventories_forwards_temp_diagnostics_to_si_inventory_summary():
    from aletheia_nexus.workbench.web.presenters.si_inventory_presenter import (
        summarize_si_inventory,
    )
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
        extract_job_inventories,
    )

    base_inv = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": "10.1000/temp-diag-forward",
        "discovery": {"status": "CHECKED", "issues": []},
        "delivery": {"status": "COMPLETED"},
        "counts": {"discovered_candidates": 0, "unique_delivered_files": 0},
        "sources": [],
        "manifests": [],
        "entries": [],
    }
    job = {
        "id": "job-temp-diag",
        "kind": "acquisition",
        "status": "COMPLETED",
        "result": {
            "status": "COMPLETED",
            "inventory": base_inv,
            "diagnostics": [
                {"status": "TEMP_CLEANUP_DEFERRED", "path": "C:/lib/SI/deferred.part"},
            ],
            "items": [
                {
                    "doi": "10.1000/temp-diag-forward",
                    "supplements": {
                        "status": "SI_NOT_FOUND",
                        "inventory": base_inv,
                        "diagnostics": [
                            {
                                "status": "FOREIGN_PART_RETAINED",
                                "path": "C:/lib/SI/other_paper__SI-01.pdf.part",
                            },
                            {
                                "status": "UNKNOWN_TEMP_ARTIFACT",
                                "filename": "mystery.tmp",
                            },
                            {"status": "IGNORED_OTHER", "filename": "skip.txt"},
                        ],
                    },
                }
            ],
        },
    }

    invs = extract_job_inventories(job)
    assert len(invs) == 1
    assert "temp_diagnostics" not in base_inv
    forwarded = invs[0]["temp_diagnostics"]
    assert {d["status"] for d in forwarded} == {
        "FOREIGN_PART_RETAINED",
        "UNKNOWN_TEMP_ARTIFACT",
        "TEMP_CLEANUP_DEFERRED",
    }

    summary = summarize_si_inventory(invs[0])
    assert summary["foreign_part_count"] == 3
    assert {fp["code"] for fp in summary["foreign_parts"]} == {
        "FOREIGN_PART_RETAINED",
        "UNKNOWN_TEMP_ARTIFACT",
        "TEMP_CLEANUP_DEFERRED",
    }
    assert {fp["filename"] for fp in summary["foreign_parts"]} == {
        "other_paper__SI-01.pdf.part",
        "mystery.tmp",
        "deferred.part",
    }


def test_tasks_presenter_bound_paper_ids_si_acquisition_distinguished_from_standalone(
    tmp_path,
):
    from pathlib import Path

    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
        is_bound_paper_ids_si_job,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/bound-si-acq-ui",
            title="Bound Library SI Job Paper",
            folder="催化",
        )
        pid = paper["id"]
        pdf = Path(paper["pdf_path"])

        bound_nr_job = ctx.jobs.submit(
            "si_acquisition",
            "库内文献补取 SI（1 篇）",
            [{"id": pid, "paper_id": pid, "doi": "10.1000/bound-si-acq-ui"}],
            lambda _t: {
                "status": "NEEDS_REVIEW",
                "needs_review": True,
                "binding_mode": "library_paper_id",
                "items": [
                    {
                        "id": pid,
                        "paper_id": pid,
                        "doi": "10.1000/bound-si-acq-ui",
                        "pdf_path": str(pdf),
                        "status": "NEEDS_REVIEW",
                        "needs_review": True,
                        "reason": "库内绑定 SI 来源回执异常，请核对。",
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "paper_ids": [pid],
                "binding_mode": "library_paper_id",
            },
        )
        done_nr = wait_job(ctx.jobs, bound_nr_job["id"])
        assert is_bound_paper_ids_si_job(done_nr) is True

        tp = TasksPresenter(app_ctx.lease)
        det_nr = tp.job_details(done_nr)
        assert det_nr["is_bound_paper_ids"] is True
        assert det_nr["is_standalone_si"] is False
        assert det_nr["needs_review"] is True
        assert "库内关联 SI" in (det_nr["needs_review_notice"] or "")
        assert "独立 SI" not in (det_nr["needs_review_notice"] or "")
        assert "NOT_REQUESTED" not in (det_nr["needs_review_notice"] or "")

        # Completed bound paper_ids job whose bound main PDF later disappears
        bound_ok_job = ctx.jobs.submit(
            "si_acquisition",
            "库内文献补取 SI（已完成）",
            [{"id": pid, "paper_id": pid, "doi": "10.1000/bound-si-acq-ui"}],
            lambda _t: {
                "status": "SI_NOT_FOUND",
                "binding_mode": "library_paper_id",
                "items": [
                    {
                        "id": pid,
                        "paper_id": pid,
                        "doi": "10.1000/bound-si-acq-ui",
                        "pdf_path": str(pdf),
                        "status": "SI_NOT_FOUND",
                        "supplements": {
                            "status": "SI_NOT_FOUND",
                            "inventory": {
                                "discovery": {"status": "CHECKED", "issues": []}
                            },
                        },
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "paper_ids": [pid],
            },
        )
        done_ok = wait_job(ctx.jobs, bound_ok_job["id"])
        pdf.unlink()
        det_deg = tp.job_details(done_ok)
        assert det_deg["is_bound_paper_ids"] is True
        assert det_deg["is_standalone_si"] is False
        assert det_deg["live_evidence"]["degraded"] is True
        assert det_deg["needs_review"] is True
        assert det_deg["controls"]["retry_acq"] is True
        assert "独立 SI" not in (det_deg["guidance"] or "")
        assert "正文未请求" not in (det_deg["guidance"] or "")
        assert "NOT_REQUESTED" not in (det_deg["guidance"] or "")
        assert "独立 SI" not in (det_deg["stage_text"] or "")
        assert "正文未请求" not in (det_deg["stage_text"] or "")
        for r in det_deg["rows"]:
            for k in ("phase", "reason", "detail", "message"):
                val = str(r.get(k) or "")
                assert "独立 SI" not in val
                assert "正文未请求" not in val

        # Guard: even if raw item text contains standalone phrasing, job_details sanitizes bound rows
        raw_leak_bound = {
            "id": "bound-leak-guard",
            "kind": "si_acquisition",
            "status": "COMPLETED",
            "parameters": {"paper_ids": [pid]},
            "result": {
                "status": "SI_NOT_FOUND",
                "items": [
                    {
                        "id": pid,
                        "paper_id": pid,
                        "status": "SI_NOT_FOUND",
                        "phase": "独立 SI 获取",
                        "reason": "正文未请求（NOT_REQUESTED），独立 SI 路线未见。",
                    }
                ],
            },
        }
        det_guarded = tp.job_details(raw_leak_bound)
        assert det_guarded["is_bound_paper_ids"] is True
        assert "独立 SI" not in det_guarded["stage_text"]
        for r in det_guarded["rows"]:
            for k in ("phase", "reason", "detail", "message"):
                val = str(r.get(k) or "")
                assert "独立 SI" not in val
                assert "正文未请求" not in val

        # Contrast: true standalone DOI_ONLY job remains is_standalone_si=True
        standalone_job = {
            "id": "standalone-contrast",
            "kind": "si_acquisition",
            "status": "NEEDS_REVIEW",
            "parameters": {"requests": [{"doi": "10.1000/standalone-only"}]},
            "result": {"needs_review": True, "items": []},
        }
        assert is_bound_paper_ids_si_job(standalone_job) is False
        det_sa = tp.job_details(standalone_job)
        assert det_sa["is_bound_paper_ids"] is False
        assert det_sa["is_standalone_si"] is True
        assert "独立 SI" in (det_sa["needs_review_notice"] or "")
