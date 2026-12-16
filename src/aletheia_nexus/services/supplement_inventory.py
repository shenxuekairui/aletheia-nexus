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
    if result.get("file_doi_aliases"):
        attempt["file_doi_aliases"] = result["file_doi_aliases"]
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
    if not isinstance(inventory, dict):
        return [{"status": "DISCOVERY_INCOMPLETE", "reason": "INVALID_INVENTORY"}]
    raw_sources = inventory.get("sources")
    if not isinstance(raw_sources, (list, tuple)):
        return [{"status": "DISCOVERY_INCOMPLETE", "reason": "INVALID_SOURCES"}]
    errors: list[dict[str, Any]] = []
    for source in raw_sources:
        if not isinstance(source, dict):
            errors.append(
                {"status": "DISCOVERY_INCOMPLETE", "reason": "INVALID_SOURCE"}
            )
            continue
        attempts = source.get("attempts")
        if (
            not isinstance(attempts, (list, tuple))
            or not attempts
            or not isinstance(attempts[-1], dict)
        ):
            errors.append(
                {"status": "DISCOVERY_INCOMPLETE", "source": source.get("id")}
            )
            continue
        latest = attempts[-1]
        excluded = latest.get("excluded")
        has_excluded_role = isinstance(excluded, (list, tuple)) and any(
            isinstance(item, dict) and item.get("role") for item in excluded
        )
        if (
            latest.get("status") not in CLEAR | {"NOT_SUPPORTED", "NOT_CHECKED"}
            or latest.get("errors")
            or latest.get("truncated")
            or has_excluded_role
        ):
            errors.append(
                {"status": "DISCOVERY_INCOMPLETE", "source": source.get("id")}
            )
    if not errors and not any(
        isinstance(s, dict) and s.get("status") in CLEAR for s in raw_sources
    ):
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
            issue_entry: dict[str, Any] = {
                "source": source["id"],
                "reason": latest["status"],
            }
            if latest["status"] == "NOT_CHECKED" and latest.get("reason") is not None:
                issue_entry["attempt_reason"] = latest.get("reason")
            issues.append(issue_entry)
        if latest["errors"]:
            issues.append({"source": source["id"], "reason": "SOURCE_ERRORS"})
        if latest["truncated"]:
            issues.append({"source": source["id"], "reason": "DISCOVERY_LIMIT"})
        if any(i.get("role") for i in latest["excluded"]):
            issues.append({"source": source["id"], "reason": "UNRESOLVED_LINKS"})
        manifests.extend({**m, "source": source["id"]} for m in latest["manifests"])

    if not sources:
        issues.append({"reason": "NO_CHECKED_SOURCES"})
    elif not any(source.get("status") in CLEAR for source in sources):
        issues.append({"reason": "NO_SUCCESSFUL_CHECK"})
    return reconcile_delivery(
        {
            "doi": doi,
            "sources": sources,
            "entries": list(entries.values()),
            "manifests": manifests,
            "discovery": {"issues": issues},
        }
    )


def _build_historical_delivery(vh: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "REUSED",
        "sha256": vh["sha256"],
        "path": vh["path"],
        "source_record": vh["source_record"],
    }
    for key in ("size_bytes", "parseable", "unparseable_reason", "integrity_depth"):
        if key in vh and vh[key] is not None:
            payload[key] = vh[key]
    return payload


def reconcile_delivery(
    inventory,
    deliveries=(),
    *,
    excluded_roles=(),
    max_files=None,
    stop_reason=None,
    historical_inventory=None,
    verified_historical_deliveries=(),
    diagnose_unverified=None,
):
    if not isinstance(inventory, dict):
        raise ValueError("inventory must be a dictionary")
    raw_entries = inventory.get("entries")
    if raw_entries is not None and not isinstance(raw_entries, (list, tuple)):
        raise ValueError("inventory.entries must be a list")
    raw_sources = inventory.get("sources")
    if raw_sources is not None and not isinstance(raw_sources, (list, tuple)):
        raise ValueError("inventory.sources must be a list")
    raw_manifests = inventory.get("manifests")
    if raw_manifests is not None and not isinstance(raw_manifests, (list, tuple)):
        raise ValueError("inventory.manifests must be a list")
    raw_disc = inventory.get("discovery")
    if raw_disc is not None and not isinstance(raw_disc, dict):
        raise ValueError("inventory.discovery must be a dictionary")
    if deliveries is not None and not isinstance(deliveries, (list, tuple)):
        raise ValueError("deliveries must be a sequence")

    inventory = deepcopy(inventory)
    current_entries_list = [
        e
        for e in (inventory.get("entries") or ())
        if isinstance(e, dict)
        and isinstance(e.get("id"), str)
        and isinstance(e.get("role"), str)
    ]
    current_entry_ids = {e["id"] for e in current_entries_list}
    entries = {e["id"]: e for e in current_entries_list}
    sources = [s for s in (inventory.get("sources") or ()) if isinstance(s, dict)]
    manifests = [m for m in (inventory.get("manifests") or ()) if isinstance(m, dict)]
    disc_dict = (
        inventory.get("discovery")
        if isinstance(inventory.get("discovery"), dict)
        else {}
    )
    raw_issues = disc_dict.get("issues")
    issues = list(raw_issues) if isinstance(raw_issues, (list, tuple)) else []
    outcomes = {
        d["candidate_id"]: d
        for d in _safe(deliveries or ())
        if isinstance(d, dict) and isinstance(d.get("candidate_id"), str)
    }

    vh_list = [
        v for v in _safe(verified_historical_deliveries or ()) if isinstance(v, dict)
    ]
    vh_by_cid = {
        v["candidate_id"]: v
        for v in vh_list
        if isinstance(v.get("candidate_id"), str) and v["candidate_id"]
    }
    vh_by_url_role = {
        (v["role"], v["source_url_sha256"]): v
        for v in vh_list
        if isinstance(v.get("role"), str)
        and isinstance(v.get("source_url_sha256"), str)
        and v["source_url_sha256"]
    }
    vh_by_content = {
        (v["role"], v["sha256"]): v
        for v in vh_list
        if isinstance(v.get("role"), str)
        and isinstance(v.get("sha256"), str)
        and v["sha256"]
    }

    def _match_verified_historical(entry_obj: dict[str, Any]) -> dict[str, Any] | None:
        eid = entry_obj.get("id")
        if isinstance(eid, str) and eid in vh_by_cid:
            return vh_by_cid[eid]
        role = entry_obj.get("role")
        url_sha = entry_obj.get("source_url_sha256")
        if isinstance(role, str) and isinstance(url_sha, str) and url_sha:
            matched = vh_by_url_role.get((role, url_sha))
            if matched is not None:
                return matched
        old_delivery = entry_obj.get("delivery")
        if (
            isinstance(old_delivery, dict)
            and old_delivery.get("status") in DELIVERED
            and isinstance(role, str)
            and isinstance(old_delivery.get("sha256"), str)
        ):
            return vh_by_content.get((role, old_delivery["sha256"]))
        return None

    if isinstance(historical_inventory, dict):
        current_sources_by_id = {
            s["id"]: s
            for s in sources
            if isinstance(s, dict) and isinstance(s.get("id"), str)
        }
        raw_hist_sources = historical_inventory.get("sources")
        if isinstance(raw_hist_sources, (list, tuple)):
            for hist_src in _safe(raw_hist_sources):
                if not isinstance(hist_src, dict) or not isinstance(
                    hist_src.get("id"), str
                ):
                    continue
                sid = hist_src["id"]
                raw_hist_attempts = hist_src.get("attempts")
                hist_attempts = (
                    [a for a in raw_hist_attempts if isinstance(a, dict)]
                    if isinstance(raw_hist_attempts, (list, tuple))
                    else []
                )
                if sid in current_sources_by_id:
                    cur_attempts = current_sources_by_id[sid].get("attempts")
                    if not isinstance(cur_attempts, list):
                        cur_attempts = []
                    if hist_attempts:
                        current_sources_by_id[sid]["attempts"] = (
                            hist_attempts + cur_attempts
                        )
                else:
                    copied_src = deepcopy(hist_src)
                    copied_src["attempts"] = hist_attempts
                    sources.append(copied_src)

        seen_manifest_ids = {
            m["id"]
            for m in manifests
            if isinstance(m, dict) and isinstance(m.get("id"), str)
        }
        raw_hist_manifests = historical_inventory.get("manifests")
        if isinstance(raw_hist_manifests, (list, tuple)):
            for hist_manifest in _safe(raw_hist_manifests):
                if not isinstance(hist_manifest, dict):
                    continue
                mid = hist_manifest.get("id")
                if isinstance(mid, str) and mid in seen_manifest_ids:
                    continue
                manifests.append(deepcopy(hist_manifest))
                if isinstance(mid, str):
                    seen_manifest_ids.add(mid)

        current_url_roles = {
            (e.get("role"), e.get("source_url_sha256"))
            for e in entries.values()
            if e.get("source_url_sha256")
        }
        raw_hist_entries = historical_inventory.get("entries")
        if isinstance(raw_hist_entries, (list, tuple)):
            for hist_entry in _safe(raw_hist_entries):
                if (
                    not isinstance(hist_entry, dict)
                    or not isinstance(hist_entry.get("id"), str)
                    or not isinstance(hist_entry.get("role"), str)
                ):
                    continue
                hid = hist_entry["id"]
                if hid in entries:
                    continue
                h_url_role = (
                    (hist_entry.get("role"), hist_entry.get("source_url_sha256"))
                    if isinstance(hist_entry.get("source_url_sha256"), str)
                    and hist_entry.get("source_url_sha256")
                    else None
                )
                if h_url_role and h_url_role in current_url_roles:
                    continue
                matched_vh = _match_verified_historical(hist_entry)
                if matched_vh is not None:
                    merged_entry = deepcopy(hist_entry)
                    merged_entry["delivery"] = _build_historical_delivery(matched_vh)
                    entries[hid] = merged_entry
                    if h_url_role:
                        current_url_roles.add(h_url_role)
                elif stop_reason is not None or bool(issues):
                    merged_entry = deepcopy(hist_entry)
                    old_deliv = merged_entry.get("delivery")
                    if (
                        isinstance(old_deliv, dict)
                        and old_deliv.get("status") in DELIVERED
                    ):
                        merged_entry["delivery"] = {
                            "status": "NOT_ATTEMPTED",
                            "reason": stop_reason or "HISTORICAL_FILE_INVALID",
                        }
                        if diagnose_unverified is not None:
                            diagnosis = diagnose_unverified(hist_entry)
                            # A digest alone cannot establish a receipt's ownership.
                            if diagnosis.get("status") in {
                                "MISSING_ON_DISK",
                                "TAMPERED_ON_DISK",
                            }:
                                merged_entry["delivery"] = diagnosis
                    entries[hid] = merged_entry
                    if h_url_role:
                        current_url_roles.add(h_url_role)

    represented_cids = set(entries.keys())
    represented_url_roles = {
        (e.get("role"), e.get("source_url_sha256"))
        for e in entries.values()
        if e.get("source_url_sha256")
    }
    for vh in vh_list:
        cid = vh.get("candidate_id")
        role = vh.get("role")
        if not isinstance(role, str) or not role:
            continue
        url_sha = vh.get("source_url_sha256")
        url_role = (
            (role, url_sha)
            if isinstance(role, str) and isinstance(url_sha, str) and url_sha
            else None
        )
        if (isinstance(cid, str) and cid in represented_cids) or (
            url_role is not None and url_role in represented_url_roles
        ):
            continue
        if not url_sha and any(
            e.get("role") == role
            and (
                (
                    isinstance(ed := e.get("delivery"), dict)
                    and ed.get("sha256") == vh.get("sha256")
                )
                or (
                    isinstance(oc := outcomes.get(e["id"]), dict)
                    and oc.get("sha256") == vh.get("sha256")
                )
            )
            for e in entries.values()
        ):
            continue
        raw_url = vh.get("source_url") or ""
        if isinstance(cid, str) and cid:
            synth_id = cid
        elif isinstance(raw_url, str) and raw_url:
            synth_id = candidate_id({"role": role, "url": raw_url})
        else:
            synth_id = (
                "sic_"
                + hashlib.sha256(
                    f"{role}\n{url_sha or vh.get('sha256', '')}".encode()
                ).hexdigest()[:24]
            )
        while synth_id in entries:
            synth_id = (
                "sic_"
                + hashlib.sha256(
                    f"{synth_id}:{vh.get('sha256', '')}".encode()
                ).hexdigest()[:24]
            )
        entries[synth_id] = {
            "id": synth_id,
            "role": role,
            "source_url": redact_url_for_record(raw_url) if raw_url else "",
            "source_url_sha256": url_sha or "",
            "label": vh.get("label"),
            "sources": list(vh.get("sources") or ["historical_receipt"]),
            "expected_size": vh.get("expected_size"),
            "expected_md5": vh.get("expected_md5"),
            "delivery": _build_historical_delivery(vh),
        }
        represented_cids.add(synth_id)
        if url_role is not None:
            represented_url_roles.add(url_role)

    selected = [e for e in entries.values() if e["role"] not in excluded_roles]
    current_selected = [
        e for e in current_entries_list if e["role"] not in excluded_roles
    ]
    over_limit = (
        {e["id"] for e in current_selected[max_files:]}
        if max_files is not None
        else set()
    )
    for entry in entries.values():
        result = outcomes.get(entry["id"])
        if result:
            entry["delivery"] = {k: v for k, v in result.items() if k != "candidate_id"}
        else:
            matched_vh = _match_verified_historical(entry)
            if matched_vh is not None:
                entry["delivery"] = _build_historical_delivery(matched_vh)
            else:
                prior_delivery = entry.get("delivery")
                if (
                    entry["id"] not in current_entry_ids
                    and isinstance(prior_delivery, dict)
                    and prior_delivery.get("status")
                    in {
                        "FAILED",
                        "CANCELLED",
                        "MISSING_ON_DISK",
                        "TAMPERED_ON_DISK",
                        "INTERACTION_REQUIRED",
                        "SKIPPED_TOO_LARGE",
                        "REFERENCE_ONLY",
                        "EXCLUDED",
                    }
                ):
                    continue
                reason = (
                    "ROLE_EXCLUDED"
                    if entry["role"] in excluded_roles
                    else "FILE_LIMIT"
                    if entry["id"] in over_limit
                    else stop_reason or "NOT_ATTEMPTED"
                )
                entry["delivery"] = {
                    "status": "EXCLUDED"
                    if reason == "ROLE_EXCLUDED"
                    else "NOT_ATTEMPTED",
                    "reason": reason,
                }

    for manifest in manifests:
        raw_ids = manifest.get("candidate_ids")
        ids = (
            list(dict.fromkeys(k for k in raw_ids if isinstance(k, str)))
            if isinstance(raw_ids, (list, tuple))
            else []
        )
        delivered_count = sum(
            isinstance(entries.get(key), dict)
            and isinstance(entries[key].get("delivery"), dict)
            and entries[key]["delivery"].get("status") in DELIVERED
            for key in ids
        )
        raw_expected = manifest.get("expected_count")
        expected = raw_expected if type(raw_expected) is int else None
        complete = bool(manifest.get("listing_complete"))
        excluded = sum(
            isinstance(entries.get(key), dict)
            and isinstance(entries[key].get("delivery"), dict)
            and entries[key]["delivery"].get("status") == "EXCLUDED"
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
                if not (
                    isinstance(entries.get(key), dict)
                    and isinstance(entries[key].get("delivery"), dict)
                    and entries[key]["delivery"].get("status") in DELIVERED
                )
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
    if stop_reason is not None:
        all_selected_delivered = False
        if is_cancelled:
            delivery_status = "PARTIAL" if delivered else "CANCELLED"
        elif is_aborted:
            delivery_status = "PARTIAL" if delivered else "ABORTED"
        else:
            delivery_status = "PARTIAL" if delivered else "FAILED"
    elif issues and delivered and not deliveries:
        all_selected_delivered = False
        delivery_status = "PARTIAL"
    else:
        all_selected_delivered = all_processed
        delivery_status = (
            "COMPLETED"
            if all_processed
            else "PARTIAL"
            if delivered
            else "NOT_DELIVERED"
        )
    delivery_payload: dict[str, Any] = {
        "status": delivery_status,
        "attempt_status": stop_reason or delivery_status,
        "all_selected_candidates_delivered": all_selected_delivered,
    }
    if stop_reason is not None:
        delivery_payload["stop_reason"] = stop_reason
        if not current_entry_ids and delivered:
            delivery_payload["preserved_previous_deliveries"] = True
            delivery_payload["verified_history_status"] = (
                "COMPLETED" if all_processed else "PARTIAL"
            )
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
        "doi": inventory.get("doi"),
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


def inventory_result_fields(inventory, persisted, diagnostics):
    """Project persistence and per-paper limit diagnostics for both SI routes."""
    failed = not persisted
    prior_failures = sum(
        d.get("status") == "SI_INVENTORY_WRITE_FAILED" for d in diagnostics
    )
    recovered = bool(prior_failures and persisted)
    if recovered:
        diagnostics.append(
            {"status": "SI_INVENTORY_WRITE_RECOVERED", "prior_failures": prior_failures}
        )
    delivery = inventory["delivery"]
    limit = delivery.get("file_limit")
    if limit and limit.get("blocked_count"):
        maximum = limit["max_files"]
        suggested = limit["suggested_min_max_files"]
        blocked = limit["blocked_count"]
        reused = sum(
            e.get("delivery", {}).get("status") == "REUSED"
            for e in inventory["entries"]
        )
        hint = (
            f"当前单篇 SI 总量上限为 {maximum} 份（含已复用附件），"
            f"另有 {blocked} 份候选因 FILE_LIMIT 未下载。"
        )
        if suggested > maximum:
            hint += f"请将单篇 SI 上限提高至 {suggested} 后重试。"
        diagnostics.append(
            {
                "status": "SI_FILE_LIMIT_REACHED",
                "max_files": maximum,
                "discovered_candidates": maximum + blocked,
                "blocked_candidates": blocked,
                "reused_within_limit": reused,
                "limit_scope": "per_paper_total",
                "suggested_min_max_files": suggested,
                "hint": hint,
            }
        )
    result: dict[str, Any] = {
        "inventory_reconciled": not failed,
        "inventory_write_failed": failed,
        "inventory_write_recovered": recovered,
    }
    if failed:
        delivery.update(result)
        result.update(
            reason_code="si_inventory_write_failed",
            reason="附件清单未能写入，请检查磁盘权限，核对已保存的文件和回执后重建清单。",
        )
    return result
