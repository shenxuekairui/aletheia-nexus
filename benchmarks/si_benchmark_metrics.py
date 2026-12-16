"""Reference-scoped scoring, deliberately independent of AN's SI recognizer."""

from __future__ import annotations

import hashlib
import math
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical_url(value):
    parts = urlsplit(value)
    # Query values can identify different files. Only the non-request fragment is ignored.
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path,
            urlencode(parse_qsl(parts.query, keep_blank_values=True)),
            "",
        )
    )


def matches(reference, candidate):
    if reference["role"] != candidate.get("role"):
        return False
    variants = set(reference["urls"])
    for url in reference["urls"]:
        parts = urlsplit(url)
        # A slash in a query value may be literal or percent-encoded. Retain
        # file selector values and never decode path separators or '&' values.
        if parts.query:
            variants.add(
                urlunsplit(
                    (
                        parts.scheme,
                        parts.netloc,
                        parts.path,
                        urlencode(
                            parse_qsl(parts.query, keep_blank_values=True), safe="/"
                        ),
                        "",
                    )
                )
            )
    if candidate.get("url_sha256") in {
        hashlib.sha256(url.encode()).hexdigest() for url in variants
    }:
        return True
    if candidate.get("canonical_url_sha256") in {
        hashlib.sha256(canonical_url(url).encode()).hexdigest()
        for url in reference["urls"]
    }:
        return True
    if candidate.get("url") and canonical_url(candidate["url"]) in {
        canonical_url(url) for url in reference["urls"]
    }:
        return True
    expected = reference.get("md5")
    observed = candidate.get("expected_md5") or candidate.get("verified_md5")
    if expected and observed and expected.lower() == observed.lower():
        return not (
            reference.get("size_bytes") is not None
            and candidate.get("expected_size") is not None
            and reference["size_bytes"] != candidate["expected_size"]
        )
    return False


def match_references(references, candidates):
    """One-to-one maximum matching: aliases cannot inflate recall or take two slots."""
    edges = [[j for j, c in enumerate(candidates) if matches(r, c)] for r in references]
    assigned = {}

    def augment(index, seen):
        for candidate in edges[index]:
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate not in assigned or augment(assigned[candidate], seen):
                assigned[candidate] = index
                return True
        return False

    for index in range(len(references)):
        augment(index, set())
    covered = set(assigned.values())
    return {
        "matched_reference_ids": [
            r["id"] for i, r in enumerate(references) if i in covered
        ],
        "missing_reference_ids": [
            r["id"] for i, r in enumerate(references) if i not in covered
        ],
        "extra_candidate_indices": [
            i for i in range(len(candidates)) if i not in assigned
        ],
    }


def ratio(numerator, denominator):
    return None if denominator == 0 else numerator / denominator


def score_discovery(case, candidates):
    references = [r for r in case["reference"]["files"] if r["role"] != "PEER_REVIEW"]
    mapping = match_references(references, candidates)
    positives = len(mapping["matched_reference_ids"])
    extra = len(mapping["extra_candidate_indices"])
    closed = case["reference"].get("scope") == "CLOSED_FIXTURE"
    return {
        **mapping,
        "known_reference_files": len(references),
        "matched_known_references": positives,
        "known_reference_recall": ratio(positives, len(references)),
        "precision": ratio(positives, positives + extra) if closed else None,
        "extra_unadjudicated": 0 if closed else extra,
        "false_positives": extra if closed else None,
        "reference_status": case["reference"]["status"],
        "reference_scope": case["reference"]["scope"],
        "not_article_completeness": True,
    }


def eligibility(reference, maximum):
    if reference["role"] == "PEER_REVIEW":
        return "ROLE_EXCLUDED"
    size = reference.get("size_bytes")
    if size is None:
        return "UNKNOWN_SIZE"
    return "TOO_LARGE" if size > maximum else "ELIGIBLE"


def summarize(rows, planned):
    attempts = rows
    rows = list(
        {
            (r["mode"], r.get("case", i), r.get("reference_id")): r
            for i, r in enumerate(rows)
        }.values()
    )
    discovery = [r for r in rows if r["mode"] == "discovery"]
    transfers = [r for r in rows if r["mode"] == "download"]
    workflows = [r for r in rows if r["mode"] == "workflow"]
    expected = sum(r["score"]["known_reference_files"] for r in discovery)
    matched = sum(r["score"]["matched_known_references"] for r in discovery)
    eligible = [r for r in transfers if r["eligibility"] == "ELIGIBLE"]
    timing = sorted(
        r["active_seconds"] for r in rows if r.get("active_seconds") is not None
    )
    by_mode = {}
    for mode in ("discovery", "workflow", "warm", "download"):
        samples = [r for r in attempts if r["mode"] == mode]
        active = sorted(
            r["active_seconds"] for r in samples if r.get("active_seconds") is not None
        )
        by_mode[mode] = {
            "rows": len(samples),
            "latest_rows": sum(r["mode"] == mode for r in rows),
            "wall_seconds": sum(r.get("wall_seconds", 0) for r in samples),
            "human_wait_seconds": sum(r.get("human_wait_seconds", 0) for r in samples),
            "active_seconds": sum(active),
            "active_p50": active[math.ceil(len(active) * 0.5) - 1] if active else None,
            "active_p95": active[math.ceil(len(active) * 0.95) - 1] if active else None,
        }
    return {
        "by_mode": by_mode,
        "planned_cases": planned,
        "discovery_cases_recorded": len(discovery),
        "workflow_cases_recorded": len(workflows),
        "reference_covered_cases": sum(
            r["score"]["known_reference_files"] > 0 for r in discovery
        ),
        "known_reference_files": expected,
        "matched_known_references": matched,
        "known_reference_recall_micro": ratio(matched, expected),
        "eligible_known_link_files": len(eligible),
        "verified_eligible_downloads": sum(r["status"] == "VERIFIED" for r in eligible),
        "eligible_download_success": ratio(
            sum(r["status"] == "VERIFIED" for r in eligible), len(eligible)
        ),
        "all_known_link_attempts": sum(
            r["eligibility"] in {"ELIGIBLE", "UNKNOWN_SIZE"} for r in transfers
        ),
        "all_known_link_verified": sum(r["status"] == "VERIFIED" for r in transfers),
        "unknown_size_downloads": sum(
            r["eligibility"] == "UNKNOWN_SIZE" for r in transfers
        ),
        "oversized_reference_files": sum(
            r["eligibility"] == "TOO_LARGE" for r in transfers
        ),
        "workflow_completed": sum(r["status"] == "COMPLETED" for r in workflows),
        "workflow_all_known_references_delivered": sum(
            r.get("delivered_reference_score", {}).get("known_reference_files", 0) > 0
            and not r["delivered_reference_score"]["missing_reference_ids"]
            for r in workflows
        ),
        "workflow_completion_over_planned": ratio(
            sum(r["status"] == "COMPLETED" for r in workflows), planned
        ),
        "active_seconds_p50": timing[math.ceil(len(timing) * 0.5) - 1]
        if timing
        else None,
        "active_seconds_p95": timing[math.ceil(len(timing) * 0.95) - 1]
        if timing
        else None,
        "timing_scope": "Mixed stage samples; use per-mode rows for comparisons. Human waits excluded from active time; browser/network caches are not cleared.",
        "unrecorded_workflows": planned - len(workflows),
        "precision_live": None,
        "notes": "Extra live candidates need adjudication. Unknown references, pending and failed cases remain visible; no overall article recall or precision is inferred.",
    }
