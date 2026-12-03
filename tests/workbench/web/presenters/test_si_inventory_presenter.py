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
    assert "MATCHED ≠ 整篇已穷尽" in summary["completeness_notice"]
