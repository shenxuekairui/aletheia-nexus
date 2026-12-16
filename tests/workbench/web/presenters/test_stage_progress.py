"""Unit tests for 4-stage progress computation across acquisition and workbench jobs."""

from __future__ import annotations

from aletheia_nexus.workbench.web.components.stage_progress import compute_task_stages


def test_completed_acquisition_without_si_translation_or_parse_does_not_claim_100_percent():
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "parameters": {
            "include_si": False,
            "workflow": {
                "template": "{title_original}",
                "auto_parse": False,
                "title_translation": {"enabled": False},
            },
        },
        "result": {
            "items": [
                {
                    "id": "1",
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "NOT_REQUESTED",
                }
            ],
            "translation": {"status": "NOT_REQUESTED", "calls": []},
        },
    }
    stages = {s["name"]: s for s in compute_task_stages(job)}
    assert stages["正文"]["pct"] == 100
    assert stages["SI"]["pct"] == 0 and stages["SI"]["state"] == "未请求"
    assert stages["翻译命名"]["pct"] == 0 and stages["翻译命名"]["state"] == "保留原名"
    assert stages["解析"]["pct"] == 0 and stages["解析"]["state"] == "未请求"


def test_completed_acquisition_with_si_only_marks_main_and_si_complete():
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "parameters": {
            "include_si": True,
            "workflow": {
                "template": "{title_original}",
                "auto_parse": False,
                "title_translation": {"enabled": False},
            },
        },
        "result": {
            "items": [{"id": "1", "status": "VERIFIED", "si_status": "COMPLETED"}],
        },
    }
    stages = {s["name"]: s for s in compute_task_stages(job)}
    assert stages["正文"]["pct"] == 100
    assert stages["SI"]["pct"] == 100 and stages["SI"]["state"] == "已完成"
    assert stages["翻译命名"]["pct"] == 0
    assert stages["解析"]["pct"] == 0 and stages["解析"]["state"] == "未请求"


def test_completed_acquisition_with_full_workflow_marks_all_four_stages_100():
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "parameters": {
            "include_si": True,
            "workflow": {
                "template": "{year}-{title_zh}",
                "auto_parse": True,
                "title_translation": {"enabled": True},
            },
        },
        "result": {
            "items": [
                {
                    "id": "1",
                    "status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "postprocess": {
                        "translation": {"status": "COMPLETED"},
                        "organization": {"status": "COMPLETED"},
                        "parsing": {"status": "COMPLETED"},
                    },
                }
            ]
        },
    }
    stages = {s["name"]: s for s in compute_task_stages(job)}
    assert all(s["pct"] == 100 for s in stages.values())


def test_completed_acquisition_without_parameters_falls_back_to_item_signals():
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "result": {
            "items": [{"id": "1", "status": "VERIFIED", "si_status": "NOT_REQUESTED"}],
        },
    }
    stages = {s["name"]: s for s in compute_task_stages(job)}
    assert stages["正文"]["pct"] == 100
    assert stages["SI"]["pct"] == 0 and stages["SI"]["state"] == "未请求"
    assert stages["翻译命名"]["pct"] == 0
    assert stages["解析"]["pct"] == 0 and stages["解析"]["state"] == "未请求"


def test_partial_acquisition_verified_main_failed_si_shows_warn_si_and_verified_main():
    job = {
        "kind": "acquisition",
        "status": "PARTIAL",
        "parameters": {
            "include_si": True,
            "workflow": {"template": "{title_original}", "auto_parse": False},
        },
        "result": {
            "items": [
                {
                    "id": "1",
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "FAILED",
                }
            ],
        },
    }
    stages = {s["name"]: s for s in compute_task_stages(job)}
    assert stages["正文"]["pct"] == 100 and stages["正文"]["tone"] == "primary"
    assert stages["SI"]["tone"] == "warn"
    assert stages["解析"]["pct"] == 0 and stages["解析"]["state"] == "未请求"


def test_parse_si_import_and_rename_jobs_only_fill_relevant_stages():
    parse_stages = {
        s["name"]: s
        for s in compute_task_stages({"kind": "parse", "status": "COMPLETED"})
    }
    assert (
        parse_stages["正文"]["pct"] == 0 and parse_stages["正文"]["state"] == "文库已有"
    )
    assert (
        parse_stages["解析"]["pct"] == 100 and parse_stages["解析"]["state"] == "已解析"
    )

    si_stages = {
        s["name"]: s
        for s in compute_task_stages({"kind": "si_acquisition", "status": "COMPLETED"})
    }
    assert si_stages["正文"]["pct"] == 0
    assert si_stages["SI"]["pct"] == 100

    imp_stages = {
        s["name"]: s
        for s in compute_task_stages({"kind": "import", "status": "COMPLETED"})
    }
    assert imp_stages["正文"]["pct"] == 100 and imp_stages["正文"]["state"] == "已导入"
    assert imp_stages["SI"]["pct"] == 0 and imp_stages["解析"]["pct"] == 0

    rename_stages = {
        s["name"]: s
        for s in compute_task_stages({"kind": "rename", "status": "COMPLETED"})
    }
    assert rename_stages["翻译命名"]["pct"] == 100
    assert (
        rename_stages["正文"]["pct"] == 0
        and rename_stages["SI"]["pct"] == 0
        and rename_stages["解析"]["pct"] == 0
    )


def test_running_batch_postprocess_does_not_claim_100_percent_after_first_paper():
    batch_job = {
        "kind": "acquisition",
        "status": "RUNNING",
        "task_phase": "postprocess",
        "stage": "解析正文与 SI",
        "total": 10,
        "current_index": 0,
        "parameters": {
            "include_si": True,
            "workflow": {
                "template": "{title_original}",
                "auto_parse": True,
                "title_translation": {"enabled": False},
            },
        },
        "result": {"items": []},
    }
    stages = {s["name"]: s for s in compute_task_stages(batch_job)}
    assert stages["正文"]["pct"] == 10 and "1/10" in stages["正文"]["state"]
    assert stages["SI"]["pct"] == 10 and "1/10" in stages["SI"]["state"]
    assert stages["翻译命名"]["pct"] == 0 and stages["翻译命名"]["state"] == "保留原名"
    assert stages["解析"]["pct"] == 5 and "1/10" in stages["解析"]["state"]

    single_job = {
        **batch_job,
        "total": 1,
        "current_index": 0,
    }
    single_stages = {s["name"]: s for s in compute_task_stages(single_job)}
    assert single_stages["正文"]["pct"] == 100
    assert single_stages["SI"]["pct"] == 100
    assert single_stages["解析"]["pct"] == 55


def test_si_acquisition_4_stage_progress_contract_across_lifecycle():
    running = {
        "kind": "si_acquisition",
        "status": "RUNNING",
        "stage": "独立 SI 获取",
        "total": 4,
        "current_index": 2,
    }
    run_stages = {s["name"]: s for s in compute_task_stages(running)}
    assert run_stages["正文"] == {
        "name": "正文",
        "pct": 0,
        "state": "未请求",
        "tone": "neutral",
    }
    assert run_stages["SI"] == {
        "name": "SI",
        "pct": 50,
        "state": "独立 SI 获取",
        "tone": "primary",
    }
    assert run_stages["翻译命名"] == {
        "name": "翻译命名",
        "pct": 0,
        "state": "保留原名",
        "tone": "neutral",
    }
    assert run_stages["解析"] == {
        "name": "解析",
        "pct": 0,
        "state": "独立池",
        "tone": "neutral",
    }

    legacy = {**running, "parameters": {"paper_ids": ["paper_A"]}}
    bound = {s["name"]: s for s in compute_task_stages(legacy)}
    assert bound["SI"] == {**run_stages["SI"], "state": "库内关联 SI 核对 / 补取"}
    assert bound["正文"]["state"] == "不重下正文"
    assert bound["解析"]["state"] == "未请求"
    assert legacy["stage"] == "独立 SI 获取"
    by_doi = {**running, "parameters": {"requests": [{"doi": "10.1000/standalone"}]}}
    assert compute_task_stages(by_doi) == compute_task_stages(running)

    waiting = {**running, "status": "INTERACTION_REQUIRED", "current_index": 0}
    wait_stages = {s["name"]: s for s in compute_task_stages(waiting)}
    assert wait_stages["SI"]["pct"] >= 25 and wait_stages["SI"]["tone"] == "warn"
    assert wait_stages["SI"]["state"] == "待完成验证"

    for status, expected_state in (
        ("PARTIAL", "部分完成"),
        ("FAILED", "失败"),
        ("CANCELLED", "已取消"),
        ("INTERRUPTED", "已中断"),
    ):
        term_stages = {
            s["name"]: s for s in compute_task_stages({**running, "status": status})
        }
        assert term_stages["SI"]["state"] == expected_state
        assert term_stages["SI"]["tone"] == "warn"
        assert term_stages["正文"]["pct"] == 0


def test_stage_progress_explicit_control_and_cancelled_states_across_real_kinds():
    control_expectations = [
        ("QUEUED", "排队中", "neutral"),
        ("PAUSE_REQUESTED", "等待暂停", "warn"),
        ("PAUSED", "已暂停", "warn"),
        ("CANCEL_REQUESTED", "等待取消", "warn"),
        ("CANCELLED", "已取消", "warn"),
    ]
    for status, expected_state, expected_tone in control_expectations:
        acq = {
            s["name"]: s
            for s in compute_task_stages(
                {
                    "kind": "acquisition",
                    "status": status,
                    "total": 4,
                    "current_index": 2,
                    "parameters": {"include_si": True},
                }
            )
        }
        assert acq["正文"]["state"] == expected_state
        assert acq["正文"]["tone"] == expected_tone
        assert acq["SI"]["state"] == expected_state
        assert acq["SI"]["tone"] == expected_tone

        si_only = {
            s["name"]: s
            for s in compute_task_stages(
                {
                    "kind": "si_acquisition",
                    "status": status,
                    "total": 4,
                    "current_index": 2,
                }
            )
        }
        assert si_only["SI"]["state"] == expected_state
        assert si_only["SI"]["tone"] == expected_tone

        parse_job = {
            s["name"]: s
            for s in compute_task_stages(
                {"kind": "parse", "status": status, "total": 4, "current_index": 2}
            )
        }
        assert parse_job["解析"]["state"] == expected_state
        assert parse_job["解析"]["tone"] == expected_tone

        org_rename = {
            s["name"]: s
            for s in compute_task_stages(
                {
                    "kind": "organization_rename",
                    "status": status,
                    "total": 4,
                    "current_index": 2,
                }
            )
        }
        assert org_rename["翻译命名"]["state"] == expected_state
        assert org_rename["翻译命名"]["tone"] == expected_tone

        research_job = {
            s["name"]: s
            for s in compute_task_stages(
                {"kind": "research", "status": status, "total": 4, "current_index": 2}
            )
        }
        assert research_job["解析"]["state"] == expected_state
        assert research_job["解析"]["tone"] == expected_tone


def test_stage_progress_surfaces_persistence_incomplete_and_needs_review():
    acq_pi = {
        s["name"]: s
        for s in compute_task_stages(
            {
                "kind": "acquisition",
                "status": "PARTIAL",
                "parameters": {"include_si": True},
                "result": {
                    "items": [
                        {
                            "id": "1",
                            "status": "VERIFIED",
                            "main_status": "VERIFIED",
                            "si_status": "PERSISTENCE_INCOMPLETE",
                        }
                    ]
                },
            }
        )
    }
    assert acq_pi["正文"]["state"] == "已核验"
    assert acq_pi["SI"]["state"] == "已交付但持久化未完成"
    assert acq_pi["SI"]["tone"] == "warn"

    acq_nr = {
        s["name"]: s
        for s in compute_task_stages(
            {
                "kind": "acquisition",
                "status": "FAILED",
                "parameters": {"include_si": True, "recovery_scope": "si_only"},
                "result": {
                    "needs_review": True,
                    "items": [
                        {
                            "id": "1",
                            "status": "NEEDS_REVIEW",
                            "main_status": "NEEDS_REVIEW",
                            "si_status": "NOT_ATTEMPTED",
                        }
                    ],
                },
            }
        )
    }
    assert acq_nr["正文"]["state"] == "需要重新核对"
    assert acq_nr["正文"]["tone"] == "warn"
