"""Pure presenter for supplement_inventory.py reconciliation records."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from aletheia_nexus.services.supplement_evidence import (
    discovery_allows_completion,
    validate_inventory_payload,
)
from aletheia_nexus.workbench.supplement_inventory import incomplete_discovery_errors
from aletheia_nexus.workbench.task_view import (
    _is_unsafe_ordinary_text,
    sanitize_ordinary_text,
)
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
    manifests = [
        m for m in _as_list(source_inv.get("manifests")) if isinstance(m, dict)
    ]
    entries = [e for e in _as_list(source_inv.get("entries")) if isinstance(e, dict)]
    sources = [s for s in _as_list(source_inv.get("sources")) if isinstance(s, dict)]
    incomplete_errs = (
        incomplete_discovery_errors(validated_inv)
        if validated_inv is not None and "sources" in validated_inv
        else []
    )

    by_status = _as_dict(counts.get("by_status"))
    skipped_large = [
        e
        for e in entries
        if _as_dict(e.get("delivery")).get("status") == "SKIPPED_TOO_LARGE"
    ]
    excluded = [
        e for e in entries if _as_dict(e.get("delivery")).get("status") == "EXCLUDED"
    ]
    reference_only = [
        e
        for e in entries
        if _as_dict(e.get("delivery")).get("status") == "REFERENCE_ONLY"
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
                    if type(man.get("expected_count")) is int
                    and man["expected_count"] >= 0
                    else None
                ),
                "discovered_count": _as_nonneg_int(man.get("discovered_count"), 0),
                "delivered_count": _as_nonneg_int(man.get("delivered_count"), 0),
                "excluded_count": _as_nonneg_int(man.get("excluded_count"), 0),
                "listing_complete": bool(man.get("listing_complete")),
            }
        )

    completeness_code = (
        _as_str(source_inv.get("article_completeness"), "UNCONFIRMED") or "UNCONFIRMED"
    )
    completeness_spec: StatusSpec = status_spec("supplement", completeness_code)
    discovery = _as_dict(source_inv.get("discovery"))
    discovery_status = (
        _as_str(
            discovery.get("status"), "UNKNOWN" if not inventory_valid else "CHECKED"
        )
        or "CHECKED"
    )
    delivery = _as_dict(source_inv.get("delivery"))
    delivery_status = (
        _as_str(
            delivery.get("status"),
            "UNKNOWN" if not inventory_valid else "NOT_DELIVERED",
        )
        or "NOT_DELIVERED"
    )
    raw_stop_reason = delivery.get("stop_reason")
    stop_reason = raw_stop_reason if isinstance(raw_stop_reason, str) else None
    persisted = (
        delivery.get("persisted") if type(delivery.get("persisted")) is bool else None
    )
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
    attempt_status = _as_str(delivery.get("attempt_status"), delivery_status)
    cancelled = bool(
        (
            delivery.get("cancelled")
            if type(delivery.get("cancelled")) is bool
            else False
        )
        or stop_reason == "CANCELLED"
        or delivery_status == "CANCELLED"
        or attempt_status == "CANCELLED"
    )
    inventory_reconciled = delivery.get("inventory_reconciled", True) is not False
    inventory_write_failed = bool(
        delivery.get("inventory_write_failed") or not inventory_reconciled
    )
    saved_count = (
        sum(1 for e in entries if _as_dict(e.get("delivery")).get("status") == "SAVED")
        if entries
        else _as_nonneg_int(by_status.get("SAVED"), 0)
    )
    reused_count = (
        sum(1 for e in entries if _as_dict(e.get("delivery")).get("status") == "REUSED")
        if entries
        else _as_nonneg_int(by_status.get("REUSED"), 0)
    )
    rebuilt = bool(
        source_inv.get("rebuilt")
        or source_inv.get("inventory_rebuilt")
        or delivery.get("rebuilt")
        or delivery.get("inventory_rebuilt")
    )
    file_limit_entries = [
        e
        for e in entries
        if _as_dict(e.get("delivery")).get("status") == "NOT_ATTEMPTED"
        and _as_dict(e.get("delivery")).get("reason") == "FILE_LIMIT"
    ]
    file_limit_count = len(file_limit_entries)
    file_limit_candidates = []
    for e in file_limit_entries[:5]:
        raw_lbl = str(e.get("label") or e.get("id") or "")
        safe_lbl = (
            raw_lbl
            if raw_lbl and not _is_unsafe_ordinary_text(raw_lbl)
            else str(e.get("id") or "未命名候选")
        )
        file_limit_candidates.append(
            {
                "id": str(e.get("id") or ""),
                "label": safe_lbl,
                "role": str(e.get("role") or "SUPPLEMENT"),
            }
        )
    discovery_issues = _as_list(discovery.get("issues"))
    bounded_exclusion_reasons = {
        "PEER_REVIEW_EXCLUDED",
        "ROLE_EXCLUDED",
        "EXPLICITLY_EXCLUDED",
    }
    # Older inventories store source status only in the final attempt.
    scope_sources = []
    for src in sources:
        attempts = _as_list(src.get("attempts"))
        last = _as_dict(attempts[-1]) if attempts else {}
        scope_sources.append({**src, "status": src.get("status") or last.get("status")})
    scope_complete = discovery_allows_completion(discovery, sources=scope_sources)
    projected_discovery_issues: list[dict[str, Any]] = []
    bounded_exclusions: list[dict[str, Any]] = []
    blocking_discovery_issues: list[dict[str, Any]] = []
    for iss in discovery_issues:
        if isinstance(iss, dict):
            code = _as_str(
                iss.get("reason") or iss.get("code") or iss.get("status"),
                "DISCOVERY_INCOMPLETE",
            )
            attempt_reason = _as_str(iss.get("attempt_reason"))
            src_id = _as_str(iss.get("source"))
        else:
            code = _as_str(iss, "DISCOVERY_INCOMPLETE") or "DISCOVERY_INCOMPLETE"
            attempt_reason = ""
            src_id = ""
        is_bounded = (
            code in bounded_exclusion_reasons
            or attempt_reason in bounded_exclusion_reasons
            or (
                code == "NOT_CHECKED"
                and attempt_reason == "EXPLICIT_PAGE_SCOPE"
                and scope_complete
            )
        )
        spec_code = (
            attempt_reason
            if attempt_reason
            in {"EXPLICIT_PAGE_SCOPE", "ROLE_EXCLUDED", "PEER_REVIEW_EXCLUDED"}
            else code
        )
        item_proj = {
            "code": code,
            "attempt_reason": attempt_reason or None,
            "source": src_id or None,
            "bounded": is_bounded,
            "status_spec": status_spec("supplement", spec_code),
        }
        projected_discovery_issues.append(item_proj)
        if is_bounded:
            bounded_exclusions.append(item_proj)
        else:
            blocking_discovery_issues.append(item_proj)

    for e in excluded:
        deliv = _as_dict(e.get("delivery"))
        ex_reason = (
            _as_str(deliv.get("reason") or e.get("exclusion_reason"), "ROLE_EXCLUDED")
            or "ROLE_EXCLUDED"
        )
        bounded_exclusions.append(
            {
                "code": ex_reason,
                "attempt_reason": ex_reason,
                "source": _as_str(e.get("role"), "PEER_REVIEW") or "PEER_REVIEW",
                "bounded": True,
                "status_spec": status_spec("supplement", ex_reason),
            }
        )

    discovery_complete = bool(
        inventory_valid
        and (
            (discovery_status == "CHECKED" and not blocking_discovery_issues)
            or (
                discovery_status == "INCOMPLETE"
                and bool(projected_discovery_issues)
                and not blocking_discovery_issues
                and scope_complete
            )
        )
    )
    discovery_incomplete = bool(
        inventory_valid
        and not discovery_complete
        and (
            discovery_status == "INCOMPLETE"
            or bool(blocking_discovery_issues)
            or bool(incomplete_errs)
        )
    )

    conflict_items: list[dict[str, Any]] = []
    for e in entries:
        deliv = _as_dict(e.get("delivery"))
        d_status = _as_str(deliv.get("status"))
        d_reason = _as_str(deliv.get("reason") or deliv.get("evidence_issue"))
        if d_status in {"FILE_CONFLICT", "NEEDS_REVIEW"} or d_reason == "FILE_CONFLICT":
            raw_path = _as_str(deliv.get("path") or deliv.get("resolved_path"))
            fname = (
                Path(raw_path).name
                if raw_path
                else (_as_str(e.get("label")) or _as_str(e.get("id")) or "冲突文件")
            )
            conflict_items.append(
                {
                    "id": _as_str(e.get("id")),
                    "filename": fname,
                    "role": _as_str(e.get("role"), "SUPPLEMENT") or "SUPPLEMENT",
                    "code": "FILE_CONFLICT"
                    if d_reason == "FILE_CONFLICT" or d_status == "FILE_CONFLICT"
                    else d_status,
                    "reason": sanitize_ordinary_text(
                        deliv.get("conflict_reason")
                        or deliv.get("message")
                        or d_reason,
                        fallback_code="FILE_CONFLICT",
                    ),
                }
            )
    conflict_count = max(
        len(conflict_items),
        _as_nonneg_int(counts.get("conflict_count"), 0),
        _as_nonneg_int(by_status.get("FILE_CONFLICT"), 0),
    )

    temp_diag_sources = [
        *_as_list(source_inv.get("temp_diagnostics")),
        *_as_list(source_inv.get("cleanup_diagnostics")),
        *_as_list(source_inv.get("diagnostics")),
        *_as_list(delivery.get("temp_diagnostics")),
    ]
    foreign_parts: list[dict[str, Any]] = []
    seen_foreign: set[tuple[str, str]] = set()
    for td in temp_diag_sources:
        if not isinstance(td, dict):
            continue
        td_status = _as_str(td.get("status") or td.get("code"))
        if td_status not in {
            "FOREIGN_PART_RETAINED",
            "UNKNOWN_TEMP_ARTIFACT",
            "TEMP_CLEANUP_DEFERRED",
        }:
            continue
        raw_tp = _as_str(td.get("filename") or td.get("name") or td.get("path"))
        leaf = Path(raw_tp).name if raw_tp else "未命名临时文件"
        key = (td_status, leaf)
        if key in seen_foreign:
            continue
        seen_foreign.add(key)
        foreign_parts.append(
            {
                "code": td_status,
                "filename": leaf,
                "status_spec": status_spec("supplement", td_status),
            }
        )
    foreign_part_count = len(foreign_parts)

    discovery_truncated = any(bool(r.get("truncated")) for r in route_rows) or any(
        isinstance(iss, dict) and iss.get("reason") == "DISCOVERY_LIMIT"
        for iss in discovery_issues
    )
    cancelled_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "CANCELLED"
    ) or _as_nonneg_int(by_status.get("CANCELLED"), 0)
    not_attempted_count = sum(
        1
        for e in entries
        if _as_dict(e.get("delivery")).get("status") == "NOT_ATTEMPTED"
    ) or _as_nonneg_int(by_status.get("NOT_ATTEMPTED"), 0)
    failed_count = sum(
        1 for e in entries if _as_dict(e.get("delivery")).get("status") == "FAILED"
    ) or _as_nonneg_int(by_status.get("FAILED"), 0)
    stop_reason_label = (
        "最近一次重试已取消（累计已验证附件完整保留）"
        if cancelled and delivery_status == "COMPLETED"
        else "已取消（在取消边界停止，已落盘附件保持完整）"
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
    limit_details = _as_dict(delivery.get("file_limit"))
    suggested = _as_nonneg_int(limit_details.get("suggested_min_max_files"), 0)
    limit_target = (
        f"至 {suggested}"
        if suggested > _as_nonneg_int(limit_details.get("max_files"), 0)
        else ""
    )
    file_limit_notice = (
        f"尚有 {file_limit_count} 项候选受单篇数量上限（FILE_LIMIT）未尝试；"
        f"如需补齐剩余材料，请调高“每篇最多获取 SI 数量”{limit_target} 后发起恢复（已有附件将自动复用）。"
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
        "attempt_status": attempt_status,
        "discovery_complete": discovery_complete,
        "discovery_incomplete": discovery_incomplete,
        "discovery_issues": projected_discovery_issues,
        "blocking_discovery_issues": blocking_discovery_issues,
        "bounded_exclusions": bounded_exclusions,
        "delivery_spec": status_spec("supplement", effective_delivery_status),
        "stop_reason": stop_reason,
        "stop_reason_label": stop_reason_label,
        "cancelled": cancelled,
        "inventory_reconciled": inventory_reconciled,
        "inventory_write_failed": inventory_write_failed,
        "file_limit_hint": file_limit_notice,
        "persisted": persisted,
        "persistence_incomplete": persistence_incomplete,
        "persistence_error": persistence_error,
        "persistence_error_type": persistence_error_type,
        "persistence_notice": persistence_notice,
        "expected_count": expected_total if has_expected else None,
        "discovered_candidates": _as_nonneg_int(
            counts.get("discovered_candidates"), len(entries)
        ),
        "unique_delivered_files": unique_delivered_files,
        "saved_count": saved_count,
        "reused_count": reused_count,
        "rebuilt": rebuilt,
        "inventory_rebuilt": rebuilt,
        "conflict_count": conflict_count,
        "conflict_items": conflict_items,
        "foreign_part_count": foreign_part_count,
        "foreign_parts": foreign_parts,
        "file_limit_count": file_limit_count,
        "file_limit_candidates": file_limit_candidates,
        "file_limit_notice": file_limit_notice,
        "discovery_truncated": discovery_truncated,
        "skipped_too_large_count": len(skipped_large)
        or _as_nonneg_int(by_status.get("SKIPPED_TOO_LARGE"), 0),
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
