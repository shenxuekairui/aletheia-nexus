"""Human-facing planning/confirmation commands; never execute model-generated code."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from uuid import uuid4

from aletheia_nexus.processing.contracts import digest
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.research_app import (
    NETWORK_AUTH_SCOPES,
    ResearchApplication,
    read_json,
)
from aletheia_nexus.research_planner import (
    DEFAULT_EXTRACTION_STRATEGY,
    draft_task,
    planning_request,
)


def _consent(message: str, *, interactive: bool) -> bool:
    return interactive and input(message + " [y/N]: ").strip().lower() in {
        "y",
        "yes",
        "是",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aletheia-nexus research")
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser(
        "ask",
        help="Draft a research task from a natural-language goal, preview it, and confirm before running.",
    )
    ask.add_argument("goal", nargs="?")
    ask.add_argument("--papers", type=Path)
    ask.add_argument("--output-dir", type=Path)
    ask.add_argument(
        "--task",
        type=Path,
        help="Use a saved/edited task JSON without calling the planning API again.",
    )
    ask.add_argument("--model-config", type=Path)
    ask.add_argument(
        "--extraction-strategy",
        choices=("direct", "source_first"),
        help="New AI tasks default to source_first; loaded tasks keep their saved strategy unless overridden and re-confirmed.",
    )
    ask.add_argument(
        "--source-assembly",
        choices=("model", "preserve_readings"),
        help="Optionally preserve initial AI reading notes; requires steps, extra claims, and repair rounds disabled (text fields only).",
    )
    ask.add_argument(
        "--material-presentation",
        choices=("compact",),
        help="Optional compact material presentation; omit to preserve the task setting.",
    )
    ask.add_argument(
        "--max-cost",
        type=float,
        default=2,
        help="Estimated cost cap for research extraction (CNY).",
    )
    ask.add_argument("--max-calls", type=int, default=10)
    ask.add_argument(
        "--max-input-characters",
        type=int,
        help="Explicitly set the per-request input character limit and re-preview (default: 100000).",
    )
    ask.add_argument("--planning-max-cost", type=float, default=0.5)
    ask.add_argument(
        "--allow-planning",
        action="store_true",
        help="Authorize sending the research goal and document metadata to the planner.",
    )
    ask.add_argument(
        "--allow-remote",
        action="store_true",
        help="Authorize sending paper materials according to the confirmed plan.",
    )
    ask.add_argument(
        "--confirm-plan",
        help="Task fingerprint matching the previewed plan, required for non-interactive execution.",
    )
    ask.add_argument("--execute", action="store_true")
    ask.add_argument("--save-only", action="store_true")
    ask.add_argument("--non-interactive", action="store_true")
    authorize = commands.add_parser(
        "authorize",
        help="Review locally and issue a one-time authorization token for MCP planning, research, or public acquisition.",
    )
    authorize.add_argument("request", type=Path)
    authorize.add_argument(
        "--approve-fingerprint",
        help="Binding fingerprint of the reviewed request for explicit non-interactive approval.",
    )
    args = parser.parse_args(argv)
    if (
        args.command == "ask"
        and args.max_input_characters is not None
        and args.max_input_characters < 1
    ):
        parser.error("--max-input-characters must be greater than 0")
    app = None
    try:
        interactive = sys.stdin.isatty() and not getattr(args, "non_interactive", False)
        if args.command == "authorize":
            request = read_json(args.request.resolve())
            if request.get("schema") != "aletheia-nexus/local-authorization-request/v1":
                raise ValueError("not an authorization request")
            app = ResearchApplication(
                request["roots"],
                request["workspace"],
                remote=request["scope"] not in NETWORK_AUTH_SCOPES,
                network=request["scope"] in NETWORK_AUTH_SCOPES,
            )
            scope, payload = request["scope"], request["payload"]
            binding = app.binding(scope, payload)
            if request["binding"] != binding:
                raise ProcessingError("authorization_request_changed")
            if scope == "execute":
                print(app.validate_research_task(payload)["plan"])
            elif scope == "acquire":
                from .research_acquisition import public_acquisition_plan

                print(public_acquisition_plan(app, payload)["plan"])
            elif scope == "discover":
                from .research_discovery import title_discovery_plan

                print(title_discovery_plan(payload)["plan"])
            else:
                print(
                    "Planning sends only the user goal and document metadata, never full paper text."
                )
                print(payload["goal"])
                for doc in payload["metadata"]:
                    print(f"  {doc['id']} · {doc['title']}")
                print(
                    f"Planning model: {payload['model']['name']}; limit: {payload['planning_budget']}"
                )
            print("Binding fingerprint: " + binding)
            if args.approve_fingerprint != binding and not _consent(
                "Issue this one-time authorization?", interactive=interactive
            ):
                raise ProcessingError("local_authorization_required")
            print("One-time authorization (pass only to the current AN MCP call):")
            print(app.authorize(scope, payload))
            return 0
        papers = args.papers
        if papers is None:
            if not interactive:
                parser.error("--papers is required in non-interactive mode")
            papers = Path(input("Papers directory: ").strip())
        output = args.output_dir
        if output is None:
            if not interactive:
                parser.error("--output-dir is required in non-interactive mode")
            output = Path(
                input("Output directory [./research-results]: ").strip()
                or "./research-results"
            )
        app = ResearchApplication([papers], output, remote=True)
        if args.task:
            checked = app.validate_research_task(read_json(args.task.resolve()))
            task_file = args.task.resolve()
        else:
            goal = args.goal
            if not goal and interactive:
                goal = input("Describe your research goal: ").strip()
            if not goal:
                parser.error("Provide a research goal or --task")
            listing = app.list_documents(str(papers.resolve()))
            paths = [
                d["path"] for d in listing["documents"] if d["status"] != "UNAVAILABLE"
            ]
            if not paths:
                raise ValueError("No readable PDFs found in the selected directory")
            print(
                f"Selected {len(paths)} PDF(s); registry and parsed copies are written only to {app.workspace}"
            )
            prepared = app.prepare_documents(paths)
            for failure in prepared["failures"]:
                print(
                    f"Preparation failed: {failure['path']} · {failure['error']}",
                    file=sys.stderr,
                )
            for warning in dict.fromkeys(prepared["warnings"]):
                print(warning)
            if not prepared["documents"]:
                raise ValueError("No documents were prepared successfully")
            if prepared["failures"] and not interactive:
                raise ProcessingError("document_scope_incomplete_review_required")
            if prepared["failures"] and not _consent(
                "Continue with only the successfully prepared documents?",
                interactive=interactive,
            ):
                return 0
            model = read_json(args.model_config) if args.model_config else None
            request = planning_request(
                app,
                goal,
                prepared["documents"],
                model=model,
                max_cost=args.max_cost,
                max_calls=args.max_calls,
                planning_max_cost=args.planning_max_cost,
            )
            print(
                f"Planning API: {request['model']['name']}; up to "
                f"{request['planning_budget']['max_calls']} call(s), estimated cap "
                f"{request['planning_budget']['max_cost']} {request['model']['currency']}."
            )
            if not args.allow_planning and not _consent(
                "Send the goal and document metadata above to the planning model?",
                interactive=interactive,
            ):
                raise ProcessingError("planning_authorization_required")
            checked = draft_task(
                app, request, authorization=app.authorize("plan", request)
            )
            task_file = Path(checked["task_file"])
        apply_cli_overrides = True
        while True:
            overrides = {}
            if apply_cli_overrides:
                if args.extraction_strategy is not None:
                    overrides["extraction_strategy"] = args.extraction_strategy
                elif args.task is None and "extraction_strategy" not in checked["task"]:
                    overrides["extraction_strategy"] = DEFAULT_EXTRACTION_STRATEGY
                if args.material_presentation is not None:
                    overrides["material_presentation"] = args.material_presentation
                if args.source_assembly is not None:
                    overrides["source_assembly"] = args.source_assembly
                if args.max_input_characters is not None:
                    overrides["budget"] = {
                        **checked["task"]["budget"],
                        "max_input_characters": args.max_input_characters,
                    }
            if overrides:
                selected = {**checked["task"], **overrides}
                checked = app.validate_research_task(selected)
                task_file = app.path(
                    app.workspace
                    / "tasks"
                    / (digest(checked["task"])[:16] + "-" + uuid4().hex + ".json"),
                    write=True,
                )
                write_json(task_file, checked["task"])
            print(checked["plan"])
            print(f"Task file: {task_file}")
            fingerprint = app.binding("execute", checked["task"])
            print("Plan fingerprint: " + fingerprint)
            if args.save_only:
                return 0
            if not interactive:
                if not args.execute:
                    print(
                        "Plan saved; confirm and execute with --task, --execute, --allow-remote, and --confirm-plan."
                    )
                    return 0
                if args.confirm_plan != fingerprint:
                    raise ProcessingError("reviewed_plan_fingerprint_required")
                if checked["task"]["mode"] != "local" and not args.allow_remote:
                    raise ProcessingError("extraction_authorization_required")
                break
            action = (
                input(
                    "Send papers and execute with this scope/budget [e] / reload after edit [m] / save only [s] / cancel [c]: "
                )
                .strip()
                .lower()
            )
            if action in {"s", "c", ""}:
                return 0
            if action == "m":
                input(
                    "Edit the task file above in your editor, save it, then press Enter: "
                )
                checked = app.validate_research_task(read_json(task_file))
                apply_cli_overrides = False
                continue
            if action == "e":
                break
        task = checked["task"]
        if app.binding("execute", task) != fingerprint:
            raise ProcessingError("reviewed_plan_sources_changed")
        if task["mode"] == "local" and task.get("allow_remote"):
            raise ProcessingError("remote_disabled")
        token = app.authorize("execute", task) if task["mode"] != "local" else None
        job = app.execute_research_task(task, authorization=token, background=False)
        print(f"{job['status']} · {job.get('run_directory', job['directory'])}")
        if job.get("usage"):
            print("Research call usage: " + str(job["usage"]))
        if job["status"] in {"FAILED", "PARTIAL"}:
            status = app.get_run_status(job["job_id"])
            manifest = status.get("manifest", {})
            for item in [
                *manifest.get("items", []),
                {"id": "Cross-document synthesis", **manifest.get("comparison", {})},
                {"id": "Research task", "error": status.get("error")},
            ]:
                if code := item.get("error"):
                    title = item.get("source", {}).get("title") or item.get("id")
                    reason = {
                        "input_budget_exceeded": "Input materials and initial readings exceeded the character budget; the model request was not sent and completed stages were preserved. Re-preview and authorize with --max-input-characters <limit>; cost and call limits are never raised automatically.",
                        "call_budget_exhausted": "Reached the authorized call limit.",
                        "cost_budget_exhausted": "Reached the authorized cost limit.",
                    }.get(code, "")
                    print(
                        f"Incomplete processing: {title} · {code}"
                        + (f" · {reason}" if reason else "")
                    )
        return 0 if job["status"] in {"COMPLETED", "PREPARED", "PARTIAL"} else 1
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(
            "Research entry failed: " + ResearchApplication.error_code(exc),
            file=sys.stderr,
        )
        return 2
    finally:
        if app:
            app.close()


if __name__ == "__main__":
    raise SystemExit(main())
