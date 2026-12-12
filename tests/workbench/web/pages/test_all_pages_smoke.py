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


def test_web_python_sources_have_no_hardcoded_colors_or_retired_deepseek_mode():
    import re

    web_root = Path("src/aletheia_nexus/workbench/web")
    hex_or_rgb = re.compile(r"(?:#[0-9a-fA-F]{3,8}\b|\brgba?\s*\()")
    checked_files = (
        "__init__.py",
        "selection.py",
        "components/normalization_dialog.py",
        "components/revision_dialog.py",
        "components/translation_dialog.py",
        "pages/acquire.py",
        "pages/library.py",
        "pages/research.py",
        "pages/results.py",
        "pages/search.py",
        "pages/settings.py",
        "presenters/acquire_presenter.py",
        "presenters/library_presenter.py",
        "presenters/research_presenter.py",
        "presenters/results_presenter.py",
        "presenters/settings_presenter.py",
        "presenters/translation_presenter.py",
    )
    for rel in checked_files:
        text = (web_root / rel).read_text(encoding="utf-8")
        assert not hex_or_rgb.search(text), f"Hardcoded color found in {rel}"

    from aletheia_nexus.workbench.web.presenters.research_presenter import (
        RESEARCH_MODE_OPTIONS,
    )

    assert set(RESEARCH_MODE_OPTIONS) == {"local", "parsed", "hybrid"}
    retired_option = re.compile(r'"deepseek"\s*:\s*"')
    for rel in ("pages/research.py", "pages/settings.py"):
        content = (web_root / rel).read_text(encoding="utf-8")
        assert not retired_option.search(content), (
            f"Retired deepseek select option in {rel}"
        )
    assert "RESEARCH_MODE_OPTIONS" in (web_root / "pages/research.py").read_text(
        encoding="utf-8"
    )
    settings_content = (web_root / "pages/settings.py").read_text(encoding="utf-8")
    assert '"parsed"' in settings_content and '"hybrid"' in settings_content
    tabular_hint = "同时阅读已绑定且通过校验的 SI PDF、Excel (.xlsx) 与 CSV/TSV 原始数据表，精确关联页码与工作表单元格。"
    assert tabular_hint in (web_root / "pages/research.py").read_text(encoding="utf-8")
    assert tabular_hint in settings_content
    assert "受控浏览器运行环境" in settings_content
    assert "导出脱敏诊断包 (.zip)" in settings_content
    assert "联网补抓 SI" in (web_root / "pages/library.py").read_text(encoding="utf-8")
