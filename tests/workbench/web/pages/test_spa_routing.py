"""Tests for explicit SPA routing, density zones, and storage lock page rendering."""

from __future__ import annotations

import pytest
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.workbench.web.router import (
    SPA_PAGE_PATHS,
    normalize_route_base,
    route_density_class,
    route_title,
)


def test_route_normalization_and_density_zones():
    assert "/{_:path}" not in SPA_PAGE_PATHS
    assert normalize_route_base("/research/task-001?tab=logs") == "/research"
    assert normalize_route_base("/results/res-9?page=2") == "/results"
    assert normalize_route_base("/library?q=DFT") == "/library"
    assert route_title("/library") == "文献库"
    assert route_density_class("/") == "an-zone-comfortable"
    assert route_density_class("/settings") == "an-zone-comfortable"
    assert route_density_class("/guide") == "an-zone-comfortable"
    assert route_density_class("/library") == "an-zone-compact"
    assert route_density_class("/tasks") == "an-zone-compact"
    assert route_density_class("/results/res-1") == "an-zone-compact"


def test_storage_lock_page_renders_without_crash(tmp_path):
    pytest.importorskip("nicegui")
    from nicegui import ui

    from aletheia_nexus.storage_paths import PathPreferences
    from aletheia_nexus.workbench.web.shell import render_storage_lock_page

    with workbench_app_context(tmp_path) as app:
        ctx = app.raw_context
        ctx.storage.preferences = PathPreferences(tmp_path / "prefs")
        destination = tmp_path / "new-library"
        ctx.storage.change("library", destination)
        assert ctx.storage.restart_required
        with pytest.raises(ValueError, match="重新启动"):
            _ = app.lease.library
        with ui.column() as panel:
            render_storage_lock_page(ctx)
        labels = [el.text for el in panel.descendants() if isinstance(el, ui.label)]
        assert any("重新启动" in text for text in labels)
        assert any(str(destination.resolve()) in text for text in labels)
