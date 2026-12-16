"""Create an owned tab without activating the browser or selecting that tab."""

from __future__ import annotations

import time

from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
from aletheia_nexus.core.task_control import TaskCancelled


class BackgroundTabTimeout(RuntimeError):
    """No navigation was issued and the exact unused target has been closed."""


def _live_target_info(context, page):
    """A closing tab may disappear between enumeration, CDP attach and read."""
    if page.is_closed():
        return None
    try:
        observer = context.new_cdp_session(page)
        try:
            info = observer.send("Target.getTargetInfo").get("targetInfo", {})
        finally:
            observer.detach()
    except (TaskCancelled, AcquisitionCancelledError):
        raise
    except Exception:
        if not page.is_closed():
            raise
        return None
    return None if page.is_closed() else info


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
            for page in list(context.pages):
                info = _live_target_info(context, page)
                if info is None:
                    continue
                identifier = info.get("browserContextId")
                if identifier in contexts:
                    params["browserContextId"] = identifier
                break
            else:
                raise RuntimeError("无法确认后台标签所属的 AN 会话，未打开前台标签。")
        created = control.send("Target.createTarget", params).get("targetId")
        if not isinstance(created, str) or not created:
            raise RuntimeError("浏览器未确认后台标签，未打开前台标签。")
        deadline = time.monotonic() + timeout
        while True:
            for page in context.pages:
                if id(page) in before:
                    continue
                info = _live_target_info(context, page)
                if info is not None and info.get("targetId") == created:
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
