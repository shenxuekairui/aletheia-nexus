"""Pure presenter for supplement_inventory.py reconciliation records."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.supplement_inventory import incomplete_discovery_errors
from aletheia_nexus.workbench.web.status_registry import StatusSpec, status_spec


def summarize_si_inventory(inventory: dict[str, Any] | None) -> dict[str, Any] | None:
    """Project supplement_inventory JSON into six-dimension UI metrics without overclaiming completeness."""
    if not isinstance(inventory, dict) or not inventory:
        return None
    counts = inventory.get("counts") or {}
    manifests = list(inventory.get("manifests") or [])
    entries = list(inventory.get("entries") or [])
    sources = list(inventory.get("sources") or [])
    incomplete_errs = (
        incomplete_discovery_errors(inventory) if "sources" in inventory else []
    )

    by_status = counts.get("by_status") or {}
    skipped_large = [
        e
        for e in entries
        if (e.get("delivery") or {}).get("status") == "SKIPPED_TOO_LARGE"
    ]
    excluded = [
        e for e in entries if (e.get("delivery") or {}).get("status") == "EXCLUDED"
    ]
    reference_only = [
        e
        for e in entries
        if (e.get("delivery") or {}).get("status") == "REFERENCE_ONLY"
    ]

    expected_total = sum(
        int(m["expected_count"])
        for m in manifests
        if isinstance(m.get("expected_count"), int)
    )
    has_expected = any(isinstance(m.get("expected_count"), int) for m in manifests)

    route_rows: list[dict[str, Any]] = []
    for src in sources:
        attempts = src.get("attempts") or []
        latest = attempts[-1] if attempts else {}
        st = str(latest.get("status") or "NOT_CHECKED")
        route_rows.append(
            {
                "id": src.get("id") or "—",
                "kind": src.get("kind") or "—",
                "transport": latest.get("transport") or "http",
                "status_spec": status_spec("supplement", st),
                "candidate_count": len(latest.get("candidate_ids") or []),
                "truncated": bool(latest.get("truncated")),
                "error_count": len(latest.get("errors") or []),
            }
        )

    manifest_rows: list[dict[str, Any]] = []
    for man in manifests:
        man_status = str(man.get("status") or "UNCONFIRMED")
        manifest_rows.append(
            {
                "status_spec": status_spec("supplement", man_status),
                "expected_count": man.get("expected_count"),
                "discovered_count": man.get("discovered_count", 0),
                "delivered_count": man.get("delivered_count", 0),
                "excluded_count": man.get("excluded_count", 0),
                "listing_complete": bool(man.get("listing_complete")),
            }
        )

    completeness_code = str(inventory.get("article_completeness") or "UNCONFIRMED")
    completeness_spec: StatusSpec = status_spec("supplement", completeness_code)
    discovery_status = str(
        (inventory.get("discovery") or {}).get("status") or "CHECKED"
    )
    delivery = inventory.get("delivery") or {}
    delivery_status = str(delivery.get("status") or "NOT_DELIVERED")
    stop_reason = delivery.get("stop_reason")
    cancelled = bool(
        delivery.get("cancelled")
        or stop_reason == "CANCELLED"
        or delivery_status == "CANCELLED"
    )
    cancelled_count = sum(
        1 for e in entries if (e.get("delivery") or {}).get("status") == "CANCELLED"
    ) or int(by_status.get("CANCELLED") or 0)
    not_attempted_count = sum(
        1 for e in entries if (e.get("delivery") or {}).get("status") == "NOT_ATTEMPTED"
    ) or int(by_status.get("NOT_ATTEMPTED") or 0)
    failed_count = sum(
        1 for e in entries if (e.get("delivery") or {}).get("status") == "FAILED"
    ) or int(by_status.get("FAILED") or 0)
    stop_reason_label = (
        "已取消（在取消边界停止，已落盘附件保持完整）"
        if cancelled
        else (str(stop_reason) if stop_reason else None)
    )

    return {
        "doi": inventory.get("doi") or "—",
        "completeness_spec": completeness_spec,
        "completeness_notice": "已核对适用路线与已知清单不构成整篇论文全部潜在 SI 的绝对完整保证（MATCHED ≠ 整篇已穷尽）。",
        "discovery_spec": status_spec("supplement", discovery_status),
        "delivery_spec": status_spec("supplement", delivery_status),
        "stop_reason": stop_reason,
        "stop_reason_label": stop_reason_label,
        "cancelled": cancelled,
        "expected_count": expected_total if has_expected else None,
        "discovered_candidates": int(
            counts.get("discovered_candidates") or len(entries)
        ),
        "unique_delivered_files": int(counts.get("unique_delivered_files") or 0),
        "skipped_too_large_count": len(skipped_large)
        or int(by_status.get("SKIPPED_TOO_LARGE") or 0),
        "excluded_count": len(excluded) or int(by_status.get("EXCLUDED") or 0),
        "cancelled_count": cancelled_count,
        "not_attempted_count": not_attempted_count,
        "failed_count": failed_count,
        "reference_only_count": (
            len(reference_only)
            or int(counts.get("non_material_candidates") or 0)
            or int(by_status.get("REFERENCE_ONLY") or 0)
        ),
        "incomplete_errors": incomplete_errs,
        "route_rows": route_rows,
        "manifest_rows": manifest_rows,
    }
