from types import SimpleNamespace

import pytest
from an_testkit.browser_fakes import (
    _CdpContext,
    _pdf_bytes,
    _Response,
    _WaitPage,
)

from aletheia_nexus.acquire.access.browser_route import (
    _browser_response_to_file_attempt,
    _CdpDownloadCapture,
    _download_to_file_attempt,
    _request_pdf_candidate,
    _safe_context_get,
)
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    FullTextCandidate,
)
from aletheia_nexus.acquire.fulltext.models import AcquisitionStatus


def test_cdp_download_capture_uses_completed_browser_domain_file(tmp_path):
    context = _CdpContext()
    capture = _CdpDownloadCapture(context, tmp_path)
    session = context.browser.session

    behavior = session.commands[0]
    assert behavior[0] == "Browser.setDownloadBehavior"
    assert behavior[1]["behavior"] == "allowAndName"
    staging_dir = capture.staging_dir
    assert staging_dir is not None
    saved = staging_dir / "download-guid"
    saved.write_bytes(_pdf_bytes())
    session.handlers["Browser.downloadWillBegin"](
        {
            "guid": "download-guid",
            "url": "https://publisher.example/article.pdf",
        }
    )
    session.handlers["Browser.downloadProgress"](
        {
            "guid": "download-guid",
            "state": "completed",
            "filePath": str(saved),
        }
    )

    result = capture.wait(_WaitPage(), 1)
    assert result == (saved, "https://publisher.example/article.pdf")

    capture.close()
    assert session.commands == [behavior]
    assert not any(
        method == "Browser.setDownloadBehavior" and params.get("behavior") == "default"
        for method, params in session.commands
    )
    assert session.detached is True
    assert not staging_dir.exists()

    # Calling close() a second time is idempotent.
    capture.close()
    assert session.commands == [behavior]


def test_cdp_download_capture_close_preserve_files_for_promotion(tmp_path):
    context = _CdpContext()
    capture = _CdpDownloadCapture(context, tmp_path)
    session = context.browser.session
    staging_dir = capture.staging_dir
    assert staging_dir is not None
    saved = staging_dir / "keep-guid"
    saved.write_bytes(_pdf_bytes())

    capture.close(remove_files=False)
    assert session.detached is True
    assert saved.is_file()
    assert not any(
        method == "Browser.setDownloadBehavior" and params.get("behavior") == "default"
        for method, params in session.commands
    )


def test_explicit_save_waits_for_download_event_after_click_acknowledgement(tmp_path):
    capture = _CdpDownloadCapture(_CdpContext(), tmp_path)
    saved = capture.staging_dir / "delayed-guid"

    class DelayedPage(_WaitPage):
        polls = 0

        def wait_for_timeout(self, value):
            self.polls += 1
            if self.polls == 1:
                capture._on_begin({"guid": "delayed-guid", "url": self.url})
            elif self.polls == 2:
                saved.write_bytes(_pdf_bytes())
                capture._on_progress({"guid": "delayed-guid", "state": "completed"})

    page = DelayedPage()
    assert not capture.started
    assert capture.wait(page, 1, wait_for_start=True) == (saved, page.url)
    assert page.polls == 2
    capture.close()


def test_save_with_no_download_event_stops_at_deadline(tmp_path, monkeypatch):
    from aletheia_nexus.acquire.access.browser_engine import downloads

    capture = _CdpDownloadCapture(_CdpContext(), tmp_path)
    clock = [0.0]
    monkeypatch.setattr(downloads.time, "monotonic", lambda: clock[0])

    class Page(_WaitPage):
        def wait_for_timeout(self, value):
            clock[0] += value / 1000

    assert capture.wait(Page(), 0.25, wait_for_start=True) is None
    assert 0.25 <= clock[0] <= 0.35
    capture.close()


def test_passive_capture_with_no_event_does_not_wait(tmp_path):
    capture = _CdpDownloadCapture(_CdpContext(), tmp_path)

    class Page(_WaitPage):
        def wait_for_timeout(self, value):
            pytest.fail("An idle delivery probe must not add a download timeout")

    assert capture.wait(Page(), 30) is None
    capture.close()


@pytest.mark.parametrize(
    "failure", ["incomplete", "canceled", "empty", "partial", "outside", "missing"]
)
def test_native_capture_rejects_unfinished_or_unowned_files(tmp_path, failure):
    context = _CdpContext()
    capture = _CdpDownloadCapture(context, tmp_path / "out")
    session = context.browser.session
    path = capture.staging_dir / "guid"
    if failure == "outside":
        path = tmp_path / "unrelated.pdf"
    if failure == "partial":
        path = path.with_suffix(".crdownload")
    if failure != "missing":
        path.write_bytes(b"" if failure == "empty" else _pdf_bytes())
    # A lone unrelated file is not a substitute for the GUID's missing file.
    if failure == "missing":
        (capture.staging_dir / "unrelated.pdf").write_bytes(_pdf_bytes())
    session.handlers["Browser.downloadWillBegin"](
        {"guid": "guid", "url": _WaitPage.url}
    )
    if failure != "incomplete":
        session.handlers["Browser.downloadProgress"](
            {
                "guid": "guid",
                "state": "canceled" if failure == "canceled" else "completed",
                "filePath": str(path),
            }
        )
    assert capture.wait(_WaitPage(), 0, expected_url=_WaitPage.url) is None
    capture.close()
    if failure == "outside":
        assert path.exists()


def test_native_capture_matches_owned_download_after_unrelated_tab(tmp_path):
    context = _CdpContext()
    capture = _CdpDownloadCapture(context, tmp_path)
    session = context.browser.session
    for guid, url in [
        ("foreign", "https://other.example/file"),
        ("owned", _WaitPage.url),
    ]:
        path = capture.staging_dir / guid
        path.write_bytes(_pdf_bytes())
        session.handlers["Browser.downloadWillBegin"]({"guid": guid, "url": url})
        session.handlers["Browser.downloadProgress"](
            {"guid": guid, "state": "completed", "filePath": str(path)}
        )
    assert capture.wait(_WaitPage(), 0, expected_url=_WaitPage.url) == (
        capture.staging_dir / "owned",
        _WaitPage.url,
    )
    assert capture.wait(_WaitPage(), 0, expected_url="https://unknown.example") is None
    capture.close()


def test_unavailable_cdp_session_is_optional_and_leaves_no_staging(tmp_path):
    def unavailable():
        raise RuntimeError("CDP is unavailable")

    capture = _CdpDownloadCapture(
        SimpleNamespace(browser=SimpleNamespace(new_browser_cdp_session=unavailable)),
        tmp_path,
    )
    assert not capture.active
    assert capture.wait(_WaitPage(), 0) is None
    capture.close()
    assert not list(tmp_path.rglob("*"))


def test_native_download_behavior_and_cleanup_are_context_scoped(tmp_path):
    context = _CdpContext()
    session = context.browser.session
    original_send = session.send

    def send(method, params=None):
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": ["owned-context", "other-context"]}
        return original_send(method, params)

    target_session = SimpleNamespace(
        send=lambda method: {"targetInfo": {"browserContextId": "owned-context"}},
        detach=lambda: None,
    )
    session.send = send
    context.pages = [_WaitPage()]
    context.new_cdp_session = lambda page: target_session
    capture = _CdpDownloadCapture(context, tmp_path)
    assert capture.active
    assert session.commands[0][1]["browserContextId"] == "owned-context"
    capture.close()
    assert session.detached is True
    assert not any(
        method == "Browser.setDownloadBehavior" and params.get("behavior") == "default"
        for method, params in session.commands
    )


def test_captured_browser_response_is_validated_without_rerequest(tmp_path):
    parent = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )
    attempt = _browser_response_to_file_attempt(
        _Response(_pdf_bytes()),
        parent=parent,
        source_page_url="https://publisher.example/article",
        output_dir=tmp_path,
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert attempt.method == "browser_response"
    assert attempt.result is not None
    assert attempt.result.status == AcquisitionStatus.VERIFIED
    assert attempt.result.file_path is not None


def test_empty_browser_response_is_transport_failure_not_identity_failure(tmp_path):
    parent = FullTextCandidate(
        doi="10.1000/empty-response",
        url="https://publisher.example/article",
        provenance=(),
    )
    attempt = _browser_response_to_file_attempt(
        _Response(b""),
        parent=parent,
        source_page_url=parent.url,
        output_dir=tmp_path,
        expected_title=None,
        config=BrowserAccessConfig(profile_root=tmp_path),
    )
    assert attempt.result is None
    assert attempt.error == "EmptyBrowserResponse"
    assert not list(tmp_path.rglob("*"))


class _BlobDownload:
    def __init__(self, path):
        self.url = "blob:https://publisher.example/7c0f1a8c"
        self._path = path

    def path(self):
        return str(self._path)


class _SaveAsDownload(_BlobDownload):
    def path(self):
        raise FileNotFoundError("Chromium temp path was already reclaimed")

    def save_as(self, destination):
        destination = type(self._path)(destination)
        destination.write_bytes(self._path.read_bytes())


def test_blob_download_is_validated_using_parent_route_provenance(tmp_path):
    source = tmp_path / "blob-download.pdf"
    source.write_bytes(_pdf_bytes())
    parent = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    attempt = _download_to_file_attempt(
        _BlobDownload(source),
        parent=parent,
        source_page_url=parent.url,
        output_dir=tmp_path / "out",
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert attempt.method == "browser_download"
    assert attempt.result is not None
    assert attempt.result.status == AcquisitionStatus.VERIFIED
    assert attempt.result.retrieved is not None
    assert attempt.result.retrieved.final_url == parent.url
    assert attempt.result.candidate.url == parent.url


def test_browser_download_prefers_save_as_over_ephemeral_path(tmp_path):
    source = tmp_path / "download.pdf"
    source.write_bytes(_pdf_bytes())
    parent = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    attempt = _download_to_file_attempt(
        _SaveAsDownload(source),
        parent=parent,
        source_page_url=parent.url,
        output_dir=tmp_path / "out",
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert attempt.result is not None
    assert attempt.result.status == AcquisitionStatus.VERIFIED


@pytest.mark.parametrize(
    "native_state", ["timeout", "mismatch", "empty", "unavailable"]
)
def test_native_failure_never_uses_empty_playwright_placeholder(tmp_path, native_state):
    source = tmp_path / "native.pdf"
    source.write_bytes(b"")
    download = _SaveAsDownload(source)
    if native_state != "unavailable":
        download.save_as = lambda path: pytest.fail("must not use placeholder")
    saved = (
        None
        if native_state == "timeout"
        else (
            source,
            download.url if native_state == "empty" else "https://other.example",
        )
    )
    capture = SimpleNamespace(
        active=native_state != "unavailable",
        wait=lambda page, timeout, **kwargs: saved,
    )
    parent = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://publisher.example/article",
        provenance=(),
    )
    attempt = _download_to_file_attempt(
        download,
        parent=parent,
        source_page_url=parent.url,
        output_dir=tmp_path / "out",
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
        native_capture=capture,
        page=_WaitPage(),
    )
    assert attempt.result is None
    assert attempt.error == (
        "EmptyBrowserDownload"
        if native_state in {"empty", "unavailable"}
        else "NativeDownloadIncomplete"
    )
    assert not list((tmp_path / "out").rglob("*"))


class _RedirectResponse:
    def __init__(self, *, url, status, location=None):
        self.url = url
        self.status = status
        self.headers = {}
        if location is not None:
            self.headers["location"] = location
        self.disposed = False

    def dispose(self):
        self.disposed = True


class _RequestClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class _RequestContext:
    def __init__(self, responses):
        self.request = _RequestClient(responses)


def test_authenticated_request_follows_public_redirects_manually():
    first = _RedirectResponse(
        url="https://publisher.example/start",
        status=302,
        location="https://cdn.example/article.pdf",
    )
    final = _RedirectResponse(
        url="https://cdn.example/article.pdf",
        status=200,
    )
    context = _RequestContext([first, final])

    response, redirects = _safe_context_get(
        context,
        url="https://publisher.example/start",
        request_kwargs={"timeout": 1000, "fail_on_status_code": False},
        max_redirects=2,
    )

    assert response is final
    assert first.disposed is True
    assert len(redirects) == 1
    assert redirects[0].to_url == "https://cdn.example/article.pdf"
    assert [call[0] for call in context.request.calls] == [
        "https://publisher.example/start",
        "https://cdn.example/article.pdf",
    ]
    assert all(call[1]["max_redirects"] == 0 for call in context.request.calls)


def test_authenticated_request_rejects_redirect_to_private_network():
    first = _RedirectResponse(
        url="https://publisher.example/start",
        status=302,
        location="http://127.0.0.1/private",
    )
    context = _RequestContext([first])

    with pytest.raises(ValueError):
        _safe_context_get(
            context,
            url="https://publisher.example/start",
            request_kwargs={"timeout": 1000, "fail_on_status_code": False},
            max_redirects=2,
        )

    assert first.disposed is True
    assert len(context.request.calls) == 1
    assert context.request.calls[0][1]["max_redirects"] == 0


def test_failed_browser_download_validation_cleans_temp_file(
    monkeypatch,
    tmp_path,
):
    source = tmp_path / "download.pdf"
    source.write_bytes(_pdf_bytes())
    output_dir = tmp_path / "out"
    parent = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    def fail_validation(**kwargs):
        raise RuntimeError("failed at https://cdn.example/pdf?token=super-secret")

    monkeypatch.setattr(
        "aletheia_nexus.acquire.access.browser_route.finalize_browser_resource",
        fail_validation,
    )

    attempt = _download_to_file_attempt(
        _BlobDownload(source),
        parent=parent,
        source_page_url=parent.url,
        output_dir=output_dir,
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert attempt.result is None
    assert attempt.error == "RuntimeError"
    assert "super-secret" not in attempt.error
    assert "cdn.example" not in attempt.error
    assert list(output_dir.glob(".an-browser-download-*.part")) == []


class _PdfRequestResponse:
    def __init__(self, body: bytes):
        self.url = "https://cdn.example/article.pdf"
        self.status = 200
        self.headers = {"content-type": "application/pdf"}
        self._body = body
        self.disposed = False

    def body(self):
        return self._body

    def dispose(self):
        self.disposed = True


def test_failed_captured_response_validation_cleans_temp_file(
    monkeypatch,
    tmp_path,
):
    output_dir = tmp_path / "captured-out"
    parent = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    monkeypatch.setattr(
        "aletheia_nexus.acquire.access.browser_route.finalize_browser_resource",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("validation failed")),
    )

    attempt = _browser_response_to_file_attempt(
        _Response(_pdf_bytes()),
        parent=parent,
        source_page_url=parent.url,
        output_dir=output_dir,
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert attempt.result is None
    assert attempt.error == "RuntimeError"
    assert list(output_dir.glob(".an-browser-*.part")) == []


def test_failed_context_request_validation_cleans_temp_file(
    monkeypatch,
    tmp_path,
):
    output_dir = tmp_path / "request-out"
    candidate = FullTextCandidate(
        doi="10.1000/captured-response",
        url="https://cdn.example/article.pdf",
        provenance=(),
        url_type=CandidateUrlType.PDF,
    )
    response = _PdfRequestResponse(_pdf_bytes())
    context = _RequestContext([response])

    monkeypatch.setattr(
        "aletheia_nexus.acquire.access.browser_route.finalize_browser_resource",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("validation failed")),
    )

    attempt, challenge = _request_pdf_candidate(
        context,
        candidate=candidate,
        source_page_url="https://publisher.example/article?ticket=secret",
        output_dir=output_dir,
        expected_title="Captured Browser Response",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert challenge is None
    assert attempt.result is None
    assert attempt.error == "RuntimeError"
    assert response.disposed is True
    assert list(output_dir.glob(".an-browser-*.part")) == []


def test_captured_response_honors_content_length_before_body(tmp_path):
    class OversizedResponse:
        url = "https://cdn.example/article.pdf"
        status = 200
        headers = {
            "content-type": "application/pdf",
            "content-length": "999999",
        }

        def body(self):
            raise AssertionError("oversized body must not be read")

    parent = FullTextCandidate(
        doi="10.1000/oversized-response",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    attempt = _browser_response_to_file_attempt(
        OversizedResponse(),
        parent=parent,
        source_page_url=parent.url,
        output_dir=tmp_path,
        expected_title=None,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            max_bytes=1024,
        ),
    )

    assert attempt.result is None
    assert "exceeds max_bytes" in attempt.error


def test_real_context_without_page_stays_inactive_and_exposes_behavior_flag():
    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        _is_attachment_download_response,
    )

    fake_real_context = SimpleNamespace(
        _impl_obj=object(),
        browser=SimpleNamespace(
            new_browser_cdp_session=lambda: pytest.fail(
                "Must not send Browser.setDownloadBehavior when page is None"
            )
        ),
    )
    capture = _CdpDownloadCapture(fake_real_context, ".")
    assert capture.active is False
    assert capture.staging_dir is None
    assert capture.uses_browser_download_behavior is False
    assert capture.supports_native_viewer_save is False
    capture.close()

    # Attachment vs inline MIME classification checks.
    assert _is_attachment_download_response(
        {
            "responseStatusCode": 200,
            "resourceType": "Document",
            "responseHeaders": [
                {"name": "Content-Type", "value": "application/pdf"},
                {
                    "name": "Content-Disposition",
                    "value": 'attachment; filename="a.pdf"',
                },
            ],
        }
    )
    assert not _is_attachment_download_response(
        {
            "responseStatusCode": 200,
            "resourceType": "Document",
            "responseHeaders": [
                {"name": "Content-Type", "value": "application/pdf"},
                {"name": "Content-Disposition", "value": 'inline; filename="a.pdf"'},
            ],
        }
    )
    assert not _is_attachment_download_response(
        {
            "responseStatusCode": 200,
            "resourceType": "Fetch",
            "responseHeaders": [
                {"name": "Content-Type", "value": "application/octet-stream"},
                {
                    "name": "Content-Disposition",
                    "value": 'attachment; filename="a.bin"',
                },
            ],
        }
    )


def test_supports_playwright_page_downloads_distinguishes_managed_and_shared_cdp():
    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        _supports_playwright_page_downloads,
    )

    def _ctx(ctx_opts, browser_opts):
        return SimpleNamespace(
            _impl_obj=SimpleNamespace(
                _options=ctx_opts,
                _browser=SimpleNamespace(_options=browser_opts),
            )
        )

    assert _supports_playwright_page_downloads(
        _ctx({"acceptDownloads": "accept", "selectorEngines": []}, {"headless": True}),
        is_incognito=True,
    )
    assert _supports_playwright_page_downloads(
        _ctx({"acceptDownloads": "accept", "selectorEngines": []}, {"headless": True}),
        is_incognito=False,
    )
    assert _supports_playwright_page_downloads(
        _ctx({"acceptDownloads": "accept", "selectorEngines": []}, {}),
        is_incognito=True,
    )
    assert not _supports_playwright_page_downloads(
        _ctx({"acceptDownloads": "deny", "selectorEngines": []}, {"headless": True}),
        is_incognito=True,
    )
    # Preexisting default context attached over connect_over_cdp has no launch options
    # even when Playwright injects selectorEngines; native save remains unavailable.
    assert not _supports_playwright_page_downloads(
        _ctx({"noDefaultViewport": True, "acceptDownloads": "accept"}, {}),
        is_incognito=False,
    )
    attached = _ctx(
        {"noDefaultViewport": True, "acceptDownloads": "accept", "selectorEngines": []},
        {"tracesDir": "client-default-traces"},
    )
    assert not _supports_playwright_page_downloads(attached, is_incognito=False)
    assert _supports_playwright_page_downloads(attached, is_incognito=True)
    attached._impl_obj._browser._options = {}
    assert not _supports_playwright_page_downloads(attached, is_incognito=False)
    assert _supports_playwright_page_downloads(
        _ctx({"acceptDownloads": "accept"}, {"executable_path": "owned-chrome.exe"}),
        is_incognito=False,
    )
    assert not _supports_playwright_page_downloads(SimpleNamespace(), is_incognito=True)


def test_fetch_paused_never_falls_back_to_whole_body_and_bounds_reads_and_timeout(
    tmp_path,
):
    import base64

    def _make_capture(send_fn, *, max_bytes=16, timeout=None):
        fetch_session = SimpleNamespace(
            send=send_fn,
            on=lambda *a: None,
            remove_listener=lambda *a: None,
            detach=lambda: None,
        )
        page = SimpleNamespace(on=lambda *a: None, remove_listener=lambda *a: None)
        ctx = SimpleNamespace(
            _impl_obj=object(),
            new_cdp_session=lambda _p: fetch_session,
            browser=None,
        )
        return _CdpDownloadCapture(
            ctx, tmp_path / "cap", page=page, max_bytes=max_bytes, timeout=timeout
        )

    event = {
        "requestId": "req-1",
        "resourceType": "Document",
        "responseStatusCode": 200,
        "request": {"url": "https://publisher.example/unknown-size.bin"},
        "responseHeaders": [
            {"name": "Content-Type", "value": "application/octet-stream"},
            {"name": "Content-Disposition", "value": 'attachment; filename="a.bin"'},
        ],
    }

    # 1. Stream API failure must NEVER call Fetch.getResponseBody.
    calls_fail: list[tuple[str, dict | None]] = []

    def send_stream_fails(method, params=None):
        calls_fail.append((method, params))
        if method == "Fetch.takeResponseBodyAsStream":
            raise RuntimeError("stream api unavailable")
        if method == "Fetch.getResponseBody":
            pytest.fail("Fetch.getResponseBody whole-body fallback must never run")
        return {}

    cap1 = _make_capture(send_stream_fails, max_bytes=16)
    try:
        cap1._on_fetch_paused(event)
        assert not any(m == "Fetch.getResponseBody" for m, _ in calls_fail)
        assert any(m == "Fetch.failRequest" for m, _ in calls_fail)
        assert cap1.too_large_detected is False
        assert cap1.staging_dir is not None and list(cap1.staging_dir.iterdir()) == []
    finally:
        cap1.close()

    # 2. Unknown-size stream caps IO.read size to max_bytes + 1 and stops immediately.
    read_sizes: list[int] = []
    closed_handles: list[str] = []

    def send_oversized_stream(method, params=None):
        if method == "Fetch.takeResponseBodyAsStream":
            return {"stream": "stream-1"}
        if method == "IO.read":
            size = int(params["size"])
            read_sizes.append(size)
            return {
                "data": base64.b64encode(b"x" * size).decode("ascii"),
                "base64Encoded": True,
                "eof": False,
            }
        if method == "IO.close":
            closed_handles.append(params["handle"])
        return {}

    cap2 = _make_capture(send_oversized_stream, max_bytes=16)
    try:
        cap2._on_fetch_paused(event)
        assert read_sizes == [17]
        assert closed_handles == ["stream-1"]
        assert cap2.too_large_detected is True
        assert cap2.staging_dir is not None and list(cap2.staging_dir.iterdir()) == []
    finally:
        cap2.close()

    # 3. IO.read TimeoutError cancels cleanly, closes stream, and uses TimedOut.
    fail_reasons: list[str] = []
    timed_out_closed: list[str] = []

    def send_timeout_stream(method, params=None):
        if method == "Fetch.takeResponseBodyAsStream":
            return {"stream": "stream-2"}
        if method == "IO.read":
            raise TimeoutError("Browser observation exceeded its read deadline")
        if method == "IO.close":
            timed_out_closed.append(params["handle"])
        if method == "Fetch.failRequest":
            fail_reasons.append(params.get("errorReason"))
        return {}

    cap3 = _make_capture(send_timeout_stream, max_bytes=1024, timeout=0.2)
    try:
        cap3._on_fetch_paused(event)
        assert timed_out_closed == ["stream-2"]
        assert fail_reasons == ["TimedOut"]
        assert cap3.staging_dir is not None and list(cap3.staging_dir.iterdir()) == []
    finally:
        cap3.close()


@pytest.mark.browser_live
def test_real_chromium_native_pdf_viewer_save_works_in_isolated_and_persistent_contexts(
    tmp_path,
):
    import hashlib
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    from aletheia_nexus.acquire.access.browser_engine import viewer
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        resolve_managed_browser_launch,
    )

    repo_root = Path(__file__).resolve().parents[3]
    pdf_bytes = (repo_root / "benchmarks/v07_fixtures/native_article.pdf").read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'inline; filename="article.pdf"')
            self.send_header("Content-Length", str(len(pdf_bytes)))
            self.end_headers()
            self.wfile.write(pdf_bytes)

        def log_message(self, *_):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/article.pdf"

    try:
        with sync_playwright() as p:
            launch_kwargs, selection_meta = resolve_managed_browser_launch(
                p.chromium, headless=True
            )
            assert selection_meta["pdf_viewer_capable"] is True, selection_meta
            browser = p.chromium.launch(**launch_kwargs)
            try:
                # 1. Isolated accept_downloads=True context saves exact PDF bytes.
                ctx = browser.new_context(accept_downloads=True)
                try:
                    page = ctx.new_page()
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=5000)
                    except Exception:
                        pass
                    page.wait_for_timeout(400)
                    diags: list[str] = []
                    saved = viewer.trigger_pdf_viewer_save(
                        ctx,
                        page,
                        doi="10.5555/an.v07.native",
                        output_dir=tmp_path / "isolated-ok",
                        expected_title="A Self-Authored Study of Traceable Parsing",
                        timeout=3,
                        max_bytes=1024 * 1024,
                        diagnostics=diags,
                    )
                    assert saved is not None, diags
                    saved_path, staging_dir = saved
                    assert saved_path.read_bytes() == pdf_bytes
                    assert (
                        hashlib.sha256(saved_path.read_bytes()).hexdigest() == pdf_sha
                    )
                    assert staging_dir.exists()

                    # Oversized cap reports NativePdfViewerDownloadSizeLimit cleanly.
                    small_diags: list[str] = []
                    rejected = viewer.trigger_pdf_viewer_save(
                        ctx,
                        page,
                        doi="10.5555/an.v07.native",
                        output_dir=tmp_path / "isolated-small",
                        expected_title="A Self-Authored Study of Traceable Parsing",
                        timeout=3,
                        max_bytes=64,
                        diagnostics=small_diags,
                    )
                    assert rejected is None
                    assert small_diags == ["NativePdfViewerDownloadSizeLimit"]
                finally:
                    ctx.close()

                # 2. accept_downloads=False context reports unavailable without saving.
                denied_ctx = browser.new_context(accept_downloads=False)
                try:
                    denied_page = denied_ctx.new_page()
                    try:
                        denied_page.goto(
                            url, wait_until="domcontentloaded", timeout=5000
                        )
                    except Exception:
                        pass
                    denied_page.wait_for_timeout(300)
                    denied_diags: list[str] = []
                    assert (
                        viewer.trigger_pdf_viewer_save(
                            denied_ctx,
                            denied_page,
                            doi="10.5555/an.v07.native",
                            output_dir=tmp_path / "denied",
                            expected_title=None,
                            timeout=2,
                            max_bytes=1024 * 1024,
                            diagnostics=denied_diags,
                        )
                        is None
                    )
                    assert denied_diags == ["NativePdfViewerCaptureUnavailable"]
                finally:
                    denied_ctx.close()
            finally:
                browser.close()

            # 3. Managed persistent context (accept_downloads=True) also saves exact bytes.
            pers = p.chromium.launch_persistent_context(
                tmp_path / "persistent-profile",
                accept_downloads=True,
                **launch_kwargs,
            )
            try:
                pers_page = pers.new_page()
                try:
                    pers_page.goto(url, wait_until="domcontentloaded", timeout=5000)
                except Exception:
                    pass
                pers_page.wait_for_timeout(400)
                pers_diags: list[str] = []
                pers_saved = viewer.trigger_pdf_viewer_save(
                    pers,
                    pers_page,
                    doi="10.5555/an.v07.native",
                    output_dir=tmp_path / "persistent-ok",
                    expected_title="A Self-Authored Study of Traceable Parsing",
                    timeout=3,
                    max_bytes=1024 * 1024,
                    diagnostics=pers_diags,
                )
                assert pers_saved is not None, pers_diags
                assert pers_saved[0].read_bytes() == pdf_bytes
            finally:
                pers.close()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.browser_live
def test_real_chromium_download_isolation_preserves_user_dir_and_captures_owned_page(
    tmp_path,
):
    import socket
    import subprocess
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    from aletheia_nexus.acquire.access.browser_engine import viewer
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        fixed_portable_browser,
    )
    from aletheia_nexus.cli import _cdp_ready

    user_payload = b"USER_ORDINARY_DOWNLOAD_BYTES"
    owned_payload = b"%PDF-1.4\nOWNED_ATTACHMENT_BYTES"
    oversized_payload = b"%PDF-1.4\n" + (b"X" * 2048)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/user/"):
                name = self.path.rsplit("/", 1)[-1]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{name}"'
                )
                self.send_header("Content-Length", str(len(user_payload)))
                self.end_headers()
                self.wfile.write(user_payload)
            elif self.path == "/owned.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="owned-leaked.pdf"'
                )
                self.send_header("Content-Length", str(len(owned_payload)))
                self.end_headers()
                self.wfile.write(owned_payload)
            elif self.path == "/oversized.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="oversized.pdf"'
                )
                self.send_header("Content-Length", str(len(oversized_payload)))
                self.end_headers()
                self.wfile.write(oversized_payload)
            else:
                body = b"<title>Inline HTML</title><p>ok</p>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *_):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    executable = fixed_portable_browser()
    if executable is None:
        with sync_playwright() as p:
            executable = Path(p.chromium.executable_path)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            str(executable),
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={tmp_path / 'cdp-profile'}",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-proxy-server",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def expect_user_download(pg, url):
        with pg.expect_download(timeout=5000) as ev:
            try:
                pg.goto(url, timeout=5000)
            except Exception:
                pass
        item = ev.value
        try:
            item.path()
        except Exception:
            pass
        pg.wait_for_timeout(100)
        return item

    try:
        deadline = time.monotonic() + 15
        while not _cdp_ready(endpoint):
            if time.monotonic() > deadline:
                raise RuntimeError("Isolated Chromium CDP failed to start")
            time.sleep(0.1)

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(endpoint)
            context = browser.contexts[0]
            user_page = context.pages[0]
            user_dir = tmp_path / "user-dir"
            user_dir.mkdir()
            orig_cdp = browser.new_browser_cdp_session()
            orig_cdp.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allow",
                    "downloadPath": str(user_dir),
                    "eventsEnabled": True,
                },
            )
            expect_user_download(user_page, base + "/user/before.bin")
            assert (user_dir / "before.bin").read_bytes() == user_payload

            # 1. page=None capture never alters user_dir before, during, or after close.
            idle = _CdpDownloadCapture(context, tmp_path / "idle-cap")
            assert idle.active is False
            assert idle.staging_dir is None
            assert idle.uses_browser_download_behavior is False
            idle.close()
            expect_user_download(user_page, base + "/user/after-idle.bin")
            assert (user_dir / "after-idle.bin").read_bytes() == user_payload

            # 2. page=owned_page captures owned attachment without leaking to user_dir,
            # passes inline HTML through, enforces max_bytes, and preserves user_dir!
            owned_page = context.new_page()
            cap = _CdpDownloadCapture(
                context, tmp_path / "owned-cap", page=owned_page, max_bytes=512
            )
            assert cap.active is True
            assert cap.uses_browser_download_behavior is False
            try:
                assert owned_page.goto(base + "/inline").status == 200
                assert owned_page.title() == "Inline HTML"
                try:
                    owned_page.goto(base + "/owned.pdf")
                except Exception:
                    pass
                saved = cap.wait(owned_page, 2)
                assert saved is not None
                assert saved[0].read_bytes() == owned_payload
                assert not (user_dir / "owned-leaked.pdf").exists()

                # Oversized attachment is canceled and never leaks.
                try:
                    owned_page.goto(base + "/oversized.pdf")
                except Exception:
                    pass
                assert cap.too_large_detected is True
                assert not (user_dir / "oversized.pdf").exists()

                # Unrelated user tab still writes to user_dir during & after per-page capture!
                expect_user_download(user_page, base + "/user/during-owned.bin")
                assert (user_dir / "during-owned.bin").read_bytes() == user_payload

                # Native PDF viewer save returns unavailable without clicking Save on shared context.
                diags = []
                assert (
                    viewer.trigger_pdf_viewer_save(
                        context,
                        owned_page,
                        doi="10.1000/test",
                        output_dir=tmp_path / "viewer-out",
                        expected_title=None,
                        timeout=1,
                        max_bytes=512,
                        diagnostics=diags,
                    )
                    is None
                )
                assert diags == ["NativePdfViewerCaptureUnavailable"]
            finally:
                cap.close()
                owned_page.close()

            expect_user_download(user_page, base + "/user/after-owned.bin")
            assert (user_dir / "after-owned.bin").read_bytes() == user_payload
            assert sorted(f.name for f in user_dir.iterdir()) == [
                "after-idle.bin",
                "after-owned.bin",
                "before.bin",
                "during-owned.bin",
            ]
            orig_cdp.detach()

            # 3. Managed browser.new_context(accept_downloads=True) preserves accept_downloads.
            ctx2 = browser.new_context(accept_downloads=True)
            try:
                p2 = ctx2.new_page()
                dl_before = expect_user_download(p2, base + "/user/ctx2-before.bin")
                assert Path(dl_before.path()).read_bytes() == user_payload
                cap2 = _CdpDownloadCapture(ctx2, tmp_path / "ctx2-cap")
                assert cap2.active is False
                cap2.close()
                dl_after = expect_user_download(p2, base + "/user/ctx2-after.bin")
                assert Path(dl_after.path()).read_bytes() == user_payload
            finally:
                ctx2.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        srv.shutdown()
        srv.server_close()


def test_normal_mode_fetch_paused_captures_inline_pdf_and_fulfills_without_set_download_behavior(
    tmp_path,
):
    import base64
    import hashlib

    pdf_bytes = _pdf_bytes()
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    sent_calls: list[tuple[str, dict | None]] = []

    def send_fn(method, params=None):
        sent_calls.append((method, params))
        if method == "Browser.setDownloadBehavior":
            pytest.fail("Must never call Browser.setDownloadBehavior in normal mode")
        if method == "Fetch.getResponseBody":
            pytest.fail("Must never call Fetch.getResponseBody inside Fetch handler")
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "owned-frame"}}}
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"browserContextId": "default-ctx"}}
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": ["incognito-only"]}
        if method == "Fetch.takeResponseBodyAsStream":
            return {"stream": "inline-stream-1"}
        if method == "IO.read":
            return {
                "data": base64.b64encode(pdf_bytes).decode("ascii"),
                "base64Encoded": True,
                "eof": True,
            }
        return {}

    fetch_session = SimpleNamespace(
        send=send_fn,
        on=lambda *a: None,
        remove_listener=lambda *a: None,
        detach=lambda: None,
    )
    page = SimpleNamespace(
        url="https://publisher.example/article.pdf",
        on=lambda *a: None,
        remove_listener=lambda *a: None,
        wait_for_timeout=lambda *a: None,
    )
    ctx = SimpleNamespace(
        _impl_obj=SimpleNamespace(
            _options={"noDefaultViewport": True},
            _browser=SimpleNamespace(_options={}),
        ),
        new_cdp_session=lambda _p: fetch_session,
        browser=SimpleNamespace(new_browser_cdp_session=lambda: fetch_session),
    )

    cap = _CdpDownloadCapture(ctx, tmp_path / "cap", page=page, max_bytes=1024 * 1024)
    try:
        assert cap.supports_native_viewer_save is False
        assert cap.uses_browser_download_behavior is False

        cap._on_fetch_paused(
            {
                "requestId": "req-inline-1",
                "resourceType": "Document",
                "responseStatusCode": 200,
                "frameId": "owned-frame",
                "request": {"url": "https://publisher.example/article.pdf"},
                "responseHeaders": [
                    {"name": "Content-Type", "value": "application/pdf"},
                    {
                        "name": "Content-Disposition",
                        "value": 'inline; filename="article.pdf"',
                    },
                    {"name": "Content-Length", "value": str(len(pdf_bytes))},
                ],
            }
        )
        assert cap.inline_pdf_started is True
        saved = cap.wait_inline_pdf(page, 0.0, expected_frame_ids={"owned-frame"})
        assert saved is not None
        path, url = saved
        assert url == "https://publisher.example/article.pdf"
        assert path.read_bytes() == pdf_bytes
        assert cap.inline_pdf_sha256(path) == expected_sha
        assert any(m == "Fetch.fulfillRequest" for m, _ in sent_calls)
        assert not any(m == "Browser.setDownloadBehavior" for m, _ in sent_calls)
    finally:
        cap.close()


def test_normal_mode_fetch_paused_rejects_oversized_and_non_pdf_inline_responses(
    tmp_path,
):
    import base64

    def _run_inline(body_bytes: bytes, *, max_bytes: int, declared: int | None = None):
        calls: list[tuple[str, dict | None]] = []

        def send_fn(method, params=None):
            calls.append((method, params))
            if method == "Fetch.takeResponseBodyAsStream":
                return {"stream": "s-1"}
            if method == "IO.read":
                return {
                    "data": base64.b64encode(body_bytes).decode("ascii"),
                    "base64Encoded": True,
                    "eof": True,
                }
            return {}

        fetch_session = SimpleNamespace(
            send=send_fn,
            on=lambda *a: None,
            remove_listener=lambda *a: None,
            detach=lambda: None,
        )
        page = SimpleNamespace(
            url="https://publisher.example/article.pdf",
            on=lambda *a: None,
            remove_listener=lambda *a: None,
            wait_for_timeout=lambda *a: None,
        )
        ctx = SimpleNamespace(
            _impl_obj=SimpleNamespace(
                _options={},
                _browser=SimpleNamespace(_options={}),
            ),
            new_cdp_session=lambda _p: fetch_session,
            browser=None,
        )
        cap = _CdpDownloadCapture(ctx, tmp_path / "cap", page=page, max_bytes=max_bytes)
        headers = [{"name": "Content-Type", "value": "application/pdf"}]
        if declared is not None:
            headers.append({"name": "Content-Length", "value": str(declared)})
        try:
            cap._on_fetch_paused(
                {
                    "requestId": "req-1",
                    "resourceType": "Document",
                    "responseStatusCode": 200,
                    "request": {"url": page.url},
                    "responseHeaders": headers,
                }
            )
            return (
                cap.too_large_detected,
                cap.wait_inline_pdf(page, 0.0),
                calls,
            )
        finally:
            cap.close()

    too_large, saved_big, calls_big = _run_inline(
        b"%PDF-1.4\n" + b"X" * 100, max_bytes=32, declared=109
    )
    assert too_large is True
    assert saved_big is None
    assert any(m == "Fetch.failRequest" for m, _ in calls_big)

    too_large_html, saved_html, calls_html = _run_inline(
        b"<html><body>Login required</body></html>", max_bytes=4096
    )
    assert too_large_html is False
    assert saved_html is None
    assert any(m == "Fetch.fulfillRequest" for m, _ in calls_html)


def test_capture_inline_pdf_from_network_validates_pdf_size_and_sha256(tmp_path):
    import base64
    import hashlib

    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        capture_inline_pdf_from_network,
    )

    pdf_bytes = _pdf_bytes()
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    sess = SimpleNamespace(
        send=lambda method, params: (
            {
                "body": base64.b64encode(pdf_bytes).decode("ascii"),
                "base64Encoded": True,
            }
            if method == "Network.getResponseBody"
            else {}
        )
    )
    captured = capture_inline_pdf_from_network(
        sess,
        "req-net-1",
        "https://publisher.example/inline.pdf",
        tmp_path,
        max_bytes=1024 * 1024,
        declared_bytes=len(pdf_bytes),
    )
    assert captured is not None
    dest, staging_dir, url, sha = captured
    assert url == "https://publisher.example/inline.pdf"
    assert sha == expected_sha
    assert dest.read_bytes() == pdf_bytes
    assert staging_dir.exists()

    with pytest.raises(ValueError, match="max_bytes"):
        capture_inline_pdf_from_network(
            sess,
            "req-net-1",
            "https://publisher.example/inline.pdf",
            tmp_path,
            max_bytes=16,
            declared_bytes=None,
        )


def test_cdp_download_capture_track_popups_fallback_captures_owned_popup_only(tmp_path):
    import base64

    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        create_download_capture,
    )

    pdf_bytes = _pdf_bytes()
    detail_page = SimpleNamespace(
        url="https://kns.cnki.net/kcms2/article/abstract?v=1",
        on=lambda *a: None,
        remove_listener=lambda *a: None,
        wait_for_timeout=lambda *a: None,
    )
    unrelated_page = SimpleNamespace(
        url="https://user.example/",
        opener=lambda: None,
        on=lambda *a: None,
        remove_listener=lambda *a: None,
    )
    popup_page = SimpleNamespace(
        url="https://docdown.cnki.net/download",
        opener=lambda: detail_page,
        on=lambda *a: None,
        remove_listener=lambda *a: None,
    )

    ctx_listeners: dict[str, list] = {}
    session_calls: list[tuple[object, str]] = []
    detached_sessions: list[object] = []

    def make_page_session(target_page):
        handlers: dict[str, list] = {}

        def send(method, params=None):
            session_calls.append((target_page, method))
            if method == "Target.getTargetInfo":
                return {
                    "targetInfo": {
                        "targetId": (
                            "tid-detail"
                            if target_page is detail_page
                            else "tid-popup"
                            if target_page is popup_page
                            else "tid-other"
                        )
                    }
                }
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "frame-detail"}}}
            if method == "Fetch.takeResponseBodyAsStream":
                return {"stream": "popup-stream-1"}
            if method == "IO.read":
                return {
                    "data": base64.b64encode(pdf_bytes).decode("ascii"),
                    "base64Encoded": True,
                    "eof": True,
                }
            return {}

        return SimpleNamespace(
            _handlers=handlers,
            on=lambda ev, cb: handlers.setdefault(ev, []).append(cb),
            remove_listener=lambda ev, cb: (
                handlers[ev].remove(cb) if cb in handlers.get(ev, []) else None
            ),
            send=send,
            detach=lambda: detached_sessions.append(target_page),
        )

    context = SimpleNamespace(
        _impl_obj=object(),
        browser=None,
        on=lambda ev, cb: ctx_listeners.setdefault(ev, []).append(cb),
        remove_listener=lambda ev, cb: (
            ctx_listeners[ev].remove(cb) if cb in ctx_listeners.get(ev, []) else None
        ),
        new_cdp_session=make_page_session,
    )
    cap = create_download_capture(
        _CdpDownloadCapture,
        context,
        tmp_path / "cap",
        page=detail_page,
        max_bytes=1024 * 1024,
        track_popups=True,
    )
    popup_cdp_holder: list[object] = []
    orig_new_cdp = context.new_cdp_session

    def tracking_new_cdp(pg):
        sess = orig_new_cdp(pg)
        if pg is popup_page:
            popup_cdp_holder.append(sess)
        return sess

    context.new_cdp_session = tracking_new_cdp
    try:
        for cb in ctx_listeners.get("page", ()):
            cb(unrelated_page)
        assert not any(pg is unrelated_page for pg, _ in session_calls)

        for cb in ctx_listeners.get("page", ()):
            cb(popup_page)
        assert len(popup_cdp_holder) == 1
        popup_sess = popup_cdp_holder[0]
        event = {
            "requestId": "req-popup-1",
            "resourceType": "Document",
            "responseStatusCode": 200,
            "frameId": "frame-popup",
            "request": {"url": "https://docdown.cnki.net/paper.pdf"},
            "responseHeaders": [
                {"name": "Content-Type", "value": "application/pdf"},
                {
                    "name": "Content-Disposition",
                    "value": 'attachment; filename="cnki-paper.pdf"',
                },
            ],
        }
        for cb in popup_sess._handlers.get("Fetch.requestPaused", ()):
            cb(event)

        saved = cap.wait(detail_page, 0.0)
        assert saved is not None
        saved_path, saved_url = saved
        assert saved_url == "https://docdown.cnki.net/paper.pdf"
        assert saved_path.read_bytes() == pdf_bytes
        assert cap.suggested_filename_for(saved_path) == "cnki-paper.pdf"
        assert cap.uses_browser_download_behavior is False
        assert not any(m == "Browser.setDownloadBehavior" for _, m in session_calls)
    finally:
        cap.close()
    assert detail_page in detached_sessions
    assert popup_page in detached_sessions


def test_cdp_download_capture_object_new_without_init_remains_safe(tmp_path):
    from aletheia_nexus.acquire.access.browser_engine.downloads import _NativeTransfer

    url = "https://publisher.example/paper.pdf"
    file_path = tmp_path / "owned"
    file_path.write_bytes(_pdf_bytes())

    cap = object.__new__(_CdpDownloadCapture)
    cap._session = object()
    cap._staging_dir = tmp_path
    cap._transfers = {"owned": _NativeTransfer(url, "completed", file_path)}

    page = SimpleNamespace(wait_for_timeout=lambda *a: None)
    assert cap.active is True
    assert cap.started is True
    assert cap.in_progress is False
    assert cap.tracks_url(url) is True
    assert cap.too_large_detected is False
    assert cap.cancelled_url is None
    saved = cap.wait(page, 0, expected_url=url, expected_guid="owned")
    assert saved is not None and saved[0] == file_path
