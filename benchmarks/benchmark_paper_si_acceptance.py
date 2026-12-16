"""Frozen, DOI-only main-paper and SI acceptance in the existing AN Edge."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from si_benchmark_metrics import digest, score_discovery
from si_benchmark_runtime import BenchmarkContext, existing_edge, safe, save


def acquisition_inputs(case):
    """The frozen reference URLs and titles are available only to the grader."""
    return [{"doi": case["doi"]}]


class Context(BenchmarkContext):
    def progress(self, completed_count, total_count, **details):
        self.state(
            "PROGRESS",
            completed_count=completed_count,
            total_count=total_count,
            details=details,
        )

    def record(self, key, status, **details):
        self.state("ENGINE_ITEM_RECORDED", key=key, outcome=status, details=details)

    def should_skip(self, _key):
        self.checkpoint()
        return False


def verify_bound_items(items, main):
    from aletheia_nexus.workbench.supplements import _validate_attachment

    files = []
    for item in items:
        if item.get("status") not in {"SAVED", "REUSED"}:
            continue
        path, source = Path(item["path"]), Path(item["source_record"])
        receipt = json.loads(source.read_text("utf-8"))
        parent = receipt.get("parent", {})
        if (
            digest(path) != item["sha256"]
            or receipt["sha256"] != item["sha256"]
            or parent.get("pdf_sha256") != main.pdf_sha256
            or parent.get("sidecar_sha256") != main.sidecar_sha256
            or parent.get("article_id") != main.article_id
            or parent.get("doi") != main.doi
        ):
            raise ValueError("acceptance_attachment_parent_or_hash_mismatch")
        validation = _validate_attachment(path, path.suffix.lower())
        with path.open("rb") as stream:
            md5 = hashlib.file_digest(stream, "md5").hexdigest()
        files.append(
            {
                "role": item["role"],
                "path": str(path),
                "bytes": path.stat().st_size,
                "sha256": item["sha256"],
                "source_record": str(source),
                "source_record_sha256": digest(source),
                "url": receipt["source_url"],
                "url_sha256": receipt["source_url_sha256"],
                "verified_md5": md5,
                "status": item["status"],
                "validation": validation,
                "association_status": "VERIFIED_MAIN_PARENT",
            }
        )
    return list({(f["role"], f["sha256"]): f for f in files}.values())


def grade_main_si(case, row):
    from aletheia_nexus.content.gate import validate_parser_input

    result = {
        "main_status": row["status"],
        "si_status": row.get("si_status", "NOT_RUN"),
        "acceptance_status": "MAIN_NOT_VERIFIED",
        "verified_files": [],
        "si_discovery_score": None,
        "si_delivery_score": None,
        "main": None,
    }
    if row["status"] != "VERIFIED":
        result["engine_si_status"] = row.get("si_status")
        result["si_status"] = "NOT_RUN_MAIN_NOT_VERIFIED"
        return result
    main = validate_parser_input(row["pdf"], requested_doi=case["doi"])
    if main.document_role != "ARTICLE" or main.identity_basis != "acquisition_verified":
        raise ValueError("acceptance_main_identity_not_verified")
    result["main"] = {**asdict(main), "bytes": main.pdf_path.stat().st_size}
    si = row.get("supplements") or {}
    files = verify_bound_items(si.get("items", []), main)
    candidates = [
        {**entry, "url_sha256": entry.get("source_url_sha256")}
        for entry in (si.get("inventory") or {}).get("entries", [])
    ]
    found, delivered = score_discovery(case, candidates), score_discovery(case, files)
    result.update(
        verified_files=files,
        si_discovery_score=found,
        si_delivery_score=delivered,
        acceptance_status="LISTED_REFERENCE_PASS"
        if not delivered["missing_reference_ids"]
        else "SI_REFERENCE_INCOMPLETE",
    )
    # Strict execution status stays independent from the listed-reference verdict.
    result["strict_workflow_complete"] = si.get("status") == "COMPLETED"
    return result


def summary(rows, planned):
    latest = {(r["mode"], r["case"]): r for r in rows}
    cold = [r for (mode, _), r in latest.items() if mode == "cold"]
    warm = [r for (mode, _), r in latest.items() if mode == "warm"]
    return {
        "planned_cases": planned,
        "cold_recorded": len(cold),
        "unrecorded_cold": planned - len(cold),
        "main_verified": sum(r.get("main_status") == "VERIFIED" for r in cold),
        "listed_reference_joint_pass": sum(
            r.get("acceptance_status") == "LISTED_REFERENCE_PASS" for r in cold
        ),
        "strict_workflow_completed": sum(
            r.get("main_status") == "VERIFIED" and r.get("si_status") == "COMPLETED"
            for r in cold
        ),
        "warm_recorded": len(warm),
        "warm_content_and_receipts_unchanged": sum(
            r.get("warm_reuse_valid") is True for r in warm
        ),
        "known_references_delivered_in_coupled_flow": sum(
            (r.get("si_delivery_score") or {}).get("matched_known_references", 0)
            for r in cold
        ),
        "timing_by_mode": {
            mode: {
                "rows": sum(r["mode"] == mode for r in rows),
                "wall_seconds": sum(
                    r.get("wall_seconds", 0) for r in rows if r["mode"] == mode
                ),
                "interaction_wait_seconds": sum(
                    r.get("interaction_wait_seconds", 0)
                    for r in rows
                    if r["mode"] == mode
                ),
                "active_seconds": sum(
                    r.get("active_seconds", 0) for r in rows if r["mode"] == mode
                ),
            }
            for mode in ["cold", "diagnostic", "warm"]
        },
    }


def options(config, limits):
    return {
        "public_only": False,
        "browser_enabled": True,
        "include_si": True,
        "interaction_policy": "wait",
        "auto_resume_interaction": True,
        "interaction_timeout": 0,
        "timeout": limits["timeout_seconds"],
        "auto_official_api": False,
        "max_si_files": limits["max_files"],
        "si_max_bytes": limits["max_bytes"],
        "metadata_max_attempts": 1,
        "discovery_max_attempts": 1,
        "max_attempts_per_route": 1,
        "max_attempts_per_file": 1,
        "max_route_attempts": 6,
        "max_file_attempts": 6,
        "source_preference": "exclude_cnki",
        "browser": {
            "profile_name": "human-handoff",
            "channel": "msedge",
            "cdp_endpoint": config.cdp_endpoint,
            "cdp_resume_existing_page": False,
            "interactive": True,
            "max_bytes": limits["max_bytes"],
        },
    }


def main():
    import aletheia_nexus
    from aletheia_nexus.workbench.acquisition import AcquisitionService
    from aletheia_nexus.workbench.jobs import TaskCancelled
    from aletheia_nexus.workbench.library import LibraryService

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text("utf-8"))
    if len(manifest["cases"]) != 20 or any(
        c["reference"]["status"] != "KNOWN_POSITIVE" for c in manifest["cases"]
    ):
        raise ValueError(
            "All twenty independent reference inventories must be frozen before acceptance"
        )
    args.output.mkdir(parents=True, exist_ok=args.resume)
    root = args.output.resolve()
    source = Path(aletheia_nexus.__file__).resolve().parents[1]
    hashes = {
        p.relative_to(source).as_posix(): digest(p)
        for p in (source / "aletheia_nexus").rglob("*.py")
    }
    protocol = {
        "manifest": str(args.manifest.resolve()),
        "manifest_sha256": digest(args.manifest),
        "source": str(source),
        "source_sha256": hashes,
        "engine_revision": hashlib.sha256(
            json.dumps(hashes, sort_keys=True).encode()
        ).hexdigest(),
        "head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "python": sys.version,
        "platform": platform.platform(),
        "input_firewall": "Each engine request contains DOI only; reference titles/files are grader-only",
        "browser": "Existing Edge human-handoff, background owned tabs, no new windows, genuine manual gates wait indefinitely",
        "cache_scope": "Empty isolated library per DOI for cold phase; existing authenticated browser and network caches retained",
        "model_calls": 0,
        "limits": manifest["limits"],
        "scripts_sha256": {
            p.name: digest(p)
            for p in [
                Path(__file__),
                Path(__file__).with_name("si_benchmark_metrics.py"),
                Path(__file__).with_name("si_benchmark_runtime.py"),
            ]
        },
    }
    if args.resume:
        old = json.loads((root / "protocol.json").read_text("utf-8"))
        if (
            old["source_sha256"] != hashes
            or old["manifest_sha256"] != protocol["manifest_sha256"]
        ):
            raise ValueError(
                "Cannot resume a frozen acceptance after changing engine or references"
            )
    else:
        save(root / "protocol.json", protocol)
    rows = (
        [
            json.loads(line)
            for line in (root / "results.jsonl").read_text("utf-8").splitlines()
        ]
        if args.resume and (root / "results.jsonl").exists()
        else []
    )
    context = Context(root)
    config = existing_edge().config
    from aletheia_nexus.workbench.acquisition import _options

    _options(options(config, manifest["limits"]))

    def record(value):
        rows.append(value)
        with (root / "results.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(safe(value), ensure_ascii=False, default=str) + "\n"
            )
        save(root / "summary.json", summary(rows, 20))

    def unchanged_engine():
        if digest(args.manifest) != protocol["manifest_sha256"] or any(
            digest(source / name) != expected for name, expected in hashes.items()
        ):
            raise ValueError(
                "Frozen acceptance engine or references changed during run"
            )

    try:
        for mode in ["cold", "diagnostic", "warm"]:
            for case in manifest["cases"]:
                if any(r["case"] == case["id"] and r["mode"] == mode for r in rows):
                    continue
                previous = next(
                    (
                        r
                        for r in rows
                        if r["case"] == case["id"] and r["mode"] == "cold"
                    ),
                    None,
                )
                if (
                    mode == "diagnostic"
                    and previous
                    and previous.get("main_status") == "VERIFIED"
                ):
                    continue
                if mode == "warm" and (
                    not previous or previous.get("main_status") != "VERIFIED"
                ):
                    record(
                        {
                            "case": case["id"],
                            "doi": case["doi"],
                            "publisher": case["publisher"],
                            "mode": mode,
                            "status": "NOT_RUN",
                            "reason": "NO_VERIFIED_COLD_MAIN",
                        }
                    )
                    continue
                context.case, context.stage = case["id"], mode
                context.checkpoint()
                unchanged_engine()
                context.state("RUNNING", doi=case["doi"])
                directory = root / "cases" / case["id"]
                directory.mkdir(parents=True, exist_ok=True)
                library_path = directory / "library"
                if mode == "cold" and library_path.exists():
                    raise ValueError(
                        "Cold library already exists without a completed row; review interrupted attempt before resuming"
                    )
                started, waited = time.monotonic(), context.wait_seconds
                base = {
                    "case": case["id"],
                    "doi": case["doi"],
                    "publisher": case["publisher"],
                    "mode": mode,
                    "engine_revision": protocol["engine_revision"],
                }
                try:
                    if mode == "diagnostic":
                        from benchmark_si_modules import verified_items

                        from aletheia_nexus.workbench.standalone_supplements import (
                            StandaloneSupplementService,
                        )

                        with existing_edge() as session:
                            raw = StandaloneSupplementService(
                                LibraryService(directory / "si-only-diagnostic-library")
                            ).acquire(
                                case["doi"],
                                browser_session=session,
                                context=context,
                                auto_resume_interaction=True,
                                interaction_timeout=0,
                                timeout=manifest["limits"]["timeout_seconds"],
                                max_files=manifest["limits"]["max_files"],
                                max_bytes=manifest["limits"]["max_bytes"],
                            )
                        save(directory / "diagnostic.json", raw)
                        files = verified_items(raw)
                        result = {
                            **base,
                            "status": raw["status"],
                            "association_status": "DOI_ONLY_DIAGNOSTIC_NOT_COUPLED",
                            "verified_files": files,
                            "si_delivery_score": score_discovery(case, files),
                        }
                    else:
                        library = LibraryService(library_path)
                        raw = AcquisitionService(library.root, library=library).run(
                            acquisition_inputs(case),
                            context=context,
                            options=options(config, manifest["limits"]),
                        )
                        save(directory / (mode + ".json"), raw)
                        result = {**base, **grade_main_si(case, raw["items"][0])}
                        if mode == "warm":
                            prior = json.loads(
                                (directory / "cold-assessment.json").read_text("utf-8")
                            )

                            def pairs(value):
                                return {
                                    (f["role"], f["sha256"], f["source_record_sha256"])
                                    for f in value.get("verified_files", [])
                                }

                            result["cold_receipts_unchanged"] = (
                                prior.get("main") or {}
                            ).get("pdf_sha256") == (result.get("main") or {}).get(
                                "pdf_sha256"
                            ) and pairs(prior) == pairs(result)
                            result["warm_reuse_valid"] = (
                                result["cold_receipts_unchanged"]
                                and prior.get("acceptance_status")
                                == "LISTED_REFERENCE_PASS"
                                and result.get("acceptance_status")
                                == "LISTED_REFERENCE_PASS"
                            )
                    save(directory / (mode + "-assessment.json"), result)
                except TaskCancelled:
                    raise
                except Exception as exc:
                    result = {
                        **base,
                        "status": "HARNESS_OR_VALIDATION_ERROR",
                        "error_type": type(exc).__name__,
                        "error": str(exc)
                        if isinstance(exc, ValueError)
                        and str(exc).replace("_", "").isalnum()
                        else None,
                    }
                    save(directory / (mode + "-assessment-error.json"), result)
                result.update(
                    wall_seconds=time.monotonic() - started,
                    interaction_wait_seconds=context.wait_seconds - waited,
                    active_seconds=max(
                        0, time.monotonic() - started - (context.wait_seconds - waited)
                    ),
                )
                unchanged_engine()
                record(result)
                context.state(
                    "CASE_FINISHED",
                    outcome=result.get("acceptance_status") or result.get("status"),
                    completed_rows=len(rows),
                )
                print(
                    json.dumps(
                        {
                            key: result.get(key)
                            for key in [
                                "case",
                                "mode",
                                "main_status",
                                "si_status",
                                "acceptance_status",
                                "status",
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
        unchanged_engine()
        context.state("FINISHED", completed_rows=len(rows))
    except BaseException as exc:
        context.state(
            "STOPPED", error_type=type(exc).__name__, completed_rows=len(rows)
        )
        raise


if __name__ == "__main__":
    main()
