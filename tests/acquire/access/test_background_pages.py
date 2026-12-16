"""Background targets preserve user focus and ownership, including concurrent tabs."""

from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access import BrowserSession
from aletheia_nexus.acquire.access.browser_engine import pages
from aletheia_nexus.acquire.access.browser_engine.pages import (
    BackgroundTabTimeout,
    new_background_page,
)


@pytest.mark.parametrize("incognito", [False, True])
def test_background_creation_uses_exact_context_and_ignores_concurrent_user_tab(
    incognito,
):
    original = SimpleNamespace(target="old", is_closed=lambda: False)
    user = SimpleNamespace(target="user", is_closed=lambda: False)
    owned = SimpleNamespace(target="owned", is_closed=lambda: False)
    # A tab may close between enumeration and CDP attach. In a private
    # context this can also be the tab used to infer the context id.
    stale = SimpleNamespace(target="closing", is_closed=lambda: False)
    context = SimpleNamespace(pages=[stale, original] if incognito else [original])
    commands = []

    def send(method, params=None):
        commands.append((method, params))
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": ["private"] if incognito else []}
        if method == "Target.createTarget":
            context.pages.extend([user, owned] if incognito else [stale, user, owned])
            return {"targetId": "owned"}
        return {}

    context.browser = SimpleNamespace(
        new_browser_cdp_session=lambda: SimpleNamespace(send=send, detach=lambda: None)
    )

    def attach(page):
        if page is stale:
            stale.is_closed = lambda: True
            raise RuntimeError("target closed while attaching")
        return SimpleNamespace(
            send=lambda *_: {
                "targetInfo": {"targetId": page.target, "browserContextId": "private"}
            },
            detach=lambda: None,
        )

    context.new_cdp_session = attach
    assert new_background_page(context) is owned
    assert stale.is_closed()
    assert sum(method == "Target.createTarget" for method, _ in commands) == 1
    params = next(
        params for method, params in commands if method == "Target.createTarget"
    )
    assert params["background"] is True and params["newWindow"] is False
    assert params.get("browserContextId") == ("private" if incognito else None)
    assert not any(
        method in {"Target.activateTarget", "Target.closeTarget"}
        for method, _ in commands
    )


def test_background_timeout_closes_only_created_target_and_never_uses_foreground_fallback(
    monkeypatch,
):
    commands = []
    confirmed = False

    def send(method, params=None):
        commands.append((method, params))
        if method == "Target.closeTarget":
            return {"success": confirmed}
        return {"targetId": "owned"} if method == "Target.createTarget" else {}

    control = SimpleNamespace(send=send, detach=lambda: None)
    context = SimpleNamespace(
        pages=[],
        browser=SimpleNamespace(new_browser_cdp_session=lambda: control),
        new_page=lambda: pytest.fail("No foreground fallback"),
    )
    # Simulate an immediate CDP timing failure, preserving the outer time budget.
    monkeypatch.setattr(
        pages,
        "new_background_page",
        lambda ctx, **_: new_background_page(ctx, timeout=0),
    )
    session = SimpleNamespace(
        _ensure_started=lambda: context,
        config=SimpleNamespace(navigation_timeout=30.0),
        _context_closed=False,
    )
    close = ("Target.closeTarget", {"targetId": "owned"})
    with pytest.raises(RuntimeError, match="后台标签连接超时"):
        BrowserSession.new_background_page(session)
    assert commands.count(close) == 1
    confirmed = True
    commands.clear()
    with pytest.raises(BackgroundTabTimeout):
        BrowserSession.new_background_page(session)
    assert commands.count(close) == 2
