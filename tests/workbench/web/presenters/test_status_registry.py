"""Contract tests for the six-dimension (dimension, code) StatusRegistry."""

from __future__ import annotations

from aletheia_nexus.processing.results import FIELD_STATUS, NATURE_LABELS
from aletheia_nexus.workbench.labels import STATUS_LABELS
from aletheia_nexus.workbench.web.status_registry import (
    all_specs,
    find_dimensions_for_code,
    status_spec,
)


def test_registry_covers_all_backend_status_and_field_codes():
    known_codes = {code for (_dim, code) in all_specs()}

    # Every legacy STATUS_LABELS key must be represented in at least one dimension
    missing_status = set(STATUS_LABELS) - known_codes
    assert not missing_status, f"Unmapped STATUS_LABELS keys: {sorted(missing_status)}"

    # Every FIELD_STATUS key & NATURE_LABELS key must be registered under science
    for code in FIELD_STATUS:
        assert ("science", code) in all_specs(), f"Missing science status: {code}"
    for code in NATURE_LABELS:
        if code is not None:
            assert ("science", code) in all_specs(), f"Missing nature code: {code}"


def test_cross_dimension_shared_codes_do_not_collide():
    partial_dims = set(find_dimensions_for_code("PARTIAL"))
    assert {"acquisition", "supplement", "parse"}.issubset(partial_dims)

    acq_partial = status_spec("acquisition", "PARTIAL")
    si_partial = status_spec("supplement", "PARTIAL")
    parse_partial = status_spec("parse", "PARTIAL")

    assert acq_partial.dimension_label == "获取"
    assert si_partial.dimension_label == "SI"
    assert parse_partial.dimension_label == "解析"
    assert (
        len({acq_partial.badge_text, si_partial.badge_text, parse_partial.badge_text})
        == 3
    )


def test_source_human_and_science_tones_are_distinct():
    source_spec = status_spec("source", "VERIFIED")
    human_spec = status_spec("human", "human_confirmed")
    science_spec = status_spec("science", "reported")
    si_spec = status_spec("supplement", "MAIN_LINKED")
    parse_spec = status_spec("parse", "PARSED")
    acq_spec = status_spec("acquisition", "COMPLETED")

    tones = {
        source_spec.tone,
        human_spec.tone,
        science_spec.tone,
        si_spec.tone,
        parse_spec.tone,
        acq_spec.tone,
    }
    assert len(tones) == 6


def test_reference_only_supplement_status_is_registered_in_chinese():
    spec = status_spec("supplement", "REFERENCE_ONLY")
    assert spec.label == "仅外部链接说明"
    assert spec.tone == "neutral"


def test_parse_dimension_covers_task_and_review_statuses_and_dynamic_dimension():
    from aletheia_nexus.workbench.web.status_registry import (
        is_registered,
        job_status_dimension,
    )

    for code in (
        "COMPLETED",
        "RUNNING",
        "QUEUED",
        "PAUSED",
        "CANCELLED",
        "INTERRUPTED",
        "SKIPPED",
        "CACHED",
        "PARSED",
        "PARSED_REVIEW",
        "PARTIAL",
        "FAILED",
        "CONCURRENT_MANUAL_EDIT",
    ):
        assert is_registered("parse", code), f"Missing parse status: {code}"
        spec = status_spec("parse", code)
        assert spec.label != code

    parsed = status_spec("parse", "PARSED")
    parsed_review = status_spec("parse", "PARSED_REVIEW")
    assert "绝对完整" in parsed.explanation
    assert "待核对" in parsed_review.label
    assert parsed_review.tone == "warn"

    assert job_status_dimension("parse", "COMPLETED") == "parse"
    assert job_status_dimension("translation", "CACHED") == "parse"
    assert job_status_dimension("si_acquisition", "PARTIAL") == "supplement"
    assert job_status_dimension("acquisition", "INTERACTION_REQUIRED") == "human"
    assert job_status_dimension("acquisition", "COMPLETED") == "acquisition"


def test_supplement_reconciliation_status_badges_are_explicit_and_registered():
    from aletheia_nexus.workbench.web.status_registry import is_registered

    expected = {
        "NOT_REQUESTED": "SI · 未请求",
        "INTERACTION_REQUIRED": "SI · 待人工验证",
        "PAUSED": "SI · 已暂停",
        "PAUSE_REQUESTED": "SI · 等待安全暂停",
        "RUNNING": "SI · 获取中",
        "QUEUED": "SI · 待调度",
        "FAILED": "SI · 获取失败",
        "PARTIAL": "SI · 部分完成",
        "SI_NOT_FOUND": "SI · 已查路线未见",
        "MAIN_LINKED": "SI · 已关联正文",
        "NOT_ATTEMPTED": "SI · 尚未尝试",
        "PERSISTENCE_INCOMPLETE": "SI · 已交付但持久化未完成",
        "NEEDS_REVIEW": "SI · 需要重新核对",
    }
    for code, expected_badge in expected.items():
        assert is_registered("supplement", code), f"Missing supplement status: {code}"
        spec = status_spec("supplement", code)
        assert spec.badge_text == expected_badge


def test_ten_core_semantic_statuses_and_persistence_incomplete_across_dimensions():
    from aletheia_nexus.workbench.web.status_registry import is_registered

    core_codes = (
        "NOT_REQUESTED",
        "NOT_ATTEMPTED",
        "INTERACTION_REQUIRED",
        "CANCELLED",
        "FAILED",
        "PARTIAL",
        "COMPLETED",
        "NEEDS_REVIEW",
        "PERSISTENCE_INCOMPLETE",
        "SI_NOT_FOUND",
    )
    for code in core_codes:
        assert find_dimensions_for_code(code), f"Unregistered core code: {code}"

    for dim in ("acquisition", "supplement"):
        assert is_registered(dim, "PERSISTENCE_INCOMPLETE")
        p_spec = status_spec(dim, "PERSISTENCE_INCOMPLETE")
        assert p_spec.tone == "warn"
        assert "持久化未完成" in p_spec.label

        assert is_registered(dim, "NEEDS_REVIEW")
        nr_spec = status_spec(dim, "NEEDS_REVIEW")
        assert nr_spec.tone == "warn"
        assert "需要重新核对" in nr_spec.label


def test_r4_newly_surfaced_evidence_conflict_discovery_and_temp_codes_are_registered():
    from aletheia_nexus.workbench.web.status_registry import is_registered

    supplement_codes = (
        "FILE_CONFLICT",
        "FOREIGN_PART_RETAINED",
        "UNKNOWN_TEMP_ARTIFACT",
        "TEMP_CLEANUP_DEFERRED",
        "NO_SUCCESSFUL_CHECK",
        "NO_CHECKED_SOURCES",
        "SOURCE_ERRORS",
        "UNRESOLVED_LINKS",
        "DISCOVERY_LIMIT",
        "PAGE_FAILED",
        "BROWSER_PAGE_UNAVAILABLE",
        "PUBLISHER_NOT_COVERED",
        "IDENTITY_NOT_CONFIRMED",
        "FILE_LIMIT",
        "ROLE_EXCLUDED",
        "EXPLICIT_PAGE_SCOPE",
        "MISSING_FILE",
        "CORRUPT_FILE",
        "MISSING_RECEIPT",
        "INVALID_RECEIPT",
        "TAMPERED_RECEIPT",
        "WRONG_PARENT",
        "PARENT_MISMATCH",
        "RECEIPT_MISMATCH",
        "LIBRARY_CONFLICT",
        "INVENTORY_MISMATCH",
        "UNSAFE_PATH",
        "MISSING_INVENTORY",
        "INVALID_INVENTORY",
        "INCOMPLETE_INVENTORY",
        "PENDING_COMMIT",
        "UNPROVEN_COMMIT_ARTIFACT",
        "MAIN_EVIDENCE_MISSING",
        "MAIN_EVIDENCE_CORRUPT",
        "INVALID_SI_TARGET",
        "SI_INCOMPLETE",
        "DEGRADED",
        "DISCOVERY_INCOMPLETE",
    )
    for code in supplement_codes:
        assert is_registered("supplement", code), f"Missing supplement code: {code}"
        spec = status_spec("supplement", code)
        assert "未在注册表显式定义" not in spec.explanation
        assert spec.label != code

    acq_codes = (
        "DISCOVERY_INCOMPLETE",
        "FILE_CONFLICT",
        "FOREIGN_PART_RETAINED",
        "UNKNOWN_TEMP_ARTIFACT",
        "TEMP_CLEANUP_DEFERRED",
        "INVALID_SI_TARGET",
        "SI_INCOMPLETE",
        "MAIN_EVIDENCE_MISSING",
        "MAIN_EVIDENCE_CORRUPT",
    )
    for code in acq_codes:
        assert is_registered("acquisition", code), f"Missing acquisition code: {code}"
        spec = status_spec("acquisition", code)
        assert "未在注册表显式定义" not in spec.explanation
        assert spec.label != code
