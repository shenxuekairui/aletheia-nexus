"""Optional local web entry point. Importing the stable CLI needs no UI extra."""

from __future__ import annotations

import argparse
import io
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace

from aletheia_nexus import DISPLAY_NAME


class ContextLease:
    """A stale browser page cannot silently write to a newly selected library."""

    def __init__(self, context):
        self._context, self._generation = context, context.generation

    def __getattr__(self, key):
        storage = getattr(self._context, "storage", None)
        if (
            key not in {"storage", "lease"}
            and storage
            and (storage.busy or storage.restart_required)
        ):
            raise ValueError("正在迁移或存储位置已切换；请等待完成后重新启动工作台")
        if key in {
            "root",
            "library",
            "acquisition",
            "research",
            "translation",
            "input_normalization",
            "switch_root",
        }:
            if self._generation != self._context.generation:
                raise ValueError(
                    "文库已在另一个页面切换；请刷新当前页面后继续，未执行此操作"
                )
        return getattr(self._context, key)


def create_context(
    root: Path, workspace: Path, library_state_dir=None, *, preferences=None
):
    from .storage_paths import PathPreferences, StoragePaths
    from .workbench.acquisition import AcquisitionService
    from .workbench.api_settings import ApiSettingsService, load_saved_api_credentials
    from .workbench.defaults import bootstrap_ui_defaults
    from .workbench.input_normalization import InputNormalizationService
    from .workbench.jobs import TERMINAL, TaskManager
    from .workbench.library import LibraryService
    from .workbench.research import WorkbenchResearch
    from .workbench.settings import SettingsStore
    from .workbench.storage import StorageManager
    from .workbench.translation import TranslationService

    workspace = workspace.resolve()
    paths = StoragePaths(
        Path(root).resolve(),
        Path(library_state_dir or Path(root) / ".an-workbench").resolve(),
        workspace,
    )
    relocations = preferences.relocations_for(paths) if preferences else {}
    workspace.mkdir(parents=True, exist_ok=True)
    settings = SettingsStore(workspace)
    bootstrap_ui_defaults(settings)
    api_credentials = load_saved_api_credentials(workspace, settings)
    context = SimpleNamespace(
        workspace=workspace,
        settings=settings,
        jobs=TaskManager(
            workspace,
            relocations=relocations,
        ),
        api_credentials=api_credentials,
    )

    def can_change_api_configuration():
        storage = getattr(context, "storage", None)
        return not (storage and (storage.busy or storage.restart_required)) and not any(
            job["status"] not in TERMINAL for job in context.jobs.list()
        )

    context.can_change_api_configuration = can_change_api_configuration
    context.api_settings = ApiSettingsService(
        settings,
        workspace,
        can_change=can_change_api_configuration,
        source=api_credentials,
    )
    context.generation = 0
    context.input_normalization = InputNormalizationService(workspace)
    context.lease = lambda: ContextLease(context)

    def switch_root(value, state_dir=None):
        target = Path(value).expanduser().resolve()
        if any(job["status"] not in TERMINAL for job in context.jobs.list()):
            raise ValueError("请等待后台任务结束后再切换文献库")
        target.mkdir(parents=True, exist_ok=True)
        library = LibraryService(
            target,
            state_dir or target / ".an-workbench",
            reference_roots=[workspace],
            relocations=relocations,
        )
        research = WorkbenchResearch(
            library,
            workspace,
            relocations=relocations,
        )
        acquisition = AcquisitionService(
            target, workspace / "acquisition", library=library
        )
        translation = TranslationService(library, workspace)
        if hasattr(context, "research"):
            context.research.close()
        context.root, context.library, context.research = target, library, research
        context.acquisition, context.translation = acquisition, translation
        context.generation += 1
        settings.set("library_root", str(target))

    context.switch_root = switch_root
    try:
        switch_root(root, library_state_dir)
    except Exception:
        context.jobs.close(wait=True)
        raise
    context.storage = StorageManager(
        context,
        preferences or PathPreferences(),
        StoragePaths(context.root, context.library.state_dir, workspace),
    )
    return context


def _workspace_session_secret(workspace: Path) -> str:
    """Persist a non-sensitive local salt so draft/basket cookies survive restarts."""
    key_path = Path(workspace) / ".an-ui-session-key"
    try:
        if key_path.is_file() and not key_path.is_symlink():
            existing = key_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
    except OSError:
        pass
    secret = secrets.token_urlsafe(32)
    try:
        key_path.write_text(secret, encoding="utf-8")
    except OSError:
        pass
    return secret


def main(argv=None) -> int:
    # Redirected Windows stdio may default to cp1252 even though the application
    # and local paths are Chinese. Configure only this optional UI entry point.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(
        prog="aletheia-nexus ui",
        description=f"Launch the {DISPLAY_NAME} local research workbench (127.0.0.1 only).",
    )
    parser.add_argument(
        "--library",
        type=Path,
        help="Library root directory; defaults to the saved location or ~/.aletheia-nexus/library.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        help="Directory for jobs, settings, and research outputs; defaults to the saved location or user workbench.",
    )
    parser.add_argument(
        "--library-state-dir",
        type=Path,
        help="Library JSON index directory; defaults to the saved location or <library>/.an-workbench.",
    )
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--no-open", action="store_true", help="Do not automatically open a browser."
    )
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1–65535")
    try:
        from nicegui import app, ui
    except ImportError:
        print(
            'Local workbench requires the UI extra: python -m pip install "aletheia-nexus[ui]"',
            file=sys.stderr,
        )
        return 2
    from .storage_paths import PathPreferences
    from .workbench.security import LoopbackGuard
    from .workbench.web import build_ui

    preferences = PathPreferences()
    context = None
    try:
        paths = preferences.resolve(
            library=args.library,
            workspace=args.workspace,
            library_state_dir=args.library_state_dir,
        )
        context = create_context(
            paths.library,
            paths.workspace,
            paths.library_state_dir,
            preferences=preferences,
        )
        preferences.save(paths)
    except (OSError, ValueError, RuntimeError) as exc:
        if context is not None:
            context.jobs.close(wait=True)
            context.research.close()
        print(
            f"Could not open data directory: {exc}. Use --library / --workspace / --library-state-dir with writable directories.",
            file=sys.stderr,
        )
        return 2
    app.add_middleware(LoopbackGuard, port=args.port)
    app.on_shutdown(lambda: context.jobs.close(wait=True))
    app.on_shutdown(lambda: context.research.close())
    build_ui(context)
    print(
        f"{DISPLAY_NAME}: http://127.0.0.1:{args.port}\nLibrary: {context.root}\nIndex: {context.library.state_dir}\nWorkspace: {context.workspace}"
    )
    ui.run(
        host="127.0.0.1",
        port=args.port,
        reload=False,
        show=not args.no_open,
        title=f"{DISPLAY_NAME} · 科研工作台",
        language="zh-CN",
        storage_secret=_workspace_session_secret(context.workspace),
        binding_refresh_interval=0.2,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
