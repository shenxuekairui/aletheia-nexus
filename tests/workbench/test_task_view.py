from copy import deepcopy
from pathlib import Path

from aletheia_nexus.workbench.task_view import (
    attachment_rows,
    task_costs,
    task_counts,
    task_rows,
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
