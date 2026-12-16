from copy import deepcopy
from pathlib import Path

from aletheia_nexus.workbench.task_view import (
    attachment_rows,
    task_cost_text,
    task_costs,
    task_counts,
    task_lineage,
    task_rows,
    task_stage_text,
)


def test_independent_si_rows_show_si_outcome_and_doi_without_fabricating_article():
    paper = {
        "doi": "10.1000/si",
        "status": "PARTIAL",
        "main_status": "NOT_REQUESTED",
        "si_directory": "/library/SI/independent/one",
        "items": [{"status": "SAVED"}, {"status": "INTERACTION_REQUIRED"}],
    }
    for payload in [
        {"result": {"items": [paper]}},
        {"records": [{"item_id": paper["doi"], "status": "PARTIAL", "result": paper}]},
    ]:
        job = {"kind": "si_acquisition", **payload}
        before = deepcopy(job)
        row = task_rows(job)[0]
        assert row["status"] == row["si_status"] == "PARTIAL"
        assert row["document_role"] == "SUPPLEMENT" and row["title"] == paper["doi"]
        assert row["folder"] == paper["si_directory"]
        assert "1 份附件" in row["reason"] and "正文未请求" in row["reason"]
        assert job == before

    # A failed extra source is not a failed file. All three entry points must
    # tell the same story and preserve the strict receipt for inspection.
    notice = "所选附件已核验，部分来源未核完。"
    selected = {
        **paper,
        "items": [{"status": "SAVED", "role": "SUPPLEMENT", "path": "a.csv"}],
        "errors": [{"status": "PAGE_FAILED"}],
        "inventory_persisted": True,
        "inventory": {
            "delivery": {
                "status": "COMPLETED",
                "all_selected_candidates_delivered": True,
            },
            "discovery": {
                "status": "INCOMPLETE",
                "issues": [{"reason": "SOURCE_ERRORS"}],
            },
            "entries": [{"role": "SUPPLEMENT", "delivery": {"status": "SAVED"}}],
        },
        "delivery_status": "VERIFIED",
        "discovery_status": "INCOMPLETE",
        "task_status": "COMPLETED",
        "coverage_notice": notice,
        "needs_network": True,
    }
    for kind, data, main in [
        ("si_acquisition", selected, "COMPLETED"),
        ("si_acquisition", {**selected, "paper_id": "paper_1"}, "COMPLETED"),
        (
            "acquisition",
            {
                "status": "VERIFIED",
                "si_status": "PARTIAL",
                "si_task_status": "COMPLETED",
                "supplements": selected,
            },
            "VERIFIED",
        ),
    ]:
        job = {"kind": kind, "result": {"items": [data]}}
        before = deepcopy(job)
        row = task_rows(job)[0]
        assert row["status"] == main and row["si_status"] == "COMPLETED"
        assert (
            notice in row["reason"]
            and not row["errors"]
            and not row.get("needs_network")
        )
        if data.get("paper_id"):
            assert "未重下正文" in row["reason"] and "正文未请求" not in row["reason"]
        assert attachment_rows(job)[-1]["status"] == "DISCOVERY_INCOMPLETE"
        assert job == before
    for adverse in [
        {"items": paper["items"]},
        {"inventory_persisted": False},
        {"needs_review": True},
        {"truncated": True},
        {"conflict_count": 1},
    ]:
        job = {"kind": "si_acquisition", "result": {"items": [{**selected, **adverse}]}}
        assert task_rows(job)[0]["si_status"] != "COMPLETED"


def test_oversized_si_has_dedicated_visible_file_status_and_size_reason():
    job = {
        "kind": "si_acquisition",
        "result": {
            "items": [
                {
                    "doi": "10.1000/si",
                    "status": "SKIPPED_TOO_LARGE",
                    "items": [
                        {
                            "status": "SKIPPED_TOO_LARGE",
                            "role": "SUPPLEMENT",
                            "label": "large.zip",
                            "size_bytes": 193367083,
                            "limit_bytes": 104857600,
                        }
                    ],
                }
            ]
        },
    }
    original = deepcopy(job)
    assert "1 份文件过大" in task_rows(job)[0]["reason"]
    row = attachment_rows(job)[0]
    assert row["status"] == "SKIPPED_TOO_LARGE" and row["filename"] == "large.zip"
    assert "193,367,083" in row["reason"] and "104,857,600" in row["reason"]
    assert task_counts(task_rows(job))["skipped"] == 1
    assert job == original


def test_clean_si_absence_is_visible_and_is_neither_failure_nor_pending():
    from aletheia_nexus.workbench.labels import status_label

    job = {
        "kind": "si_acquisition",
        "result": {
            "items": [{"doi": "10.1000/no-si", "status": "SI_NOT_FOUND", "items": []}]
        },
    }
    row = task_rows(job)[0]
    counts = task_counts([row])
    assert status_label(row["status"]) == "未发现 SI"
    assert "未发现 SI" in row["reason"]
    assert counts["not_found"] == 1 and counts["failed"] == counts["pending"] == 0


def test_title_presentation_flattens_scientific_markup_without_changing_source():
    item = {"status": "EXHAUSTED", "title": "Growth of TiO<sub>2</sub> &amp; x < y"}
    job = {"kind": "acquisition", "result": {"items": [item]}}
    original = deepcopy(job)
    assert task_rows(job)[0]["title"] == "Growth of TiO2 & x < y"
    assert job == original


def test_legacy_verified_row_does_not_repeat_old_main_failure_advice(tmp_path):
    import json

    item = {
        "status": "VERIFIED",
        "main_status": "VERIFIED",
        "si_status": "FAILED",
        "reason": "仍未取得正文；请只重试这篇论文。",
        "diagnostics": [{"reason_code": "NativePdfViewerPlaceholder: old candidate"}],
        "postprocess": {"status": "PARTIAL", "parsing": {"status": "PARTIAL"}},
    }
    job = {"kind": "acquisition", "result": {"items": [item]}}
    path = tmp_path / "legacy-task.json"
    path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    before = path.read_bytes()
    snapshot = deepcopy(job)
    row = task_rows(job)[0]
    assert row["status"] == "VERIFIED" and row["si_status"] == "FAILED"
    assert "正文已取得并通过来源身份核验" in row["reason"]
    assert "后续处理：部分完成" in row["reason"]
    assert "仍未取得正文" not in row["reason"] and "重试这篇" not in row["reason"]
    assert job == snapshot and path.read_bytes() == before


def test_real_si_page_failures_explain_access_and_identity_separately():
    rows = attachment_rows(
        {
            "result": {
                "items": [
                    {
                        "request": {"doi": "10.9999/a"},
                        "supplements": {
                            "errors": [
                                {
                                    "status": "PAGE_FAILED",
                                    "error": "AcquisitionAccessBlockedError",
                                    "page": "https://doi.org/10.9999/a",
                                }
                            ]
                        },
                    },
                    {
                        "request": {"doi": "10.9999/b"},
                        "supplements": {
                            "errors": [
                                {
                                    "status": "IDENTITY_NOT_CONFIRMED",
                                    "page": "https://publisher.example/article",
                                }
                            ]
                        },
                    },
                ]
            }
        }
    )
    assert "拒绝当前访问" in rows[0]["reason"] and rows[0]["reason"].startswith(
        "doi.org："
    )
    assert "未能确认属于当前论文" in rows[1]["reason"]


def test_realistic_acquisition_failure_and_independent_si_are_readable():
    receipt = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "a",
                    "request": {"title": "论文甲"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "PARTIAL",
                    "reason": "正文已验证；SI仍有未完成项",
                    "source": "nature.com",
                    "attempts": 1,
                    "folder": "D:/文库",
                    "supplements": {
                        "truncated": True,
                        "items": [
                            {
                                "path": "D:/文库/SI/a.pdf",
                                "role": "SUPPLEMENT",
                                "status": "SAVED",
                            }
                        ],
                    },
                },
                {
                    "id": "b",
                    "request": {"doi": "10.1000/test"},
                    "status": "EXHAUSTED",
                    "si_status": "NOT_ATTEMPTED",
                    "reason": "所有可用路线已尝试，请核对机构权限。",
                    "attempts": 3,
                },
                {"id": "c", "request": {"title": "论文丙"}, "status": "AUTH_REQUIRED"},
                {"id": "d", "status": "SKIPPED"},
                {"id": "e", "status": "BROWSER_UNAVAILABLE"},
            ]
        },
    }
    unchanged = deepcopy(receipt)
    rows = task_rows(receipt)
    counts = task_counts(rows)
    assert counts == {
        "total": 5,
        "success": 1,
        "failed": 2,
        "interaction": 1,
        "partial": 0,
        "skipped": 1,
        "not_found": 0,
        "pending": 0,
    }
    assert rows[0]["status"] == "VERIFIED" and rows[0]["si_status"] == "PARTIAL"
    assert rows[1]["reason"].startswith("所有可用路线")
    attachments = attachment_rows(receipt)
    assert attachments[-1]["status"] == "PARTIAL"
    assert "数量限制" in attachments[-1]["reason"]
    assert receipt == unchanged


def test_cancelled_research_keeps_delivered_results_pending_items_and_usage():
    job = {
        "kind": "research",
        "status": "CANCELLED",
        "result": {
            "native_runs": [
                {
                    "items": [
                        {"id": "a", "status": "COMPLETED"},
                        {"id": "b", "status": "PENDING"},
                    ],
                    "usage": {
                        "http_attempts": 1,
                        "estimated_cost": 0.01,
                        "currency": "CNY",
                        "unknown_usage_calls": 0,
                    },
                }
            ]
        },
    }
    assert task_counts(task_rows(job))["pending"] == 1
    assert task_costs(job)[0]["calls"] == 1
    assert task_costs(job)[0]["known_cost"] == 0.01
    assert "预计费用 0.01 CNY" in task_cost_text(task_costs(job)[0])


def test_unknown_billing_retains_reservation_and_does_not_report_zero_as_known():
    job = {
        "kind": "import",
        "result": {
            "translation": {
                "options": {"model": {"currency": "CNY"}},
                "calls": [
                    {"status": "timeout", "estimated_cost": None, "reserved_cost": 0.2}
                ],
            }
        },
    }
    cost = task_costs(job)[0]
    assert cost["unknown_calls"] == 1 and cost["reserved_cost"] == 0.2
    assert cost["known_cost"] is None
    display = task_cost_text(cost)
    assert "费用待核对" in display and "预留 0.2 CNY" in display
    assert "预计费用 0" not in display


def test_planning_ledger_survives_failure_and_observed_zero_is_explicit():
    job = {"result": None, "planning_calls": [], "planning_usage": {"http_attempts": 0}}
    assert task_costs(job)[0]["calls"] == 0
    job["planning_calls"] = [{"estimated_cost": None, "reserved_cost": 0.13}]
    row = task_costs(job)[0]
    assert row["label"] == "自然语言规划" and row["known_cost"] is None
    assert row["unknown_calls"] == 1 and row["reserved_cost"] == 0.13


def test_rolled_back_rename_does_not_reuse_the_preflight_ready_state():
    job = {
        "kind": "rename",
        "status": "FAILED",
        "result": {
            "status": "ROLLED_BACK",
            "preview": {
                "items": [
                    {
                        "id": "a",
                        "title": "论文",
                        "status": "READY",
                        "new_path": "D:/文库/new.pdf",
                    }
                ]
            },
        },
    }
    assert task_rows(job)[0]["status"] == "ROLLED_BACK"


def test_skipped_preflight_keeps_old_path_and_is_not_claimed_successful():
    job = {
        "kind": "rename",
        "status": "COMPLETED",
        "result": {
            "status": "COMPLETED",
            "preview": {
                "items": [
                    {
                        "id": "a",
                        "status": "SKIP",
                        "old_path": "D:/old/paper.pdf",
                        "new_path": "D:/new/paper.pdf",
                        "errors": ["missing Chinese translation"],
                    }
                ]
            },
        },
    }
    row = task_rows(job)[0]
    assert row["status"] == "SKIPPED" and Path(row["folder"]) == Path("D:/old")
    assert task_counts([row])["success"] == 0


def test_reused_verified_main_and_reference_only_attachments_are_surfaced():
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "result": {
            "items": [
                {
                    "id": "p1",
                    "request": {"doi": "10.1000/reused-paper", "title": "Cached Paper"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "SI_NOT_FOUND",
                    "reused": True,
                    "supplements": {
                        "items": [
                            {
                                "label": "external_links.zip",
                                "role": "SUPPLEMENT",
                                "status": "REFERENCE_ONLY",
                            }
                        ]
                    },
                },
                {
                    "id": "p2",
                    "request": {"doi": "10.1000/fresh-paper", "title": "Fresh Paper"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "NOT_REQUESTED",
                    "reused": False,
                },
            ]
        },
    }
    rows = task_rows(job)
    assert rows[0]["reused"] is True
    assert "复用已验证正文" in rows[0]["reason"]
    assert rows[1]["reused"] is False
    assert "正文已取得并通过来源身份核验" in rows[1]["reason"]
    assert "复用已验证正文" not in rows[1]["reason"]

    atts = attachment_rows(job)
    assert len(atts) == 1
    assert atts[0]["status"] == "REFERENCE_ONLY"
    assert "外部材料链接说明" in atts[0]["reason"]

    indep_si_job = {
        "kind": "si_acquisition",
        "result": {
            "items": [
                {
                    "doi": "10.1000/si-ref",
                    "status": "SI_NOT_FOUND",
                    "main_status": "NOT_REQUESTED",
                    "items": [{"status": "REFERENCE_ONLY", "label": "links.zip"}],
                }
            ]
        },
    }
    indep_row = task_rows(indep_si_job)[0]
    assert "仅外部链接说明" in indep_row["reason"]


def test_task_rows_isolates_reused_labels_and_exposes_translation_diagnostics():
    trans_job = {
        "kind": "translation",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "paper_1",
                    "paper_id": "paper_1",
                    "title": "Oxidation of Fe",
                    "status": "CACHED",
                    "new_title_zh": "铁的氧化",
                    "previous_title_zh": "",
                },
                {
                    "id": "paper_2",
                    "paper_id": "paper_2",
                    "title": "TiO2",
                    "status": "FAILED",
                    "error": "untranslated_title_output",
                    "detail": "模型返回结果未包含有效中文译名，建议人工核对填写。",
                    "formula_hint": True,
                },
            ]
        },
    }
    rows = task_rows(trans_job)
    assert rows[0]["status_dimension"] == "parse"
    assert rows[0]["reused"] is True
    assert rows[0]["reused_label"] == "命中标题缓存"
    assert "复用已验证正文" not in rows[0]["reused_label"]
    assert rows[1]["status"] == "FAILED"
    assert rows[1]["errors"][0]["code"] == "untranslated_title_output"
    assert rows[1]["paper_id"] == "paper_2"


def test_partial_parse_row_summarizes_page_extraction_errors_in_reason():
    parse_job = {
        "kind": "parse",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "paper_1",
                    "paper_id": "paper_1",
                    "title": "Damaged Page Paper",
                    "status": "PARTIAL",
                    "quality": {
                        "page_coverage": {"parsed": 9, "total": 10, "ratio": 0.9},
                        "text_characters": 200,
                        "manual_review_required": True,
                    },
                    "warnings": [],
                    "errors": [
                        {
                            "code": "PAGE_EXTRACTION_FAILED",
                            "page": 4,
                            "detail": "page 4: ValueError: broken stream",
                        }
                    ],
                }
            ]
        },
    }
    row = task_rows(parse_job)[0]
    assert "处理 9/10 页" in row["reason"]
    assert "200 字" in row["reason"]
    assert "第 4 页提取失败" in row["reason"]


def test_legacy_receipt_without_browser_connection_sanitizes_raw_reason_and_errors():
    import json

    job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "legacy-1",
                    "request": {"doi": "10.1000/legacy-1", "title": "Legacy Paper 1"},
                    "status": "FAILED",
                    "main_status": "FAILED",
                    "reason": (
                        "原始 SDK 消息 ws://127.0.0.1:1234/devtools/browser/private-uuid "
                        "PrivateInternalSDKClass https://pub.test/a?token=private-secret"
                    ),
                },
                {
                    "id": "legacy-2",
                    "request": {"doi": "10.1000/legacy-2", "title": "Legacy Paper 2"},
                    "status": "BROWSER_UNAVAILABLE",
                    "main_status": "BROWSER_UNAVAILABLE",
                    "reason": "PrivateInternalSDKClass: connect_over_cdp failed ws://127.0.0.1:9222/devtools/browser/11111111-2222-3333-4444-555555555555",
                    "errors": [
                        "原始错误 ws://127.0.0.1:9222/devtools/browser/private-uuid token=private-secret"
                    ],
                },
            ]
        },
    }
    rows = task_rows(job)
    blob = json.dumps(rows, ensure_ascii=False)
    for forbidden in (
        "ws://",
        "https://",
        "http://",
        "/devtools/",
        "private-uuid",
        "private-secret",
        "PrivateInternalSDKClass",
        "11111111-2222-3333-4444-555555555555",
        "token=",
    ):
        assert forbidden not in blob, f"Leaked {forbidden!r} into ordinary rows"
    assert "浏览器连接未完成" in rows[0]["reason"]
    assert (
        "机构浏览器不可用" in rows[1]["reason"]
        or "浏览器连接未完成" in rows[1]["reason"]
    )


def test_historical_connection_diagnostic_on_recovered_paper_is_not_current_error_and_coexisting_errors_preserved():
    import json

    from aletheia_nexus.workbench.task_view import browser_connection_summaries

    conn_diag = {
        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
        "code": "browser_cdp_attach_timeout",
        "stage": "cdp_attach",
        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid PrivateInternalSDKClass",
    }
    job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                # Case A: Recovered paper (VERIFIED + COMPLETED) with historical connection diagnostic
                {
                    "id": "recovered",
                    "request": {"doi": "10.1000/recovered", "title": "Recovered Paper"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "browser_connection": dict(conn_diag),
                    "supplements": {"diagnostics": [dict(conn_diag)]},
                },
                # Case B: Active main BROWSER_UNAVAILABLE + another co-existing real error
                {
                    "id": "main-multi",
                    "request": {
                        "doi": "10.1000/main-multi",
                        "title": "Main Multi Error",
                    },
                    "status": "BROWSER_UNAVAILABLE",
                    "main_status": "BROWSER_UNAVAILABLE",
                    "si_status": "NOT_ATTEMPTED",
                    "browser_connection": dict(conn_diag),
                    "errors": [
                        {
                            "code": "browser_cdp_attach_timeout",
                            "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid",
                        },
                        {"code": "AcquisitionAccessBlockedError"},
                    ],
                },
                # Case C: Main VERIFIED, SI FAILED with SI connection diag + SI access error
                {
                    "id": "si-multi",
                    "request": {"doi": "10.1000/si-multi", "title": "SI Multi Error"},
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
    rows = task_rows(job)
    assert (
        browser_connection_summaries(
            {
                "kind": "acquisition",
                "status": "COMPLETED",
                "result": {"items": [job["result"]["items"][0]]},
            }
        )
        == []
    )

    # Case A: recovered paper has NO current errors, only safe historical notes
    assert rows[0]["errors"] == []
    assert len(rows[0]["historical_notes"]) >= 1
    assert any("浏览器连接超时" in n["detail"] for n in rows[0]["historical_notes"])

    # Case B: both connection timeout AND co-existing AcquisitionAccessBlockedError preserved
    codes_b = [e["code"] for e in rows[1]["errors"]]
    assert "browser_cdp_attach_timeout" in codes_b
    assert "AcquisitionAccessBlockedError" in codes_b

    # Case C: SI connection timeout tagged stage="si" AND SI access error both preserved
    codes_c = [(e["code"], e.get("stage")) for e in rows[2]["errors"]]
    assert ("browser_cdp_attach_timeout", "si") in codes_c
    assert ("AcquisitionAccessBlockedError", "si") in codes_c

    # Zero raw leaks across all rows and historical notes
    blob = json.dumps(rows, ensure_ascii=False)
    for forbidden in ("ws://", "private-uuid", "PrivateInternalSDKClass", "/devtools/"):
        assert forbidden not in blob


def test_main_historical_timeout_not_misattributed_to_si_access_failure():
    import json

    from aletheia_nexus.workbench.task_view import browser_connection_summaries

    main_timeout = {
        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
        "code": "browser_cdp_attach_timeout",
        "stage": "cdp_attach",
        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid PrivateInternalSDKClass",
    }
    job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "main-ok-si-blocked",
                    "request": {
                        "doi": "10.1000/si-blocked",
                        "title": "Main OK SI Blocked",
                    },
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    # Historical main-stage browser connection timeout ONLY; NO SI connection diagnostic
                    "browser_connection": dict(main_timeout),
                    "supplements": {
                        "errors": [{"code": "AcquisitionAccessBlockedError"}],
                    },
                }
            ]
        },
    }

    # Must NOT create a bogus SI browser connection recovery card
    assert browser_connection_summaries(job) == []

    row = task_rows(job)[0]
    assert "正文已取得并通过来源身份核验" in row["reason"]
    assert "SI 浏览器连接未完成" not in row["reason"]
    assert "拒绝当前访问" in row["reason"]

    # Current errors must contain ONLY the actual SI access-blocked error, never main timeout
    assert [(e["code"], e.get("stage")) for e in row["errors"]] == [
        ("AcquisitionAccessBlockedError", "si")
    ]
    # Main-stage timeout must be preserved as a main-stage historical note
    assert len(row["historical_notes"]) == 1
    assert row["historical_notes"][0]["code"] == "browser_cdp_attach_timeout"
    assert row["historical_notes"][0]["stage"] == "main"
    assert "正文阶段" in row["historical_notes"][0]["detail"]

    blob = json.dumps(row, ensure_ascii=False)
    for forbidden in ("ws://", "private-uuid", "PrivateInternalSDKClass", "/devtools/"):
        assert forbidden not in blob


def test_same_connection_code_in_main_history_and_active_si_preserves_both():
    import json

    timeout_diag = {
        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
        "code": "browser_cdp_attach_timeout",
        "stage": "cdp_attach",
        "message": "ws://127.0.0.1:1234/devtools/browser/private-uuid PrivateInternalSDKClass",
    }
    job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "same-code-two-stages",
                    "request": {
                        "doi": "10.1000/same-code",
                        "title": "Same Code Across Stages",
                    },
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                    "browser_connection": dict(timeout_diag),
                    "supplements": {
                        "diagnostics": [dict(timeout_diag)],
                        "errors": [{"code": "AcquisitionAccessBlockedError"}],
                    },
                }
            ]
        },
    }
    row = task_rows(job)[0]

    # Active SI errors keep SI timeout AND co-existing SI access error
    err_pairs = [(e["code"], e.get("stage")) for e in row["errors"]]
    assert ("browser_cdp_attach_timeout", "si") in err_pairs
    assert ("AcquisitionAccessBlockedError", "si") in err_pairs

    # Main historical timeout with the SAME code must NOT be dropped by cross-stage dedup
    hist_pairs = [(n["code"], n.get("stage")) for n in row["historical_notes"]]
    assert ("browser_cdp_attach_timeout", "main") in hist_pairs
    assert any("正文阶段" in n["detail"] for n in row["historical_notes"])

    blob = json.dumps(row, ensure_ascii=False)
    for forbidden in ("ws://", "private-uuid", "PrivateInternalSDKClass", "/devtools/"):
        assert forbidden not in blob


def test_task_lineage_and_non_terminal_stage_text():
    child_job = {
        "id": "child-1",
        "kind": "acquisition",
        "status": "PAUSED",
        "resume_of": "parent-1",
        "parameters": {
            "lineage_root_id": "root-0",
            "recovery_scope": "si_only",
            "checkpoint_source": "D:/ws/acquisition/checkpoints/parent-1.checkpoint.json",
        },
    }
    lin = task_lineage(child_job)
    assert lin["has_lineage"] is True
    assert lin["resume_of"] == "parent-1"
    assert lin["lineage_root_id"] == "root-0"
    assert lin["recovery_scope"] == "si_only"
    assert lin["recovery_scope_label"] == "仅补取 SI"
    assert lin["checkpoint_source"].endswith("parent-1.checkpoint.json")

    assert task_stage_text(child_job) == "已暂停"
    assert task_stage_text({"kind": "acquisition", "status": "CANCELLED"}) == "已取消"
    assert task_stage_text({"kind": "acquisition", "status": "QUEUED"}) == "待执行"

    plain = task_lineage({"id": "plain-1", "kind": "acquisition", "status": "RUNNING"})
    assert plain["has_lineage"] is False
    assert plain["resume_of"] is None


def test_attachment_rows_never_label_zero_delivery_failure_as_partial_and_surface_persistence_incomplete():
    # 1. Zero-delivery FAILED / CANCELLED / INTERACTION_REQUIRED with errors/truncated MUST NOT become PARTIAL
    for si_status in ("FAILED", "CANCELLED", "INTERACTION_REQUIRED"):
        job = {
            "kind": "acquisition",
            "status": si_status,
            "result": {
                "items": [
                    {
                        "id": "p0",
                        "request": {
                            "doi": "10.1000/zero-del",
                            "title": "Zero Delivery",
                        },
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": si_status,
                        "supplements": {
                            "status": si_status,
                            "items": [],
                            "truncated": True,
                            "errors": [{"status": si_status}],
                        },
                    }
                ]
            },
        }
        atts = attachment_rows(job)
        assert len(atts) == 1
        assert atts[0]["status"] == si_status
        assert atts[0]["status"] != "PARTIAL"

    # 2. PERSISTENCE_INCOMPLETE projects clear coverage status and reason
    pers_job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "p-pers",
                    "request": {
                        "doi": "10.1000/pers-inc",
                        "title": "Persistence Incomplete",
                    },
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "PERSISTENCE_INCOMPLETE",
                    "supplements": {
                        "status": "PERSISTENCE_INCOMPLETE",
                        "inventory_persisted": False,
                        "items": [
                            {
                                "status": "SAVED",
                                "label": "SI-01.csv",
                                "role": "SUPPLEMENT",
                                "path": "SI-01.csv",
                            }
                        ],
                        "inventory": {
                            "counts": {"unique_delivered_files": 1},
                            "delivery": {"status": "COMPLETED", "persisted": False},
                            "entries": [],
                        },
                    },
                }
            ]
        },
    }
    pers_atts = attachment_rows(pers_job)
    cov = pers_atts[-1]
    assert cov["status"] == "PERSISTENCE_INCOMPLETE"
    assert "持久化未完成" in cov["reason"]
    assert "1 份" in cov["reason"]

    # 3. Real partial delivery (1 saved + FILE_LIMIT) projects PARTIAL coverage
    partial_job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "p-part",
                    "request": {"doi": "10.1000/real-part", "title": "Real Partial"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "PARTIAL",
                    "supplements": {
                        "status": "PARTIAL",
                        "truncated": True,
                        "items": [
                            {
                                "status": "SAVED",
                                "label": "SI-01.csv",
                                "role": "SUPPLEMENT",
                                "path": "SI-01.csv",
                            }
                        ],
                        "inventory": {
                            "counts": {"unique_delivered_files": 1},
                            "delivery": {"status": "PARTIAL"},
                            "entries": [
                                {"id": "e1", "delivery": {"status": "SAVED"}},
                                {
                                    "id": "e2",
                                    "delivery": {
                                        "status": "NOT_ATTEMPTED",
                                        "reason": "FILE_LIMIT",
                                    },
                                },
                            ],
                        },
                    },
                }
            ]
        },
    }
    part_atts = attachment_rows(partial_job)
    assert part_atts[-1]["status"] == "PARTIAL"

    # task_rows & task_counts never count PERSISTENCE_INCOMPLETE or NEEDS_REVIEW as success
    rows = task_rows(
        {
            "kind": "si_acquisition",
            "status": "PARTIAL",
            "result": {
                "items": [
                    {"id": "a", "doi": "10.1000/a", "status": "PERSISTENCE_INCOMPLETE"},
                    {"id": "b", "doi": "10.1000/b", "status": "NEEDS_REVIEW"},
                ]
            },
        }
    )
    assert [r["status"] for r in rows] == ["PERSISTENCE_INCOMPLETE", "NEEDS_REVIEW"]
    counts = task_counts(rows)
    assert counts["success"] == 0


def test_jobs_run_never_coerces_persistence_incomplete_or_needs_review_to_completed(
    tmp_path,
):
    from an_testkit.workbench import wait_job, workbench_app_context

    with workbench_app_context(tmp_path) as app_ctx:
        jobs = app_ctx.raw_context.jobs
        j1 = jobs.submit(
            "si_acquisition",
            "Single persistence incomplete",
            [{"doi": "10.1000/p"}],
            lambda _t: {"status": "PERSISTENCE_INCOMPLETE", "items": []},
        )
        r1 = wait_job(jobs, j1["id"])
        assert r1["status"] == "PARTIAL"

        j2 = jobs.submit(
            "acquisition",
            "Single needs review",
            [{"doi": "10.1000/nr"}],
            lambda _t: {"status": "NEEDS_REVIEW", "items": []},
        )
        r2 = wait_job(jobs, j2["id"])
        assert r2["status"] == "FAILED"

        j3 = jobs.submit(
            "acquisition",
            "Record persistence incomplete",
            [{"doi": "10.1000/rec-pi"}],
            lambda task: (
                task.record("10.1000/rec-pi", "PERSISTENCE_INCOMPLETE"),
                {"status": "COMPLETED", "items": []},
            )[1],
        )
        r3 = wait_job(jobs, j3["id"])
        assert r3["status"] == "PARTIAL"


def test_m2_task_view_resolved_vs_historical_paths_scope_label_and_si_acquisition(
    tmp_path,
):
    import json
    from pathlib import Path

    from aletheia_nexus.workbench.task_view import (
        _RECOVERY_SCOPE_LABELS,
        attachment_rows,
        browser_connection_summaries,
        task_rows,
    )

    assert _RECOVERY_SCOPE_LABELS["inventory_repair"] == "仅重建本地 SI 清单"

    # 1. Relocated/resolved attachment path vs historical_path & missing resolved_path=None
    hist_moved = tmp_path / "old_dir" / "Moved__SI-01.csv"
    resolved_file = tmp_path / "new_dir" / "Moved__SI-01.csv"
    resolved_file.parent.mkdir(parents=True, exist_ok=True)
    resolved_file.write_text("k,v\nok,1\n", encoding="utf-8")
    receipt_file = tmp_path / "Moved__SI-01.csv.attachment.json"
    receipt_orig = {
        "schema": "aletheia-nexus/attachment-record/v1",
        "path": str(hist_moved),
        "role": "SUPPLEMENT",
    }
    receipt_file.write_text(json.dumps(receipt_orig), encoding="utf-8")

    missing_hist = tmp_path / "gone_dir" / "Missing__SI-02.csv"

    job = {
        "kind": "si_acquisition",
        "status": "PARTIAL",
        "result": {
            "items": [
                {
                    "id": "10.1000/path-proj",
                    "doi": "10.1000/path-proj",
                    "status": "COMPLETED",
                    "items": [
                        {
                            "status": "SAVED",
                            "label": "Moved SI",
                            "role": "SUPPLEMENT",
                            "path": str(hist_moved),
                            "resolved_path": str(resolved_file),
                            "historical_path": str(hist_moved),
                            "source_record": str(receipt_file),
                        },
                        {
                            "status": "SAVED",
                            "label": "Missing SI",
                            "role": "SUPPLEMENT",
                            "path": str(missing_hist),
                        },
                    ],
                },
                {
                    "id": "10.1000/si-nr",
                    "doi": "10.1000/si-nr",
                    "status": "NEEDS_REVIEW",
                    "inventory_rebuilt": True,
                    "needs_network": False,
                    "reused_count": 2,
                },
                {
                    "id": "10.1000/si-conn",
                    "doi": "10.1000/si-conn",
                    "status": "BROWSER_UNAVAILABLE",
                    "browser_connection": {
                        "schema": "aletheia-nexus/browser-connection-diagnostic/v1",
                        "code": "browser_cdp_attach_timeout",
                        "timeout_seconds": 5,
                    },
                },
            ]
        },
    }

    atts = attachment_rows(job)
    moved_row = next(a for a in atts if a["filename"] == "Moved SI")
    assert moved_row["resolved_path"] == str(resolved_file)
    assert moved_row["historical_path"] == str(hist_moved)
    assert moved_row["path"] == str(resolved_file)
    # Receipt file on disk must never be mutated by task_view projection
    assert json.loads(Path(receipt_file).read_text(encoding="utf-8")) == receipt_orig

    missing_row = next(a for a in atts if a["filename"] == "Missing SI")
    assert missing_row["resolved_path"] is None
    assert missing_row["historical_path"] == str(missing_hist)

    # 2. si_acquisition NEEDS_REVIEW wording & recovery metrics in task_rows
    rows = task_rows(job)
    nr_row = next(r for r in rows if r["id"] == "10.1000/si-nr")
    assert "正文依据发生变化" not in nr_row["reason"]
    assert nr_row["inventory_rebuilt"] is True
    assert nr_row["needs_network"] is False
    assert nr_row["reused_count"] == 2

    # 3. browser_connection_summaries includes si_acquisition jobs
    summaries = browser_connection_summaries(job)
    assert len(summaries) == 1
    assert summaries[0]["code"] == "browser_cdp_attach_timeout"


def test_m2_task_view_standalone_rebuilt_completed_and_malformed_task_rows(tmp_path):
    from aletheia_nexus.workbench.task_view import attachment_rows, task_rows

    # 1. Standalone SI locally rebuilt COMPLETED (needs_network=False) must NOT fabricate a PARTIAL coverage row
    si_file = tmp_path / "rebuilt.csv"
    si_file.write_text("a,b\n1,2\n", encoding="utf-8")
    rebuilt_ok_job = {
        "kind": "si_acquisition",
        "status": "COMPLETED",
        "result": {
            "items": [
                {
                    "id": "10.1000/rebuilt-ok",
                    "doi": "10.1000/rebuilt-ok",
                    "status": "COMPLETED",
                    "inventory_rebuilt": True,
                    "needs_network": False,
                    "reused_count": 1,
                    "saved_count": 0,
                    "items": [
                        {
                            "status": "REUSED",
                            "label": "SI-01",
                            "role": "SUPPLEMENT",
                            "path": str(si_file),
                            "resolved_path": str(si_file),
                            "historical_path": str(si_file),
                        }
                    ],
                }
            ]
        },
    }
    atts = attachment_rows(rebuilt_ok_job)
    assert len(atts) == 1
    assert atts[0]["status"] == "REUSED"

    # 2. Malformed types across records / native / items / request / document never crash task_rows
    malformed_jobs = [
        {
            "kind": "acquisition",
            "status": "FAILED",
            "parameters": "bad-params",
            "records": "bad-records",
            "result": "bad-result",
        },
        {
            "kind": "acquisition",
            "status": "PARTIAL",
            "records": [{"item_id": "k1", "native": "bad-native"}, "bad-event"],
            "result": None,
        },
        {
            "kind": "si_acquisition",
            "status": "PARTIAL",
            "result": {
                "items": [
                    "bad-item",
                    {
                        "id": "10.1000/malformed-si",
                        "doi": "10.1000/malformed-si",
                        "status": "FAILED",
                        "result": "bad-nested",
                        "request": "bad-request",
                        "document": "bad-document",
                        "items": "bad-items-list",
                    },
                ]
            },
        },
    ]
    for bad_job in malformed_jobs:
        rows = task_rows(bad_job)
        assert isinstance(rows, list)


def test_m2_attachment_rows_resolves_across_library_rename_and_safe_without_library(
    tmp_path, monkeypatch
):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from an_testkit.workbench import acquisition_sidecar_path, write_pdf

    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.supplements import acquire_supplements
    from aletheia_nexus.workbench.task_view import attachment_rows

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    lib = LibraryService(tmp_path / "library")
    req = PaperRequest(
        doi="10.1000/flow9-rename", title="Flow Nine Title", folder="旧分类"
    )
    pdf_dir = lib.root / "旧分类"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    main_pdf = pdf_dir / "flow9_main.pdf"
    write_pdf(main_pdf, "Flow 9 main article content")
    sc = acquisition_sidecar_path(main_pdf)
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {
                    "title": req.title,
                    "doi": req.doi,
                    "article_id": f"doi:{req.doi}",
                    "year": "2024",
                },
                "retrieval": {
                    "sha256": sha256_file(main_pdf),
                    "final_url": "https://www.nature.com/articles/flow9",
                },
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
            }
        ),
        encoding="utf-8",
    )
    lib.scan()

    html = (
        f'<meta name="citation_doi" content="{req.doi}">'
        '<a href="/files/si_flow9.csv">Supplementary Data 1</a>'
    )

    def page_fetch(*_a, **_k):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/flow9",
            redirects=(),
            body_truncated=False,
        )

    def file_fetch(url, output_dir, **_k):
        part = Path(output_dir) / ".si_flow9.csv.part"
        part.write_text("col,val\nflow9,1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=part,
            sha256=sha256_file(part),
            final_url=url,
            content_type="text/csv",
        )

    si_res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=["https://www.nature.com/articles/flow9"],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert si_res["status"] == "COMPLETED"
    old_si_path = str(si_res["items"][0]["path"])
    old_inv_snapshot = json.loads(
        Path(si_res["inventory_path"]).read_text(encoding="utf-8")
    )

    # Historical job snapshot retaining pre-rename paths
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "result": {
            "items": [
                {
                    "id": req.batch_key,
                    "request": {"doi": req.doi, "title": req.title, "folder": "旧分类"},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "pdf": str(main_pdf),
                    "supplements": {
                        "status": "COMPLETED",
                        "inventory": old_inv_snapshot,
                        "items": [],
                    },
                }
            ]
        },
    }

    # Execute legitimate rename moving main PDF & SI attachments to 新分类
    paper_id = lib.scan()["items"][0]["id"]
    rename_preview = lib.preview_rename(
        [paper_id], "{year}_{title_original}", folder="新分类"
    )
    lib.execute_rename(rename_preview)
    assert not Path(old_si_path).exists()

    # 1. Backward compatible without library: resolved_path is None, historical_path preserved
    atts_no_lib = attachment_rows(job)
    assert len(atts_no_lib) == 1
    assert atts_no_lib[0]["resolved_path"] is None
    assert atts_no_lib[0]["historical_path"] == old_si_path

    # 2. With library: resolved_path & path point to relocated file while historical_path keeps old path
    atts_with_lib = attachment_rows(job, library=lib)
    assert len(atts_with_lib) == 1
    row = atts_with_lib[0]
    assert row["resolved_path"] is not None
    assert row["resolved_path"] != old_si_path
    assert Path(row["resolved_path"]).is_file()
    assert row["path"] == row["resolved_path"]
    assert row["historical_path"] == old_si_path
    assert old_inv_snapshot["entries"][0]["delivery"]["path"] == old_si_path

    # 3. Broken library.scan() never crashes attachment_rows
    class BrokenLibrary:
        def scan(self):
            raise RuntimeError("corrupt index")

    atts_broken = attachment_rows(job, library=BrokenLibrary())
    assert len(atts_broken) == 1
    assert atts_broken[0]["resolved_path"] is None
    assert atts_broken[0]["historical_path"] == old_si_path


def test_r4_task_rows_and_attachment_rows_conflict_saved_reused_projection(tmp_path):
    si_dir = tmp_path / "SI" / "independent" / "abc"
    si_dir.mkdir(parents=True, exist_ok=True)
    f_saved = si_dir / "saved.csv"
    f_reused = si_dir / "reused.csv"
    f_conf = si_dir / "conflict.csv"
    f_saved.write_text("a,1\n", encoding="utf-8")
    f_reused.write_text("b,2\n", encoding="utf-8")
    f_conf.write_text("user_modified\n", encoding="utf-8")

    job = {
        "id": "job-r4-tv-conflict",
        "kind": "si_acquisition",
        "status": "PARTIAL",
        "needs_review": True,
        "parameters": {
            "library": str(tmp_path),
            "requests": [{"doi": "10.1000/r4-tv"}],
        },
        "result": {
            "status": "PARTIAL",
            "needs_review": True,
            "items": [
                {
                    "doi": "10.1000/r4-tv",
                    "status": "PARTIAL",
                    "needs_review": True,
                    "saved_count": 1,
                    "reused_count": 1,
                    "conflict_count": 1,
                    "items": [
                        {
                            "status": "SAVED",
                            "role": "SUPPLEMENT",
                            "path": str(f_saved),
                            "filename": "saved.csv",
                        },
                        {
                            "status": "REUSED",
                            "role": "SUPPLEMENT",
                            "path": str(f_reused),
                            "filename": "reused.csv",
                        },
                        {
                            "status": "NEEDS_REVIEW",
                            "reason": "FILE_CONFLICT",
                            "role": "SUPPLEMENT",
                            "path": str(f_conf),
                            "filename": "conflict.csv",
                            "needs_review": True,
                        },
                    ],
                }
            ],
        },
        "records": [],
    }
    rows = task_rows(job)
    assert len(rows) == 1
    assert rows[0]["saved_count"] == 1
    assert rows[0]["reused_count"] == 1
    assert rows[0]["conflict_count"] == 1
    assert rows[0]["needs_review"] is True

    atts = attachment_rows(job)
    by_name = {a["filename"]: a for a in atts}
    assert by_name["conflict.csv"]["status"] == "NEEDS_REVIEW"
    assert by_name["conflict.csv"]["exists"] is True
    assert by_name["conflict.csv"]["file_issue"] == "FILE_CONFLICT"
    assert "文件冲突" in by_name["conflict.csv"]["reason"]


def test_r4_jobs_terminal_gating_incomplete_discovery_and_needs_review(tmp_path):
    from an_testkit.workbench import wait_job, workbench_app_context

    with workbench_app_context(tmp_path) as app_ctx:
        mgr = app_ctx.raw_context.jobs
        # 1. Incomplete discovery SI_NOT_FOUND must NEVER finalize as COMPLETED
        j_inc_zero = mgr.submit(
            "si_acquisition",
            "inc-zero",
            [{"doi": "10.1000/inc-zero"}],
            lambda _ctx: {
                "status": "SI_NOT_FOUND",
                "discovery_incomplete": True,
                "items": [],
            },
            parameters={"requests": [{"doi": "10.1000/inc-zero"}]},
        )
        s_inc_zero = wait_job(mgr, j_inc_zero["id"])
        assert s_inc_zero["status"] == "FAILED"

        # 2. Clean complete discovery SI_NOT_FOUND maps -> COMPLETED
        j_clean_zero = mgr.submit(
            "si_acquisition",
            "clean-zero",
            [{"doi": "10.1000/clean-zero"}],
            lambda _ctx: {
                "status": "SI_NOT_FOUND",
                "items": [],
                "inventory": {
                    "discovery": {"status": "CHECKED", "issues": []},
                    "sources": [{"id": "article", "status": "NOT_FOUND"}],
                },
            },
            parameters={"requests": [{"doi": "10.1000/clean-zero"}]},
        )
        s_clean_zero = wait_job(mgr, j_clean_zero["id"])
        assert s_clean_zero["status"] == "COMPLETED"

        # 3. SI_INCOMPLETE / FILE_LIMIT / DISCOVERY_INCOMPLETE / FILE_CONFLICT never become COMPLETED
        for bad_state in (
            "SI_INCOMPLETE",
            "FILE_LIMIT",
            "DISCOVERY_INCOMPLETE",
            "FILE_CONFLICT",
        ):
            j_bad = mgr.submit(
                "si_acquisition",
                bad_state,
                [{"doi": f"10.1000/{bad_state.lower()}"}],
                lambda _ctx, st=bad_state: {
                    "status": st,
                    "items": [{"status": "SAVED", "role": "SUPPLEMENT"}]
                    if st in {"SI_INCOMPLETE", "FILE_LIMIT"}
                    else [],
                },
                parameters={"requests": [{"doi": f"10.1000/{bad_state.lower()}"}]},
            )
            s_bad = wait_job(mgr, j_bad["id"])
            assert s_bad["status"] != "COMPLETED"

        # 4. needs_review=True preserved on both job receipt & result
        j_nr = mgr.submit(
            "si_acquisition",
            "nr-gate",
            [{"doi": "10.1000/nr-gate"}],
            lambda _ctx: {
                "status": "PARTIAL",
                "saved_count": 1,
                "items": [
                    {"status": "SAVED", "role": "SUPPLEMENT"},
                    {
                        "status": "NEEDS_REVIEW",
                        "reason": "FILE_CONFLICT",
                        "needs_review": True,
                    },
                ],
            },
            parameters={"requests": [{"doi": "10.1000/nr-gate"}]},
        )
        s_nr = wait_job(mgr, j_nr["id"])
        assert s_nr["status"] == "PARTIAL"
        assert s_nr["needs_review"] is True
        assert s_nr["result"]["needs_review"] is True


def test_r4_gate2_task_view_receipt_issue_distinct_from_file_conflict(tmp_path):
    si_dir = tmp_path / "SI" / "independent" / "r3"
    si_dir.mkdir(parents=True, exist_ok=True)
    f_rc = si_dir / "bad_receipt.csv"
    f_rc.write_text("a,1\n", encoding="utf-8")

    job = {
        "id": "job-r4-tv-receipt",
        "kind": "si_acquisition",
        "status": "NEEDS_REVIEW",
        "needs_review": True,
        "parameters": {
            "library": str(tmp_path),
            "requests": [{"doi": "10.1000/r4-rc"}],
        },
        "result": {
            "status": "NEEDS_REVIEW",
            "needs_review": True,
            "items": [
                {
                    "doi": "10.1000/r4-rc",
                    "status": "NEEDS_REVIEW",
                    "needs_review": True,
                    "items": [
                        {
                            "status": "NEEDS_REVIEW",
                            "reason": "MISSING_RECEIPT",
                            "role": "SUPPLEMENT",
                            "path": str(f_rc),
                            "filename": "bad_receipt.csv",
                            "needs_review": True,
                        }
                    ],
                }
            ],
        },
        "records": [],
    }
    atts = attachment_rows(job)
    assert len(atts) == 1
    assert atts[0]["status"] == "NEEDS_REVIEW"
    assert atts[0]["receipt_issue"] == "MISSING_RECEIPT"
    assert "file_issue" not in atts[0]
    assert "来源回执" in atts[0]["reason"]


def test_r4_challenger2_task_rows_bound_paper_ids_no_standalone_phrasing(tmp_path):
    job = {
        "id": "job-r4-bound-pids-tv",
        "kind": "si_acquisition",
        "status": "COMPLETED",
        "parameters": {
            "library": str(tmp_path),
            "requests": [],
            "paper_ids": ["paper_abc123"],
        },
        "result": {
            "status": "COMPLETED",
            "items": [
                {
                    "paper_id": "paper_abc123",
                    "doi": "10.1000/r4-pids-tv",
                    "title": "Bound Paper Title",
                    "pdf_path": str(tmp_path / "A" / "Bound Paper Title.pdf"),
                    "status": "COMPLETED",
                    "main_status_unchanged": True,
                    "items": [
                        {
                            "status": "SAVED",
                            "role": "SUPPLEMENT",
                            "path": str(
                                tmp_path / "A" / "SI" / "Bound Paper Title__SI-01.csv"
                            ),
                        }
                    ],
                }
            ],
        },
        "records": [],
    }
    rows = task_rows(job)
    assert len(rows) == 1
    assert rows[0]["phase"] == "库内关联 SI 核对 / 补取"
    assert "独立 SI" not in rows[0]["phase"]
    assert "正文未请求" not in rows[0]["reason"]
    assert "未重下正文" in rows[0]["reason"]
    assert rows[0]["saved_count"] == 1
