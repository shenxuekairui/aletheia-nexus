"""Independent SI submission freezes the chosen library and browser scope."""

from types import SimpleNamespace

import pytest

pytest.importorskip("nicegui")
from nicegui import ui

from aletheia_nexus.storage_paths import PathPreferences
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench import ui_supplements


@pytest.mark.parametrize("browser,maximum", [(False, 100), (True, 100), (True, 256)])
def test_independent_si_dialog_submits_selected_session_and_frozen_library(
    tmp_path, monkeypatch, browser, maximum
):
    ctx = create_context(
        tmp_path / "library",
        tmp_path / "workspace",
        preferences=PathPreferences(tmp_path / "preferences"),
    )
    submitted, callbacks, workers = [], {}, []
    original_button = ui.button

    def button(text, **kwargs):
        callbacks[text] = kwargs.get("on_click")
        return original_button(text, **kwargs)

    monkeypatch.setattr(ui, "button", button)
    monkeypatch.setattr(ui_supplements, "guard", lambda callback: callback)
    monkeypatch.setattr(
        ui_supplements.StandaloneSupplementService,
        "acquire_many",
        lambda self, requests, **options: workers.append(
            (self.library, requests, options)
        ),
    )
    before = set(ui.context.client.elements)
    try:
        page = SimpleNamespace(ctx=ctx, submit=lambda *args: submitted.append(args))
        ui_supplements.independent_si_dialog(page)
        elements = [
            e for key, e in ui.context.client.elements.items() if key not in before
        ]
        next(
            e for e in elements if getattr(e, "label", "") == "论文 DOI（每行一篇）"
        ).set_value("10.1000/independent")
        next(
            e for e in elements if getattr(e, "label", "") == "单文件上限（MiB）"
        ).set_value(maximum)
        next(
            e
            for e in elements
            if getattr(e, "text", "") == "公开路线失败时使用 AN 浏览器会话"
        ).set_value(browser)
        if browser:
            next(
                e
                for e in elements
                if getattr(e, "text", "") == "公开路线失败时使用 AN 浏览器会话"
            ).set_value(True)
            profile = next(
                e for e in elements if getattr(e, "label", "") == "浏览器会话"
            )
            # Simulate the select's add-unique new-value event before selecting.
            profile.set_options([*profile.options, "independent-test-session"])
            profile.set_value("independent-test-session")
            next(
                e
                for e in elements
                if getattr(e, "label", "") == "人工等待秒数（0 为持续等待）"
            ).set_value(0)
        callbacks["开始单独获取 SI"]()
        assert len(submitted) == 1 and submitted[0][0] == "si_acquisition"
        library = ctx.library
        ctx.library = object()  # Submission may not follow later context switches.
        submitted[0][3](None)
        saved_library, requests, options = workers[0]
        assert options["max_bytes"] == maximum * 1024**2
        assert saved_library is library and requests[0]["doi"] == "10.1000/independent"
        config = options["browser_config"]
        if browser:
            assert (
                config.profile_name == "independent-test-session"
                and not config.headless
            )
            assert options["interaction_timeout"] == 0
            assert options["auto_resume_interaction"] is True
            assert submitted[0][4]["browser"]["profile_name"] == config.profile_name
        else:
            assert config is None and "interaction_timeout" not in options
    finally:
        ctx.jobs.close(wait=True)
        ctx.research.close()
