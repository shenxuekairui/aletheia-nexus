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
