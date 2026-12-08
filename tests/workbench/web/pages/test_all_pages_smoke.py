"""Layer 2 smoke verification of all 9 page renderers and explicit 11 SPA routes."""

from __future__ import annotations

from pathlib import Path

import pytest
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.workbench.web.router import SPA_PAGE_PATHS, build_route_table


def test_all_11_routes_registered_without_placeholders_or_catchall():
    pytest.importorskip("nicegui")
    from nicegui import PageArguments
    from nicegui.elements.sub_pages import builder_annotations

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
    pytest.importorskip("nicegui")
    from nicegui import PageArguments, ui
    from nicegui.elements.sub_pages import builder_annotations

    with workbench_app_context(tmp_path) as app_ctx:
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
