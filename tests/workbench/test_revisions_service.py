"""Unit tests for pure scientific revision helpers extracted from UI."""

from __future__ import annotations

import pytest

from aletheia_nexus.workbench.revisions import revised_field, revision_history_rows


def _sample_field():
    return {
        "value": "25 C",
        "raw_value": "25 C",
        "unit": "C",
        "status": "reported",
        "nature": "reported",
        "context": "measurement",
        "step_ids": ["s1"],
        "citations": [
            {"source_id": "src1", "page": 1, "block_id": "b1", "quote": "25 C"}
        ],
    }


def test_revised_field_handles_not_reported_and_typed_conversions():
    original = _sample_field()
    cleared = revised_field(
        original,
        "string",
        {"status": "not_reported", "context": "missing", "value": "x"},
    )
    assert cleared["value"] is None
    assert cleared["raw_value"] is None
    assert cleared["unit"] is None
    assert cleared["nature"] is None
    assert cleared["citations"] == original["citations"]
    assert original["value"] == "25 C"

    listed = revised_field(
        original,
        "string_list",
        {
            "status": "reported",
            "context": "conditions",
            "value": "  alpha \n\n beta ",
            "raw_value": "  ",
            "nature": "reported",
            "unit": " ",
        },
    )
    assert listed["value"] == ["alpha", "beta"]
    assert listed["raw_value"] is None
    assert listed["unit"] is None

    integered = revised_field(
        original,
        "integer",
        {
            "status": "reported",
            "context": "count",
            "value": 3.0,
            "raw_value": "3",
            "nature": "reported",
        },
    )
    assert integered["value"] == 3 and isinstance(integered["value"], int)

    booled = revised_field(
        original,
        "boolean",
        {
            "status": "reported",
            "context": "flag",
            "value": "false",
            "raw_value": "no",
            "nature": "author_interpretation",
        },
    )
    assert booled["value"] is False


def test_revised_field_rejects_invalid_status_nature_or_non_integer():
    original = _sample_field()
    with pytest.raises(ValueError, match="科学报告状态"):
        revised_field(original, "string", {"status": "bad", "context": "c"})
    with pytest.raises(ValueError, match="小数"):
        revised_field(
            original,
            "integer",
            {
                "status": "reported",
                "context": "c",
                "value": 1.5,
                "raw_value": "1.5",
                "nature": "reported",
            },
        )
    with pytest.raises(ValueError, match="小数"):
        revised_field(
            original,
            "integer",
            {
                "status": "reported",
                "context": "c",
                "value": True,
                "raw_value": "true",
                "nature": "reported",
            },
        )
    with pytest.raises(ValueError, match="科学内容来自"):
        revised_field(
            original,
            "string",
            {
                "status": "reported",
                "context": "c",
                "value": "x",
                "raw_value": "x",
                "nature": "guessed",
            },
        )


def test_revision_history_rows_derives_versions_and_targets():
    result = {
        "artifact_id": "res-v4",
        "history": [
            {
                "record_id": "r1",
                "author": "Alice",
                "reason": "fix unit",
                "authority": "human",
                "confirm": True,
                "at": "2026-11-01T00:00:00Z",
                "parent_result_id": "res-v1",
            },
            {
                "claim_index": 0,
                "author": "Bot",
                "reason": "reword",
                "authority": "assistant",
                "confirm": False,
                "at": "2026-11-02T00:00:00Z",
                "parent_result_id": "res-v2",
            },
            {
                "issue_index": 1,
                "author": "Bob",
                "reason": "note",
                "confirm": False,
                "at": "2026-11-03T00:00:00Z",
                "parent_result_id": "res-v3",
            },
        ],
    }
    rows = revision_history_rows(result)
    assert [r["version"] for r in rows] == ["第 2 版", "第 3 版", "第 4 版"]
    assert [r["id"] for r in rows] == ["res-v2", "res-v3", "res-v4"]
    assert [r["target"] for r in rows] == ["记录 r1", "主张 1", "诊断 2"]
    assert [r["authority"] for r in rows] == ["人工修订", "AI 修订", "人工修订"]
    assert [r["confirmed"] for r in rows] == ["人工已确认", "未人工确认", "未人工确认"]
