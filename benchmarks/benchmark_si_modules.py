"""Frozen SI discovery, DOI-only workflow, warm reuse and known-link benchmark.

Reference file URLs never enter discovery or DOI-only workflow inputs. All modes
use existing AN services and their safety/identity/size guards, in one fixed Edge.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from si_benchmark_metrics import (
    canonical_url,
    digest,
    eligibility,
    score_discovery,
    summarize,
)
from si_benchmark_runtime import BenchmarkContext, existing_edge, safe, save


def discovery_inputs(case):
    """An explicit input firewall. References are available only to later graders."""
    return {
        "doi": case["doi"],
        "title": case["title"],
        "source_record": {
            "candidate": {
                "url": case["article_url"],
                "host_type": "publisher",
                "url_type": "landing_page",
            }
        },
    }


def observed_candidate(candidate):
    return {
        "role": candidate["role"],
        "url": candidate["url"],
        "url_sha256": hashlib.sha256(candidate["url"].encode()).hexdigest(),
        "canonical_url_sha256": hashlib.sha256(
            canonical_url(candidate["url"]).encode()
        ).hexdigest(),
        "expected_md5": candidate.get("expected_md5"),
        "expected_size": candidate.get("expected_size"),
    }


def has_interaction(result):
    return result.get("status") == "INTERACTION_REQUIRED" or any(
        i.get("status") == "INTERACTION_REQUIRED"
        for i in [*result.get("items", []), *result.get("errors", [])]
    )


def verified_items(result):
    from aletheia_nexus.content.gate import sha256_file

    verified = []
    for item in result.get("items", []):
        if item["status"] not in {"SAVED", "REUSED"}:
            continue
        path, receipt = Path(item["path"]), Path(item["source_record"])
        if (
            sha256_file(path) != item["sha256"]
            or sha256_file(receipt) != item["source_record_sha256"]
        ):
            raise ValueError("benchmark_artifact_integrity_mismatch")
        record = json.loads(receipt.read_text("utf-8"))
        with path.open("rb") as stream:
            actual_md5 = hashlib.file_digest(stream, "md5").hexdigest()
        verified.append(
            {
                "path": str(path),
                "bytes": path.stat().st_size,
                "sha256": item["sha256"],
                "source_record": str(receipt),
                "source_record_sha256": item["source_record_sha256"],
                "role": item["role"],
                "status": item["status"],
                "url_sha256": record["source_url_sha256"],
                "url": record["source_url"],
                "verified_md5": actual_md5,
            }
        )
    return verified


def known_attachment(case, reference):
    if reference.get("attachment"):
        return reference["attachment"]
    url = reference["urls"][0]
    parts = urlsplit(url)
    extension = Path(unquote(parts.path)).suffix.lower()
    query = parse_qs(parts.query)
    if query.get("file"):
        extension = Path(query["file"][0]).suffix.lower()
    extension = reference.get("extension") or extension
    return {
        "url": url,
        "page": case["article_url"],
        "label": reference["label"],
        "role": reference["role"],
        "extension": extension,
        **(
            {"expected_size": reference["size_bytes"]}
            if reference.get("size_bytes") is not None
            else {}
        ),
        **({"expected_md5": reference["md5"]} if reference.get("md5") else {}),
    }


def download_reference(
    case, reference, directory, session, context, limits, interaction_timeout=0
):
    from aletheia_nexus.workbench.supplement_interaction import (
        SIInteraction,
        SIWaitStopped,
    )
    from aletheia_nexus.workbench.supplements import (
        _is_attachment_too_large,
        _retrieve_official_file,
        validate_downloaded_attachment,
    )
    from aletheia_nexus.workbench.supplements_browser import SupplementBrowserTransport

    eligible = eligibility(reference, limits["max_bytes"])
    if eligible in {"TOO_LARGE", "ROLE_EXCLUDED"}:
        return {
            "status": "SKIPPED_TOO_LARGE"
            if eligible == "TOO_LARGE"
            else "ROLE_EXCLUDED",
            "eligibility": eligible,
            "downloaded": False,
        }
    directory.mkdir(parents=True, exist_ok=True)
    attachment, resource, diagnostics = known_attachment(case, reference), None, []
    interaction = SIInteraction(context, case["doi"], interaction_timeout)
    browser = SupplementBrowserTransport(
        session, doi=case["doi"], title=case["title"], interaction=interaction
    )
    transport = "http"
    try:
        try:
            resource = _retrieve_official_file(
                attachment["url"],
                source_page=attachment["page"],
                attachment=attachment,
                diagnostics=diagnostics,
                output_dir=directory,
                max_bytes=limits["max_bytes"],
                timeout=limits["timeout_seconds"],
            )
            validation = validate_downloaded_attachment(
                resource,
                attachment,
                max_bytes=limits["max_bytes"],
                diagnostics=diagnostics,
            )
        except Exception as exc:
            if _is_attachment_too_large(exc):
                raise
            if resource is not None:
                resource.local_path.unlink(missing_ok=True)
                resource = None
            transport = "browser"
            resource = browser.file_fetch(
                attachment["url"],
                source_page=attachment["page"],
                extension=attachment["extension"],
                attachment=attachment,
                diagnostics=diagnostics,
                output_dir=directory,
                max_bytes=limits["max_bytes"],
                timeout=limits["timeout_seconds"],
            )
            validation = validate_downloaded_attachment(
                resource,
                attachment,
                max_bytes=limits["max_bytes"],
                diagnostics=diagnostics,
            )
        if digest(resource.local_path) != resource.sha256:
            raise ValueError("benchmark_transfer_hash_mismatch")
        target = directory / (reference["id"] + validation["detected_extension"])
        resource.local_path.rename(target)
        return {
            "status": "VERIFIED",
            "eligibility": eligible,
            "downloaded": True,
            "path": str(target),
            "bytes": target.stat().st_size,
            "sha256": resource.sha256,
            "validation": validation,
            "transport": transport,
            "diagnostics": diagnostics,
        }
    except SIWaitStopped as exc:
        if exc.error is not None:
            raise exc.error
        return {
            "status": "INTERACTION_SKIPPED",
            "eligibility": eligible,
            "downloaded": False,
        }
    except Exception as exc:
        return {
            "status": "SKIPPED_TOO_LARGE"
            if _is_attachment_too_large(exc)
            else "INTERACTION_REQUIRED"
            if str(exc) == "attachment_interaction_required"
            else "FAILED",
            "eligibility": eligible,
            "downloaded": False,
            "error_type": type(exc).__name__,
            "error": str(exc)
            if isinstance(exc, ValueError) and re.fullmatch(r"[a-z_]+", str(exc))
            else None,
            "transport": transport,
            "diagnostics": diagnostics,
        }
    finally:
        if resource is not None:
            resource.local_path.unlink(missing_ok=True)
        interaction.close()
        browser.close()


def main():
    import aletheia_nexus
    from aletheia_nexus.workbench.jobs import TaskCancelled
    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.standalone_supplements import (
        StandaloneSupplementService,
    )
    from aletheia_nexus.workbench.supplement_interaction import (
        SIInteraction,
        SIWaitStopped,
    )
    from aletheia_nexus.workbench.supplements import discover_supplement_candidates
    from aletheia_nexus.workbench.supplements_browser import SupplementBrowserTransport

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--profile", default="human-handoff")
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=["discovery", "workflow", "warm", "download"],
        default=["discovery", "workflow", "warm", "download"],
    )
    parser.add_argument("--case", action="append", dest="selected")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--retry-case",
        action="append",
        default=[],
        help="Explicit failed/partial case recovery; retain old rows and use a new empty workflow library",
    )
    parser.add_argument(
        "--engine-update",
        action="append",
        default=[],
        help="Exact changed source paths allowed for an explicitly recorded staged recovery",
    )
    parser.add_argument("--resume-note", default="")
    parser.add_argument(
        "--interaction-timeout",
        type=float,
        default=0,
        help="0 waits indefinitely; a positive probe budget retains unresolved pages",
    )
    args = parser.parse_args()
    if args.retry_case and not args.resume:
        raise ValueError("Case recovery requires resume")
    manifest = json.loads(args.manifest.read_text("utf-8"))
    cases = [
        c for c in manifest["cases"] if not args.selected or c["id"] in args.selected
    ]
    if not cases or (args.selected and set(args.selected) != {c["id"] for c in cases}):
        raise ValueError("invalid benchmark case selection")
    if set(args.retry_case) - {c["id"] for c in cases}:
        raise ValueError("invalid recovery case selection")
    if any(not re.fullmatch(r"[a-z]+-\d+", c["id"]) for c in cases):
        raise ValueError("invalid benchmark case identifier")
    if any(c["reference"]["status"] != "KNOWN_POSITIVE" for c in cases):
        raise ValueError(
            "Every selected case must have a frozen positive reference; unknown counts are not zero"
        )
    args.output.mkdir(parents=True, exist_ok=args.resume)
    root = args.output.resolve()
    engine_source = Path(aletheia_nexus.__file__).resolve().parents[1]
    protocol = {
        "manifest_sha256": digest(args.manifest),
        "manifest": str(args.manifest.resolve()),
        "cases": [c["id"] for c in cases],
        "modes": args.modes,
        "profile": args.profile,
        "new_browser_windows": 0,
        "python": sys.version,
        "platform": platform.platform(),
        "head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "source_sha256": {
            p.relative_to(engine_source).as_posix(): digest(p)
            for p in (engine_source / "aletheia_nexus").rglob("*.py")
        },
        "engine_source": str(engine_source),
        "scripts_sha256": {
            p.name: digest(p) for p in Path(__file__).parent.glob("*si*benchmark*.py")
        },
        "input_scope": {
            "discovery": "DOI plus frozen bibliographic title/article URL; never reference file URLs",
            "workflow": "DOI only, initially empty library per case",
            "warm": "Same DOI and that case's workflow library",
            "download": "Known official reference URL plus provenance/size/checksum",
        },
        "cache_scope": "Empty libraries, existing authenticated Edge; browser/network caches not cleared. Discovery and reference capture can warm pages.",
        "model_calls": 0,
        "limits": manifest["limits"],
        "interaction_timeout": args.interaction_timeout,
    }
    protocol_path = root / "protocol.json"
    revision = hashlib.sha256(
        json.dumps(protocol["source_sha256"], sort_keys=True).encode()
    ).hexdigest()
    protocol["engine_revision"] = revision
    if args.resume:
        prior_resumes = sorted(root.glob("resume-protocol-*.json"))
        original = json.loads(
            (prior_resumes[-1] if prior_resumes else protocol_path).read_text("utf-8")
        )
        for key in ("manifest_sha256", "cases", "modes"):
            if protocol[key] != original[key]:
                raise ValueError(
                    "Cannot resume after changing frozen inputs or production code: "
                    + key
                )
        changed = {
            key
            for key in set(original["source_sha256"]) | set(protocol["source_sha256"])
            if original["source_sha256"].get(key) != protocol["source_sha256"].get(key)
        }
        if changed != set(args.engine_update) or (changed and not args.resume_note):
            raise ValueError(
                "Changed engine files require an exact explicit revision list and note"
            )
        protocol.update(
            previous_engine_revision=original.get("engine_revision"),
            changed_source_files=sorted(changed),
            resume_note=args.resume_note,
            prior_rows=len((root / "results.jsonl").read_text("utf-8").splitlines()),
            retry_cases=args.retry_case,
        )
        save(root / f"resume-protocol-{len(prior_resumes) + 1:03d}.json", protocol)
    else:
        save(protocol_path, protocol)
    context = BenchmarkContext(root)
    rows = (
        [
            json.loads(line)
            for line in (root / "results.jsonl").read_text("utf-8").splitlines()
        ]
        if args.resume and (root / "results.jsonl").exists()
        else []
    )

    def record(row):
        row["engine_revision"] = revision
        rows.append(row)
        with (root / "results.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(safe(row), ensure_ascii=False, default=str) + "\n")
        summary = summarize(rows, len(cases))
        summary["requested_modes"] = args.modes
        if "workflow" not in args.modes:
            summary["workflow_completion_over_planned"] = None
        save(root / "summary.json", summary)

    with existing_edge(args.profile) as session:
        if args.interaction_timeout > 0:
            from dataclasses import replace

            session.config = replace(session.config, interactive=False)
        browser_context = session._ensure_started()
        save(
            root / "browser.json",
            {"version": browser_context.browser.version, "profile": args.profile},
        )
        try:
            for mode in args.modes:
                for case in cases:
                    previous = [
                        r for r in rows if r["case"] == case["id"] and r["mode"] == mode
                    ]
                    retry = (
                        case["id"] in args.retry_case
                        and mode == "workflow"
                        and previous
                        and previous[-1]["status"] != "COMPLETED"
                    )
                    if mode != "download" and previous and not retry:
                        continue
                    context.case, context.stage = case["id"], mode
                    context.checkpoint()
                    context.state("RUNNING", doi=case["doi"])
                    directory = root / "cases" / case["id"]
                    directory.mkdir(parents=True, exist_ok=True)
                    started, waited = time.monotonic(), context.wait_seconds
                    base = {
                        "case": case["id"],
                        "doi": case["doi"],
                        "publisher": case["publisher"],
                        "page_family": case["page_family"],
                        "mode": mode,
                    }
                    try:
                        if mode == "discovery":
                            interaction = SIInteraction(
                                context, case["doi"], args.interaction_timeout
                            )
                            browser = SupplementBrowserTransport(
                                session,
                                doi=case["doi"],
                                title=case["title"],
                                interaction=interaction,
                            )
                            try:
                                result = discover_supplement_candidates(
                                    **discovery_inputs(case),
                                    browser=browser,
                                    timeout=manifest["limits"]["timeout_seconds"],
                                )
                                result["diagnostics"].extend(browser.diagnostics)
                                candidates = [
                                    observed_candidate(c) for c in result["items"]
                                ]
                                save(
                                    directory / "discovery.json",
                                    {"result": result, "candidates": candidates},
                                )
                                row = {
                                    **base,
                                    "status": "RECORDED",
                                    "score": score_discovery(case, candidates),
                                    "candidate_count": len(candidates),
                                    "errors": result["errors"],
                                    "inventory": result["inventory"],
                                }
                            finally:
                                interaction.close()
                                browser.close()
                        elif mode in {"workflow", "warm"}:
                            library_path = directory / "workflow-library"
                            if retry:
                                generation = len(previous)
                                while (
                                    directory
                                    / f"workflow-library-retry-{generation:03d}"
                                ).exists():
                                    generation += 1
                                for name in ("workflow.json", "workflow-attempts.json"):
                                    path = directory / name
                                    if path.exists():
                                        shutil.copyfile(
                                            path,
                                            directory
                                            / f"prior-{generation:03d}-{name}",
                                        )
                                library_path = (
                                    directory
                                    / f"workflow-library-retry-{generation:03d}"
                                )
                                if library_path.exists():
                                    raise ValueError(
                                        "Recovery library must start empty"
                                    )
                            elif mode == "warm":
                                prior_workflow = [
                                    r
                                    for r in rows
                                    if r["case"] == case["id"]
                                    and r["mode"] == "workflow"
                                ]
                                if prior_workflow:
                                    library_path = Path(
                                        prior_workflow[-1].get("library", library_path)
                                    )
                            library = LibraryService(library_path)
                            service = StandaloneSupplementService(library)
                            if (
                                mode == "warm"
                                and not (directory / "workflow.json").exists()
                            ):
                                row = {
                                    **base,
                                    "status": "NOT_RUN",
                                    "reason": "workflow phase required before warm reuse",
                                }
                            else:
                                attempts = []
                                while True:
                                    result = service.acquire(
                                        case["doi"],
                                        context=context,
                                        browser_session=session,
                                        auto_resume_interaction=args.interaction_timeout
                                        == 0,
                                        interaction_timeout=args.interaction_timeout,
                                        timeout=manifest["limits"]["timeout_seconds"],
                                        max_files=manifest["limits"]["max_files"],
                                        max_bytes=manifest["limits"]["max_bytes"],
                                    )
                                    attempts.append(dict(result))
                                    save(
                                        directory / (mode + "-attempts.json"), attempts
                                    )
                                    if not has_interaction(result):
                                        break
                                    if args.interaction_timeout > 0:
                                        break
                                    decision = context.wait_interaction(
                                        {
                                            "challenge": "SI_RECHECK",
                                            "paper": {"doi": case["doi"]},
                                            "message": "请完成该篇验证后继续；结果尚未计为无 SI。",
                                        },
                                        pump=session.pump_events,
                                    )
                                    if decision != "continue":
                                        break
                                files = verified_items(result)
                                if mode == "warm":
                                    cold = json.loads(
                                        (directory / "workflow.json").read_text("utf-8")
                                    )
                                    verified_items(cold)
                                save(directory / (mode + ".json"), result)
                                row = {
                                    **base,
                                    "status": result["status"],
                                    "library": str(library_path),
                                    "recovery_from_empty_library": bool(retry),
                                    "verified_files": files,
                                    "verified_bytes": sum(f["bytes"] for f in files),
                                    "attempts": len(attempts),
                                    "new_saved": sum(
                                        f["status"] == "SAVED" for f in files
                                    ),
                                    "reused": sum(
                                        f["status"] == "REUSED" for f in files
                                    ),
                                    "delivered_reference_score": score_discovery(
                                        case, files
                                    ),
                                    "inventory": result.get("inventory"),
                                    "errors": result.get("errors", []),
                                }
                        else:
                            references = case["reference"]["files"]
                            for reference in references:
                                previous_files = [
                                    row
                                    for row in rows
                                    if row["case"] == case["id"]
                                    and row["mode"] == "download"
                                    and row.get("reference_id") == reference["id"]
                                ]
                                if previous_files and not (
                                    case["id"] in args.retry_case
                                    and previous_files[-1]["status"]
                                    not in {
                                        "VERIFIED",
                                        "ROLE_EXCLUDED",
                                        "SKIPPED_TOO_LARGE",
                                    }
                                ):
                                    continue
                                file_started, file_wait = (
                                    time.monotonic(),
                                    context.wait_seconds,
                                )
                                attempts = []
                                while True:
                                    result = download_reference(
                                        case,
                                        reference,
                                        directory / "known-links" / reference["id"],
                                        session,
                                        context,
                                        manifest["limits"],
                                        args.interaction_timeout,
                                    )
                                    attempts.append(dict(result))
                                    if result["status"] != "INTERACTION_REQUIRED":
                                        break
                                    if args.interaction_timeout > 0:
                                        break
                                    decision = context.wait_interaction(
                                        {
                                            "challenge": "SI_RECHECK",
                                            "paper": {"doi": case["doi"]},
                                            "reference_id": reference["id"],
                                            "message": "请完成当前附件访问验证后继续；页面和任务保留。",
                                        },
                                        pump=session.pump_events,
                                    )
                                    if decision != "continue":
                                        break
                                result["attempts"] = attempts.copy()
                                record(
                                    {
                                        **base,
                                        **result,
                                        "reference_id": reference["id"],
                                        "wall_seconds": time.monotonic() - file_started,
                                        "human_wait_seconds": context.wait_seconds
                                        - file_wait,
                                        "active_seconds": max(
                                            0,
                                            time.monotonic()
                                            - file_started
                                            - (context.wait_seconds - file_wait),
                                        ),
                                    }
                                )
                            continue
                    except SIWaitStopped as exc:
                        if exc.error is not None:
                            raise exc.error
                        row = (
                            {
                                **base,
                                "status": "INTERACTION_SKIPPED",
                                "score": score_discovery(case, []),
                            }
                            if mode == "discovery"
                            else {**base, "status": "INTERACTION_SKIPPED"}
                        )
                    except TaskCancelled:
                        raise
                    except Exception as exc:
                        row = {
                            **base,
                            "status": "FAILED",
                            "error_type": type(exc).__name__,
                        }
                        if mode == "discovery":
                            row["score"] = score_discovery(case, [])
                    row.update(
                        wall_seconds=time.monotonic() - started,
                        human_wait_seconds=context.wait_seconds - waited,
                        active_seconds=max(
                            0,
                            time.monotonic()
                            - started
                            - (context.wait_seconds - waited),
                        ),
                    )
                    record(row)
                    context.state(
                        "CASE_FINISHED", outcome=row["status"], completed_rows=len(rows)
                    )
            context.state("FINISHED", completed_rows=len(rows))
        except BaseException as exc:
            context.state(
                "STOPPED", error_type=type(exc).__name__, completed_rows=len(rows)
            )
            raise
    if digest(args.manifest) != protocol["manifest_sha256"]:
        raise ValueError("frozen benchmark manifest changed during run")
    if any(
        digest(engine_source / name) != expected
        for name, expected in protocol["source_sha256"].items()
    ):
        raise ValueError("production source changed during benchmark")
    save(root / "final-protocol.json", protocol)
    print(json.dumps(summarize(rows, len(cases)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
