"""Session borrowing is explicit, DOI-gated and read-only for existing tabs."""

import base64
import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import BrowserAccessConfig, BrowserSession
from aletheia_nexus.acquire.access.browser_engine.runtime import fixed_portable_browser
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError
from aletheia_nexus.content.gate import validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench import supplements, supplements_browser
from aletheia_nexus.workbench.supplements import _validate_attachment
from aletheia_nexus.workbench.supplements_browser import SupplementBrowserTransport

DOI = "10.1021/ja0659323"
PAGE = "https://pubs.acs.org/jacsat/article/128/51/16414/3525402/Competitive"
FILE = "https://pubs.acs.org/jacsat/article-supplement/3525402/pdf/ja0659323_si_001/"
HTML = f'<meta name="citation_doi" content="{DOI}"><a href="{FILE}">suppl-mat1</a>'


def fake_session(*pages):
    calls = []
    context = SimpleNamespace(pages=list(pages))
    return SimpleNamespace(
        _ensure_started=lambda: calls.append("start") or context,
        pump_events=lambda seconds: calls.append(("pump", seconds)),
        config=SimpleNamespace(max_source_routes=12),
        _context=context,
        calls=calls,
    )


def page(url=PAGE, html=HTML):
    return SimpleNamespace(url=url, html=html, is_closed=lambda: False)


def test_explicit_session_can_start_normally_and_borrow_only_doi_confirmed_page(
    monkeypatch,
):
    wrong = page(html=HTML.replace(DOI, "10.1021/wrong"))
    actual = page()
    session = fake_session(wrong, actual)
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(
        supplements_browser, "bounded_read", lambda p, *args, **kw: p.html
    )
    transport = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    found = transport.page_fetch("https://doi.org/" + DOI)
    assert found.text == HTML and found.http_status is None
    assert session.calls == ["start", ("pump", 0)]
    assert transport.pages[PAGE] is actual


def test_missing_or_ambiguous_open_page_is_diagnostic_without_navigating_any_tab(
    monkeypatch,
):
    session = fake_session(page(html=HTML.replace(DOI, "10.1021/other")))
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(
        supplements_browser, "bounded_read", lambda p, *args, **kw: p.html
    )
    with pytest.raises(
        supplements_browser.SupplementBrowserError,
        match="browser_parent_page_not_available",
    ):
        supplements_browser.SupplementBrowserTransport(session, doi=DOI).page_fetch(
            PAGE
        )
    assert not hasattr(session._context.pages[0], "goto")


def test_si_preserves_precise_connection_diagnostic_without_observing_or_closing_tabs():
    from aletheia_nexus.acquire.access.browser import BrowserCapabilityUnavailable

    details = {
        "code": "browser_cdp_attach_timeout",
        "stage": "cdp_attach",
        "timeout_seconds": 45,
        "websocket_connected": True,
        "endpoint_reachable": True,
        "page_count": 15,
        "pdf_like_page_count": 2,
        "message": "浏览器连接超时；原有标签保留，检查后可仅补取 SI。",
    }

    def unavailable():
        raise BrowserCapabilityUnavailable(details["message"], diagnostic=details)

    adapter = supplements_browser.SupplementBrowserTransport(
        SimpleNamespace(_ensure_started=unavailable), doi=DOI
    )
    with pytest.raises(BrowserCapabilityUnavailable):
        adapter.page_fetch(PAGE)
    assert adapter.diagnostics == [
        {"status": "BROWSER_CONNECTION_UNAVAILABLE", **details}
    ]
    assert not adapter.pages


def test_existing_tab_inventory_is_not_truncated_by_source_route_budget(monkeypatch):
    wrong = [
        page(
            url=f"https://pubs.acs.org/old/{i}", html=HTML.replace(DOI, "10.1021/other")
        )
        for i in range(15)
    ]
    actual = page()
    session = fake_session(*wrong, actual)
    session.config.max_source_routes = 1
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    reads = []

    def read(p, *args, **kwargs):
        reads.append(p.url)
        return p.html

    monkeypatch.setattr(supplements_browser, "bounded_read", read)
    result = supplements_browser.SupplementBrowserTransport(
        session, doi=DOI
    ).page_fetch("https://doi.org/" + DOI)
    assert result.final_url == PAGE
    assert reads[0] == PAGE  # Changed canonical/new tab is preferred over old PDFs.


def test_blocked_http_uses_explicit_session_and_saves_real_si_with_original_source_unchanged(
    tmp_path, monkeypatch
):
    main = tmp_path / "main.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with main.open("wb") as f:
        writer.write(f)
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Parent title")
    main_before, source_before = (
        main.read_bytes(),
        validate_parser_input(main).sidecar_path.read_bytes(),
    )
    si = tmp_path / "si-source.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=120, height=100)
    with si.open("wb") as f:
        writer.write(f)

    class Browser:
        diagnostics = []

        def __init__(self, session, **kwargs):
            assert session is explicit

        def close(self):
            pass

        def page_fetch(self, *args, **kwargs):
            return SimpleNamespace(text=HTML, final_url=PAGE)

        def file_fetch(self, url, *, output_dir, **kwargs):
            target = Path(output_dir) / "browser.part"
            target.write_bytes(si.read_bytes())
            return SimpleNamespace(
                local_path=target,
                final_url=url,
                sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
            )

    explicit = object()
    monkeypatch.setattr(supplements_browser, "SupplementBrowserTransport", Browser)

    def blocked(*args, **kwargs):
        raise RuntimeError("public HTTP blocked")

    monkeypatch.setattr(supplements, "_retrieve_official_file", blocked)
    result = supplements.acquire_supplements(
        main, page_urls=[PAGE], page_fetch=blocked, browser_session=explicit
    )
    assert result["status"] == "COMPLETED" and result["errors"] == []
    assert result["items"][0]["transport"] == "browser_session"
    receipt = json.loads(Path(result["items"][0]["source_record"]).read_text("utf-8"))
    assert receipt["transport"] == "browser_session" and receipt["parent"]["doi"] == DOI
    assert result["diagnostics"][0]["status"] == "PAGE_FAILED"
    assert (
        main.read_bytes(),
        validate_parser_input(main).sidecar_path.read_bytes(),
    ) == (main_before, source_before)


def test_no_session_never_starts_browser_on_blocked_public_sources(
    tmp_path, monkeypatch
):
    main = tmp_path / "main.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with main.open("wb") as f:
        writer.write(f)
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Parent title")
    monkeypatch.setattr(
        supplements_browser,
        "SupplementBrowserTransport",
        lambda *a, **k: pytest.fail("no browser authorization"),
    )

    def blocked(*args, **kwargs):
        raise RuntimeError("public HTTP blocked")

    assert (
        supplements.acquire_supplements(main, page_urls=[PAGE], page_fetch=blocked)[
            "status"
        ]
        == "FAILED"
    )


def test_same_origin_pdf_fetch_streams_chunks_without_navigation(tmp_path, monkeypatch):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    source = page()
    routes, removed = [], []
    source.route = lambda pattern, handler: routes.append((pattern, handler))
    source.unroute = lambda pattern, handler: removed.append((pattern, handler))
    transport = supplements_browser.SupplementBrowserTransport(
        fake_session(source), doi=DOI
    )
    transport.pages[PAGE] = source
    body = b"%PDF-fixture bytes"
    chunks = iter([body[:6], body[6:], None])
    closed = []

    def read(p, operation, script, params, **kwargs):
        assert p is source and operation == "evaluate"
        if script is streaming._START:
            assert params["maxBytes"] == 100
            return {
                "url": FILE,
                "status": 200,
                "declaredBytes": len(body),
                "contentType": "application/pdf",
            }
        if script is streaming._CLOSE:
            closed.append(True)
            return None
        assert script is streaming._PULL
        part = next(chunks)
        return (
            {"done": True}
            if part is None
            else {"done": False, "bodyBase64": base64.b64encode(part).decode()}
        )

    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(streaming, "bounded_read", read)
    resource = transport.file_fetch(
        FILE,
        source_page=PAGE,
        extension=".pdf",
        output_dir=tmp_path,
        max_bytes=100,
        timeout=2,
    )
    assert resource.local_path.read_bytes() == body
    assert resource.http_status == 200
    assert closed == [True]
    assert routes == removed and not hasattr(source, "goto")
    assert any(
        d["status"] == "BROWSER_PDF_STREAM_COMPLETED" for d in transport.diagnostics
    )


def test_fetch_redirect_to_other_host_cannot_be_accepted(tmp_path, monkeypatch):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    source = page()
    source.route = lambda *a: None
    source.unroute = lambda *a: None
    transport = supplements_browser.SupplementBrowserTransport(
        fake_session(source), doi=DOI
    )
    transport.pages[PAGE] = source
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )

    def read(p, operation, script, params, **kwargs):
        if script is streaming._START:
            return {
                "url": "https://foreign.example/unrelated.pdf",
                "status": 200,
                "declaredBytes": 9,
                "contentType": "application/pdf",
            }
        return None

    monkeypatch.setattr(streaming, "bounded_read", read)
    with pytest.raises(
        supplements_browser.SupplementBrowserError,
        match="attachment_redirect_host_not_covered",
    ):
        transport.file_fetch(
            FILE,
            source_page=PAGE,
            extension=".pdf",
            output_dir=tmp_path,
            max_bytes=100,
            timeout=2,
        )
    assert list(tmp_path.iterdir()) == []


def test_browser_network_url_normalization_keeps_redirect_guard_bound_before_http(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    source = page()
    handlers, actions = [], []
    source.route = lambda pattern, handler: handlers.append(handler)
    source.unroute = lambda *args: None
    transport = supplements_browser.SupplementBrowserTransport(
        fake_session(source), doi=DOI
    )
    transport.pages[PAGE] = source

    def read(_page, _operation, script, _params, *args, **kwargs):
        if script is not streaming._START:
            return None
        # Browser-internal viewer requests retain the original guard behavior.
        internal = SimpleNamespace(
            url="chrome-extension://fixture/internal", redirected_from=None
        )
        handlers[0](
            SimpleNamespace(
                request=internal, fallback=lambda: actions.append("internal_allowed")
            )
        )
        original = SimpleNamespace(url=FILE, redirected_from=None)
        redirect = SimpleNamespace(
            url="https://uncovered.example/other.pdf", redirected_from=original
        )
        handlers[0](
            SimpleNamespace(
                request=redirect,
                abort=lambda _: actions.append("redirect_blocked"),
                fallback=lambda: pytest.fail("foreign redirect reached HTTP"),
            )
        )
        return None

    monkeypatch.setattr(streaming, "bounded_read", read)
    with pytest.raises(
        supplements_browser.SupplementBrowserError, match="unsafe_attachment_redirect"
    ):
        transport.file_fetch(
            FILE + "#supplementary-section",
            source_page=PAGE,
            extension=".pdf",
            output_dir=tmp_path,
            max_bytes=100,
            timeout=1,
        )
    assert actions == ["internal_allowed", "redirect_blocked"]


def test_cors_stream_blocked_pdf_falls_back_to_native_download(tmp_path, monkeypatch):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    source = page()
    source.route = lambda *a: None
    source.unroute = lambda *a: None
    transport = supplements_browser.SupplementBrowserTransport(
        fake_session(source), doi=DOI
    )
    transport.pages[PAGE] = source
    expected_bytes = b"%PDF-cors-native-fallback"
    native_called = []

    def cors_blocked_read(p, operation, script, params, **kwargs):
        if script is streaming._START:
            return {
                "ok": False,
                "reason": "CORS_STREAM_BLOCKED",
                "errorType": "TypeError",
                "message": "Failed to fetch",
            }
        return None

    def fake_native(
        url, *, source_page, output_dir, max_bytes, timeout, attachment=None
    ):
        native_called.append(url)
        target = Path(output_dir) / "native-fallback.part"
        target.write_bytes(expected_bytes)
        return SimpleNamespace(
            requested_url=url,
            final_url=url,
            http_status=None,
            content_type="application/pdf",
            local_path=target,
            size_bytes=len(expected_bytes),
            sha256=hashlib.sha256(expected_bytes).hexdigest(),
        )

    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(streaming, "bounded_read", cors_blocked_read)
    monkeypatch.setattr(
        transport,
        "_origin_pdf_fetch",
        lambda *a, **k: pytest.fail(
            "CORS_STREAM_BLOCKED must fall back directly to native capture"
        ),
    )
    monkeypatch.setattr(transport, "_native_file", fake_native)

    resource = transport.file_fetch(
        FILE,
        source_page=PAGE,
        extension=".pdf",
        output_dir=tmp_path,
        max_bytes=1024,
        timeout=2,
    )
    assert native_called == [FILE]
    assert resource.local_path.read_bytes() == expected_bytes
    assert any(d.get("reason") == "CORS_STREAM_BLOCKED" for d in transport.diagnostics)
    assert not list(tmp_path.glob(".an-browser-*"))


def test_cors_stream_blocked_media_closes_probe_and_falls_back_to_native(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    media_url = "https://cdn.example/video.mp4"
    cdn_probe = SimpleNamespace(
        url="about:blank",
        closed=False,
        route=lambda *a: None,
        is_closed=lambda: cdn_probe.closed,
        close=lambda: setattr(cdn_probe, "closed", True),
        goto=lambda url, **_: setattr(cdn_probe, "url", url),
    )
    source = page()
    session = fake_session(source)
    session.new_background_page = lambda: cdn_probe
    transport = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    transport.pages[PAGE] = source
    expected_bytes = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41mdat"

    def cors_blocked_read(p, operation, script, params, **kwargs):
        if script is streaming._START:
            return {
                "ok": False,
                "reason": "CORS_STREAM_BLOCKED",
                "errorType": "TypeError",
                "message": "Failed to fetch",
            }
        return None

    def fake_native(
        url, *, source_page, output_dir, max_bytes, timeout, attachment=None
    ):
        assert max_bytes == 1024
        target = Path(output_dir) / "media-native.part"
        target.write_bytes(expected_bytes)
        return SimpleNamespace(
            requested_url=url,
            final_url=url,
            http_status=None,
            content_type="video/mp4",
            local_path=target,
            size_bytes=len(expected_bytes),
            sha256=hashlib.sha256(expected_bytes).hexdigest(),
        )

    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(
        "aletheia_nexus.services.supplements._attachment_url_allowed",
        lambda *a, **k: True,
    )
    monkeypatch.setattr(streaming, "bounded_read", cors_blocked_read)
    monkeypatch.setattr(transport, "_native_file", fake_native)

    resource = transport.file_fetch(
        media_url,
        source_page=PAGE,
        extension=".mp4",
        output_dir=tmp_path,
        max_bytes=1024,
        timeout=2,
    )
    assert cdn_probe.closed is True
    assert resource.local_path.read_bytes() == expected_bytes
    assert not any(
        d.get("status") == "BROWSER_MEDIA_STREAM_UNAVAILABLE"
        for d in transport.diagnostics
    )
    assert any(
        d.get("status") == "BROWSER_MEDIA_STREAM_CORS_BLOCKED"
        and d.get("reason") == "CORS_STREAM_BLOCKED"
        for d in transport.diagnostics
    )
    assert not list(tmp_path.glob(".an-browser-*"))


@pytest.mark.parametrize(
    "oversized,timed_out,cancel_failures",
    [
        (False, False, 0),
        (True, False, 0),
        (False, True, 0),
        (True, False, 1),
        (True, False, 2),
    ],
)
def test_native_capture_does_not_cancel_or_delete_unrelated_user_transfer(
    tmp_path, monkeypatch, oversized, timed_out, cancel_failures
):
    captures = []
    wanted = "https://pubs.acs.org/explicit-supplement.docx"
    unrelated = wanted  # Same URL in another user tab must remain independent.

    class Cdp:
        def __init__(self):
            self.handlers, self.commands = {}, []
            self.remaining_failures = cancel_failures

        def on(self, event, handler):
            self.handlers[event] = handler

        def send(self, method, params):
            self.commands.append((method, params))
            if method == "Browser.cancelDownload" and self.remaining_failures:
                self.remaining_failures -= 1
                raise RuntimeError("simulated browser cancellation failure")

    class Capture:
        active = True
        _context_params = {}

        def __init__(self, context, directory):
            self.session = Cdp()
            self.staging_dir = Path(directory) / "browser-staging"
            self.staging_dir.mkdir(parents=True)
            self.owned = self.staging_dir / "owned-transfer"
            self.other = self.staging_dir / "other-transfer"
            self.owned.write_bytes(b"downloaded fixture")
            self.other.write_bytes(b"preserve this unrelated user download")
            captures.append(self)

        def wait(self, page, seconds, *, expected_url, expected_guid):
            assert expected_url == wanted
            assert expected_guid == "owned-transfer"
            if timed_out:
                return None
            return self.owned, wanted

        def close(self, *, remove_files):
            assert remove_files is False

    class Page:
        def on(self, *args):
            pass

        def route(self, pattern, handler):
            self.guard = handler

        def goto(self, url, **kwargs):
            request = SimpleNamespace(url=url, redirected_from=None)
            self.guard(SimpleNamespace(request=request, fallback=lambda: None))
            cdp = captures[0].session
            cdp.handlers["Browser.downloadWillBegin"](
                {
                    "url": unrelated,
                    "guid": "other-transfer",
                    "frameId": "unrelated-frame",
                }
            )
            cdp.handlers["Browser.downloadProgress"](
                {"guid": "other-transfer", "totalBytes": 10**9}
            )
            cdp.handlers["Browser.downloadWillBegin"](
                {"url": wanted, "guid": "owned-transfer", "frameId": "owned-frame"}
            )
            cdp.handlers["Browser.downloadProgress"](
                {
                    "guid": "owned-transfer",
                    "totalBytes": 200 if oversized else 18,
                    "state": "inProgress" if oversized or timed_out else "completed",
                }
            )

        def is_closed(self):
            return False

        def close(self):
            pass

    session = fake_session()
    session._context.new_page = Page
    session._context.new_cdp_session = lambda page: SimpleNamespace(
        send=lambda method: {"frameTree": {"frame": {"id": "owned-frame"}}},
        on=lambda *args: None,
        detach=lambda: None,
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", Capture)
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    adapter = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    if timed_out:
        with pytest.raises(
            supplements_browser.SupplementBrowserError,
            match="browser_attachment_delivery_not_completed",
        ):
            adapter._native_file(
                wanted, source_page=PAGE, output_dir=tmp_path, max_bytes=100, timeout=0
            )
    elif oversized:
        from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError

        with pytest.raises(AcquisitionTooLargeError):
            adapter._native_file(
                wanted, source_page=PAGE, output_dir=tmp_path, max_bytes=100, timeout=1
            )
    else:
        resource = adapter._native_file(
            wanted, source_page=PAGE, output_dir=tmp_path, max_bytes=100, timeout=1
        )
        assert resource.local_path.read_bytes() == b"downloaded fixture"
    capture = captures[0]
    assert capture.other.read_bytes() == b"preserve this unrelated user download"
    assert capture.owned.exists() is (cancel_failures == 2)
    cancelled = [
        params["guid"]
        for method, params in capture.session.commands
        if method == "Browser.cancelDownload"
    ]
    assert cancelled == (
        ["owned-transfer"] * (2 if cancel_failures else 1)
        if oversized or timed_out
        else []
    )
    if cancel_failures == 2:
        assert (
            adapter.diagnostics[-1]["status"] == "BROWSER_DOWNLOAD_CANCEL_UNCONFIRMED"
        )
        assert adapter.diagnostics[-1]["needs_manual_check"] is True
    else:
        assert not any(
            d["status"] == "BROWSER_DOWNLOAD_CANCEL_UNCONFIRMED"
            for d in adapter.diagnostics
        )


def test_shared_capture_guid_filter_cannot_select_other_tabs_same_url(tmp_path):
    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        CdpDownloadCapture,
        _NativeTransfer,
    )

    wanted = "https://pubs.acs.org/shared-supplement.docx"
    capture = object.__new__(CdpDownloadCapture)
    capture._session = object()
    capture._staging_dir = tmp_path
    capture._transfers = {}
    for guid, body in [("unrelated", b"user tab"), ("owned", b"owned tab")]:
        path = tmp_path / guid
        path.write_bytes(body)
        capture._transfers[guid] = _NativeTransfer(wanted, "completed", path)
    page = SimpleNamespace(wait_for_timeout=lambda *a: pytest.fail("no waiting needed"))
    assert (
        capture.wait(page, 0, expected_url=wanted, expected_guid="owned")[0]
        == tmp_path / "owned"
    )
    assert capture.wait(page, 0, expected_url=wanted, expected_guid="unknown") is None
    # Existing callers without a GUID retain their original behavior.
    assert capture.wait(page, 0, expected_url=wanted)[0] == tmp_path / "unrelated"


@pytest.mark.parametrize("interaction", [False, True])
def test_dom_discovery_tries_public_file_before_browser_and_preserves_real_attachment_gate(
    tmp_path, monkeypatch, interaction
):
    main = tmp_path / "main.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with main.open("wb") as handle:
        writer.write(handle)
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Parent")
    original = main.read_bytes(), validate_parser_input(main).sidecar_path.read_bytes()
    calls = []

    class Browser:
        diagnostics = []

        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            pass

        def page_fetch(self, *args, **kwargs):
            calls.append("browser_dom")
            return SimpleNamespace(text=HTML, final_url=PAGE)

        def file_fetch(self, url, *, diagnostics, **kwargs):
            calls.append("browser_file")
            diagnostics.append(
                {
                    "status": "NATIVE_ATTACHMENT_PAGE",
                    "challenge": "BOT_CHALLENGE",
                    "page_retained": True,
                    "needs_manual_check": True,
                }
            )
            raise supplements_browser.SupplementBrowserError(
                "attachment_interaction_required"
            )

    def public_file(url, *, output_dir, diagnostics, **kwargs):
        calls.append("public_file")
        diagnostics.append(
            {"status": "HTTP_FILE_RESPONSE", "http_status": 403 if interaction else 200}
        )
        if interaction:
            raise RuntimeError("HTTP blocked")
        path = Path(output_dir) / "public.part"
        writer = PdfWriter()
        writer.add_blank_page(width=120, height=100)
        with path.open("wb") as handle:
            writer.write(handle)
        return SimpleNamespace(
            local_path=path,
            final_url=url,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            http_status=200,
        )

    def blocked_page(*args, **kwargs):
        raise RuntimeError("HTTP page blocked")

    monkeypatch.setattr(supplements_browser, "SupplementBrowserTransport", Browser)
    monkeypatch.setattr(supplements, "_retrieve_official_file", public_file)
    result = supplements.acquire_supplements(
        main, page_urls=[PAGE], page_fetch=blocked_page, browser_session=object()
    )
    assert calls == ["browser_dom", "public_file"] + (
        ["browser_file"] if interaction else []
    )
    if interaction:
        assert (
            result["status"] == result["items"][0]["status"] == "INTERACTION_REQUIRED"
        )
        assert result["items"][0]["error"] == "attachment_interaction_required"
        assert result["items"][0]["diagnostics"][-1]["page_retained"] is True
    else:
        assert result["status"] == "COMPLETED"
        assert result["items"][0]["transport"] == "http"
    assert (
        main.read_bytes(),
        validate_parser_input(main).sidecar_path.read_bytes(),
    ) == original


def test_supplements_browser_registers_controlled_pages_and_supports_per_page_capture(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )
    from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError

    registered = []
    unregistered = []

    class PerPageCapture:
        active = True
        uses_browser_download_behavior = False
        _context_params = {}

        def __init__(self, context, directory, *, page=None, max_bytes=None):
            assert page is not None
            assert max_bytes == 50
            self.handlers = {}
            self.too_large_detected = False
            self.staging_dir = Path(directory) / "per-page"
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            self.file = self.staging_dir / "owned-guid"
            self.file.write_bytes(b"PER_PAGE_SUPPLEMENT_BYTES")
            self.session = SimpleNamespace(
                on=lambda ev, cb: self.handlers.setdefault(ev, []).append(cb),
                send=lambda method, *_a: pytest.fail(
                    f"Per-page mode must not call {method}"
                ),
            )
            captures.append(self)

        def wait(self, page, timeout, *, expected_url=None, expected_guid=None):
            if self.too_large_detected:
                return None
            return self.file, FILE

        def close(self, *, remove_files=True):
            pass

    captures = []
    closed_pages = []

    class Page:
        url = FILE
        main_frame = object()

        def __init__(self):
            self.closed = False
            self.handlers = {}

        def on(self, ev, cb):
            self.handlers[ev] = cb

        def route(self, pattern, fn):
            pass

        def goto(self, url, **kwargs):
            cap = captures[-1]
            for cb in cap.handlers.get("Browser.downloadWillBegin", ()):
                cb({"guid": "owned-guid", "url": url, "frameId": "owned-frame"})
            for cb in cap.handlers.get("Browser.downloadProgress", ()):
                cb(
                    {
                        "guid": "owned-guid",
                        "state": "completed",
                        "receivedBytes": 25,
                        "totalBytes": 25,
                    }
                )
            raise RuntimeError("Page.goto: net::ERR_BLOCKED_BY_CLIENT")

        def wait_for_timeout(self, ms):
            pass

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True
            closed_pages.append(self)

    context = SimpleNamespace(
        pages=[],
        new_page=Page,
        new_cdp_session=lambda p: SimpleNamespace(
            send=lambda m: {"frameTree": {"frame": {"id": "owned-frame"}}},
            on=lambda *a: None,
            detach=lambda: None,
        ),
    )
    session = SimpleNamespace(
        _context=context,
        config=BrowserAccessConfig(auto_challenge_grace=0),
        _register_controlled_page=lambda p, **kw: registered.append((p, kw)),
        _unregister_controlled_page=lambda p: unregistered.append(p),
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", PerPageCapture)
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *a, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )

    transport = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    adopted = Page()
    adopted.url = PAGE
    transport._remember_page(adopted, PAGE, HTML, transport="browser_existing_DOM")
    assert registered[0] == (adopted, {"adopted": True})

    res = transport._native_file(
        FILE, source_page=PAGE, output_dir=tmp_path, max_bytes=50, timeout=1
    )
    assert res.local_path.read_bytes() == b"PER_PAGE_SUPPLEMENT_BYTES"
    assert len(registered) == 2
    assert len(unregistered) == 1
    assert not captures[0].staging_dir.exists()

    # Oversized per-page transfer surfaces AcquisitionTooLargeError cleanly.
    def fail_oversized(url, **kwargs):
        captures[-1].too_large_detected = True
        raise RuntimeError("Page.goto: net::ERR_BLOCKED_BY_CLIENT")

    context.new_page = lambda: SimpleNamespace(
        url=FILE,
        main_frame=object(),
        on=lambda *a: None,
        route=lambda *a: None,
        goto=fail_oversized,
        wait_for_timeout=lambda *a: None,
        is_closed=lambda: False,
        close=lambda: None,
    )
    with pytest.raises(AcquisitionTooLargeError):
        transport._native_file(
            FILE, source_page=PAGE, output_dir=tmp_path, max_bytes=50, timeout=1
        )


@pytest.mark.parametrize(
    "page_url, elapsed, interactive, expect_probe",
    [
        ("about:blank", 0.0625, False, False),
        ("about:blank", 0.046875, False, False),
        ("", 0.046875, False, False),
        (FILE, 0.0625, False, True),
        ("about:blank", 0.0625, True, True),
    ],
)
def test_native_file_passes_timeout_and_skips_challenge_probe_after_blank_timeout(
    monkeypatch, tmp_path, page_url, elapsed, interactive, expect_probe
):

    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )

    captured_timeouts: list[float | None] = []
    challenge_calls: list[bool] = []

    class RecordingCapture:
        active = True
        uses_browser_download_behavior = False
        too_large_detected = False

        def __init__(
            self, context, output_dir, *, page=None, max_bytes=None, timeout=None
        ):
            captured_timeouts.append(timeout)
            self.staging_dir = tmp_path / "timeout-staging"
            self.staging_dir.mkdir(exist_ok=True)
            self.session = SimpleNamespace(on=lambda *a: None)

        def poll(self):
            pass

        def wait(self, *args, **kwargs):
            return None

        def close(self, *, remove_files=True):
            pass

    # A 50 ms browser timeout can land between two host clock ticks.
    # Patch this module's clock only, leaving the event loop clock intact.
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(
        supplements_browser, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )

    def advance(ms):
        clock.now += ms / 1000

    def timed_out_goto(url, **kwargs):
        clock.now += elapsed
        raise TimeoutError("Page.goto: Timeout 50ms exceeded.")

    page = SimpleNamespace(
        url=page_url,
        main_frame=object(),
        on=lambda *a: None,
        route=lambda *a: None,
        goto=timed_out_goto,
        wait_for_timeout=advance,
        is_closed=lambda: False,
        close=lambda: None,
    )
    context = SimpleNamespace(
        pages=[],
        new_page=lambda: page,
        new_cdp_session=lambda p: SimpleNamespace(
            send=lambda m: {"frameTree": {"frame": {"id": "owned-frame"}}},
            on=lambda *a: None,
            detach=lambda: None,
        ),
    )
    session = SimpleNamespace(
        _context=context,
        config=BrowserAccessConfig(auto_challenge_grace=0),
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", RecordingCapture)
    monkeypatch.setattr(
        supplements_browser, "validate_browser_network_url", lambda url: url
    )
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *a, **kw: (
            challenge_calls.append(True),
            (ChallengeReport(ChallengeKind.NONE), (), False),
        )[1],
    )

    handoff = SimpleNamespace(config=lambda cfg, *_: cfg) if interactive else None
    transport = supplements_browser.SupplementBrowserTransport(
        session, doi=DOI, interaction=handoff
    )
    out = tmp_path / "stalled-out"
    out.mkdir()
    with pytest.raises(
        supplements_browser.SupplementBrowserError,
        match="browser_attachment_delivery_not_completed",
    ):
        transport._native_file(
            FILE, source_page=PAGE, output_dir=out, max_bytes=1024, timeout=0.05
        )
    assert captured_timeouts == [0.05]
    assert challenge_calls == ([True] if expect_probe else [])
    assert any(
        d.get("reason") == "NAVIGATION_TIMEOUT" for d in transport.diagnostics
    ) is (not expect_probe)
    assert clock.now >= 10.05
    assert list(out.rglob("*")) == []


def test_internal_schemes_allow_pdf_viewer_resources_and_reject_unsafe_chrome_schemes(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    source = page()
    handlers = []
    source.route = lambda pattern, handler: handlers.append(handler)
    source.unroute = lambda *args: None
    transport = supplements_browser.SupplementBrowserTransport(
        fake_session(source), doi=DOI
    )
    transport.pages[PAGE] = source

    actions = []

    def read(_page, _operation, script, _params, *args, **kwargs):
        if script is not streaming._START:
            return None
        for allowed_url in (
            "chrome://resources/js/cr.js",
            "chrome://theme/IDR_PDF_ICON",
        ):
            handlers[0](
                SimpleNamespace(
                    request=SimpleNamespace(url=allowed_url, redirected_from=None),
                    fallback=lambda u=allowed_url: actions.append(("allowed", u)),
                    abort=lambda reason: pytest.fail(f"must allow {allowed_url}"),
                )
            )
        for blocked_url in (
            "chrome://settings/passwords",
            "chrome://flags/",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ):
            handlers[0](
                SimpleNamespace(
                    request=SimpleNamespace(url=blocked_url, redirected_from=None),
                    fallback=lambda u=blocked_url: pytest.fail(f"must block {u}"),
                    abort=lambda reason, u=blocked_url: actions.append(
                        ("blocked", u, reason)
                    ),
                )
            )
        return None

    monkeypatch.setattr(streaming, "bounded_read", read)
    with pytest.raises(
        supplements_browser.SupplementBrowserError, match="unsafe_attachment_redirect"
    ):
        transport.file_fetch(
            FILE,
            source_page=PAGE,
            extension=".pdf",
            output_dir=tmp_path,
            max_bytes=1024,
            timeout=1,
        )
    assert actions == [
        ("allowed", "chrome://resources/js/cr.js"),
        ("allowed", "chrome://theme/IDR_PDF_ICON"),
        ("blocked", "chrome://settings/passwords", "blockedbyclient"),
        ("blocked", "chrome://flags/", "blockedbyclient"),
        ("blocked", "file:///etc/passwd", "blockedbyclient"),
        ("blocked", "javascript:alert(1)", "blockedbyclient"),
    ]


def test_root_request_url_normalizes_fragment_and_trailing_slash_without_cross_origin_weakening(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )

    actions = []

    class Capture:
        active = True
        uses_browser_download_behavior = True
        too_large_detected = False

        def __init__(self, context, output_dir, **kwargs):
            self.staging_dir = tmp_path / "staging"
            self.staging_dir.mkdir(exist_ok=True)
            self.session = SimpleNamespace(on=lambda *a: None)

        def poll(self):
            pass

        def wait(self, *args, **kwargs):
            return None

        def close(self, *, remove_files=True):
            pass

    target_url = "https://pubs.acs.org/doi/pdf/10.1021/ja0659323_si_001"
    pdf_bytes = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"

    class FakePage:
        url = target_url
        main_frame = object()

        def __init__(self):
            self.handlers = {}
            self.guard = None

        def on(self, ev, cb):
            self.handlers[ev] = cb

        def route(self, pattern, fn):
            self.guard = fn

        def goto(self, u, **kwargs):
            # Same URL with trailing slash + fragment matches root request;
            # redirect to evil.example is still blocked; unrelated cross-origin
            # URL on another host is checked via _validate_url, not treated as root.
            root_req = SimpleNamespace(
                url=target_url + "/#page=1", redirected_from=None
            )
            self.guard(
                SimpleNamespace(
                    request=SimpleNamespace(
                        url="https://evil.example/payload.pdf",
                        redirected_from=root_req,
                    ),
                    abort=lambda reason: actions.append(("abort_redirect", reason)),
                    fallback=lambda: pytest.fail("cross-origin redirect must abort"),
                )
            )
            self.guard(
                SimpleNamespace(
                    request=SimpleNamespace(
                        url="chrome://resources/pdf/viewer.js",
                        redirected_from=None,
                    ),
                    abort=lambda reason: pytest.fail(
                        "chrome://resources/ must be allowed"
                    ),
                    fallback=lambda: actions.append(("allow_resources", True)),
                )
            )
            self.guard(
                SimpleNamespace(
                    request=SimpleNamespace(
                        url="chrome://settings/security",
                        redirected_from=None,
                    ),
                    abort=lambda reason: actions.append(("abort_settings", reason)),
                    fallback=lambda: pytest.fail("chrome://settings must be blocked"),
                )
            )

        def wait_for_timeout(self, ms):
            pass

        def is_closed(self):
            return False

        def close(self):
            pass

    context = SimpleNamespace(
        pages=[],
        new_page=FakePage,
        new_cdp_session=lambda p: SimpleNamespace(
            send=lambda m: {"frameTree": {"frame": {"id": "owned-frame"}}},
            on=lambda *a: None,
            detach=lambda: None,
        ),
    )
    session = SimpleNamespace(
        _context=context,
        config=BrowserAccessConfig(auto_challenge_grace=0),
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", Capture)
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *a, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    transport = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    with pytest.raises(
        supplements_browser.SupplementBrowserError, match="unsafe_attachment_redirect"
    ):
        transport._native_file(
            target_url + "#view=Fit",
            source_page=PAGE,
            output_dir=tmp_path,
            max_bytes=len(pdf_bytes) + 100,
            timeout=1,
        )
    assert actions == [
        ("abort_redirect", "blockedbyclient"),
        ("allow_resources", True),
        ("abort_settings", "blockedbyclient"),
    ]


def test_normal_mode_inline_pdf_captured_via_per_page_cdp_fetch_without_download_behavior(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )

    pdf_bytes = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    cdp_commands = []
    stream_chunks = [
        {
            "data": base64.b64encode(pdf_bytes[:15]).decode("ascii"),
            "base64Encoded": True,
            "eof": False,
        },
        {
            "data": base64.b64encode(pdf_bytes[15:]).decode("ascii"),
            "base64Encoded": True,
            "eof": True,
        },
    ]

    class Capture:
        active = True
        uses_browser_download_behavior = True
        too_large_detected = False

        def __init__(self, context, output_dir, **kwargs):
            self.staging_dir = tmp_path / "staging"
            self.staging_dir.mkdir(exist_ok=True)
            self.session = SimpleNamespace(
                on=lambda *a: None,
                send=lambda method, *_: pytest.fail(f"Must never call {method}"),
            )

        def poll(self):
            pass

        def wait(self, *args, **kwargs):
            return None

        def close(self, *, remove_files=True):
            pass

    class FetchCdpSession:
        def __init__(self):
            self.handlers = {}

        def on(self, event, cb):
            self.handlers[event] = cb

        def remove_listener(self, event, cb):
            self.handlers.pop(event, None)

        def send(self, method, params=None):
            cdp_commands.append(method)
            if method == "Browser.setDownloadBehavior":
                pytest.fail("Must never call Browser.setDownloadBehavior")
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "owned-frame"}}}
            if method == "Fetch.takeResponseBodyAsStream":
                return {"stream": "inline-stream-1"}
            if method == "IO.read":
                return stream_chunks.pop(0)
            return {}

        def detach(self):
            cdp_commands.append("detach")

    sessions = []

    def new_cdp_session(_page):
        s = FetchCdpSession()
        sessions.append(s)
        return s

    target_url = "https://pubs.acs.org/doi/pdf/10.1021/ja0659323_si_001"

    class FakePage:
        url = target_url
        main_frame = object()

        def on(self, *a):
            pass

        def route(self, *a):
            pass

        def goto(self, u, **kwargs):
            fetch_sess = sessions[-1]
            cb = fetch_sess.handlers["Fetch.requestPaused"]
            cb(
                {
                    "requestId": "req-inline-pdf",
                    "responseStatusCode": 200,
                    "resourceType": "Document",
                    "frameId": "owned-frame",
                    "request": {"url": u},
                    "responseHeaders": [
                        {"name": "Content-Type", "value": "application/pdf"},
                        {"name": "Content-Disposition", "value": "inline"},
                        {"name": "Content-Length", "value": str(len(pdf_bytes))},
                    ],
                }
            )
            raise RuntimeError("Page.goto: net::ERR_BLOCKED_BY_CLIENT")

        def wait_for_timeout(self, ms):
            pass

        def is_closed(self):
            return False

        def close(self):
            pass

    context = SimpleNamespace(
        pages=[],
        new_page=FakePage,
        new_cdp_session=new_cdp_session,
    )
    session = SimpleNamespace(
        _context=context,
        config=BrowserAccessConfig(launch_mode="normal", auto_challenge_grace=0),
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", Capture)
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *a, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )

    transport = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    res = transport._native_file(
        target_url,
        source_page=PAGE,
        output_dir=tmp_path,
        max_bytes=1024 * 1024,
        timeout=1,
    )
    assert res.local_path.read_bytes() == pdf_bytes
    assert res.sha256 == expected_sha
    assert "Browser.setDownloadBehavior" not in cdp_commands
    assert "Fetch.enable" in cdp_commands
    assert "Fetch.takeResponseBodyAsStream" in cdp_commands
    assert any(
        d.get("capture_method") == "cdp_fetch_stream" for d in transport.diagnostics
    )


def test_normal_mode_inline_pdf_falls_back_to_network_get_response_body(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )

    pdf_bytes = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()

    class Capture:
        active = True
        uses_browser_download_behavior = True
        too_large_detected = False

        def __init__(self, context, output_dir, **kwargs):
            self.staging_dir = tmp_path / "staging"
            self.staging_dir.mkdir(exist_ok=True)
            self.session = SimpleNamespace(on=lambda *a: None)

        def poll(self):
            pass

        def wait(self, *args, **kwargs):
            return None

        def close(self, *, remove_files=True):
            pass

    class NetworkCdpSession:
        def __init__(self):
            self.handlers = {}

        def on(self, event, cb):
            self.handlers[event] = cb

        def remove_listener(self, event, cb):
            self.handlers.pop(event, None)

        def send(self, method, params=None):
            if method == "Fetch.enable":
                raise RuntimeError("Fetch unavailable")
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "owned-frame"}}}
            if method == "Network.getResponseBody":
                return {
                    "body": base64.b64encode(pdf_bytes).decode("ascii"),
                    "base64Encoded": True,
                }
            return {}

        def detach(self):
            pass

    frame_sessions = []

    def new_cdp_session(_page):
        s = NetworkCdpSession()
        frame_sessions.append(s)
        return s

    target_url = "https://pubs.acs.org/doi/pdf/10.1021/ja0659323_si_001"

    class FakePage:
        url = target_url
        main_frame = object()

        def on(self, *a):
            pass

        def route(self, *a):
            pass

        def goto(self, u, **kwargs):
            fs = frame_sessions[0]
            fs.handlers["Network.responseReceived"](
                {
                    "requestId": "net-req-1",
                    "frameId": "owned-frame",
                    "response": {
                        "url": u,
                        "status": 200,
                        "mimeType": "application/pdf",
                        "headers": {"content-type": "application/pdf"},
                    },
                }
            )
            fs.handlers["Network.loadingFinished"]({"requestId": "net-req-1"})

        def wait_for_timeout(self, ms):
            pass

        def is_closed(self):
            return False

        def close(self):
            pass

    context = SimpleNamespace(
        pages=[],
        new_page=FakePage,
        new_cdp_session=new_cdp_session,
    )
    session = SimpleNamespace(
        _context=context,
        config=BrowserAccessConfig(launch_mode="normal", auto_challenge_grace=0),
    )
    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", Capture)
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *a, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )

    transport = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    res = transport._native_file(
        target_url,
        source_page=PAGE,
        output_dir=tmp_path,
        max_bytes=1024 * 1024,
        timeout=1,
    )
    assert res.local_path.read_bytes() == pdf_bytes
    assert res.sha256 == expected_sha
    assert any(
        d.get("capture_method") == "cdp_network_body" for d in transport.diagnostics
    )


def test_sso_renavigation_guard_skips_oauth_urls_and_allows_fake_ip_forwarding():
    from aletheia_nexus.acquire.access.models import BrowserAccessConfig

    sidecar = {
        "access": {
            "source_page_url": "https://id.elsevier.com/as/authorization.oauth2?state=secret"
        },
        "candidate": {
            "url": "https://pdf.sciencedirectassets.com/271355/1-s2.0-S0013468624004353/main.pdf?token=secret"
        },
    }
    candidates = supplements._source_page_candidates(
        sidecar, "10.1016/j.electacta.2024.144193"
    )
    assert not any("id.elsevier.com" in c for c in candidates)
    assert (
        candidates[0]
        == "https://www.sciencedirect.com/science/article/pii/S0013468624004353"
    )

    fake_url = "https://198.18.0.10/article"
    default_transport = supplements_browser.SupplementBrowserTransport(
        SimpleNamespace(config=BrowserAccessConfig(allow_fake_ip=False)),
        doi=DOI,
    )
    with pytest.raises(ValueError):
        default_transport._validate_url(fake_url)
    forwarded_transport = supplements_browser.SupplementBrowserTransport(
        SimpleNamespace(config=BrowserAccessConfig(allow_fake_ip=False)),
        doi=DOI,
        allow_fake_ip=True,
    )
    assert forwarded_transport._validate_url(fake_url) == fake_url


def test_open_article_page_allow_download_intercepts_attachment_via_cdp_fetch_without_native_download(
    monkeypatch,
):
    from aletheia_nexus.acquire.access.models import BrowserAccessConfig

    cdp_calls = []

    class ProbeCdpSession:
        def __init__(self):
            self.handlers = {}
            self.detached = False

        def on(self, event, cb):
            self.handlers[event] = cb

        def remove_listener(self, event, cb):
            self.handlers.pop(event, None)

        def send(self, method, params=None):
            cdp_calls.append((method, params))
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main-frame"}}}
            return {}

        def detach(self):
            self.detached = True
            cdp_calls.append(("detach", None))

    def run_probe(url, *, final_url, headers, expected_error=None):
        cdp_calls.clear()
        sessions = []
        native_downloads = []

        class ProbePage:
            def __init__(self):
                self.url = "about:blank"
                self.main_frame = object()
                self.handlers = {}
                self._closed = False

            def route(self, *a):
                pass

            def on(self, ev, cb):
                self.handlers[ev] = cb

            def remove_listener(self, ev, cb):
                self.handlers.pop(ev, None)

            def goto(self, target_url, **kwargs):
                cb = sessions[-1].handlers["Fetch.requestPaused"]
                cb(
                    {
                        "requestId": "probe-req-1",
                        "responseStatusCode": 200,
                        "resourceType": "Document",
                        "frameId": "main-frame",
                        "request": {"url": final_url},
                        "responseHeaders": headers,
                    }
                )
                raise RuntimeError("Page.goto: net::ERR_BLOCKED_BY_CLIENT")

            def wait_for_timeout(self, ms):
                pass

            def is_closed(self):
                return self._closed

            def close(self):
                self._closed = True

        def new_cdp_session(_page):
            s = ProbeCdpSession()
            sessions.append(s)
            return s

        context = SimpleNamespace(
            pages=[],
            new_page=ProbePage,
            new_cdp_session=new_cdp_session,
        )
        session = SimpleNamespace(
            _context=context,
            _ensure_started=lambda: context,
            _register_controlled_page=lambda p: None,
            _unregister_controlled_page=lambda p: None,
            pump_events=lambda *a, **kw: None,
            config=BrowserAccessConfig(launch_mode="normal", auto_challenge_grace=0),
        )
        transport = supplements_browser.SupplementBrowserTransport(
            session, doi="10.3390/molecules29071518"
        )
        if expected_error is not None:
            with pytest.raises(
                supplements_browser.SupplementBrowserError, match=expected_error
            ):
                transport.supplement_page_fetch(url, timeout=5, max_bytes=1024 * 1024)
            return None, sessions, native_downloads
        result = transport.supplement_page_fetch(url, timeout=5, max_bytes=1024 * 1024)
        return result, sessions, native_downloads

    res, sessions, native_downloads = run_probe(
        "https://www.mdpi.com/article/10.3390/molecules29071518/s1",
        final_url="https://www.mdpi.com/article/10.3390/molecules29071518/s1",
        headers=[
            {"name": "Content-Type", "value": "application/zip"},
            {
                "name": "Content-Disposition",
                "value": 'attachment; filename="molecules-29-01518-s001.zip"',
            },
        ],
    )
    assert res is not None
    assert res.transport == "browser_download_headers"
    assert res.download_hint == {"extension": ".zip"}
    assert native_downloads == []
    assert sessions[-1].detached is True
    assert (
        "Fetch.failRequest",
        {"requestId": "probe-req-1", "errorReason": "BlockedByClient"},
    ) in cdp_calls
    assert ("Fetch.disable", None) in cdp_calls

    # Uncovered redirect host and unsupported extension fail closed after aborting native download
    run_probe(
        "https://www.mdpi.com/article/10.3390/molecules29071518/s1",
        final_url="https://evil.example/payload.zip",
        headers=[
            {"name": "Content-Type", "value": "application/zip"},
            {"name": "Content-Disposition", "value": 'attachment; filename="si.zip"'},
        ],
        expected_error="attachment_redirect_host_not_covered",
    )
    assert (
        "Fetch.failRequest",
        {"requestId": "probe-req-1", "errorReason": "BlockedByClient"},
    ) in cdp_calls

    run_probe(
        "https://www.mdpi.com/article/10.3390/molecules29071518/s1",
        final_url="https://www.mdpi.com/article/10.3390/molecules29071518/s1",
        headers=[
            {"name": "Content-Type", "value": "application/octet-stream"},
            {"name": "Content-Disposition", "value": 'attachment; filename="bad.exe"'},
        ],
        expected_error="attachment_extension_not_supported",
    )
    assert (
        "Fetch.failRequest",
        {"requestId": "probe-req-1", "errorReason": "BlockedByClient"},
    ) in cdp_calls


def test_native_file_skips_competing_fetch_session_when_capture_owns_fetch(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )

    attachment_url = (
        "https://pubs.rsc.org/en/content/articlepdf/2024/sc/d4sc01841a-si.zip"
    )
    attachment_bytes = b"PK\x03\x04rsc-zip-bytes"
    pdf_url = "https://pubs.rsc.org/en/content/articlepdf/2024/sc/d4sc01841a-si.pdf"
    pdf_bytes = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"
    cdp_methods = []

    class CaptureOwningFetch:
        active = True
        uses_browser_download_behavior = False
        too_large_detected = False
        inline_pdf_started = False

        def __init__(self, context, output_dir, **kwargs):
            self.staging_dir = tmp_path / "staging"
            self.staging_dir.mkdir(exist_ok=True)
            self.handlers = {}
            self.completed_path = None
            self.inline_path = None
            self.session = SimpleNamespace(
                on=lambda ev, cb: self.handlers.setdefault(ev, []).append(cb),
                send=lambda *a: pytest.fail("Must not send Browser.* commands"),
            )
            captures.append(self)

        def poll(self):
            pass

        def wait(
            self,
            page,
            timeout,
            *,
            expected_url=None,
            expected_guid=None,
            expected_frame_ids=None,
        ):
            if self.completed_path is not None:
                return self.completed_path, expected_url
            return None

        def wait_inline_pdf(
            self, page, timeout=0.0, *, expected_url=None, expected_frame_ids=None
        ):
            if self.inline_path is not None:
                return self.inline_path, pdf_url
            return None

        def close(self, *, remove_files=True):
            pass

    class FrameOnlyCdp:
        def on(self, *a):
            pass

        def send(self, method, params=None):
            cdp_methods.append(method)
            if method == "Fetch.enable":
                pytest.fail(
                    "_native_file must NOT open competing Fetch.enable when capture owns Fetch"
                )
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "owned-frame"}}}
            return {}

        def detach(self):
            pass

    def make_page(mode):
        class Page:
            url = attachment_url if mode == "attachment" else pdf_url
            main_frame = object()

            def on(self, *a):
                pass

            def route(self, *a):
                pass

            def goto(self, target, **kwargs):
                cap = captures[-1]
                if mode == "attachment":
                    dest = cap.staging_dir / "dl-rsc"
                    dest.write_bytes(attachment_bytes)
                    cap.completed_path = dest
                    for cb in cap.handlers.get("Browser.downloadWillBegin", ()):
                        cb({"guid": "dl-rsc", "url": target, "frameId": "owned-frame"})
                    for cb in cap.handlers.get("Browser.downloadProgress", ()):
                        cb(
                            {
                                "guid": "dl-rsc",
                                "state": "completed",
                                "receivedBytes": len(attachment_bytes),
                                "filePath": str(dest),
                            }
                        )
                    raise RuntimeError("Page.goto: net::ERR_BLOCKED_BY_CLIENT")
                dest = cap.staging_dir / "inline-rsc.pdf"
                dest.write_bytes(pdf_bytes)
                cap.inline_path = dest
                cap.inline_pdf_started = True
                return SimpleNamespace(
                    status=200, headers={"content-type": "application/pdf"}, url=target
                )

            def wait_for_timeout(self, ms):
                pass

            def is_closed(self):
                return False

            def close(self):
                pass

        return Page()

    monkeypatch.setattr(supplements_browser, "CdpDownloadCapture", CaptureOwningFetch)
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *a, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )

    # Case 1: Attachment download via CdpDownloadCapture without competing Fetch.enable
    captures = []
    ctx_att = SimpleNamespace(
        pages=[],
        new_page=lambda: make_page("attachment"),
        new_cdp_session=lambda _p: FrameOnlyCdp(),
    )
    sess_att = SimpleNamespace(
        _context=ctx_att,
        config=BrowserAccessConfig(launch_mode="normal", auto_challenge_grace=0),
    )
    transport_att = supplements_browser.SupplementBrowserTransport(
        sess_att, doi="10.1039/d4sc01841a"
    )
    res_att = transport_att._native_file(
        attachment_url,
        source_page="https://pubs.rsc.org/en/content/articlelanding/2024/sc/d4sc01841a",
        output_dir=tmp_path / "out_att",
        max_bytes=1024 * 1024,
        timeout=1,
    )
    assert res_att.local_path.read_bytes() == attachment_bytes
    assert "Fetch.enable" not in cdp_methods

    # Case 2: Inline PDF captured by CdpDownloadCapture.wait_inline_pdf without competing Fetch.enable
    cdp_methods.clear()
    captures.clear()
    ctx_pdf = SimpleNamespace(
        pages=[],
        new_page=lambda: make_page("inline_pdf"),
        new_cdp_session=lambda _p: FrameOnlyCdp(),
    )
    sess_pdf = SimpleNamespace(
        _context=ctx_pdf,
        config=BrowserAccessConfig(launch_mode="normal", auto_challenge_grace=0),
    )
    transport_pdf = supplements_browser.SupplementBrowserTransport(
        sess_pdf, doi="10.1039/d4sc01841a"
    )
    res_pdf = transport_pdf._native_file(
        pdf_url,
        source_page="https://pubs.rsc.org/en/content/articlelanding/2024/sc/d4sc01841a",
        output_dir=tmp_path / "out_pdf",
        max_bytes=1024 * 1024,
        timeout=1,
    )
    assert res_pdf.local_path.read_bytes() == pdf_bytes
    assert "Fetch.enable" not in cdp_methods
    assert any(
        d.get("capture_method") == "cdp_capture_inline_pdf"
        for d in transport_pdf.diagnostics
    )


def _live_browser_config(tmp_path):
    return BrowserAccessConfig(
        profile_root=tmp_path / "isolated-browser-profile",
        executable_path=os.environ.get("AN_TEST_BROWSER_EXECUTABLE")
        or fixed_portable_browser(),
        launch_mode="managed",
        headless=True,
        interactive=False,
        navigation_timeout=10,
        auto_challenge_grace=0,
    )


@pytest.mark.browser_live
def test_real_browser_same_origin_bounded_pdf_fetch_keeps_article_tab_unchanged(
    tmp_path,
):
    pytest.importorskip("playwright.sync_api")
    doi = "10.1021/ja0659323"
    page_url = "https://pubs.acs.org/jacsat/article/128/51/16414/3525402/Fixture"
    file_url = (
        "https://pubs.acs.org/jacsat/article-supplement/3525402/pdf/ja0659323_si_001/"
    )
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(buffer)
    body = buffer.getvalue()
    requests = []
    with BrowserSession(_live_browser_config(tmp_path)) as session:
        context = session._ensure_started()

        def respond(route):
            requests.append(route.request.url)
            if route.request.url == file_url:
                route.fulfill(content_type="application/pdf", body=body)
            else:
                route.fulfill(
                    content_type="text/html",
                    body=f'<title>Local ACS-style fixture</title><meta name="citation_doi" content="{doi}"><h1>Fixture</h1>',
                )

        context.route("https://pubs.acs.org/**", respond)
        source = context.new_page()
        source.goto(page_url)
        source.evaluate("window.ownedFixture = 'preserved'")
        adapter = SupplementBrowserTransport(session, doi=doi)
        adapter.page_fetch(page_url)
        resource = adapter.file_fetch(
            file_url,
            source_page=page_url,
            extension=".pdf",
            output_dir=tmp_path / "files",
            max_bytes=1024 * 1024,
            timeout=10,
        )
        assert resource.local_path.read_bytes() == body
        assert _validate_attachment(resource.local_path, ".pdf")["parseable"]
        assert (
            source.url == page_url
            and source.evaluate("window.ownedFixture") == "preserved"
        )
        assert requests.count(file_url) == 1
        print(
            json.dumps(
                {
                    "transport": "browser_same_origin_bounded_pdf",
                    "bytes": len(body),
                    "main_tab_unchanged": True,
                    "external_http": False,
                }
            )
        )


@pytest.mark.browser_live
def test_attachment_challenge_is_observed_and_owned_page_retained_without_main_callback(
    tmp_path,
):
    from aletheia_nexus.workbench.supplements_browser import SupplementBrowserError

    doi = "10.1021/ja0659323"
    parent = "https://pubs.acs.org/jacsat/article/128/51/16414/3525402/Fixture"
    attachment = (
        "https://pubs.acs.org/jacsat/article-supplement/3525402/pdf/ja0659323_si_001/"
    )
    with BrowserSession(_live_browser_config(tmp_path)) as session:
        context = session._ensure_started()

        def respond(route):
            if route.request.url == attachment:
                route.fulfill(
                    status=403,
                    content_type="text/html",
                    body="<title>Checking your browser</title><main>Verify you are human. CAPTCHA security check.</main>",
                )
            else:
                route.fulfill(
                    content_type="text/html",
                    body=f'<title>Local article</title><meta name="citation_doi" content="{doi}">',
                )

        observed = []
        context.on(
            "response",
            lambda r: observed.append(r.status) if r.url == attachment else None,
        )
        context.route("https://pubs.acs.org/**", respond)
        source = context.new_page()
        source.goto(parent)
        adapter = SupplementBrowserTransport(session, doi=doi)
        adapter.page_fetch(parent)
        before_pages = set(context.pages)
        diagnostics = []
        with pytest.raises(
            SupplementBrowserError, match="attachment_interaction_required"
        ):
            adapter.file_fetch(
                attachment,
                source_page=parent,
                extension=".pdf",
                output_dir=tmp_path / "files",
                max_bytes=1024 * 1024,
                timeout=10,
                diagnostics=diagnostics,
            )
        navigation = next(
            d for d in diagnostics if d["status"] == "NATIVE_ATTACHMENT_NAVIGATION"
        )
        gate = next(d for d in diagnostics if d["status"] == "NATIVE_ATTACHMENT_PAGE")
        assert observed and set(observed) == {403}
        assert navigation["http_status"] == 403 and not navigation["error_type"]
        assert not list((tmp_path / "files").rglob("*.pdf"))
        assert gate["challenge"] in {"BOT_CHALLENGE", "CAPTCHA"}
        assert gate["content_type"] == "text/html" and gate["page_retained"] is True
        assert gate["needs_manual_check"] is True
        assert source.url == parent and len(context.pages) == len(before_pages) + 1
        assert all(not page.is_closed() for page in before_pages)
        assert any(p.url == attachment and not p.is_closed() for p in context.pages)
        print(
            json.dumps(
                {
                    "transport": "attachment_gate_fixture",
                    "fetch_http_status": navigation["http_status"],
                    "challenge": gate["challenge"],
                    "page_retained": True,
                    "main_tab_unchanged": True,
                    "external_http": False,
                }
            )
        )


@pytest.mark.browser_live
@pytest.mark.parametrize(
    "exceeds_limit", [False, True], ids=["docx-delivery", "docx-byte-cap"]
)
def test_real_browser_native_nonpdf_download_is_correlated_and_bounded(
    tmp_path, exceeds_limit
):
    pytest.importorskip("playwright.sync_api")
    doi = "10.1016/j.elecom.2022.107204"
    page_url = "https://www.sciencedirect.com/science/article/pii/S1388248122000066"
    file_url = (
        "https://ars.els-cdn.com/content/image/1-s2.0-S1388248122000066-mmc1.docx"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml", "<document>Fixture supplementary data</document>"
        )
    body = buffer.getvalue()
    with BrowserSession(_live_browser_config(tmp_path)) as session:
        context = session._ensure_started()
        context.route(
            "https://www.sciencedirect.com/**",
            lambda route: route.fulfill(
                content_type="text/html",
                body=f'<title>Local Elsevier-style fixture</title><meta name="citation_doi" content="{doi}"><h2>Supplementary data</h2>',
            ),
        )
        context.route(
            "https://ars.els-cdn.com/**",
            lambda route: route.fulfill(
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={"Content-Disposition": "attachment; filename=supplement.docx"},
                body=body,
            ),
        )
        source = context.new_page()
        source.goto(page_url)
        adapter = SupplementBrowserTransport(session, doi=doi)
        adapter.page_fetch(page_url)
        arguments = dict(
            source_page=page_url,
            extension=".docx",
            output_dir=tmp_path / "files",
            max_bytes=1 if exceeds_limit else 1024 * 1024,
            timeout=10,
        )
        if exceeds_limit:
            with pytest.raises(AcquisitionTooLargeError):
                adapter.file_fetch(file_url, **arguments)
        else:
            resource = adapter.file_fetch(file_url, **arguments)
            assert resource.local_path.read_bytes() == body
            assert _validate_attachment(resource.local_path, ".docx")["type"] == "docx"
        assert source.url == page_url and not source.is_closed()
        print(
            json.dumps(
                {
                    "transport": "browser_native_docx",
                    "exceeds_limit": exceeds_limit,
                    "bytes": len(body),
                    "main_tab_unchanged": True,
                    "external_http": False,
                }
            )
        )


def test_close_owned_page_unregisters_before_close_across_all_five_sites(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessConfig,
        ChallengeKind,
        ChallengeReport,
    )
    from aletheia_nexus.services import supplements_browser as sb_mod

    events: list[tuple[str, str, object]] = []

    class TrackingPage:
        def __init__(self, url: str = PAGE, *, closed: bool = False):
            self.url = url
            self._closed = closed
            self.main_frame = object()

        def is_closed(self):
            return self._closed

        def close(self):
            events.append(("page.close", self.url, self._closed))
            self._closed = True

        def route(self, *_a):
            pass

        def unroute(self, *_a):
            pass

        def on(self, *_a):
            pass

        def remove_listener(self, *_a):
            pass

        def goto(self, *_a, **_k):
            return SimpleNamespace(status=200, headers={"content-type": "text/html"})

        def wait_for_timeout(self, _ms):
            pass

    def make_session(default_url: str = PAGE):
        context = SimpleNamespace(
            pages=[],
            new_page=lambda: TrackingPage(default_url),
            new_cdp_session=lambda _p: SimpleNamespace(
                send=lambda *_a, **_k: {"frameTree": {"frame": {"id": "f1"}}},
                on=lambda *_a: None,
                remove_listener=lambda *_a: None,
                detach=lambda: events.append(("frame_session.detach", "", None)),
            ),
        )
        return SimpleNamespace(
            _context=context,
            config=BrowserAccessConfig(launch_mode="normal", auto_challenge_grace=0),
            _ensure_started=lambda: context,
            new_background_page=lambda: TrackingPage(default_url),
            pump_events=lambda *_a, **_k: None,
            _unregister_controlled_page=lambda p, *, target_closed=False: events.append(
                ("unregister", getattr(p, "url", ""), target_closed)
            ),
        )

    # Site 1: SupplementBrowserTransport.close() unregisters before closing owned pages, skips already-closed page.close()
    p_alive = TrackingPage("https://example.org/alive")
    p_dead = TrackingPage("https://example.org/dead", closed=True)
    sess1 = make_session()
    t1 = sb_mod.SupplementBrowserTransport(sess1, doi=DOI)
    t1._owned_pages.extend([p_alive, p_dead])
    t1.close()
    assert events == [
        ("unregister", "https://example.org/alive", False),
        ("page.close", "https://example.org/alive", False),
        ("unregister", "https://example.org/dead", True),
    ]

    # Site 2: page_fetch cleanup unregisters owned page before close
    events.clear()
    sess2 = make_session(PAGE)
    t2 = sb_mod.SupplementBrowserTransport(sess2, doi=DOI)
    monkeypatch.setattr(sb_mod, "validate_browser_network_url", lambda u: u)
    monkeypatch.setattr(
        sb_mod,
        "_resolve_page_challenge",
        lambda *_a, **_k: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(
        t2,
        "_confirmed_html",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(sb_mod.SupplementBrowserError):
        t2.page_fetch(PAGE)
    assert events.index(("unregister", PAGE, False)) < events.index(
        ("page.close", PAGE, False)
    )

    # Site 3: _origin_media_fetch unregisters owned page before close
    events.clear()
    sess3 = make_session("https://www.nature.com/movie.mp4")
    t3 = sb_mod.SupplementBrowserTransport(sess3, doi=DOI)
    monkeypatch.setattr(
        sb_mod,
        "stream_browser_file",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stream_err")),
    )
    t3._origin_media_fetch(
        "https://www.nature.com/movie.mp4",
        source_page=PAGE,
        output_dir=tmp_path,
        max_bytes=1024,
        timeout=1,
        attachment={"url": "https://www.nature.com/movie.mp4", "page": PAGE},
    )
    assert events.index(
        ("unregister", "https://www.nature.com/movie.mp4", False)
    ) < events.index(("page.close", "https://www.nature.com/movie.mp4", False))

    # Site 4: _origin_pdf_fetch unregisters owned page before close
    events.clear()
    sess4 = make_session(FILE)
    t4 = sb_mod.SupplementBrowserTransport(sess4, doi=DOI)
    t4._origin_pdf_fetch(
        FILE,
        source_page=PAGE,
        output_dir=tmp_path,
        max_bytes=1024,
        timeout=1,
    )
    assert events.index(("unregister", FILE, False)) < events.index(
        ("page.close", FILE, False)
    )

    # Site 5: _native_file unregisters owned page before close AND skips frame_session.detach() when page already closed
    events.clear()
    p_native_closed = TrackingPage("https://www.nature.com/s1.csv", closed=True)
    sess5 = make_session("https://www.nature.com/s1.csv")
    sess5._context.new_page = lambda: p_native_closed
    sess5.new_background_page = lambda: p_native_closed

    class DeadCapture:
        active = False
        uses_browser_download_behavior = False
        too_large_detected = False
        inline_pdf_started = False
        session = None

        def __init__(self, _ctx, _dir):
            self.staging_dir = None

        def close(self, **_k):
            pass

    monkeypatch.setattr(sb_mod, "CdpDownloadCapture", DeadCapture)
    t5 = sb_mod.SupplementBrowserTransport(sess5, doi=DOI, cancel_check=lambda: True)
    with pytest.raises(Exception):
        t5._native_file(
            "https://www.nature.com/s1.csv",
            source_page=PAGE,
            output_dir=tmp_path,
            max_bytes=1024,
            timeout=1,
        )
    assert ("frame_session.detach", "", None) not in events
    assert ("unregister", "https://www.nature.com/s1.csv", True) in events
    assert not any(ev[0] == "page.close" for ev in events)
