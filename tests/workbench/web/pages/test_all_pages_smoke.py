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


def test_resolve_browser_profile_selector_lists_real_options_and_updates_browser_config(
    tmp_path,
):
    from aletheia_nexus.workbench.acquisition_workflow import acquisition_recipe
    from aletheia_nexus.workbench.web.pages.acquire import (
        _set_browser_profile,
        resolve_browser_profile_selector,
    )

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    for name in ("default", "human-handoff", "institution-chrome"):
        (profiles_dir / name).mkdir()

    params = {
        "public_only": False,
        "browser_enabled": True,
        "browser": {"profile_root": str(profiles_dir), "profile_name": "human-handoff"},
    }
    info = resolve_browser_profile_selector(params)
    assert info["profiles"] == {
        "default": "default",
        "human-handoff": "human-handoff",
        "institution-chrome": "institution-chrome",
    }
    assert info["selected"] == "human-handoff"
    assert info["warnings"] == []
    assert info["message"]

    # Selecting another profile writes browser.profile_name (never invalid top-level browser_profile)
    _set_browser_profile(params, "institution-chrome")
    assert "browser_profile" not in params
    assert params["browser"]["profile_name"] == "institution-chrome"
    recipe = acquisition_recipe(params, {"auto_parse": False})
    assert recipe["parameters"]["browser"]["profile_name"] == "institution-chrome"


def test_resolve_browser_profile_selector_refuses_silent_fallback_on_invalid_saved_value(
    tmp_path,
):
    """Invalid saved profile values must warn explicitly and never fall back to 'default'."""
    import aletheia_nexus.workbench.web.pages.acquire as acquire_page
    from aletheia_nexus.workbench.web.pages.acquire import (
        resolve_browser_profile_selector,
    )

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "default").mkdir()

    def fake_choices(_cfg=None):
        return {
            "options": ["default"],
            "current": "../outside",
            "warnings": ["已保存的会话名称无效，请检查后再获取；未替换原值。"],
            "message": "选择已有会话可复用该目录中的登录状态。",
        }

    orig = acquire_page.browser_profile_choices
    try:
        acquire_page.browser_profile_choices = fake_choices
        info = resolve_browser_profile_selector(
            {
                "public_only": False,
                "browser_enabled": True,
                "browser": {"profile_name": "../outside"},
            }
        )
        assert info["browser_allowed"] is True
        assert info["profiles"] == {"default": "default"}
        assert info["selected"] is None
        assert info["valid"] is False
        assert info["warnings"] == [
            "已保存的会话名称无效，请检查后再获取；未替换原值。"
        ]

        restricted_info = resolve_browser_profile_selector(
            {
                "public_only": True,
                "browser_enabled": False,
                "browser": {"profile_name": "default"},
            }
        )
        assert restricted_info["browser_allowed"] is False
        assert restricted_info["selected"] is None
        assert restricted_info["profiles"] == {}
    finally:
        acquire_page.browser_profile_choices = orig


def test_render_acquire_page_renders_browser_profile_select_with_options(
    tmp_path, monkeypatch
):
    pytest.importorskip("nicegui")
    from nicegui import ui

    from aletheia_nexus.workbench.web.pages.acquire import render_acquire_page

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    for name in ("default", "human-handoff", "campus-edge"):
        (profiles_dir / name).mkdir()

    with workbench_app_context(tmp_path) as app_ctx:
        saved_acq = dict(app_ctx.lease.settings.get("acquisition") or {})
        saved_acq["public_only"] = False
        saved_acq["browser_enabled"] = True
        saved_acq["browser"] = {
            **dict(saved_acq.get("browser") or {}),
            "profile_root": str(profiles_dir),
            "profile_name": "default",
        }
        app_ctx.lease.settings.set("acquisition", saved_acq)

        with ui.column() as root:
            render_acquire_page(app_ctx)

        selects = [el for el in root.descendants() if isinstance(el, ui.select)]
        profile_selects = [
            s for s in selects if isinstance(s.options, dict) and "default" in s.options
        ]
        assert len(profile_selects) == 2
        for sel in profile_selects:
            assert sel.options == {
                "campus-edge": "campus-edge",
                "default": "default",
                "human-handoff": "human-handoff",
            }
            assert sel.value == "default"


@pytest.mark.parametrize(
    "public_only,browser_enabled",
    [(True, False), (True, True), (False, False)],
)
def test_render_acquire_page_disables_browser_profile_select_when_restricted(
    tmp_path, public_only: bool, browser_enabled: bool
):
    pytest.importorskip("nicegui")
    from nicegui import ui

    from aletheia_nexus.workbench.web.pages.acquire import render_acquire_page

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    for name in ("default", "human-handoff"):
        (profiles_dir / name).mkdir()

    with workbench_app_context(tmp_path) as app_ctx:
        saved_acq = dict(app_ctx.lease.settings.get("acquisition") or {})
        saved_acq["public_only"] = public_only
        saved_acq["browser_enabled"] = browser_enabled
        saved_acq["browser"] = {
            **dict(saved_acq.get("browser") or {}),
            "profile_root": str(profiles_dir),
            "profile_name": "default",
        }
        app_ctx.lease.settings.set("acquisition", saved_acq)

        with ui.column() as root:
            render_acquire_page(app_ctx)

        selects = [el for el in root.descendants() if isinstance(el, ui.select)]
        browser_selects = [
            s for s in selects if "浏览器会话" in str(s._props.get("label") or "")
        ]
        assert len(browser_selects) == 2
        for sel in browser_selects:
            assert sel.value is None
            assert sel.options == {}
            assert sel.enabled is False


def test_shell_brand_subtitle_displays_v09():
    from aletheia_nexus.workbench.web.copy import BRAND_SUBTITLE

    assert "v0.9" in BRAND_SUBTITLE
    assert "v0.8" not in BRAND_SUBTITLE
