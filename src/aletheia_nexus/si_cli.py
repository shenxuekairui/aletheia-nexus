"""Independent public SI acquisition, using the shared library service."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .storage_paths import PathPreferences
from .workbench.library import LibraryService
from .workbench.standalone_supplements import StandaloneSupplementService


class _SIConsoleContext:
    def checkpoint(self, **_):
        pass

    def progress(self, *_a, **_k):
        pass

    def record(self, *_a, **_k):
        pass

    def begin_interaction(self, details):
        print(
            f"SI 等待人工验证：{details['paper']['doi']} · {details['source']}；通过后自动继续，Ctrl+C 可取消。",
            file=sys.stderr,
            flush=True,
        )

    def poll_interaction(self, **_):
        return None

    def finish_interaction(self, resolution):
        print(f"SI 验证等待结果：{resolution}", file=sys.stderr, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="aletheia-nexus si", description="按 DOI 单独获取 SI，无需先取得正文。"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser(
        "acquire", help="获取公开 SI，先按 DOI 保存，之后可关联正文"
    )
    acquire.add_argument("dois", nargs="+")
    acquire.add_argument("--title", help="单篇论文的预期原题")
    acquire.add_argument("--max-files", type=int, default=20)
    acquire.add_argument(
        "--max-bytes",
        type=int,
        default=100 * 1024**2,
        help="单文件字节上限；默认 100 MiB，超限记录 SKIPPED_TOO_LARGE；显式调高可下载大文件",
    )
    acquire.add_argument("--timeout", type=float, default=30)
    acquire.add_argument("--include-peer-review", action="store_true")
    acquire.add_argument(
        "--browser", action="store_true", help="公开 HTTP 失败时使用所选 AN 浏览器会话"
    )
    acquire.add_argument(
        "--browser-profile", default="default", help="AN 浏览器会话名称"
    )
    acquire.add_argument(
        "--browser-channel", choices=["chrome", "msedge"], default="msedge"
    )
    acquire.add_argument(
        "--direct-connection",
        action="store_true",
        help="仅本次 AN 浏览器直连，不修改系统代理",
    )
    acquire.add_argument(
        "--interaction-policy",
        choices=["wait", "skip"],
        default="wait",
        help="浏览器人工验证策略；默认等待并自动续取",
    )
    acquire.add_argument(
        "--interaction-timeout",
        type=float,
        default=0,
        help="人工等待秒数；默认 0 持续等待，网络超时不计入此等待",
    )
    listing = commands.add_parser("list", help="查看独立获取的附件")
    listing.add_argument("--pending-only", action="store_true")
    attach = commands.add_parser(
        "attach", help="按 DOI/题名和哈希核对后关联已入库正文，保留原件"
    )
    attach.add_argument("--main-pdf", type=Path, required=True)
    attach.add_argument(
        "--attachment-id", action="append", help="省略时关联该 DOI 的全部独立附件"
    )
    for command in [acquire, listing, attach]:
        command.add_argument("--library", type=Path)
        command.add_argument("--library-state-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        paths = PathPreferences().resolve(
            library=args.library, library_state_dir=args.library_state_dir
        )
        service = StandaloneSupplementService(
            LibraryService(paths.library, paths.library_state_dir)
        )
        if args.command == "acquire":
            if args.title and len(args.dois) != 1:
                raise ValueError("--title 仅适用于单篇 DOI")
            browser_config = None
            if args.browser:
                from .acquire.access.models import BrowserAccessConfig

                browser_config = BrowserAccessConfig(
                    profile_name=args.browser_profile,
                    channel=args.browser_channel,
                    direct_connection=args.direct_connection,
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
                if args.browser and args.interaction_policy == "wait"
                else None,
                auto_resume_interaction=args.browser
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
        print(f"SI 操作失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
