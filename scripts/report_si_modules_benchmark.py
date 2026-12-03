"""Regrade both engines against identical corrected references and verified bytes."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

from si_benchmark_metrics import digest, score_discovery, summarize


def read(path):
    return json.loads(path.read_text("utf-8"))


def rows(root):
    path = root / "results.jsonl"
    return (
        [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        if path.exists()
        else []
    )


def unique_files(row):
    return list(
        {
            (item["role"], item["sha256"]): item
            for item in row.get("verified_files", [])
        }.values()
    )


def verify_file(item):
    path = Path(item["path"])
    if digest(path) != item["sha256"]:
        raise ValueError("retained artifact hash mismatch")
    if (
        item.get("source_record")
        and digest(Path(item["source_record"])) != item["source_record_sha256"]
    ):
        raise ValueError("retained receipt hash mismatch")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "md5").hexdigest()


def grade(case, observed, workflow, references):
    # Extra checksum evidence comes only from independently supplied official
    # known links after engine calls. It never enters the engine's inputs.
    delivered = {
        item["url_sha256"]: item["verified_md5"]
        for item in workflow.get("verified_files", [])
    }
    candidates = [
        {
            **item,
            **(
                {"verified_md5": delivered[item["url_sha256"]]}
                if item.get("url_sha256") in delivered
                else {}
            ),
        }
        for item in observed
    ]
    extended = {**case, "reference": {**case["reference"], "files": references}}
    return score_discovery(extended, candidates)


def assess(root, cases, evidence, correction=None):
    raw = rows(root)
    if correction:
        raw += rows(correction)
    indexed = {
        (row["case"], row["mode"]): row for row in raw if row["mode"] != "download"
    }
    if correction:
        indexed.update({(row["case"], row["mode"]): row for row in rows(correction)})
    results = []
    for case in cases:
        workflow = indexed.get((case["id"], "workflow"), {})
        discovery = indexed.get((case["id"], "discovery"), {})
        observed_path = (
            (
                correction
                if correction
                and (correction / "cases" / case["id"] / "discovery.json").exists()
                else root
            )
            / "cases"
            / case["id"]
            / "discovery.json"
        )
        observed = read(observed_path)["candidates"] if observed_path.exists() else []
        refs = []
        for ref in case["reference"]["files"]:
            refs.append({**ref, **evidence.get((case["id"], ref["id"]), {})})
        discovery_score = grade(case, observed, workflow, refs)
        delivery_score = grade(case, workflow.get("verified_files", []), workflow, refs)
        files = unique_files(workflow)
        for item in files:
            verify_file(item)
        warm = indexed.get((case["id"], "warm"), {})
        results.append(
            {
                "id": case["id"],
                "doi": case["doi"],
                "publisher": case["publisher"],
                **case["reference_counts"],
                "discovery_recorded": bool(discovery),
                "discovery_score": discovery_score,
                "workflow_status": workflow.get("status", "NOT_RUN"),
                "delivery_score": delivery_score,
                "unique_files": len(files),
                "unique_si_files": sum(item["role"] == "SUPPLEMENT" for item in files),
                "unique_bytes": sum(item["bytes"] for item in files),
                "warm_status": warm.get("status", "NOT_RUN"),
                "warm_new_saved": warm.get("new_saved"),
                "warm_reused_candidates": warm.get("reused"),
                "workflow_active_seconds": workflow.get("active_seconds"),
                "discovery_active_seconds": discovery.get("active_seconds"),
            }
        )
    expected = sum(row["discovery_score"]["known_reference_files"] for row in results)
    matched = sum(row["discovery_score"]["matched_known_references"] for row in results)
    delivered = sum(
        row["delivery_score"]["matched_known_references"] for row in results
    )
    return {
        "cases": results,
        "known_references": expected,
        "matched_discovery": matched,
        "discovery_recall": matched / expected,
        "matched_delivery": delivered,
        "delivery_recall": delivered / expected,
        "workflow_completed": sum(
            row["workflow_status"] == "COMPLETED" for row in results
        ),
        "initial_workflow_completed": sum(
            row["status"] == "COMPLETED"
            for row in {
                r["case"]: next(
                    x for x in raw if x["case"] == r["case"] and x["mode"] == "workflow"
                )
                for r in raw
                if r["mode"] == "workflow"
            }.values()
        ),
        "workflow_recovery_attempts": sum(r["mode"] == "workflow" for r in raw)
        - len({r["case"] for r in raw if r["mode"] == "workflow"}),
        "workflow_all_known_references_delivered": sum(
            not row["delivery_score"]["missing_reference_ids"] for row in results
        ),
        "unique_files_per_doi_summed": sum(row["unique_files"] for row in results),
        "unique_bytes_per_doi_summed": sum(row["unique_bytes"] for row in results),
        "raw_phase_summary": summarize(raw, len(cases)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--baseline-correction", type=Path)
    parser.add_argument("--final", type=Path, required=True)
    parser.add_argument("--final-correction", type=Path)
    parser.add_argument("--reference-review", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = read(args.manifest)
    final_rows = rows(args.final)
    evidence = {}
    for row in final_rows:
        if row["mode"] == "download" and row["status"] == "VERIFIED":
            evidence[(row["case"], row["reference_id"])] = {
                "md5": verify_file(row),
                "size_bytes": row["bytes"],
            }
    review = read(args.reference_review) if args.reference_review else None
    if review:
        for item in review["replacements"]:
            case = next(c for c in manifest["cases"] if c["id"] == item["case"])
            ref = next(
                r for r in case["reference"]["files"] if r["id"] == item["reference_id"]
            )
            if case["doi"] != item["doi"] or item["old_url"] not in ref["urls"]:
                raise ValueError("Reference review does not match frozen inputs")
            evidence.setdefault((case["id"], ref["id"]), {})["urls"] = list(
                dict.fromkeys([*ref["urls"], item["current_url"]])
            )
    result = {
        "manifest_sha256": digest(args.manifest),
        "reference_totals": {
            key: sum(case["reference_counts"][key] for case in manifest["cases"])
            for key in manifest["cases"][0]["reference_counts"]
        },
        "independent_known_link_checksums": len(evidence),
        "baseline": assess(
            args.baseline, manifest["cases"], evidence, args.baseline_correction
        ),
        "final": assess(args.final, manifest["cases"], evidence, args.final_correction),
        "reference_review": review,
        "frozen_url_only_final_discovery": sum(
            r["score"]["matched_known_references"]
            for r in final_rows
            if r["mode"] == "discovery"
        ),
        "comparison_limits": [
            "Same 20 DOI; metadata and PLOS reference errata disclosed; original manifests/results retained.",
            "Baseline discovery royal-01 repeated with corrected title; baseline DOI-only workflow was not seeded with titles.",
            "Browser/network caches were not cleared; observed timing is not a general network speed multiplier.",
            "Peer review excluded; live extras unadjudicated; whole-article completeness unconfirmed.",
            "Unique files are deduplicated by role/hash within DOI; candidate reuse is not proof of zero network traffic.",
        ],
    }
    result["download_statuses"] = dict(
        Counter(
            row["status"]
            for row in {
                (r["case"], r.get("reference_id")): r
                for r in final_rows
                if r["mode"] == "download"
            }.values()
        )
    )
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "comparison.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    fields = [
        "id",
        "publisher",
        "doi",
        "si_files",
        "source_data_files",
        "base_found",
        "final_found",
        "expected",
        "base_status",
        "final_status",
        "base_delivered",
        "final_delivered",
        "unique_files",
        "unique_bytes",
        "warm_status",
        "warm_new_saved",
    ]
    with (args.output / "per-paper.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for old, new in zip(
            result["baseline"]["cases"], result["final"]["cases"], strict=True
        ):
            writer.writerow(
                {
                    **{key: new[key] for key in fields if key in new},
                    "base_found": old["discovery_score"]["matched_known_references"],
                    "final_found": new["discovery_score"]["matched_known_references"],
                    "expected": new["discovery_score"]["known_reference_files"],
                    "base_status": old["workflow_status"],
                    "final_status": new["workflow_status"],
                    "base_delivered": old["delivery_score"]["matched_known_references"],
                    "final_delivered": new["delivery_score"][
                        "matched_known_references"
                    ],
                }
            )
    print(
        json.dumps(
            {
                "baseline_found": result["baseline"]["matched_discovery"],
                "final_found": result["final"]["matched_discovery"],
                "expected": result["final"]["known_references"],
                "baseline_completed": result["baseline"]["workflow_completed"],
                "final_completed": result["final"]["workflow_completed"],
                "download_statuses": result["download_statuses"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
