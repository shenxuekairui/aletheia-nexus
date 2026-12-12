"""Regression tests for /acquire browser profile dropdown via browser_profile_choices()."""

from __future__ import annotations

import pytest
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.workbench import defaults
from aletheia_nexus.workbench.acquisition_workflow import acquisition_recipe
from aletheia_nexus.workbench.web.pages.acquire import (
    _set_browser_profile,
    render_acquire_page,
    resolve_browser_profile_selector,
)


def test_resolve_browser_profile_selector_lists_real_options_and_updates_browser_config(
    tmp_path,
):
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


def test_resolve_browser_profile_selector_falls_back_cleanly_on_invalid_saved_value(
    tmp_path,
):
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "default").mkdir()

    # Monkeypatch browser_profile_choices to simulate an invalid current profile alongside valid options
    def fake_choices(_cfg=None):
        return {
            "options": ["default"],
            "current": "../outside",
            "warnings": ["已保存的会话名称无效，请检查后再获取；未替换原值。"],
            "message": "选择已有会话可复用该目录中的登录状态。",
        }

    orig = defaults.browser_profile_choices
    import aletheia_nexus.workbench.web.pages.acquire as acquire_page

    try:
        acquire_page.browser_profile_choices = fake_choices
        info = resolve_browser_profile_selector(
            {"browser": {"profile_name": "../outside"}}
        )
        assert info["profiles"] == {"default": "default"}
        assert info["selected"] == "default"
        assert info["warnings"] == [
            "已保存的会话名称无效，请检查后再获取；未替换原值。"
        ]
    finally:
        acquire_page.browser_profile_choices = orig


def test_render_acquire_page_renders_browser_profile_select_with_options(
    tmp_path, monkeypatch
):
    pytest.importorskip("nicegui")
    from nicegui import ui

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    for name in ("default", "human-handoff", "campus-edge"):
        (profiles_dir / name).mkdir()

    with workbench_app_context(tmp_path) as app_ctx:
        saved_acq = dict(app_ctx.lease.settings.get("acquisition") or {})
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
