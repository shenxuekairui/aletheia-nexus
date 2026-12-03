"""Layer 2 smoke verification of all 9 page renderers and explicit 11 SPA routes."""

from __future__ import annotations

from pathlib import Path

from nicegui import PageArguments, ui
from nicegui.elements.sub_pages import builder_annotations

from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.file_delivery import FileRegistry
from aletheia_nexus.workbench.web.drafts import DraftStore
from aletheia_nexus.workbench.web.live import ClientSnapshotHub
from aletheia_nexus.workbench.web.router import SPA_PAGE_PATHS, build_route_table
from aletheia_nexus.workbench.web.selection import SelectionBasket
from aletheia_nexus.workbench.web.shell import AppContext


def test_all_11_routes_registered_without_placeholders_or_catchall():
    assert len(SPA_PAGE_PATHS) == 11
    assert "/{_:path}" not in SPA_PAGE_PATHS
    placeholders = Path("src/aletheia_nexus/workbench/web/pages/placeholders.py")
    assert not placeholders.exists()

    routes = build_route_table(None)
    assert set(routes.keys()) == set(SPA_PAGE_PATHS)
    for key in (
        "/acquire",
        "/library",
        "/search",
        "/research",
        "/research/{task_id}",
        "/results",
        "/results/{artifact_id}",
        "/tasks",
        "/settings",
    ):
        assert builder_annotations(routes[key]).get("args") is PageArguments


def test_all_nine_page_builders_render_without_exceptions(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    ctx = create_context(lib, ws)
    try:
        leased = ctx.lease()
        drafts = DraftStore(ws, leased.library.root)
        app_ctx = AppContext(
            raw_context=ctx,
            lease=leased,
            files=FileRegistry([leased.library.root, ws]),
            drafts=drafts,
            basket=SelectionBasket(leased, drafts),
            hub=ClientSnapshotHub(leased, client=None),
        )
        routes = build_route_table(app_ctx)
        for path, fn in routes.items():
            args = PageArguments(
                path=path,
                frame=None,  # type: ignore[arg-type]
                path_parameters={"task_id": "t1", "artifact_id": "a1"},
                query_parameters={},  # type: ignore[arg-type]
                data={},
            )
            with ui.column():
                if builder_annotations(fn).get("args") is PageArguments:
                    fn(args)
                else:
                    fn()
    finally:
        ctx.jobs.close(wait=True)
