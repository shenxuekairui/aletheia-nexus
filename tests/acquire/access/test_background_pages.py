"""Background targets preserve user focus and ownership, including concurrent tabs."""

from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access.browser_engine.pages import new_background_page


@pytest.mark.parametrize("incognito", [False, True])
def test_background_creation_uses_exact_context_and_ignores_concurrent_user_tab(
    incognito,
):
    original = SimpleNamespace(target="old", is_closed=lambda: False)
    user = SimpleNamespace(target="user", is_closed=lambda: False)
    owned = SimpleNamespace(target="owned", is_closed=lambda: False)
    context = SimpleNamespace(pages=[original])
    commands = []

    def send(method, params=None):
        commands.append((method, params))
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": ["private"] if incognito else []}
        if method == "Target.createTarget":
            context.pages.extend([user, owned])
            return {"targetId": "owned"}
        return {}

    context.browser = SimpleNamespace(
        new_browser_cdp_session=lambda: SimpleNamespace(send=send, detach=lambda: None)
    )
    context.new_cdp_session = lambda page: SimpleNamespace(
        send=lambda *_: {
            "targetInfo": {"targetId": page.target, "browserContextId": "private"}
        },
        detach=lambda: None,
    )
    assert new_background_page(context) is owned
    params = next(
        params for method, params in commands if method == "Target.createTarget"
    )
    assert params["background"] is True and params["newWindow"] is False
    assert params.get("browserContextId") == ("private" if incognito else None)
    assert not any(
        method in {"Target.activateTarget", "Target.closeTarget"}
        for method, _ in commands
    )


def test_background_timeout_closes_only_created_target_and_never_uses_foreground_fallback():
    commands = []

    def send(method, params=None):
        commands.append((method, params))
        return {"targetId": "owned"} if method == "Target.createTarget" else {}

    control = SimpleNamespace(send=send, detach=lambda: None)
    context = SimpleNamespace(
        pages=[],
        browser=SimpleNamespace(new_browser_cdp_session=lambda: control),
        new_page=lambda: pytest.fail("No foreground fallback"),
    )
    with pytest.raises(RuntimeError, match="后台标签连接超时"):
        new_background_page(context, timeout=0)
    assert ("Target.closeTarget", {"targetId": "owned"}) in commands
