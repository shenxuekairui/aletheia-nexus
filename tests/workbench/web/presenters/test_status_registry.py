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
