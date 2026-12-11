from aletheia_nexus.acquire.access.browser import (
    _install_context_event_capture,
    _install_context_request_guard,
)


class _Request:
    def __init__(self, url):
        self.url = url


class _Route:
    def __init__(self, url):
        self.request = _Request(url)
        self.continued = False
        self.aborted = None

    def continue_(self):
        self.continued = True

    def abort(self, reason):
        self.aborted = reason


class _Page:
    def __init__(self):
        self.handlers = {}

    def on(self, event, callback):
        self.handlers[event] = callback


class _Context:
    def __init__(self):
        self.handlers = {}
        self.route_handler = None
        self.pages = []

    def route(self, pattern, callback):
        assert pattern == "**/*"
        self.route_handler = callback

    def on(self, event, callback):
        self.handlers[event] = callback


class _Response:
    def __init__(self, url, content_type):
        self.url = url
        self.headers = {"content-type": content_type}


def test_context_request_guard_protects_popup_and_main_page_requests():
    context = _Context()
    blocked = _install_context_request_guard(context)

    public = _Route("https://publisher.example/article")
    context.route_handler(public)
    assert public.continued is True
    assert public.aborted is None

    local = _Route("http://127.0.0.1/private")
    context.route_handler(local)
    assert local.continued is False
    assert local.aborted == "blockedbyclient"
    assert blocked == ["http://127.0.0.1/private"]


def test_context_event_capture_observes_popup_pdf_and_download():
    context = _Context()
    first_page = _Page()
    context.pages.append(first_page)
    pdf_responses = []
    downloads = []

    _install_context_event_capture(
        context,
        pdf_responses=pdf_responses,
        downloads=downloads,
    )

    assert "download" in first_page.handlers

    context.handlers["response"](
        _Response("https://publisher.example/page", "text/html")
    )
    assert pdf_responses == []

    pdf = _Response("https://cdn.example/article.pdf", "application/pdf")
    context.handlers["response"](pdf)
    assert pdf_responses == [pdf]

    popup = _Page()
    context.handlers["page"](popup)
    assert "download" in popup.handlers

    download = object()
    popup.handlers["download"](download)
    assert downloads == [download]


def test_direct_context_request_guard_preserves_preexisting_pages_and_scopes_new_pages():
    preexisting = _Page()
    new_tab = _Page()
    context = _Context()
    context.pages.append(preexisting)

    class FrameRequest:
        def __init__(self, url, owner):
            self.url = url
            self.frame = type("Frame", (), {"page": owner})()

    class FallbackRoute:
        def __init__(self, url, owner):
            self.request = FrameRequest(url, owner)
            self.continued = False
            self.fell_back = False
            self.aborted = None

        def continue_(self):
            self.continued = True

        def fallback(self):
            self.fell_back = True

        def abort(self, reason):
            self.aborted = reason

    blocked = _install_context_request_guard(context)

    unrelated = FallbackRoute("http://127.0.0.1:3000/local-app", preexisting)
    context.route_handler(unrelated)
    assert unrelated.fell_back is True
    assert unrelated.aborted is None
    assert blocked == []

    owned_bad = FallbackRoute("http://127.0.0.1:3000/private", new_tab)
    context.route_handler(owned_bad)
    assert owned_bad.aborted == "blockedbyclient"
    assert owned_bad.fell_back is False
    assert blocked == ["http://127.0.0.1:3000/private"]

    owned_ok = FallbackRoute("https://publisher.example/paper", new_tab)
    context.route_handler(owned_ok)
    assert owned_ok.fell_back is True
    assert owned_ok.aborted is None


def test_context_event_capture_skips_uncontrolled_pages_when_predicate_supplied():
    controlled = _Page()
    unrelated = _Page()
    context = _Context()
    context.pages.extend([controlled, unrelated])
    pdf_responses = []
    downloads = []

    class OwnedResponse:
        def __init__(self, url, owner):
            self.url = url
            self.status = 200
            self.headers = {"content-type": "application/pdf"}
            self.request = type(
                "Req",
                (),
                {
                    "frame": type("F", (), {"page": owner})(),
                    "timing": {"responseEnd": 1},
                },
            )()
            self.body_reads = 0

        def body(self):
            self.body_reads += 1
            return b"%PDF-1.4\n"

    _install_context_event_capture(
        context,
        pdf_responses=pdf_responses,
        downloads=downloads,
        snapshot_pdf_responses=True,
        is_controlled_page=lambda page: page is controlled,
    )

    unrelated_resp = OwnedResponse("https://user.example/private.pdf", unrelated)
    context.handlers["response"](unrelated_resp)
    assert unrelated_resp.body_reads == 0
    assert pdf_responses == []

    unrelated_dl = object()
    unrelated.handlers["download"](unrelated_dl)
    assert downloads == []

    controlled_resp = OwnedResponse("https://publisher.example/paper.pdf", controlled)
    context.handlers["response"](controlled_resp)
    assert controlled_resp.body_reads == 1
    assert len(pdf_responses) == 1

    controlled_dl = object()
    controlled.handlers["download"](controlled_dl)
    assert downloads == [controlled_dl]
