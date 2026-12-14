"""Layer 1 tests for SI inventory reconciliation presentation and UNCONFIRMED guarantee."""

from __future__ import annotations

from aletheia_nexus.workbench.supplement_inventory import (
    reconcile_delivery,
    reconcile_inventory,
    record_source,
)
from aletheia_nexus.workbench.web.presenters.si_inventory_presenter import (
    summarize_si_inventory,
)


def test_si_inventory_presenter_projects_limits_and_never_claims_article_complete():
    sources = []
    cand_a = {"role": "SUPPLEMENT", "url": "https://example.org/si_1.pdf"}
    cand_b = {"role": "SUPPLEMENT", "url": "https://example.org/si_big.zip"}
    cand_rev = {"role": "PEER_REVIEW", "url": "https://example.org/review.pdf"}
    record_source(
        sources,
        "publisher:html",
        "publisher_html",
        {
            "status": "DISCOVERED",
            "manifests": [
                {
                    "expected_count": 2,
                    "listing_complete": True,
                    "candidate_ids": [],
                }
            ],
        },
        items=[cand_a, cand_b, cand_rev],
    )
    inv = reconcile_inventory("10.1038/s41467-019-08805-x", sources, [cand_a, cand_b, cand_rev])
    from aletheia_nexus.workbench.supplement_inventory import candidate_id

    reconciled = reconcile_delivery(
        inv,
        deliveries=[
            {"candidate_id": candidate_id(cand_a), "status": "SAVED", "sha256": "a" * 64},
            {"candidate_id": candidate_id(cand_b), "status": "SKIPPED_TOO_LARGE", "size_bytes": 120_000_000},
        ],
        excluded_roles=("PEER_REVIEW",),
    )

    summary = summarize_si_inventory(reconciled)
    assert summary is not None
    assert summary["completeness_spec"].code == "UNCONFIRMED"
    assert summary["discovered_candidates"] == 3
    assert summary["unique_delivered_files"] == 1
    assert summary["skipped_too_large_count"] == 1
    assert summary["excluded_count"] == 1
    assert summary["reference_only_count"] == 0
    assert "MATCHED ≠ 整篇已穷尽" in summary["completeness_notice"]


def test_si_inventory_presenter_exposes_reference_only_count():
    cand_ref = {"role": "SUPPLEMENT", "url": "https://example.org/ext_refs.zip"}
    cand_real = {"role": "SUPPLEMENT", "url": "https://example.org/si_actual.pdf"}
    sources = []
    record_source(
        sources,
        "publisher:html",
        "publisher_html",
        {"status": "DISCOVERED", "manifests": []},
        items=[cand_ref, cand_real],
    )
    inv = reconcile_inventory("10.1038/ref-only-test", sources, [cand_ref, cand_real])
    from aletheia_nexus.workbench.supplement_inventory import candidate_id

    reconciled = reconcile_delivery(
        inv,
        deliveries=[
            {
                "candidate_id": candidate_id(cand_ref),
                "status": "REFERENCE_ONLY",
                "error": "attachment_archive_contains_only_external_references",
            },
            {"candidate_id": candidate_id(cand_real), "status": "SAVED", "sha256": "b" * 64},
        ],
    )
    summary = summarize_si_inventory(reconciled)
    assert summary is not None
    assert summary["reference_only_count"] == 1
    assert summary["unique_delivered_files"] == 1


def test_si_inventory_presenter_projects_persistence_incomplete_and_file_limit_breakdown():
    from aletheia_nexus.workbench.supplement_inventory import candidate_id

    cand1 = {"role": "SUPPLEMENT", "url": "https://example.org/si_1.csv", "label": "SI Data 1"}
    cand2 = {"role": "SUPPLEMENT", "url": "https://example.org/si_2.csv", "label": "SI Data 2"}
    cand3 = {"role": "SUPPLEMENT", "url": "https://example.org/si_3.csv", "label": "SI Data 3"}
    sources = []
    record_source(
        sources,
        "publisher:html",
        "publisher_html",
        {"status": "DISCOVERED", "truncated": True, "manifests": []},
        items=[cand1, cand2, cand3],
    )
    inv = reconcile_inventory("10.1038/file-limit-test", sources, [cand1, cand2, cand3])
    reconciled = reconcile_delivery(
        inv,
        deliveries=[
            {"candidate_id": candidate_id(cand1), "status": "REUSED", "sha256": "a" * 64},
            {"candidate_id": candidate_id(cand2), "status": "SAVED", "sha256": "b" * 64},
        ],
        max_files=2,
    )
    # Simulate boundary-3 persistence failure metadata injected on in-memory inventory
    reconciled["delivery"]["persisted"] = False
    reconciled["delivery"]["persistence_error"] = {
        "status": "SI_INVENTORY_WRITE_FAILED",
        "error": "PermissionError",
    }

    summary = summarize_si_inventory(reconciled)
    assert summary is not None
    assert summary["persistence_incomplete"] is True
    assert summary["delivery_spec"].code == "PERSISTENCE_INCOMPLETE"
    assert summary["persistence_error_type"] == "PermissionError"
    assert summary["persistence_notice"] is not None
    assert "持久化未完成" in summary["persistence_notice"]
    assert summary["saved_count"] == 1
    assert summary["reused_count"] == 1
    assert summary["file_limit_count"] == 1
    assert summary["discovery_truncated"] is True
    assert summary["file_limit_candidates"][0]["label"] == "SI Data 3"
    assert summary["file_limit_notice"] is not None
    assert "FILE_LIMIT" in summary["file_limit_notice"]
    assert summary["inventory_valid"] is True
    assert summary["validation_notice"] is None


def test_si_inventory_presenter_survives_malformed_nested_types_without_crashing():
    malformed_cases = [
        {
            "doi": "10.1000/mal-1",
            "counts": ["bad"],
            "delivery": ["FAILED"],
            "entries": 2,
            "sources": "invalid-sources",
            "manifests": 99,
            "resolved_path": "/tmp/current/inv.si-inventory.json",
            "historical_path": "/tmp/old/inv.si-inventory.json",
        },
        {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": "10.1000/mal-2",
            "discovery": ["bad"],
            "delivery": {"status": "COMPLETED", "all_selected_candidates_delivered": True},
            "counts": {"unique_delivered_files": "nan", "by_status": ["bad"]},
            "entries": [123, {"id": "e1", "role": "SUPPLEMENT", "delivery": ["FAILED"]}],
            "sources": [{"id": "s1", "attempts": "bad"}],
            "manifests": ["bad-manifest"],
        },
    ]
    for bad_inv in malformed_cases:
        summary = summarize_si_inventory(bad_inv)  # type: ignore[arg-type]
        assert summary is not None
        assert summary["inventory_valid"] is False
        assert summary["validation_errors"]
        assert summary["validation_notice"] is not None
        assert "校验未通过" in summary["validation_notice"]
        assert summary["incomplete_errors"] == []

    first_summary = summarize_si_inventory(malformed_cases[0])  # type: ignore[arg-type]
    assert first_summary is not None
    assert first_summary["resolved_path"] == "/tmp/current/inv.si-inventory.json"
    assert first_summary["historical_path"] == "/tmp/old/inv.si-inventory.json"

    assert summarize_si_inventory(None) is None
    assert summarize_si_inventory({}) is None
    assert summarize_si_inventory(["not-a-dict"]) is None  # type: ignore[arg-type]
