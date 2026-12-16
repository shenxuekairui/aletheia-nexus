"""Test owned PDF saves in isolated browsers against loopback fixtures only."""

import json
import os
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from aletheia_nexus.acquire.access import (
    BrowserAccessConfig,
    BrowserSession,
    browser_route,
)
from aletheia_nexus.acquire.access import browser as browser_module
from aletheia_nexus.acquire.access.browser_engine import viewer
from aletheia_nexus.acquire.access.browser_engine.downloads import CdpDownloadCapture
from aletheia_nexus.acquire.access.browser_engine.runtime import fixed_portable_browser
from aletheia_nexus.acquire.access.models import (
    BrowserAttemptStatus,
    BrowserFileAttempt,
)
from aletheia_nexus.acquire.discovery.models import FullTextCandidate
from aletheia_nexus.acquire.fulltext.models import AcquisitionStatus

pytestmark = pytest.mark.browser_live


def _restrict_fixture_routes(monkeypatch, server, paths):
    def local_only(value):
        parsed = urlsplit(value)
        if (
            parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
            and parsed.port == server.server_port
            and parsed.path in paths
        ):
            return value
        raise ValueError("Only exact owned local fixture endpoints are allowed")

    monkeypatch.setattr(browser_module, "validate_browser_network_url", local_only)
    monkeypatch.setattr(browser_route, "validate_browser_network_url", local_only)


@pytest.mark.parametrize("channel", [None, "msedge"])
@pytest.mark.parametrize("popup_mode", [False, True])
def test_main_inline_pdf_native_save_retains_unrelated_same_url_tab(
    tmp_path, monkeypatch, channel, popup_mode
):
    pytest.importorskip("playwright.sync_api")
    if channel == "msedge" and os.name != "nt":
        pytest.skip("real Edge local-toolbar check requires Windows Edge")
    body = (
        Path(__file__).parents[3] / "benchmarks/v07_fixtures/native_article.pdf"
    ).read_bytes()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            mode = self.headers.get("Sec-Fetch-Mode")
            if self.path == "/article":
                status, content, kind = (
                    200,
                    (
                        b"<title>A Self-Authored Study of Traceable Parsing</title>"
                        b'<meta name="citation_doi" content="10.5555/an.v07.native">'
                        b"<button onclick=\"window.open('/short.pdf')\">Open PDF</button>"
                    ),
                    "text/html",
                )
            elif self.path == "/short.pdf" and mode in {"navigate", "no-cors"}:
                status, content, kind = 200, body, "application/pdf"
            else:
                status, content, kind = (
                    403,
                    b"Local fixture HTTP/JS method gate",
                    "text/plain",
                )
            requests.append({"status": status, "mode": mode, "path": self.path})
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            if kind == "application/pdf":
                self.send_header("Content-Disposition", 'inline; filename="short.pdf"')
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/short.pdf"

    _restrict_fixture_routes(monkeypatch, server, {"/short.pdf", "/article"})
    if channel == "msedge":
        # Explicitly authorize owned-page activation for this positive Save
        # scenario; the production no-focus default is covered independently.
        monkeypatch.setattr(
            browser_route,
            "_trigger_pdf_viewer_save",
            partial(viewer.trigger_pdf_viewer_save, allow_page_activation=True),
        )
    # Force the exact reported failure: native document is rendered but SDK
    # response bytes are its shell, and ordinary credentialed HTTP cannot read.
    monkeypatch.setattr(
        browser_route,
        "_browser_response_to_file_attempt",
        lambda *args, **kw: BrowserFileAttempt(
            candidate=kw["parent"],
            error="NativePdfViewerPlaceholder: synthetic unreadable response",
        ),
    )
    original_wait = CdpDownloadCapture.wait

    def observed_wait(capture, page, timeout, **kwargs):
        result = original_wait(capture, page, timeout, **kwargs)
        if kwargs.get("expected_frame_ids") is not None and result is None:
            print(
                json.dumps(
                    {
                        "capture_failed": True,
                        "owned_frames": len(kwargs["expected_frame_ids"]),
                        "transfers": [
                            {
                                "state": t.state,
                                "owned_frame": t.frame_id
                                in kwargs["expected_frame_ids"],
                                "same_url": t.url == page.url,
                            }
                            for t in capture._transfers.values()
                        ],
                    }
                )
            )
        return result

    monkeypatch.setattr(CdpDownloadCapture, "wait", observed_wait)
    config = BrowserAccessConfig(
        profile_root=tmp_path / "isolated-profile",
        profile_name="local-main-viewer",
        launch_mode="managed",
        channel=channel,
        executable_path=(
            os.environ.get("AN_TEST_BROWSER_EXECUTABLE") or fixed_portable_browser()
        )
        if channel is None
        else None,
        headless=False,
        interactive=False,
        auto_challenge_grace=0,
        request_timeout=15,
        navigation_timeout=10,
    )
    try:
        with BrowserSession(config) as session:
            context = session._ensure_started()
            other = context.new_page()
            other.goto(url, wait_until="domcontentloaded")
            other.evaluate("window.anUnrelatedPdf='preserved'")
            outcome = session.acquire(
                doi="10.5555/an.v07.native",
                expected_title="A Self-Authored Study of Traceable Parsing",
                routes=[
                    FullTextCandidate(
                        doi="10.5555/an.v07.native",
                        url=url.rsplit("/", 1)[0] + "/article" if popup_mode else url,
                        provenance=(),
                    )
                ],
                output_dir=tmp_path / "output",
            )
            if outcome.verified_result is None:
                print(
                    json.dumps(
                        {
                            "channel": channel,
                            "requests": requests,
                            "attempts": [
                                {
                                    "status": a.status.value,
                                    "error": a.error,
                                    "challenge": [
                                        c.kind.value for c in a.challenge_history
                                    ],
                                    "files": [
                                        {
                                            "method": f.method,
                                            "error": f.error,
                                            "status": f.result.status.value
                                            if f.result
                                            else None,
                                        }
                                        for f in a.file_attempts
                                    ],
                                }
                                for a in outcome.attempts
                            ],
                        }
                    )
                )
            assert outcome.verified_result is not None, outcome
            assert outcome.verified_result.status == AcquisitionStatus.VERIFIED
            assert outcome.verified_result.file_path.read_bytes() == body
            assert any(
                f.method == "browser_viewer_save"
                and f.result
                and f.result.status == AcquisitionStatus.VERIFIED
                for a in outcome.attempts
                for f in a.file_attempts
            ), outcome
            assert (
                not other.is_closed()
                and other.evaluate("window.anUnrelatedPdf") == "preserved"
            )
            print(
                json.dumps(
                    {
                        "fixture": "main_placeholder_to_owned_native_save",
                        "channel": channel or "chromium",
                        "popup_mode": popup_mode,
                        "bytes": len(body),
                        "verified": True,
                        "other_same_url_page_unchanged": True,
                        "requests": requests,
                    }
                )
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.skipif(
    os.name != "nt",
    reason="owned background-PDF native-save smoke requires isolated Windows Edge",
)
def test_edge_background_pdf_finishes_native_save_without_touching_other_pages(
    tmp_path, monkeypatch
):
    pytest.importorskip("playwright.sync_api")
    body = (
        Path(__file__).parents[3] / "benchmarks/v07_fixtures/native_article.pdf"
    ).read_bytes()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            mode = self.headers.get("Sec-Fetch-Mode")
            pdf = self.path == "/same.pdf" and mode in {"navigate", "no-cors"}
            plain = self.path == "/plain"
            status = 200 if pdf or plain else 403
            payload = (
                body
                if pdf
                else b"<title>Unrelated foreground page</title>"
                if plain
                else b"Local fixture cors gate"
            )
            requests.append(
                {"pdf": self.path == "/same.pdf", "mode": mode, "status": status}
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/pdf" if pdf else "text/html")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"

    _restrict_fixture_routes(monkeypatch, server, {"/same.pdf", "/plain"})
    # This positive native-save scenario explicitly permits activating only
    # the correlated owned PDF. Production callers retain the no-focus default.
    monkeypatch.setattr(
        browser_route,
        "_trigger_pdf_viewer_save",
        partial(viewer.trigger_pdf_viewer_save, allow_page_activation=True),
    )
    config = BrowserAccessConfig(
        profile_root=tmp_path / "isolated",
        profile_name="edge-background",
        channel="msedge",
        launch_mode="managed",
        headless=False,
        interactive=False,
        auto_challenge_grace=0,
        request_timeout=15,
        navigation_timeout=10,
    )
    try:
        with BrowserSession(config) as session:
            context = session._ensure_started()
            owned = context.new_page()
            owned.goto(origin + "/same.pdf", wait_until="domcontentloaded")
            other = context.new_page()
            other.goto(origin + "/same.pdf", wait_until="domcontentloaded")
            other.evaluate("window.anOther='preserved'")
            plain = context.new_page()
            plain.goto(origin + "/plain")
            plain.evaluate("window.anPlain='preserved'")
            plain.bring_to_front()
            baseline = list(context.pages)
            urls = {p: p.url for p in baseline}
            focus = []
            original_read = viewer.bounded_read

            def observe_focus(target, method, *args, **kwargs):
                if method == "bring_to_front":
                    assert target is owned
                    focus.append(True)
                return original_read(target, method, *args, **kwargs)

            monkeypatch.setattr(viewer, "bounded_read", observe_focus)
            before = len(requests)
            outcome = browser_route.attempt_browser_route(
                context,
                owned,
                source=FullTextCandidate(
                    doi="10.5555/an.v07.native", url=owned.url, provenance=()
                ),
                output_dir=tmp_path / "output",
                expected_title="A Self-Authored Study of Traceable Parsing",
                config=config,
                session_blocked_urls=[],
                session_pdf_responses=[],
                session_downloads=[],
                _navigate_source=False,
                _browser_native_only=True,
            )
            assert outcome.status == BrowserAttemptStatus.VERIFIED, outcome
            assert outcome.result.file_path.read_bytes() == body and focus == [True]
            assert all(not p.is_closed() and p.url == urls[p] for p in baseline)
            assert (
                other.evaluate("window.anOther") == "preserved"
                and plain.evaluate("window.anPlain") == "preserved"
            )
            assert len(requests) == before
            receipt = json.loads(
                outcome.result.sidecar_path.read_text(encoding="utf-8")
            )
            assert any(
                "caller-owned built-in Edge" in item
                for item in receipt["access"]["evidence"]
            )
            print(
                json.dumps(
                    {
                        "fixture": "owned_background_edge_pdf_save",
                        "verified": True,
                        "bytes": len(body),
                        "owned_focus_count": len(focus),
                        "other_pages_preserved": True,
                        "new_http_requests": 0,
                        "new_browser_pages": len(context.pages) - len(baseline),
                    }
                )
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
