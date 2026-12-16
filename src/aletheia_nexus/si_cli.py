"""Independent public SI acquisition, using the shared library service."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .services.library import LibraryService
from .services.standalone_supplements import StandaloneSupplementService
from .storage_paths import PathPreferences


class _SIConsoleContext:
    def checkpoint(self, **_):
        pass

    def progress(self, *_a, **_k):
        pass

    def record(self, *_a, **_k):
        pass

    def begin_interaction(self, details):
        print(
            f"SI waiting for manual verification: {details['paper']['doi']} · {details['source']}; "
            "acquisition will resume automatically once cleared (press Ctrl+C to cancel).",
            file=sys.stderr,
            flush=True,
        )

    def poll_interaction(self, **_):
        return None

    def finish_interaction(self, resolution):
        print(
            f"SI verification wait finished: {resolution}", file=sys.stderr, flush=True
        )


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="aletheia-nexus si",
        description="Acquire supplementary information (SI) independently by DOI without fetching the main article first.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser(
        "acquire",
        help="Acquire public SI by DOI and store it independently for later article binding.",
    )
    acquire.add_argument("dois", nargs="+")
    acquire.add_argument("--title", help="Expected article title for a single DOI.")
    acquire.add_argument("--max-files", type=int, default=20)
    acquire.add_argument(
        "--max-bytes",
        type=int,
        default=100 * 1024**2,
        help="Per-file byte limit (default: 100 MiB); oversized files record SKIPPED_TOO_LARGE unless raised explicitly.",
    )
    acquire.add_argument("--timeout", type=float, default=30)
    acquire.add_argument("--include-peer-review", action="store_true")
    acquire.add_argument(
        "--browser",
        action="store_true",
        help="Use the selected AN browser session if public HTTP retrieval fails.",
    )
    acquire.add_argument(
        "--browser-profile", default="default", help="AN browser profile name."
    )
    acquire.add_argument(
        "--browser-channel", choices=["chrome", "msedge"], default="msedge"
    )
    acquire.add_argument(
        "--cdp-url",
        "--cdp-endpoint",
        dest="cdp_url",
        default=None,
        help="Loopback Chromium CDP endpoint URL to attach to (for example http://127.0.0.1:9222).",
    )
    acquire.add_argument(
        "--direct-connection",
        action="store_true",
        help="Bypass browser proxies for this session without modifying OS proxy settings.",
    )
    acquire.add_argument(
        "--interaction-policy",
        choices=["wait", "skip"],
        default="wait",
        help="Browser manual-verification policy (default: wait and resume automatically).",
    )
    acquire.add_argument(
        "--interaction-timeout",
        type=float,
        default=0,
        help="Seconds to wait for manual verification (default: 0 waits indefinitely; network timeouts are separate).",
    )
    listing = commands.add_parser(
        "list", help="List independently acquired standalone SI attachments."
    )
    listing.add_argument("--pending-only", action="store_true")
    attach = commands.add_parser(
        "attach",
        help="Bind standalone attachments to an ingested main PDF after DOI/title and hash checks, preserving originals.",
    )
    attach.add_argument("--main-pdf", type=Path, required=True)
    attach.add_argument(
        "--attachment-id",
        action="append",
        help="Bind only the specified attachment ID; omit to bind all standalone attachments for the main PDF DOI.",
    )
    for command in [acquire, listing, attach]:
        command.add_argument("--library", type=Path)
        command.add_argument("--library-state-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        preferences = PathPreferences()
        paths = preferences.resolve(
            library=args.library, library_state_dir=args.library_state_dir
        )
        service = StandaloneSupplementService(
            LibraryService(
                paths.library,
                paths.library_state_dir,
                relocations=preferences.relocations_for(paths),
            )
        )
        if args.command == "acquire":
            if args.title and len(args.dois) != 1:
                raise ValueError("--title applies only to a single DOI")
            if args.cdp_url is not None and not args.cdp_url.strip():
                raise ValueError("--cdp-url must not be blank")
            use_browser = bool(args.browser or args.cdp_url)
            browser_config = None
            if use_browser:
                from .acquire.access.models import BrowserAccessConfig

                browser_config = BrowserAccessConfig(
                    profile_name=args.browser_profile,
                    channel=args.browser_channel,
                    direct_connection=args.direct_connection,
                    cdp_endpoint=args.cdp_url.strip() if args.cdp_url else None,
                )
            result = service.acquire_many(
                [
                    {"doi": doi, **({"title": args.title} if args.title else {})}
                    for doi in args.dois
                ],
                max_files=args.max_files,
                max_bytes=args.max_bytes,
                timeout=args.timeout,
                include_peer_review=args.include_peer_review,
                browser_config=browser_config,
                context=_SIConsoleContext()
                if use_browser and args.interaction_policy == "wait"
                else None,
                auto_resume_interaction=use_browser
                and args.interaction_policy == "wait",
                interaction_timeout=args.interaction_timeout,
            )
        elif args.command == "list":
            result = service.list(pending_only=args.pending_only)
        else:
            result = service.bind(args.main_pdf, args.attachment_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status", "COMPLETED") == "COMPLETED" else 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"SI operation failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
