"""Offline integrity and scoped novelty audit of the frozen SI dataset."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path

from finalize_si_benchmark_references import counts, validate
from si_benchmark_metrics import digest


def main():
    repo = Path(__file__).resolve().parents[1]
    folder = repo / "benchmarks/si_modules_20261202"
    manifest_path = folder / "manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8"))
    freeze = json.loads((folder / "freeze.json").read_text("utf-8"))
    validate(manifest)
    if digest(manifest_path) != freeze["manifest_sha256"]:
        raise ValueError("frozen manifest hash mismatch")
    cases = []
    for case in manifest["cases"]:
        search = subprocess.run(
            [
                "git",
                "grep",
                "-n",
                "-i",
                "-F",
                case["doi"],
                freeze["head"],
                "--",
                "benchmarks",
                "docs/validation",
                "tests",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if search.returncode not in {0, 1}:
            raise RuntimeError(search.stderr)
        matches = search.stdout.splitlines()
        if matches:
            raise ValueError(f"DOI already occurs in audited baseline: {case['id']}")
        if counts(case) != case["reference_counts"]:
            raise ValueError("reference counts mismatch")
        cases.append({"id": case["id"], "doi": case["doi"], "prior_matches": matches})
    files = [ref for case in manifest["cases"] for ref in case["reference"]["files"]]
    result = {
        "status": "DATASET_READY_NOT_BENCHMARKED",
        "manifest_sha256": digest(manifest_path),
        "audited_head": freeze["head"],
        "novelty_scope": "Tracked benchmarks, docs/validation, tests at the frozen HEAD only; not all external history",
        "cases": cases,
        "publishers": dict(Counter(case["publisher"] for case in manifest["cases"])),
        "totals": freeze["totals"],
        "all_reference_files": len(files),
        "exact_size_and_md5_files": sum(
            ref.get("size_bytes") is not None and bool(ref.get("md5")) for ref in files
        ),
        "unknown_exact_size_files": sum(ref.get("size_bytes") is None for ref in files),
        "known_over_100_mib_files": sum(
            (ref.get("size_bytes") or 0) > 100 * 1024**2 for ref in files
        ),
        "an_discovery_evaluations": 0,
        "an_download_evaluations": 0,
        "performance_measurements": 0,
        "model_calls": 0,
    }
    (folder / "audit.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(
        json.dumps(
            {key: value for key, value in result.items() if key != "cases"},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
