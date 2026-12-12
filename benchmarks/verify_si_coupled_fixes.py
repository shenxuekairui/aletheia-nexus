"""Targeted regressions in copies of the completed benchmark libraries."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path

from benchmark_paper_si_acceptance import Context, grade_main_si, options
from si_benchmark_metrics import digest
from si_benchmark_runtime import existing_edge, save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--baseline", type=Path, default=Path("F:/AI4S/outputs/P20A_20261203")
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("benchmarks/paper_si_acceptance_20261203/manifest.json"),
    )
    parser.add_argument(
        "--cases", nargs="+", default=["elsevier-02", "mdpi-01", "royal-01", "tandf-02"]
    )
    args = parser.parse_args()
    from aletheia_nexus.acquire.access.cache import VerifiedArticleCache
    from aletheia_nexus.workbench.acquisition import AcquisitionService
    from aletheia_nexus.workbench.library import LibraryService

    source = Path(__file__).resolve().parents[1] / "src"
    hashes = {
        p.relative_to(source).as_posix(): digest(p)
        for p in sorted(source.rglob("*.py"))
    }
    args.output.mkdir(parents=True, exist_ok=True)
    protocol = {
        "scope": "Targeted development regression, not an independent holdout",
        "source_sha256": hashes,
        "engine_revision": hashlib.sha256(
            json.dumps(hashes, sort_keys=True).encode()
        ).hexdigest(),
        "manifest_sha256": digest(args.manifest),
        "baseline": str(args.baseline),
    }
    protocol_path = args.output / "protocol.json"
    if (
        protocol_path.exists()
        and json.loads(protocol_path.read_text("utf-8")) != protocol
    ):
        raise ValueError("target_regression_protocol_changed")
    save(protocol_path, protocol)
    manifest = json.loads(args.manifest.read_text("utf-8"))
    selected = [c for c in manifest["cases"] if c["id"] in args.cases]
    if len(selected) != len(set(args.cases)):
        raise ValueError("unknown_target_case")
    context = Context(args.output)
    results = []
    for case in selected:
        directory = args.output / case["id"]
        directory.mkdir(exist_ok=True)
        if (directory / "assessment.json").exists():
            results.append(
                json.loads((directory / "assessment.json").read_text("utf-8"))
            )
            continue
        library_path = directory / "library"
        if not library_path.exists():
            shutil.copytree(
                args.baseline / "cases" / case["id"] / "library", library_path
            )
        cached = VerifiedArticleCache(library_path).find(case["doi"])
        if cached is None:
            raise ValueError("baseline_has_no_trusted_main")
        retained = {
            str(cached.pdf_path): digest(cached.pdf_path),
            str(cached.sidecar_path): digest(cached.sidecar_path),
        }
        context.case, context.stage = case["id"], "coupled_target_regression"
        context.state("RUNNING")
        started = time.monotonic()
        with existing_edge() as browser:
            library = LibraryService(library_path)
            raw = AcquisitionService(library_path, library=library).run(
                [{"doi": case["doi"]}],
                context=context,
                options=options(browser.config, manifest["limits"]),
            )
        save(directory / "result.json", raw)
        assessment = {
            "case": case["id"],
            **grade_main_si(case, raw["items"][0]),
            "main_reused": raw["items"][0].get("reused", False),
            "elapsed_seconds": time.monotonic() - started,
            "retained_main_unchanged": all(
                digest(Path(p)) == h for p, h in retained.items()
            ),
        }
        if any(digest(source / p) != sha for p, sha in hashes.items()):
            raise ValueError("source_changed_during_target_regression")
        save(directory / "assessment.json", assessment)
        results.append(assessment)
        save(args.output / "summary.json", results)
        print(
            json.dumps(
                {
                    k: assessment[k]
                    for k in [
                        "case",
                        "main_status",
                        "si_status",
                        "acceptance_status",
                        "main_reused",
                        "retained_main_unchanged",
                    ]
                }
            ),
            flush=True,
        )
    context.state("FINISHED")


if __name__ == "__main__":
    main()
