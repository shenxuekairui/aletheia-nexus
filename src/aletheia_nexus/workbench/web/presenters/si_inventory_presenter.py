"""Pure presenter for supplement_inventory.py reconciliation records."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.services.supplement_evidence import validate_inventory_payload
from aletheia_nexus.workbench.supplement_inventory import incomplete_discovery_errors
from aletheia_nexus.workbench.web.status_registry import StatusSpec, status_spec


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_nonneg_int(value: Any, default: int = 0) -> int:
    if type(value) is int and value >= 0:
        return value
    return default


def _as_str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def summarize_si_inventory(inventory: dict[str, Any] | None) -> dict[str, Any] | None:
    """Project supplement_inventory JSON into six-dimension UI metrics without overclaiming completeness."""
    if not isinstance(inventory, dict) or not inventory:
        return None
    validated_inv, validation_errors = validate_inventory_payload(inventory)
    inventory_valid = validated_inv is not None
    source_inv = validated_inv if validated_inv is not None else inventory

    counts = _as_dict(source_inv.get("counts"))
    manifests = [m for m in _as_list(source_inv.get("manifests")) if isinstance(m, dict)]
    entries = [e for e in _as_list(source_inv.get("entries")) if isinstance(e, dict)]
    sources = [s for s in _as_list(source_inv.get("sources")) if isinstance(s, dict)]
    incomplete_errs = (
        incomplete_discovery_errors(validated_inv)
        if validated_inv is not None and "sources" in validated_inv
        else []
    )

    by_status = _as_dict(counts.get("by_status"))
    skipped_large = [
        e for e in entries if _as_dict(e.get("delivery")).get("status") == "SKIPPED_TOO_LARGE"
    ]
    excluded = [
        e for e in entries if _as_dict(e.get("delivery")).get("status") == "EXCLUDED"
    ]
    reference_only = [
        e for e in entries if _as_dict(e.get("delivery")).get("status") == "REFERENCE_ONLY"
    ]

    expected_total = sum(
        m["expected_count"]
        for m in manifests
        if type(m.get("expected_count")) is int and m["expected_count"] >= 0
    )
    has_expected = any(
        type(m.get("expected_count")) is int and m["expected_count"] >= 0
        for m in manifests
    )

    route_rows: list[dict[str, Any]] = []
    for src in sources:
        attempts = [a for a in _as_list(src.get("attempts")) if isinstance(a, dict)]
        latest = attempts[-1] if attempts else {}
        st = _as_str(latest.get("status"), "NOT_CHECKED") or "NOT_CHECKED"
        route_rows.append(
            {
                "id": _as_str(src.get("id"), "—") or "—",
                "kind": _as_str(src.get("kind"), "—") or "—",
                "transport": _as_str(latest.get("transport"), "http") or "http",
                "status_spec": status_spec("supplement", st),
                "candidate_count": len(_as_list(latest.get("candidate_ids"))),
                "truncated": bool(latest.get("truncated")),
                "error_count": len(_as_list(latest.get("errors"))),
            }
        )

    manifest_rows: list[dict[str, Any]] = []
    for man in manifests:
        man_status = _as_str(man.get("status"), "UNCONFIRMED") or "UNCONFIRMED"
        manifest_rows.append(
            {
                "status_spec": status_spec("supplement", man_status),
                "expected_count": (
                    man["expected_count"]
                    if type(man.get("expected_count")) is int and man["expected_count"] >= 0
                    else None
                ),
                "discovered_count": _as_nonneg_int(man.get("discovered_count"), 0),
                "delivered_count": _as_nonneg_int(man.get("delivered_count"), 0),
                "excluded_count": _as_nonneg_int(man.get("excluded_count"), 0),
                "listing_complete": bool(man.get("listing_complete")),
            }
        )

    completeness_code = _as_str(source_inv.get("article_completeness"), "UNCONFIRMED") or "UNCONFIRMED"
    completeness_spec: StatusSpec = status_spec("supplement", completeness_code)
    discovery = _as_dict(source_inv.get("discovery"))
    discovery_status = _as_str(discovery.get("status"), "UNKNOWN" if not inventory_valid else "CHECKED") or "CHECKED"
    delivery = _as_dict(source_inv.get("delivery"))
    delivery_status = _as_str(delivery.get("status"), "UNKNOWN" if not inventory_valid else "NOT_DELIVERED") or "NOT_DELIVERED"
    raw_stop_reason = delivery.get("stop_reason")
    stop_reason = raw_stop_reason if isinstance(raw_stop_reason, str) else None
    persisted = delivery.get("persisted") if type(delivery.get("persisted")) is bool else None
    persistence_error = (
        delivery.get("persistence_error")
        if isinstance(delivery.get("persistence_error"), dict)
        else None
    )
    persistence_incomplete = (persisted is False) or (
        delivery_status == "PERSISTENCE_INCOMPLETE"
    )
    effective_delivery_status = (
        "PERSISTENCE_INCOMPLETE" if persistence_incomplete else delivery_status
    )
    cancelled = bool(
        (delivery.get("cancelled") if type(delivery.get("cancelled")) is bool else False)
        or stop_reason == "CANCELLED"
        or delivery_status == "CANCELLED"
    )
    saved_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "SAVED"
    ) or _as_nonneg_int(by_status.get("SAVED"), 0)
    reused_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "REUSED"
    ) or _as_nonneg_int(by_status.get("REUSED"), 0)
    file_limit_entries = [
        e
        for e in entries
        if _as_dict(e.get("delivery")).get("status") == "NOT_ATTEMPTED"
        and _as_dict(e.get("delivery")).get("reason") == "FILE_LIMIT"
    ]
    file_limit_count = len(file_limit_entries)
    file_limit_candidates = [
        {
            "id": str(e.get("id") or ""),
            "label": str(e.get("label") or e.get("id") or ""),
            "role": str(e.get("role") or "SUPPLEMENT"),
        }
        for e in file_limit_entries[:5]
    ]
    discovery_issues = _as_list(discovery.get("issues"))
    discovery_truncated = any(bool(r.get("truncated")) for r in route_rows) or any(
        isinstance(iss, dict) and iss.get("reason") == "DISCOVERY_LIMIT"
        for iss in discovery_issues
    )
    cancelled_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "CANCELLED"
    ) or _as_nonneg_int(by_status.get("CANCELLED"), 0)
    not_attempted_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "NOT_ATTEMPTED"
    ) or _as_nonneg_int(by_status.get("NOT_ATTEMPTED"), 0)
    failed_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "FAILED"
    ) or _as_nonneg_int(by_status.get("FAILED"), 0)
    stop_reason_label = (
        "已取消（在取消边界停止，已落盘附件保持完整）"
        if cancelled
        else (stop_reason if stop_reason else None)
    )
    unique_delivered_files = _as_nonneg_int(counts.get("unique_delivered_files"), 0)
    persistence_error_type = (
        str(persistence_error.get("error") or persistence_error.get("status") or "")
        if persistence_error
        else ""
    ) or None
    persistence_notice = (
        f"已交付但持久化未完成：已保存 {unique_delivered_files} 份附件与单件回执，"
        f"但 .si-inventory.json 写入失败（{persistence_error_type or 'SI_INVENTORY_WRITE_FAILED'}）。"
        "恢复写入权限后可从恢复入口重建清单，无需重复下载。"
        if persistence_incomplete
        else None
    )
    file_limit_notice = (
        f"尚有 {file_limit_count} 项候选受单篇数量上限（FILE_LIMIT）未尝试；"
        "如需补齐剩余材料，请调高“每篇最多获取 SI 数量”后发起恢复（已有附件将自动复用）。"
        if file_limit_count > 0
        else None
    )
    validation_notice = None
    if not inventory_valid and validation_errors:
        bad_fields = "、".join(
            str(err.get("field") or "")
            for err in validation_errors[:3]
            if isinstance(err, dict) and err.get("field")
        )
        validation_notice = (
            f"SI 批次清单结构或字段类型校验未通过（{bad_fields or '格式错误'}），"
            "已安全降级展示并停用不安全统计；请核对磁盘文件或重建清单。"
        )
    resolved_path = _as_str(source_inv.get("resolved_path")) or None
    historical_path = _as_str(source_inv.get("historical_path")) or None

    return {
        "doi": _as_str(source_inv.get("doi"), "—") or "—",
        "inventory_valid": inventory_valid,
        "validation_errors": validation_errors,
        "validation_notice": validation_notice,
        "resolved_path": resolved_path,
        "historical_path": historical_path,
        "completeness_spec": completeness_spec,
        "completeness_notice": "已核对适用路线与已知清单不构成整篇论文全部潜在 SI 的绝对完整保证（MATCHED ≠ 整篇已穷尽）。",
        "discovery_spec": status_spec("supplement", discovery_status),
        "delivery_spec": status_spec("supplement", effective_delivery_status),
        "stop_reason": stop_reason,
        "stop_reason_label": stop_reason_label,
        "cancelled": cancelled,
        "persisted": persisted,
        "persistence_incomplete": persistence_incomplete,
        "persistence_error": persistence_error,
        "persistence_error_type": persistence_error_type,
        "persistence_notice": persistence_notice,
        "expected_count": expected_total if has_expected else None,
        "discovered_candidates": _as_nonneg_int(counts.get("discovered_candidates"), len(entries)),
        "unique_delivered_files": unique_delivered_files,
        "saved_count": saved_count,
        "reused_count": reused_count,
        "file_limit_count": file_limit_count,
        "file_limit_candidates": file_limit_candidates,
        "file_limit_notice": file_limit_notice,
        "discovery_truncated": discovery_truncated,
        "skipped_too_large_count": len(skipped_large) or _as_nonneg_int(by_status.get("SKIPPED_TOO_LARGE"), 0),
        "excluded_count": len(excluded) or _as_nonneg_int(by_status.get("EXCLUDED"), 0),
        "cancelled_count": cancelled_count,
        "not_attempted_count": not_attempted_count,
        "failed_count": failed_count,
        "reference_only_count": (
            len(reference_only)
            or _as_nonneg_int(counts.get("non_material_candidates"), 0)
            or _as_nonneg_int(by_status.get("REFERENCE_ONLY"), 0)
        ),
        "incomplete_errors": incomplete_errs,
        "route_rows": route_rows,
        "manifest_rows": manifest_rows,
    }
