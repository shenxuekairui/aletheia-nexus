import asyncio
import time

import pytest

from aletheia_nexus.acquire.access import browser_route
from aletheia_nexus.acquire.access.browser_engine.observation import (
    _with_deadline,
    bounded_read,
)
from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport


@pytest.mark.parametrize("include_shadow", [None, True, False])
def test_bounded_read_supplies_public_api_defaults(include_shadow):
    class Impl:
        async def content(self, include_shadow):
            return ("document", include_shadow)

    class Page:
        _impl_obj = Impl()

        def _sync(self, operation):
            return asyncio.run(operation)

        def content(self, *, include_shadow=None):
            raise AssertionError("the public sync API would bypass our deadline")

    kwargs = {} if include_shadow is None else {"include_shadow": include_shadow}
    assert bounded_read(Page(), "content", **kwargs) == ("document", include_shadow)


def test_bounded_read_preserves_older_api_without_shadow_option():
    class Impl:
        async def content(self):
            return "document"

    class Page:
        _impl_obj = Impl()

        def _sync(self, operation):
            return asyncio.run(operation)

        def content(self):
            raise AssertionError("the public sync API would bypass our deadline")

    assert bounded_read(Page(), "content") == "document"


def test_bounded_read_enforces_deadline_with_public_defaults():
    class Impl:
        async def evaluate(self, expression, arg):
            assert expression == "stalled" and arg is None
            await asyncio.Future()

    class Page:
        _impl_obj = Impl()

        def _sync(self, operation):
            return asyncio.run(operation)

        def evaluate(self, expression, arg=None):
            raise AssertionError("the public sync API would bypass our deadline")

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="read deadline"):
        bounded_read(Page(), "evaluate", "stalled", timeout=0.02)
    assert time.monotonic() - started < 1


def test_unreadable_page_never_requests_human_login(monkeypatch):
    from aletheia_nexus.acquire.access import BrowserAccessConfig
    from aletheia_nexus.acquire.access.models import BrowserAttemptStatus

    class Page:
        url = "https://publisher.example/article"

        def is_closed(self):
            return False

        def wait_for_timeout(self, ms):
            time.sleep(ms / 1000)

    # A browser error document can mention login and keep the HTTPS address
    # in the address bar. Its own location is authoritative for this check.
    notices = []
    with monkeypatch.context() as patch:
        patch.setattr(
            browser_route,
            "_page_snapshot",
            lambda _: (
                "隐私错误",
                "chrome-error://chromewebdata/",
                "登录  NET::ERR_CERT_COMMON_NAME_INVALID",
                "",
            ),
        )
        config = BrowserAccessConfig(
            interactive=True,
            wait_for_interaction=True,
            auto_challenge_grace=0,
            interaction_callback=lambda *args: notices.append(args),
        )
        error = browser_route._report_for_page(Page())
        assert error.kind == ChallengeKind.UNKNOWN
        assert "ERR_CERT_COMMON_NAME_INVALID" in error.evidence
        assert (
            browser_route._status_from_challenge(error)
            == BrowserAttemptStatus.RETRIEVAL_FAILED
        )
        report, _, used = browser_route._resolve_page_challenge(Page(), config=config)
        assert report == error and not used and not notices
        history = [ChallengeReport(ChallengeKind.CAPTCHA)]
        assert (
            browser_route._wait_until_challenge_changes(
                Page(),
                initial=history[0],
                history=history,
                seconds=0.3,
                poll_interval=0.01,
                interaction_callback=lambda *args: notices.append(args),
            )
            == error
        )
        assert history[-1] == error and not notices

    unavailable = ChallengeReport(
        ChallengeKind.UNKNOWN, (browser_route._OBSERVATION_UNAVAILABLE,)
    )
    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: unavailable)
    notices = []
    report, history, used = browser_route._resolve_page_challenge(
        Page(),
        config=BrowserAccessConfig(
            interactive=True,
            wait_for_interaction=True,
            auto_challenge_grace=0.03,
            poll_interval=0.01,
            interaction_callback=lambda *args: notices.append(args),
        ),
    )
    assert report == unavailable
    assert history and not used and not notices
    assert (
        browser_route._status_from_challenge(report)
        == BrowserAttemptStatus.RETRIEVAL_FAILED
    )


@pytest.mark.browser_live
@pytest.mark.parametrize("pdf", [True, False])
def test_browser_mime_distinguishes_native_pdf_from_html_gate(
    browser_page, monkeypatch, pdf
):
    from io import BytesIO

    from pypdf import PdfWriter

    page = browser_page
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    data = BytesIO()
    writer.write(data)
    page.route(
        "**/*",
        lambda route: route.fulfill(
            content_type="application/pdf" if pdf else "text/html",
            body=data.getvalue()
            if pdf
            else '<title>Log In</title><p>Please log in to access this article</p><label>Username</label><input><label>Password</label><input type="password">',
        ),
    )
    page.goto("https://publisher.example/article.pdf", wait_until="commit")
    if not pdf:
        page.wait_for_load_state("domcontentloaded")
    if pdf:
        # Reproduce an unusable JS execution context while protocol metadata
        # still identifies the browser's native document.
        monkeypatch.setattr(
            browser_route, "_SNAPSHOT_SCRIPT", "() => new Promise(() => {})"
        )
        snapshot = browser_route._page_snapshot
        monkeypatch.setattr(
            browser_route,
            "_page_snapshot",
            lambda target: snapshot(target, timeout=0.2),
        )
        # Only the intentionally stalled JS read needs a shortened deadline.
        # Keep the real CDP fallback at its production budget, including under
        # load; shrinking both would test unrelated protocol scheduling.
    report = browser_route._report_for_page(page)
    if not pdf:
        assert report.kind == ChallengeKind.AUTHENTICATION
        return
    assert report.kind == ChallengeKind.NONE
    assert browser_route._NATIVE_PDF in report.evidence


@pytest.mark.browser_live
def test_native_pdf_is_not_blocked_by_stale_child_frame(browser_page, monkeypatch):
    from io import BytesIO

    from pypdf import PdfWriter

    page = browser_page
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    data = BytesIO()
    writer.write(data)
    page.route(
        "**/*",
        lambda route: route.fulfill(
            content_type="application/pdf", body=data.getvalue()
        ),
    )
    page.goto("https://publisher.example/document.pdf", wait_until="commit")
    monkeypatch.setattr(
        type(page), "frames", property(lambda p: [p.main_frame, object()])
    )
    result = browser_route._report_for_page(page)
    assert result.kind == ChallengeKind.NONE
    history = []
    report = browser_route._wait_until_challenge_changes(
        page,
        initial=ChallengeReport(ChallengeKind.CAPTCHA),
        seconds=3,
        poll_interval=0.01,
        history=history,
    )
    assert report.kind == ChallengeKind.NONE
    assert browser_route._NATIVE_PDF in report.evidence


def test_deadline_does_not_wait_for_stalled_cancellation_cleanup():
    async def scenario():
        cleanup = asyncio.Event()
        cancelled = asyncio.Event()

        async def operation():
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
                await cleanup.wait()

        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await _with_deadline(operation(), 0.05)
        assert time.monotonic() - started < 1
        await asyncio.wait_for(cancelled.wait(), 1)
        cleanup.set()
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_unreadable_observation_preserves_login_until_real_clearance(monkeypatch):
    class Page:
        url = "https://publisher.example/article"
        polls = 0

        def is_closed(self):
            return False

        def wait_for_timeout(self, ms):
            self.polls += 1
            assert self.polls < 10

    page = Page()
    initial = ChallengeReport(ChallengeKind.SSO)
    unavailable = ChallengeReport(
        ChallengeKind.UNKNOWN, (browser_route._OBSERVATION_UNAVAILABLE,)
    )
    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda p: unavailable if p.polls <= 2 else ChallengeReport(ChallengeKind.NONE),
    )
    monkeypatch.setattr(
        browser_route,
        "_page_snapshot",
        lambda p: ("Article", p.url, "Article abstract", ""),
    )
    notices = []
    history = []
    report = browser_route._wait_until_challenge_changes(
        page,
        initial=initial,
        seconds=None,
        poll_interval=0.01,
        history=history,
        interaction_callback=lambda *args: notices.append(args),
    )
    assert report.kind == ChallengeKind.NONE
    assert page.polls == 6  # two failed reads, then four stable clear observations
    assert not notices
    assert unavailable in history


def test_failed_clearance_snapshot_can_still_be_cancelled_by_user(monkeypatch):
    class Page:
        url = "https://publisher.example/article"
        polls = 0

        def is_closed(self):
            return self.polls >= 2

        def wait_for_timeout(self, ms):
            self.polls += 1

    def failed_snapshot(page):
        raise TimeoutError()

    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(browser_route, "_page_snapshot", failed_snapshot)
    initial = ChallengeReport(ChallengeKind.CAPTCHA)
    report = browser_route._wait_until_challenge_changes(
        Page(),
        initial=initial,
        seconds=None,
        poll_interval=0.01,
        history=[],
    )
    assert report == initial


@pytest.mark.parametrize("external", [False, True])
def test_transient_observation_unavailable_survives_over_three_misses_and_recovers(
    monkeypatch, external
):
    from aletheia_nexus.acquire.access import BrowserAccessConfig

    class Page:
        url = "https://publisher.example/article"
        polls = 0

        def is_closed(self):
            return False

        def wait_for_timeout(self, ms):
            self.polls += 1
            assert self.polls < 15, "wait loop must terminate once page stabilizes"

    page = Page()
    unavailable = ChallengeReport(
        ChallengeKind.UNKNOWN, (browser_route._OBSERVATION_UNAVAILABLE,)
    )
    initial = ChallengeReport(ChallengeKind.SSO)
    # 5 consecutive _OBSERVATION_UNAVAILABLE misses (>3) followed by clearance.
    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda p: (
            initial
            if p.polls == 0
            else unavailable
            if p.polls <= 5
            else ChallengeReport(ChallengeKind.NONE)
        ),
    )
    monkeypatch.setattr(
        browser_route,
        "_page_snapshot",
        lambda p: ("Article", p.url, "Article abstract", ""),
    )
    poll_states = []
    if external:
        report, history, used = browser_route._resolve_external_auth_page(
            page,
            source_host="publisher.example",
            config=BrowserAccessConfig(
                interactive=True,
                wait_for_interaction=True,
                poll_interval=0.005,
                interaction_poll_callback=lambda event, r, _url: poll_states.append(
                    (event, r.kind)
                ),
            ),
        )
        assert used
    else:
        history = []
        report = browser_route._wait_until_challenge_changes(
            page,
            initial=initial,
            seconds=None,
            poll_interval=0.005,
            history=history,
            interaction_poll_callback=lambda event, r, _url: poll_states.append(
                (event, r.kind)
            ),
        )
    assert report.kind == ChallengeKind.NONE
    assert page.polls > 5
    assert unavailable in history
    assert not any(kind == ChallengeKind.UNKNOWN for _, kind in poll_states)
    assert any(
        event == "poll" and kind == ChallengeKind.SSO for event, kind in poll_states
    )


@pytest.mark.parametrize("external", [False, True])
def test_persistent_observation_unavailable_exits_at_deadline_or_close_preserving_challenge(
    monkeypatch, external
):
    from aletheia_nexus.acquire.access import BrowserAccessConfig

    class Page:
        url = "https://publisher.example/article"
        polls = 0

        def is_closed(self):
            return False

        def wait_for_timeout(self, ms):
            self.polls += 1
            time.sleep(ms / 1000)

    page = Page()
    unavailable = ChallengeReport(
        ChallengeKind.UNKNOWN, (browser_route._OBSERVATION_UNAVAILABLE,)
    )
    initial = ChallengeReport(ChallengeKind.SSO)
    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda p: initial if p.polls == 0 else unavailable,
    )
    if external:
        report, _, used = browser_route._resolve_external_auth_page(
            page,
            source_host="publisher.example",
            config=BrowserAccessConfig(
                interactive=True,
                wait_for_interaction=False,
                interaction_timeout=0.025,
                poll_interval=0.005,
            ),
        )
        assert used
    else:
        report = browser_route._wait_until_challenge_changes(
            page,
            initial=initial,
            seconds=0.025,
            poll_interval=0.005,
            history=[],
        )
    assert report == initial
    assert page.polls >= 1

    class ClosedAfterFourPage(Page):
        def is_closed(self):
            return self.polls >= 4

    closed_page = ClosedAfterFourPage()
    closed_report = browser_route._wait_until_challenge_changes(
        closed_page,
        initial=initial,
        seconds=None,
        poll_interval=0.001,
        history=[],
    )
    assert closed_report == initial
    assert closed_page.polls == 4


def _stall_frame_read(monkeypatch, frame, step="evaluate"):
    evaluate = frame._impl_obj.evaluate
    cancelled = asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            # The private implementation requires the serialized argument even
            # for an expression that takes no input. A TypeError is not a stall.
            return await evaluate("() => new Promise(() => {})", None)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(frame._impl_obj, step, stalled)
    return cancelled


@pytest.mark.browser_live
def test_embedded_native_pdf_with_unreadable_js_does_not_block_article(
    browser_page, monkeypatch
):
    from io import BytesIO

    from pypdf import PdfWriter

    page = browser_page
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    data = BytesIO()
    writer.write(data)

    def respond(route):
        if route.request.url.endswith("/article"):
            route.fulfill(
                content_type="text/html",
                body='<title>Article PDF</title><iframe src="/document"></iframe>',
            )
        else:
            route.fulfill(content_type="application/pdf", body=data.getvalue())

    page.route("**/*", respond)
    page.goto("https://publisher.example/article")
    frame = next(f for f in page.frames if f.url.endswith("/document"))
    # An opaque endpoint still needs the bounded JS read and MIME fallback.
    with monkeypatch.context() as patch:
        cancelled = _stall_frame_read(patch, frame)
        snapshot = browser_route._page_snapshot

        def snapshot_with_stalled_pdf(target, *, timeout=None):
            # Shorten only the injected stall. Keep the article, visibility and
            # CDP MIME checks at their normal deadlines.
            if target is frame:
                timeout = min(timeout, 0.2) if timeout is not None else 0.2
            return snapshot(target, timeout=timeout)

        patch.setattr(browser_route, "_page_snapshot", snapshot_with_stalled_pdf)
        assert browser_route._report_for_page(page).kind == ChallengeKind.NONE
        assert cancelled.is_set()
        result = browser_route._wait_until_challenge_changes(
            page,
            initial=ChallengeReport(ChallengeKind.SSO),
            seconds=4,
            poll_interval=0.01,
            history=[],
            return_host="publisher.example",
        )
        assert result.kind == ChallengeKind.NONE

        # The viewer now has a PDF route. Recheck MIME on each visit, even when
        # the same URL starts returning an institution selector.
        pdf_url = "https://publisher.example/document.pdf"
        frame.goto(pdf_url)
        cancelled.clear()
        assert browser_route._report_for_page(page).kind == ChallengeKind.NONE
        assert not cancelled.is_set()
    page.route(
        pdf_url,
        lambda route: route.fulfill(
            content_type="text/html",
            body="<title>Choose your institution</title><p>Choose your institution</p>",
        ),
    )
    frame.goto(pdf_url)
    assert browser_route._report_for_page(page).kind == ChallengeKind.SSO


@pytest.fixture
def browser_page():
    pw_sync = pytest.importorskip("playwright.sync_api")

    with pw_sync.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page()
        yield page
        browser.close()


@pytest.mark.browser_live
def test_real_browser_never_resolving_read_times_out_and_connection_recovers(
    browser_page, monkeypatch
):
    page = browser_page
    page.set_content("<title>Article</title><main>Article abstract</main>")
    with monkeypatch.context() as patch:
        patch.setattr(browser_route, "_SNAPSHOT_SCRIPT", "() => new Promise(() => {})")
        patch.setattr(browser_route, "_OBSERVATION_TIMEOUT", 0.2)
        start = time.monotonic()
        assert browser_route._report_for_page(page).kind == ChallengeKind.UNKNOWN
        assert time.monotonic() - start < 2
    assert browser_route._report_for_page(page).kind == ChallengeKind.NONE
    assert page.title() == "Article"


@pytest.mark.browser_live
@pytest.mark.parametrize("stalled_step", ["evaluate", "frame_element"])
def test_real_visible_frame_read_failure_is_bounded_and_does_not_clear_login(
    browser_page, monkeypatch, stalled_step
):
    page = browser_page
    page.set_content(
        '<title>Article</title><p>Article abstract</p><iframe srcdoc="&lt;title&gt;Choose your institution&lt;/title&gt;&lt;p&gt;Choose your institution&lt;/p&gt;"></iframe>'
    )
    frame = page.frames[1]
    with monkeypatch.context() as patch:
        cancelled = _stall_frame_read(patch, frame, stalled_step)
        patch.setattr(browser_route, "_OBSERVATION_TIMEOUT", 0.2)
        start = time.monotonic()
        assert browser_route._report_for_page(page).kind == ChallengeKind.UNKNOWN
        assert time.monotonic() - start < 2
        assert cancelled.is_set()
    assert browser_route._report_for_page(page).kind == ChallengeKind.SSO
    assert not page.is_closed()


@pytest.mark.browser_live
def test_multiple_stalled_frames_share_one_scan_budget(browser_page, monkeypatch):
    page = browser_page
    page.set_content(
        "<title>Article</title><p>Abstract</p>"
        + '<iframe srcdoc="Loading"></iframe>' * 8
    )
    cancelled = [_stall_frame_read(monkeypatch, frame) for frame in page.frames[1:]]
    monkeypatch.setattr(browser_route, "_OBSERVATION_TIMEOUT", 0.25)
    monkeypatch.setattr(browser_route, "_FRAME_SCAN_TIMEOUT", 0.4)
    start = time.monotonic()
    assert browser_route._report_for_page(page).kind == ChallengeKind.UNKNOWN
    assert time.monotonic() - start < 1.5
    assert 0 < sum(event.is_set() for event in cancelled) < len(cancelled)


def test_bounded_read_preserves_fakes_cancellation_and_sync_defaults():
    from aletheia_nexus.acquire.access.browser_engine.observation import bounded_read

    class FakePlain:
        def evaluate(self, expression, arg=None):
            return (expression, arg)

    assert bounded_read(FakePlain(), "evaluate", "1+1") == ("1+1", None)

    class FakeSyncWrapper:
        def __init__(self):
            self.calls = []
            self._impl_obj = self

        def evaluate(self, expression: str, arg=None):
            return expression, arg

        def _sync(self, awaitable):
            return asyncio.run(awaitable)

    wrapper = FakeSyncWrapper()

    async def fake_impl_eval(expression, arg):
        wrapper.calls.append((expression, arg))
        return f"{expression}:{arg}"

    wrapper._impl_obj = type("Impl", (), {"evaluate": staticmethod(fake_impl_eval)})()
    assert (
        bounded_read(wrapper, "evaluate", "() => document.title")
        == "() => document.title:None"
    )
    assert wrapper.calls == [("() => document.title", None)]

    class CancelError(BaseException):
        pass

    async def cancelled_impl(*args, **kwargs):
        raise CancelError("user cancel")

    wrapper._impl_obj = type("Impl", (), {"evaluate": staticmethod(cancelled_impl)})()
    with pytest.raises(CancelError):
        bounded_read(wrapper, "evaluate", "() => 1", timeout=0.5)


@pytest.mark.browser_live
def test_real_browser_observation_ordinary_challenge_cleared_and_css_visibility(
    tmp_path,
):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from aletheia_nexus.acquire.access import BrowserAccessConfig, cnki_runtime
    from aletheia_nexus.acquire.access.browser_engine.observation import bounded_read

    pw_sync = pytest.importorskip("playwright.sync_api")

    pages = {
        "/article": (
            "text/html",
            "<title>Electrocatalysis Results</title>"
            "<article><p>Accessible scholarly article text.</p></article>",
        ),
        "/dormant-css": (
            "text/html",
            '<head><link rel="stylesheet" href="/site.css">'
            "<style>.inline-style-hidden{display:none}</style></head>"
            "<body><article>Loaded scholarly article.</article>"
            '<div class="dormant"><iframe src="about:blank#recaptcha/api2/anchor" width="250" height="100"></iframe></div>'
            '<div class="inline-style-hidden"><iframe src="about:blank#recaptcha/api2/anchor" width="250" height="100"></iframe></div>'
            '<div style="opacity:0"><iframe src="about:blank#recaptcha/api2/anchor" width="250" height="100"></iframe></div>'
            "</body>",
        ),
        "/site.css": ("text/css", ".dormant { display: none; }"),
        "/vis-override": (
            "text/html",
            "<title>Article</title><article>Loaded scholarly article.</article>"
            '<div style="visibility:hidden">'
            '<iframe style="visibility:visible" src="about:blank#recaptcha/api2/anchor" width="250" height="100"></iframe>'
            "</div>",
        ),
        "/challenge": (
            "text/html",
            "<title>Publisher Challenge</title>"
            "<body><main>"
            '<iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/v0/abc" width="250" height="100"></iframe>'
            "</main></body>",
        ),
        "/auth-gate": (
            "text/html",
            "<title>Verify you are human</title>"
            '<p>Verify you are human</p><div class="g-recaptcha"></div>',
        ),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ctype, body = pages.get(self.path, ("text/html", "<p>Not found</p>"))
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    caller_thread = threading.get_ident()
    try:
        with pw_sync.sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=True,
                channel="chromium",
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(f"{base}/article", wait_until="domcontentloaded")
                title, url, visible_text, html = browser_route._page_snapshot(page)
                assert title == "Electrocatalysis Results"
                assert "/article" in url
                assert "Accessible scholarly article text." in visible_text
                assert "<article>" in html
                assert browser_route._report_for_page(page).kind == ChallengeKind.NONE
                assert bounded_read(page, "evaluate", "() => document.title") == title
                assert (
                    bounded_read(page, "evaluate", "() => document.title", None)
                    == title
                )
                assert title in bounded_read(page, "content")
                assert bounded_read(page.locator("article"), "is_visible") is True
                assert "Accessible scholarly article text." in bounded_read(
                    page.locator("article"), "inner_text"
                )
                handle = bounded_read(page, "evaluate_handle", "() => document.body")
                handle.dispose()
                assert cnki_runtime._resume_ready(page) is True
                assert threading.get_ident() == caller_thread

                # DOMContentLoaded can precede the external stylesheet. Verify
                # the fixture loaded before checking the rendered frame.
                with page.expect_response(f"{base}/site.css") as stylesheet:
                    page.goto(f"{base}/dormant-css", wait_until="load")
                assert stylesheet.value.ok
                assert page.locator("iframe").count() == 3
                assert page.locator("iframe").first.is_visible() is False
                assert browser_route._report_for_page(page).kind == ChallengeKind.NONE

                page.goto(f"{base}/vis-override", wait_until="domcontentloaded")
                assert page.locator("iframe").is_visible() is True
                assert (
                    browser_route._report_for_page(page).kind == ChallengeKind.CAPTCHA
                )

                page.goto(f"{base}/challenge", wait_until="domcontentloaded")
                assert (
                    browser_route._report_for_page(page).kind == ChallengeKind.CAPTCHA
                )

                page.goto(f"{base}/auth-gate", wait_until="domcontentloaded")
                assert (
                    browser_route._report_for_page(page).kind == ChallengeKind.CAPTCHA
                )
                # Simulate post-auth clearance back to the article after initial gate.
                cleared_once = [False]

                def navigate_to_cleared():
                    if not cleared_once[0]:
                        cleared_once[0] = True
                        page.goto(f"{base}/article", wait_until="domcontentloaded")
                    return False

                report, _, used = browser_route._resolve_page_challenge(
                    page,
                    config=BrowserAccessConfig(
                        interactive=True,
                        wait_for_interaction=False,
                        auto_challenge_grace=0.5,
                        interaction_timeout=1.5,
                        poll_interval=0.01,
                    ),
                    completion_check=navigate_to_cleared,
                )
                assert report.kind == ChallengeKind.NONE
                assert used is False

                # Thread-affinity and timeout enforcement on bounded_read.
                with pytest.raises(TimeoutError):
                    bounded_read(
                        page, "evaluate", "() => new Promise(() => {})", timeout=0.15
                    )
                assert bounded_read(page, "evaluate", "() => 40 + 2") == 42
            finally:
                context.close()
    finally:
        server.shutdown()
        server.server_close()


def test_with_deadline_drains_task_exceptions_and_propagates_outer_cancellation():
    import contextlib
    import gc
    import io

    async def scenario():
        # 1. Task raising after timeout must not emit "Task exception was never retrieved"
        async def failing_after_cancel():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                raise RuntimeError("cleanup_boom")

        with pytest.raises(TimeoutError):
            await _with_deadline(failing_after_cancel(), 0.01)
        await asyncio.sleep(0.02)

        # 2. Outer cancellation cancels child task, drains exception, and re-raises CancelledError
        child_cancelled = asyncio.Event()

        async def slow_op():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                child_cancelled.set()
                raise

        outer = asyncio.create_task(_with_deadline(slow_op(), 5.0))
        await asyncio.sleep(0.01)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert child_cancelled.is_set()
        await asyncio.sleep(0.01)

    stderr_buf = io.StringIO()
    with contextlib.redirect_stderr(stderr_buf):
        asyncio.run(scenario())
        gc.collect()
    assert "Task exception was never retrieved" not in stderr_buf.getvalue()
