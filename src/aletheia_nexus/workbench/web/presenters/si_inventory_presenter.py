"""Pure presenter for supplement_inventory.py reconciliation records."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from aletheia_nexus.workbench.supplement_inventory import incomplete_discovery_errors
from aletheia_nexus.workbench.web.status_registry import StatusSpec, status_spec


def resolve_inventory_current_paths(
    inventory: dict[str, Any] | None,
    *,
    library: Any = None,
    main_pdf_sha256: str | None = None,
) -> dict[str, Any] | None:
    """Resolve current on-disk attachment paths via live library lookup without mutating receipts."""
    if not isinstance(inventory, dict) or not inventory:
        return None
    projected = deepcopy(inventory)
    by_role_sha: dict[tuple[str, str], str] = {}
    by_sha: dict[str, str] = {}
    if library is not None and hasattr(library, "scan"):
        try:
            papers = (library.scan() or {}).get("items") or []
        except Exception:
            papers = []
        for paper in papers:
            if not isinstance(paper, dict):
                continue
            if main_pdf_sha256 and paper.get("pdf_sha256") != main_pdf_sha256:
                continue
            for att in paper.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                sha = att.get("sha256")
                role = att.get("role")
                raw_path = att.get("path")
                if (
                    isinstance(sha, str)
                    and isinstance(raw_path, str)
                    and Path(raw_path).is_file()
                ):
                    if isinstance(role, str):
                        by_role_sha[(role, sha)] = raw_path
                    by_sha.setdefault(sha, raw_path)
    for entry in projected.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        delivery = entry.get("delivery")
        if not isinstance(delivery, dict):
            continue
        raw_cur = delivery.get("current_path") or delivery.get("path")
        if isinstance(raw_cur, str) and raw_cur and Path(raw_cur).is_file():
            delivery["current_path"] = raw_cur
            continue
        sha = delivery.get("sha256")
        role = entry.get("role")
        if isinstance(sha, str):
            found = (
                by_role_sha.get((str(role), sha)) if isinstance(role, str) else None
            ) or by_sha.get(sha)
            if found:
                if delivery.get("path") and delivery.get("path") != found:
                    delivery.setdefault("original_path", delivery["path"])
                delivery["current_path"] = found
    return projected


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
    attempt_status = str(delivery.get("attempt_status") or delivery_status)
    stop_reason = delivery.get("stop_reason")
    cancelled = bool(
        delivery.get("cancelled")
        or stop_reason == "CANCELLED"
        or delivery_status == "CANCELLED"
        or attempt_status == "CANCELLED"
    )
    inventory_reconciled = delivery.get("inventory_reconciled", True) is not False
    inventory_write_failed = bool(
        delivery.get("inventory_write_failed") or not inventory_reconciled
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
    file_limit_entries = [
        e for e in entries if (e.get("delivery") or {}).get("reason") == "FILE_LIMIT"
    ]
    file_limit_count = len(file_limit_entries)
    raw_file_limit = delivery.get("file_limit")
    file_limit_meta: dict[str, Any] = (
        raw_file_limit if isinstance(raw_file_limit, dict) else {}
    )
    file_limit_hint: str | None = None
    if file_limit_count > 0:
        max_files_val = file_limit_meta.get("max_files")
        suggested_val = file_limit_meta.get("suggested_min_max_files") or min(
            len(entries), 100
        )
        if max_files_val is not None:
            file_limit_hint = (
                f"有 {file_limit_count} 项候选因达到单篇 SI 总量上限（{max_files_val} 份，含已交付复用件）未下载；"
                f"如需补齐剩余附件，请将单篇 SI 上限提高至至少 {suggested_val} 后重试。"
            )
        else:
            file_limit_hint = (
                f"有 {file_limit_count} 项候选因达到单篇 SI 总量上限（FILE_LIMIT，含已交付复用件）未下载；"
                f"如需补齐剩余附件，请提高单篇 SI 上限后重试。"
            )
    stop_reason_label = (
        "最近一次重试已取消（累计已验证附件完整保留）"
        if cancelled and delivery_status == "COMPLETED"
        else "已取消（在取消边界停止，已落盘附件保持完整）"
        if cancelled
        else (str(stop_reason) if stop_reason else None)
    )

    return {
        "doi": inventory.get("doi") or "—",
        "completeness_spec": completeness_spec,
        "completeness_notice": "已核对适用路线与已知清单不构成整篇论文全部潜在 SI 的绝对完整保证（MATCHED ≠ 整篇已穷尽）。",
        "discovery_spec": status_spec("supplement", discovery_status),
        "delivery_spec": status_spec("supplement", delivery_status),
        "attempt_status": attempt_status,
        "stop_reason": stop_reason,
        "stop_reason_label": stop_reason_label,
        "cancelled": cancelled,
        "inventory_reconciled": inventory_reconciled,
        "inventory_write_failed": inventory_write_failed,
        "file_limit_count": file_limit_count,
        "file_limit_hint": file_limit_hint,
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
