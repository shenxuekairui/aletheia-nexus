"""Source-scoped SI accounting; no network, file mutation, or absence inference."""

from __future__ import annotations

import hashlib
from collections import Counter
from copy import deepcopy
from typing import Any

from aletheia_nexus.core.urls import redact_url_for_record

SCHEMA = "aletheia-nexus/supplement-inventory/v1"
DELIVERED = {"SAVED", "REUSED"}
CLEAR = {"DISCOVERED", "NOT_FOUND", "COMPLETED"}


def candidate_id(item):
    # Preserve query strings in identity, including signed URLs, but never log them.
    value = item["role"] + "\n" + item["url"]
    return "sic_" + hashlib.sha256(value.encode()).hexdigest()[:24]


def _safe(value):
    if isinstance(value, dict):
        return {k: _safe(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_safe(v) for v in value]
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return redact_url_for_record(value)
    return value


def record_source(sources, key, kind, result, *, items=None, transport="http"):
    """Append an attempt. Only a later attempt at the same source can supersede it."""
    candidates = result.get("items", []) if items is None else items
    source = next((s for s in sources if s["id"] == key), None)
    if source is None:
        source = {"id": key, "kind": kind, "attempts": []}
        sources.append(source)
    attempt = {
        "status": result.get("status", "FAILED"),
        "transport": transport,
        "page": result.get("page_url"),
        "reason": result.get("reason"),
        "candidate_ids": list(dict.fromkeys(candidate_id(i) for i in candidates)),
        "errors": result.get("errors", []),
        "excluded": result.get("excluded", []),
        "truncated": bool(result.get("truncated")),
        "manifests": result.get("manifests", []),
    }
    source["attempts"].append(_safe(attempt))


def record_delivery(deliveries, attachment, result):
    deliveries.append(
        {
            "candidate_id": candidate_id(attachment),
            **_safe(
                {
                    k: result[k]
                    for k in (
                        "status",
                        "reason",
                        "sha256",
                        "path",
                        "source_record",
                        "error",
                        "error_type",
                        "size_bytes",
                        "limit_bytes",
                        "parseable",
                        "unparseable_reason",
                        "integrity_depth",
                    )
                    if k in result
                }
            ),
        }
    )


def incomplete_discovery_errors(inventory):
    errors = []
    for source in inventory["sources"]:
        latest = source["attempts"][-1]
        if (
            latest["status"] not in CLEAR | {"NOT_SUPPORTED", "NOT_CHECKED"}
            or latest["errors"]
            or latest["truncated"]
            or any(item.get("role") for item in latest["excluded"])
        ):
            errors.append({"status": "DISCOVERY_INCOMPLETE", "source": source["id"]})
    if not errors and not any(s["status"] in CLEAR for s in inventory["sources"]):
        errors.append(
            {"status": "DISCOVERY_INCOMPLETE", "reason": "NO_SUCCESSFUL_CHECK"}
        )
    return errors


def reconcile_inventory(doi, sources, candidates):
    """Account for every discovered candidate separately from unique saved files.

    A matched official manifest proves that manifest's delivery only. It cannot
    prove that an article has no additional SI on another route or version.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for source in _safe(sources):
        if source["id"] in grouped:
            grouped[source["id"]]["attempts"].extend(source["attempts"])
        else:
            grouped[source["id"]] = source
    sources = list(grouped.values())
    entries: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = candidate_id(candidate)
        entry = entries.setdefault(
            key,
            {
                "id": key,
                "role": candidate["role"],
                "source_url": redact_url_for_record(candidate["url"]),
                "source_url_sha256": hashlib.sha256(
                    candidate["url"].encode()
                ).hexdigest(),
                "label": _safe(candidate.get("label")),
                "sources": [],
                "expected_size": candidate.get("expected_size"),
                "expected_md5": candidate.get("expected_md5"),
            },
        )
        for field in ("expected_size", "expected_md5"):
            if entry[field] is None:
                entry[field] = candidate.get(field)
            elif candidate.get(field) not in (None, entry[field]):
                entry.setdefault("conflicts", []).append(field)
    issues = [
        {"candidate_id": e["id"], "reason": "METADATA_CONFLICT"}
        for e in entries.values()
        if e.get("conflicts")
    ]
    manifests: list[dict[str, Any]] = []
    for source in sources:
        latest = source["attempts"][-1]
        source["status"] = latest["status"]
        source["truncated"] = latest["truncated"]
        for attempt in source["attempts"]:
            for key in attempt["candidate_ids"]:
                if key in entries and source["id"] not in entries[key]["sources"]:
                    entries[key]["sources"].append(source["id"])
        if latest["status"] not in CLEAR | {"NOT_SUPPORTED"}:
            issues.append({"source": source["id"], "reason": latest["status"]})
        if latest["errors"]:
            issues.append({"source": source["id"], "reason": "SOURCE_ERRORS"})
        if latest["truncated"]:
            issues.append({"source": source["id"], "reason": "DISCOVERY_LIMIT"})
        if any(i.get("role") for i in latest["excluded"]):
            issues.append({"source": source["id"], "reason": "UNRESOLVED_LINKS"})
        manifests.extend({**m, "source": source["id"]} for m in latest["manifests"])

    if not sources:
        issues.append({"reason": "NO_CHECKED_SOURCES"})
    return reconcile_delivery(
        {
            "doi": doi,
            "sources": sources,
            "entries": list(entries.values()),
            "manifests": manifests,
            "discovery": {"issues": issues},
        }
    )


def reconcile_delivery(
    inventory, deliveries=(), *, excluded_roles=(), max_files=None, stop_reason=None
):
    inventory = deepcopy(inventory)
    entries = {e["id"]: e for e in inventory["entries"]}
    sources, manifests = inventory["sources"], inventory["manifests"]
    issues = inventory["discovery"]["issues"]
    outcomes = {d["candidate_id"]: d for d in _safe(deliveries)}
    selected = [e for e in entries.values() if e["role"] not in excluded_roles]
    over_limit = (
        {e["id"] for e in selected[max_files:]} if max_files is not None else set()
    )
    for entry in entries.values():
        result = outcomes.get(entry["id"])
        if result:
            entry["delivery"] = {k: v for k, v in result.items() if k != "candidate_id"}
        else:
            reason = (
                "ROLE_EXCLUDED"
                if entry["role"] in excluded_roles
                else "FILE_LIMIT"
                if entry["id"] in over_limit
                else stop_reason or "NOT_ATTEMPTED"
            )
            entry["delivery"] = {
                "status": "EXCLUDED" if reason == "ROLE_EXCLUDED" else "NOT_ATTEMPTED",
                "reason": reason,
            }

    for manifest in manifests:
        ids = list(dict.fromkeys(manifest.get("candidate_ids", [])))
        delivered_count = sum(
            entries.get(key, {}).get("delivery", {}).get("status") in DELIVERED
            for key in ids
        )
        expected = manifest.get("expected_count")
        complete = bool(manifest.get("listing_complete"))
        excluded = sum(
            entries.get(key, {}).get("delivery", {}).get("status") == "EXCLUDED"
            for key in ids
        )
        manifest.update(
            discovered_count=len(ids),
            delivered_count=delivered_count,
            excluded_count=excluded,
            unresolved_declared_count=max(0, expected - len(ids))
            if expected is not None
            else None,
            missing_candidate_ids=[
                key
                for key in ids
                if entries.get(key, {}).get("delivery", {}).get("status")
                not in DELIVERED
            ],
        )
        manifest["status"] = (
            "UNCONFIRMED"
            if not complete or expected is None
            else "CONFLICT"
            if any(entries.get(key, {}).get("conflicts") for key in ids)
            else "MISMATCH"
            if expected != len(ids)
            else "MATCHED_ALL_EXCLUDED"
            if expected > 0 and delivered_count == 0 and excluded == expected
            else "MATCHED"
            if delivered_count + excluded == expected
            else "INCOMPLETE"
        )

    counts = Counter(entry["delivery"]["status"] for entry in entries.values())
    delivered = [e for e in entries.values() if e["delivery"]["status"] in DELIVERED]
    unique = {(e["role"], e["delivery"].get("sha256") or e["id"]) for e in delivered}
    material = [
        e
        for e in selected
        if e["delivery"]["status"] not in {"REFERENCE_ONLY", "EXCLUDED"}
    ]
    all_processed = bool(material) and all(
        e["delivery"]["status"] in DELIVERED for e in material
    )
    is_cancelled = stop_reason == "CANCELLED"
    is_aborted = stop_reason == "ABORTED"
    if is_cancelled:
        delivery_status = "PARTIAL" if delivered else "CANCELLED"
    elif is_aborted:
        delivery_status = "PARTIAL" if delivered else "ABORTED"
    else:
        delivery_status = (
            "COMPLETED"
            if all_processed
            else "PARTIAL"
            if delivered
            else "NOT_DELIVERED"
        )
    delivery_payload: dict[str, Any] = {
        "status": delivery_status,
        "attempt_status": "CANCELLED"
        if is_cancelled
        else "ABORTED"
        if is_aborted
        else delivery_status,
        "all_selected_candidates_delivered": False
        if (is_cancelled or is_aborted)
        else all_processed,
    }
    if stop_reason is not None:
        delivery_payload["stop_reason"] = stop_reason
    if is_cancelled:
        delivery_payload["cancelled"] = True
    if over_limit and max_files is not None:
        delivery_payload["file_limit"] = {
            "max_files": max_files,
            "blocked_count": len(over_limit),
            "limit_scope": "per_paper_total",
            "suggested_min_max_files": min(len(selected), 100),
        }
    return {
        "schema": SCHEMA,
        "doi": inventory["doi"],
        "article_completeness": "UNCONFIRMED",
        "completeness_reason": "CHECKED_ROUTES_ARE_NOT_AN_EXHAUSTIVE_ARTICLE_MANIFEST",
        "discovery": {
            "status": "INCOMPLETE" if issues else "CHECKED",
            "issues": issues,
        },
        "delivery": delivery_payload,
        "counts": {
            "discovered_candidates": len(entries),
            "selected_candidates": len(material),
            "non_material_candidates": counts["REFERENCE_ONLY"],
            "delivered_candidates": len(delivered),
            "unique_delivered_files": len(unique),
            "by_status": dict(counts),
        },
        "sources": sources,
        "manifests": manifests,
        "entries": list(entries.values()),
    }


def preserve_verified_inventory_on_cancel(
    previous_inventory: dict[str, Any],
    *,
    verify_entry,
    excluded_roles=(),
    stop_reason: str = "CANCELLED",
    cancel_source_id: str = "article",
    cancel_source_kind: str = "official_article",
) -> dict[str, Any]:
    """Re-verify on-disk deliveries from an existing inventory before persisting a cancel snapshot.

    Never erases valid on-disk deliveries with an empty discovery snapshot, and never
    counts missing or tampered files as delivered.
    """
    inventory = deepcopy(previous_inventory)
    raw_entries = list(inventory.get("entries") or [])
    entries: dict[str, dict[str, Any]] = {}
    for entry in raw_entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        prev_delivery = entry.get("delivery")
        prev_delivery = dict(prev_delivery) if isinstance(prev_delivery, dict) else {}
        if prev_delivery.get("status") in DELIVERED:
            verified = verify_entry(entry)
            if isinstance(verified, dict) and verified:
                entry["delivery"] = _safe(verified)
            else:
                entry["delivery"] = {
                    "status": "MISSING_ON_DISK",
                    "reason": "DELIVERED_FILE_MISSING",
                    "previous_status": prev_delivery.get("status"),
                }
        elif not prev_delivery:
            entry["delivery"] = {
                "status": "NOT_ATTEMPTED",
                "reason": stop_reason,
            }
        entries[str(entry["id"])] = entry

    sources = list(inventory.get("sources") or [])
    record_source(
        sources,
        cancel_source_id,
        cancel_source_kind,
        {"status": stop_reason, "reason": stop_reason},
    )
    manifests = list(inventory.get("manifests") or [])
    for manifest in manifests:
        ids = list(dict.fromkeys(manifest.get("candidate_ids", [])))
        delivered_count = sum(
            entries.get(key, {}).get("delivery", {}).get("status") in DELIVERED
            for key in ids
        )
        expected = manifest.get("expected_count")
        complete = bool(manifest.get("listing_complete"))
        excluded = sum(
            entries.get(key, {}).get("delivery", {}).get("status") == "EXCLUDED"
            for key in ids
        )
        manifest.update(
            discovered_count=len(ids),
            delivered_count=delivered_count,
            excluded_count=excluded,
            unresolved_declared_count=max(0, expected - len(ids))
            if expected is not None
            else None,
            missing_candidate_ids=[
                key
                for key in ids
                if entries.get(key, {}).get("delivery", {}).get("status")
                not in DELIVERED
            ],
        )
        manifest["status"] = (
            "UNCONFIRMED"
            if not complete or expected is None
            else "CONFLICT"
            if any(entries.get(key, {}).get("conflicts") for key in ids)
            else "MISMATCH"
            if expected != len(ids)
            else "MATCHED_ALL_EXCLUDED"
            if expected > 0 and delivered_count == 0 and excluded == expected
            else "MATCHED"
            if delivered_count + excluded == expected
            else "INCOMPLETE"
        )

    counts = Counter(
        (entry.get("delivery") or {}).get("status", "NOT_ATTEMPTED")
        for entry in entries.values()
    )
    delivered = [
        e
        for e in entries.values()
        if (e.get("delivery") or {}).get("status") in DELIVERED
    ]
    unique = {
        (e.get("role"), (e.get("delivery") or {}).get("sha256") or e["id"])
        for e in delivered
    }
    selected = [e for e in entries.values() if e.get("role") not in excluded_roles]
    material = [
        e
        for e in selected
        if (e.get("delivery") or {}).get("status") not in {"REFERENCE_ONLY", "EXCLUDED"}
    ]
    all_verified_delivered = bool(material) and all(
        (e.get("delivery") or {}).get("status") in DELIVERED for e in material
    )
    is_cancelled = stop_reason == "CANCELLED"
    if all_verified_delivered:
        delivery_status = "COMPLETED"
    elif delivered:
        delivery_status = "PARTIAL"
    else:
        delivery_status = "CANCELLED" if is_cancelled else "NOT_DELIVERED"

    delivery_payload: dict[str, Any] = {
        "status": delivery_status,
        "attempt_status": "CANCELLED" if is_cancelled else stop_reason,
        "all_selected_candidates_delivered": all_verified_delivered,
        "stop_reason": stop_reason,
        "preserved_previous_deliveries": bool(delivered),
    }
    if is_cancelled:
        delivery_payload["cancelled"] = True

    prev_discovery = inventory.get("discovery")
    prev_issues = (
        list(prev_discovery.get("issues") or [])
        if isinstance(prev_discovery, dict)
        else []
    )
    cancel_issue = {"source": cancel_source_id, "reason": stop_reason}
    if cancel_issue not in prev_issues:
        prev_issues.append(cancel_issue)

    return {
        "schema": SCHEMA,
        "doi": inventory.get("doi"),
        "article_completeness": "UNCONFIRMED",
        "completeness_reason": "CHECKED_ROUTES_ARE_NOT_AN_EXHAUSTIVE_ARTICLE_MANIFEST",
        "discovery": {
            "status": "INCOMPLETE",
            "issues": prev_issues,
        },
        "delivery": delivery_payload,
        "counts": {
            "discovered_candidates": len(entries),
            "selected_candidates": len(material),
            "non_material_candidates": counts["REFERENCE_ONLY"],
            "delivered_candidates": len(delivered),
            "unique_delivered_files": len(unique),
            "by_status": dict(counts),
        },
        "sources": sources,
        "manifests": manifests,
        "entries": list(entries.values()),
    }


__all__ = [
    "SCHEMA",
    "DELIVERED",
    "CLEAR",
    "candidate_id",
    "record_source",
    "record_delivery",
    "incomplete_discovery_errors",
    "reconcile_inventory",
    "reconcile_delivery",
    "preserve_verified_inventory_on_cancel",
]
