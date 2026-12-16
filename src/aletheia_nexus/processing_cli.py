"""CLI for opt-in, local-persisted literature processing."""

from __future__ import annotations

import argparse
import json
import sys
from copy import deepcopy
from pathlib import Path

from aletheia_nexus.processing.contracts import EXPORT_FORMATS, export_formats
from aletheia_nexus.processing.engine import run_task, write_json
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import (
    _document_tabular_sources,
    export_results,
    revise_result,
    verify_result,
)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"ask", "authorize"}:
        from aletheia_nexus.research_ask import main as entry_main

        return entry_main(arguments)
    parser = argparse.ArgumentParser(
        prog="aletheia-nexus research",
        description="Local-persisted literature organization, field extraction, and synthesis; remote AI must be enabled explicitly.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "ask",
        help="Draft a research task from a natural-language goal, preview it, and confirm before running.",
    )
    commands.add_parser(
        "authorize",
        help="Review and issue a one-time local authorization token for MCP planning or research.",
    )
    run = commands.add_parser("run", help="Run or resume a JSON research task.")
    run.add_argument("task", type=Path)
    run.add_argument("--output-dir", type=Path, required=True)
    run.add_argument(
        "--allow-remote",
        action="store_true",
        help="Also requires allow_remote=true in the task file.",
    )
    run.add_argument("--no-resume", action="store_true")
    run.add_argument("--mode", choices=["local", "parsed", "hybrid", "direct"])
    export = commands.add_parser(
        "export", help="Re-export from local verified results without calling AI."
    )
    export.add_argument("results", type=Path, nargs="+")
    export.add_argument("--output-dir", type=Path, required=True)
    export.add_argument(
        "--formats",
        nargs="+",
        choices=EXPORT_FORMATS,
        help="Export formats for this run; defaults to the task configuration.",
    )
    revision = commands.add_parser(
        "revise",
        help="Save an immutable revised version of a field, claim, or issue while keeping the original result.",
    )
    revision.add_argument("result", type=Path)
    revision.add_argument("revision", type=Path)
    revision.add_argument("--output", type=Path, required=True)
    read_cmd = commands.add_parser(
        "read",
        help="Verify and inspect a saved research result locally, including tabular SI provenance.",
    )
    read_cmd.add_argument("result", type=Path)
    read_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output structured JSON including tabular provenance.",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            task = json.loads(args.task.read_text(encoding="utf-8-sig"))
            if args.mode:
                task["mode"] = args.mode
            manifest = run_task(
                task,
                base_dir=args.task.resolve().parent,
                output_dir=args.output_dir,
                allow_remote=args.allow_remote,
                resume=not args.no_resume,
            )
            print(f"{manifest['status']} · {manifest['run_directory']}")
            for row in manifest["items"]:
                print(
                    f"  {row['id']}: {row['status']}"
                    + (f" ({row['error']})" if row.get("error") else "")
                )
            print(
                f"HTTP attempts: {manifest['usage']['http_attempts']}; "
                + " / ".join([*manifest["outputs"], "manifest.json"])
            )
            return 0 if manifest["status"] in {"COMPLETED", "PREPARED"} else 1
        if args.command == "export":
            results = [
                json.loads(p.read_text(encoding="utf-8-sig")) for p in args.results
            ]
            for result in results:
                verify_result(result)
            task = results[0]["task"]
            comparable = ("type", "objective", "fields", "rules")
            if any(any(r["task"][k] != task[k] for k in comparable) for r in results):
                raise ValueError(
                    "export requires the same question, field definitions, type and rules"
                )
            export_task = deepcopy(task)
            if args.formats:
                export_task["export_formats"] = args.formats
            outputs = export_results(results, export_task, args.output_dir)
            write_json(
                args.output_dir / "export-manifest.json",
                {
                    "schema": "aletheia-nexus/research-export/v1",
                    "inputs": [
                        {
                            "path": str(path.resolve()),
                            "result_id": result["artifact_id"],
                        }
                        for path, result in zip(args.results, results, strict=True)
                    ],
                    "contract": {k: task[k] for k in comparable},
                    "export_formats": export_formats(export_task),
                    "outputs": outputs,
                },
            )
            print(str(args.output_dir.resolve()))
        elif args.command == "read":
            result = json.loads(args.result.read_text(encoding="utf-8-sig"))
            verify_result(result)
            validation = result.get("validation") or {}
            scientific_support = validation.get("scientific_support", "not-verified")
            sources_summary = []
            for doc in (result.get("package") or {}).get("documents", []):
                tab_srcs = _document_tabular_sources(doc)
                entry = {
                    "id": doc.get("id"),
                    "source": doc.get("source"),
                    "parsed_artifact_id": doc.get("parsed_artifact_id"),
                }
                if tab_srcs:
                    entry["tabular_sources"] = [
                        {
                            "paper_id": ts.get("paper_id"),
                            "source_id": ts.get("source_id"),
                            "attachment_id": ts.get("attachment_id"),
                            "attachment_filename": ts.get("attachment_filename"),
                            "attachment_sha256": ts.get("attachment_sha256"),
                            "receipt_sha256": ts.get("receipt_sha256"),
                            "sheets": [
                                s.get("sheet") for s in (ts.get("sheets") or [])
                            ],
                            "unselected_sheets": list(
                                ts.get("unselected_sheets") or []
                            ),
                            "table_notices": list(ts.get("table_notices") or []),
                        }
                        for ts in tab_srcs
                    ]
                if doc.get("table_notices"):
                    entry["table_notices"] = list(doc["table_notices"])
                sources_summary.append(entry)
            tabular_citations = [
                {
                    "source_id": cit.get("source_id"),
                    "parent_paper_id": cit.get("parent_paper_id"),
                    "attachment_id": cit.get("attachment_id"),
                    "attachment_filename": cit.get("attachment_filename"),
                    "attachment_sha256": cit.get("attachment_sha256"),
                    "receipt_sha256": cit.get("receipt_sha256"),
                    "sheet": cit.get("sheet"),
                    "cell": cit.get("cell"),
                    "cell_ref": cit.get("cell_ref"),
                    "literal_value": cit.get("literal_value"),
                    "formula": cit.get("formula"),
                    "cached_value": cit.get("cached_value"),
                    "cache_state": cit.get("cache_state"),
                    "reading": cit.get("reading"),
                    "scientific_support": cit.get("scientific_support", "not-verified"),
                    "table_notice": cit.get("table_notice"),
                    "quote": cit.get("quote"),
                }
                for cit in (validation.get("citations") or [])
                if cit.get("source_kind") == "tabular_cell"
            ]
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "artifact_id": result.get("artifact_id"),
                            "schema": result.get("schema"),
                            "scientific_support": scientific_support,
                            "record_states": validation.get("record_states") or {},
                            "sources": sources_summary,
                            "tabular_citations": tabular_citations,
                            "history_length": len(result.get("history") or []),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(
                    f"Result: {result.get('artifact_id')} | scientific_support={scientific_support}"
                )
                for rec_id, state in (validation.get("record_states") or {}).items():
                    print(f"  record {rec_id}: {state}")
                for cit in tabular_citations:
                    formula_note = (
                        f" formula={cit['formula']} cached={cit.get('cached_value')} ({cit.get('cache_state')})"
                        if cit.get("formula")
                        else ""
                    )
                    print(
                        f"  tabular {cit.get('source_id')} (paper={cit.get('parent_paper_id')}): "
                        f"attachment={cit.get('attachment_filename')} id={cit.get('attachment_id')} "
                        f"sha256={cit.get('attachment_sha256')} cell={cit.get('cell_ref')} "
                        f"literal={cit.get('literal_value')!r}{formula_note} "
                        f"reading={cit.get('reading')} scientific_support={cit.get('scientific_support')}"
                    )
        else:
            result = json.loads(args.result.read_text(encoding="utf-8-sig"))
            revision = json.loads(args.revision.read_text(encoding="utf-8-sig"))
            updated = revise_result(result, revision)
            write_json(args.output, updated)
            print(str(args.output.resolve()))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        # Never echo a provider response, key, request body or arbitrary exception repr.
        code = exc.code if isinstance(exc, ProcessingError) else type(exc).__name__
        print(f"Research task failed: {code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
