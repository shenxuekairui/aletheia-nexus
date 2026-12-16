"""Create an owned tab without activating the browser or selecting that tab."""

from __future__ import annotations

import time


class BackgroundTabTimeout(RuntimeError):
    """No navigation was issued and the exact unused target has been closed."""


def new_background_page(context, *, timeout=5.0):
    """Use a correlated Chromium background target; never fall back to foreground.

    Existing and concurrently user-created tabs are read only. A failed creation
    cleans up only the exact target id returned by our create request.
    """
    browser = context.browser
    control = browser.new_browser_cdp_session()
    before = {id(page) for page in context.pages}
    created = None
    try:
        params = {"url": "about:blank", "background": True, "newWindow": False}
        contexts = control.send("Target.getBrowserContexts").get(
            "browserContextIds", []
        )
        if contexts:
            pages = list(context.pages)
            if not pages:
                raise RuntimeError("无法确认后台标签所属的 AN 会话，未打开前台标签。")
            observer = context.new_cdp_session(pages[0])
            try:
                identifier = (
                    observer.send("Target.getTargetInfo")
                    .get("targetInfo", {})
                    .get("browserContextId")
                )
            finally:
                observer.detach()
            if identifier in contexts:
                params["browserContextId"] = identifier
        created = control.send("Target.createTarget", params).get("targetId")
        if not isinstance(created, str) or not created:
            raise RuntimeError("浏览器未确认后台标签，未打开前台标签。")
        deadline = time.monotonic() + timeout
        while True:
            for page in context.pages:
                if id(page) in before or page.is_closed():
                    continue
                observer = context.new_cdp_session(page)
                try:
                    target = (
                        observer.send("Target.getTargetInfo")
                        .get("targetInfo", {})
                        .get("targetId")
                    )
                finally:
                    observer.detach()
                if target == created:
                    created = None
                    return page
            if time.monotonic() >= deadline:
                message = "AN 后台标签连接超时，未切换现有标签。"
                expired, created = created, None
                closed = control.send("Target.closeTarget", {"targetId": expired})
                if isinstance(closed, dict) and closed.get("success") is True:
                    raise BackgroundTabTimeout(message)
                raise RuntimeError(message)
            # CDP calls dispatch pending Playwright page events on this thread.
            control.send("Target.getTargetInfo", {"targetId": created})
            time.sleep(0.01)
    finally:
        if created is not None:
            try:
                control.send("Target.closeTarget", {"targetId": created})
            except Exception:
                pass
        control.detach()
