"""Offline browser, CDP, and viewer fake objects for acquire/access tests."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from an_testkit.pdf import _pdf_bytes

EXTENSION = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html"


class _RoutePage:
    def __init__(self, url):
        self.url = url
        self.goto_calls = []
        self.handlers = {}

    def goto(self, url, **kwargs):
        self.url = url
        self.goto_calls.append(url)
        return None

    def on(self, event, callback):
        self.handlers[event] = callback

    def content(self):
        return "<html><body>Target article</body></html>"

    def is_closed(self):
        return False

    def wait_for_timeout(self, milliseconds):
        return None


class _RouteContext:
    def __init__(self, page):
        self.pages = [page]


class _Response:
    def __init__(self, body: bytes):
        self.url = "https://cdn.example/article.pdf?signature=secret"
        self.status = 200
        self.headers = {"content-type": "application/pdf"}
        self._body = body

    def body(self) -> bytes:
        return self._body


class _CdpSession:
    def __init__(self):
        self.handlers = {}
        self.commands = []
        self.detached = False

    def on(self, event, callback):
        self.handlers[event] = callback

    def send(self, method, params=None):
        self.commands.append((method, params or {}))

    def detach(self):
        self.detached = True


class _CdpBrowser:
    def __init__(self):
        self.session = _CdpSession()

    def new_browser_cdp_session(self):
        return self.session


class _CdpContext:
    def __init__(self):
        self.browser = _CdpBrowser()


class _WaitPage:
    url = "https://publisher.example/article.pdf"

    def wait_for_timeout(self, value):
        return None


class _Page:
    def __init__(self):
        self.closed = False

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


class _Context:
    def __init__(self):
        self.closed = False

    def set_default_timeout(self, value):
        self.timeout = value

    def new_page(self):
        return _Page()

    def close(self):
        self.closed = True


class _Chromium:
    def __init__(self, context):
        self.context = context

    def launch_persistent_context(self, **kwargs):
        self.kwargs = kwargs
        return self.context


class _Playwright:
    def __init__(self, context):
        self.chromium = _Chromium(context)


class _Manager:
    def __init__(self, context):
        self.playwright = _Playwright(context)

    def __enter__(self):
        return self.playwright

    def __exit__(self, exc_type, exc, tb):
        return False


class _AttachedPage(_Page):
    def __init__(self, url, *, title=""):
        super().__init__()
        self.url = url
        self._title = title

    def title(self):
        return self._title


class _AttachedContext(_Context):
    def __init__(self, page, *additional_pages):
        super().__init__()
        self.pages = [page, *additional_pages]


class _AttachedBrowser:
    def __init__(self, context):
        self.contexts = [context]


class _AttachedChromium(_Chromium):
    def __init__(self, context):
        super().__init__(context)
        self.endpoint = None
        self.browser = _AttachedBrowser(context)

    def connect_over_cdp(self, endpoint, **kwargs):
        self.endpoint = endpoint
        self.connect_kwargs = kwargs
        return self.browser


class _AttachedPlaywright(_Playwright):
    def __init__(self, context):
        self.chromium = _AttachedChromium(context)


class _AttachedManager(_Manager):
    def __init__(self, context):
        self.playwright = _AttachedPlaywright(context)


def target(identity, parent, *, kind="iframe", url=EXTENSION):
    return {
        "targetId": identity,
        "type": kind,
        "parentId": parent,
        "url": url,
        "title": "same.pdf",
    }


def fixture(tmp_path, targets):
    commands = []

    class Session:
        callback = None

        def on(self, _event, callback):
            self.callback = callback

        def remove_listener(self, _event, callback):
            assert self.callback == callback
            self.callback = None

        def send(self, method, params=None):
            commands.append((method, params))
            if method == "Target.getTargets":
                return {"targetInfos": targets}
            if method == "Target.attachToTarget":
                return {"sessionId": params["targetId"]}
            if method == "Target.sendMessageToTarget":
                command = json.loads(params["message"])
                result = (
                    {
                        "frameTree": {
                            "frame": {"id": "owned-viewer-frame"},
                            "childFrames": [{"frame": {"id": "owned-pdf-frame"}}],
                        }
                    }
                    if command["method"] == "Page.getFrameTree"
                    else {"result": {"value": {"clicked": True, "ready": True}}}
                )
                self.callback(
                    {
                        "sessionId": params["sessionId"],
                        "message": json.dumps({"id": command["id"], "result": result}),
                    }
                )
            return {}

    class Capture:
        session = Session()
        staging_dir = tmp_path

        def close(self, **kwargs):
            pytest.fail("Injected native capture belongs to the SI caller")

    class Owner:
        def send(self, method):
            return (
                {"targetInfo": {"targetId": "owned-page"}}
                if method == "Target.getTargetInfo"
                else {"frameTree": {"frame": {"id": "owned-frame"}}}
            )

        def detach(self):
            pass

    page = SimpleNamespace(
        url="https://pubs.acs.org/same.pdf", wait_for_timeout=lambda *_: None
    )
    context = SimpleNamespace(new_cdp_session=lambda p: Owner())
    return context, page, Capture(), commands


__all__ = [
    "EXTENSION",
    "_AttachedBrowser",
    "_AttachedChromium",
    "_AttachedContext",
    "_AttachedManager",
    "_AttachedPage",
    "_AttachedPlaywright",
    "_CdpBrowser",
    "_CdpContext",
    "_CdpSession",
    "_Chromium",
    "_Context",
    "_Manager",
    "_Page",
    "_Playwright",
    "_Response",
    "_RouteContext",
    "_RoutePage",
    "_WaitPage",
    "_pdf_bytes",
    "fixture",
    "target",
]


def browser_path_fixture(directory, monkeypatch):
    """Project a browser identity for path wiring tests without launching a binary."""
    import os

    from aletheia_nexus.workbench import defaults

    path = directory / ("msedge.exe" if os.name == "nt" else "chromium")
    path.write_bytes(b"fixture")
    path.chmod(0o755)
    if os.name == "nt":
        monkeypatch.setattr(
            defaults,
            "windows_browser_version",
            lambda candidate, *, require_browser: (
                (155, 0, 0, 0) if require_browser and candidate == path else None
            ),
        )
    return path
