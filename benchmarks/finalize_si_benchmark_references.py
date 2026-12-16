"""Freeze the independently collected 20-case SI reference inventory."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from freeze_si_modules_benchmark import file_reference
from si_benchmark_metrics import digest


def read(path):
    return json.loads(path.read_text("utf-8"))


def counts(case):
    roles = Counter(item["role"] for item in case["reference"]["files"])
    return {
        "si_files": roles["SUPPLEMENT"],
        "source_data_files": roles["SOURCE_DATA"],
        "reporting_summary_files": roles["REPORTING_SUMMARY"],
        "peer_review_files_excluded": roles["PEER_REVIEW"],
        "downloadable_files": sum(
            value for role, value in roles.items() if role != "PEER_REVIEW"
        ),
    }


def validate(manifest):
    cases = manifest["cases"]
    if len(cases) != 20 or len({case["doi"] for case in cases}) != 20:
        raise ValueError("Exactly 20 distinct frozen cases are required")
    if len({case["publisher"] for case in cases}) != 10:
        raise ValueError("Expected 10 publishers")
    for case in cases:
        ref = case["reference"]
        if ref["status"] != "KNOWN_POSITIVE" or not counts(case)["si_files"]:
            raise ValueError(f"Missing independently confirmed SI: {case['id']}")
        if "[redacted]" in json.dumps(case) or "%5Bredacted%5D" in json.dumps(case):
            raise ValueError(f"Public reference selectors were redacted: {case['id']}")
        if len({item["id"] for item in ref["files"]}) != len(ref["files"]):
            raise ValueError("Duplicate reference identifiers")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", type=Path, required=True)
    parser.add_argument("--rendered", type=Path, required=True)
    parser.add_argument(
        "--selection",
        type=Path,
        default=Path("benchmarks/si_modules_20261202/selection.json"),
    )
    parser.add_argument(
        "--annotations",
        type=Path,
        default=Path("benchmarks/si_modules_20261202/reference_annotations.json"),
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = read(args.selection)
    network = {case["id"]: case for case in read(args.network)["cases"]}
    rendered = {case["id"]: case for case in read(args.rendered)["cases"]}
    annotations = read(args.annotations)["cases"]
    for case in manifest["cases"]:
        native = network[case["id"]]["reference"]
        case["reference"] = (
            native if native["files"] else rendered[case["id"]]["reference"]
        )
        if case["id"] in annotations:
            annotation = annotations[case["id"]]
            files = []
            for item in annotation["files"]:
                ref = file_reference(item["url"], item["label"])
                ref["role"] = item["role"]
                ref["reported_size"] = item["reported_size"]
                files.append(ref)
            case["reference"] = {
                "status": "KNOWN_POSITIVE",
                "scope": annotation["scope"],
                "files": files,
                "evidence": [
                    {
                        "url": annotation["source"],
                        "declared_si_count": annotation["si_count"],
                    }
                ],
                "complete_article_gold": False,
                "label_author": "assistant_checked_official_listing",
            }
        case["reference_counts"] = counts(case)
    manifest["reference_policy"] = {
        "label_author": "assistant independent official-source review; not human or expert gold",
        "count_unit": "delivered file; archive members and figures are not separate files",
        "discovery_scope": "SI, source data, reporting summary; peer review excluded",
        "completeness": "Observed official listings or exact publisher repository record versions, not whole-article exhaustive gold",
        "newness_scope": "No DOI matches in pre-existing repository benchmarks, docs/validation, or tests",
        "selection": "All 20 selected before evaluation; retain failed cases; no success-based replacement",
    }
    validate(manifest)
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / "manifest.json"
    if path.exists():
        raise FileExistsError("Never overwrite an already frozen manifest")
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
    fields = [
        "id",
        "publisher",
        "doi",
        "si_files",
        "source_data_files",
        "reporting_summary_files",
        "peer_review_files_excluded",
        "downloadable_files",
        "page_family",
        "article_url",
    ]
    with (args.output / "inventory.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for case in manifest["cases"]:
            writer.writerow(
                {
                    **{key: case[key] for key in fields if key in case},
                    **case["reference_counts"],
                }
            )
    totals = {
        key: sum(case["reference_counts"][key] for case in manifest["cases"])
        for key in counts(manifest["cases"][0])
    }
    freeze = {
        "frozen_at_utc": datetime.now(timezone.utc).isoformat(),
        "head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "manifest_sha256": digest(path),
        "cases": 20,
        "publishers": 10,
        "totals": totals,
        "inputs_sha256": {
            str(p.resolve()): digest(p)
            for p in [args.selection, args.network, args.rendered, args.annotations]
        },
    }
    (args.output / "freeze.json").write_text(
        json.dumps(freeze, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(json.dumps(freeze, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
