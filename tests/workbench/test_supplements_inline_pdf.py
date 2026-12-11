"""Native inline PDFs are files, not evidence of an unfinished download event."""

import base64
from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError
from aletheia_nexus.workbench import supplements_browser as module

DOI = "10.1002/cctc.202201687"
PAGE = "https://chemistry-europe.onlinelibrary.wiley.com/doi/" + DOI
FILE = "https://chemistry-europe.onlinelibrary.wiley.com/action/downloadSupplement?doi=10.1002%2Fcctc.202201687&file=local-supplement.pdf"
PDF = b"%PDF-local-fixture-content"
SHELL = b'<html><embed type="application/pdf" src="about:blank" internalid="local-only"></html>'


def native_fixture(
    monkeypatch,
    *,
    body=PDF,
    declared=None,
    frame="owned",
    root=None,
    finished=True,
    viewer=None,
    mime="application/pdf",
):
    reads, scripts, captures = [], [], []

    class Capture:
        active = True
        staging_dir = None
        _context_params = {}

        def __init__(self, *_):
            self.handlers = {}
            self.session = SimpleNamespace(on=self.handlers.__setitem__)
            captures.append(self)

        def close(self, *, remove_files):
            self.closed = True

    class Page:
        def __init__(self):
            self.main_frame = object()
            self.url, self.closed, self.handlers = FILE, False, {}

        def route(self, *args):
            pass

        def on(self, event, handler):
            self.handlers[event] = handler

        def goto(self, url, **kwargs):
            request = SimpleNamespace(
                url=root or url,
                redirected_from=None,
                frame=self.main_frame if frame == "owned" else object(),
                timing={"responseEnd": 0 if finished else -1},
            )
            if root:
                request = SimpleNamespace(
                    url=url,
                    redirected_from=request,
                    frame=request.frame,
                    timing=request.timing,
                )
            response = SimpleNamespace(
                url=url,
                request=request,
                status=200,
                headers={
                    "content-type": mime + ";charset=UTF-8",
                    "content-length": str(len(body) if declared is None else declared),
                },
                body=lambda: reads.append(True) or body,
            )
            self.handlers["response"](response)
            return response

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

        def wait_for_timeout(self, *_):
            pass

    page = Page()
    context = SimpleNamespace(
        new_page=lambda: page,
        new_cdp_session=lambda _: SimpleNamespace(
            send=lambda method: {"frameTree": {"frame": {"id": "owned-frame"}}},
            on=lambda *_: None,
            detach=lambda: None,
        ),
    )
    session = SimpleNamespace(
        _context=context, config=BrowserAccessConfig(auto_challenge_grace=0)
    )

    from aletheia_nexus.acquire.access.browser_engine import streaming

    viewer_chunks = (
        iter([base64.b64decode(viewer["bodyBase64"]), None])
        if isinstance(viewer, dict) and isinstance(viewer.get("bodyBase64"), str)
        else iter([None])
    )

    def read(target, operation, *args, **kwargs):
        if operation == "body":
            return target.body()
        if operation == "title":
            return ""
        if args[0] == "document.contentType":
            return "application/pdf"
        pytest.fail(f"Unexpected bounded_read call: {operation} {args}")

    def stream_read(target, operation, script, params, **kwargs):
        assert operation == "evaluate"
        if script is streaming._START:
            scripts.append(params)
            if isinstance(viewer, dict) and viewer.get("reason") == "STREAM_SIZE_LIMIT":
                return {"url": FILE, "status": 200, "declaredBytes": 0}
            return viewer
        if script is streaming._CLOSE:
            return None
        assert script is streaming._PULL
        if isinstance(viewer, dict) and viewer.get("reason") == "STREAM_SIZE_LIMIT":
            return {"reason": "SIZE_LIMIT"}
        part = next(viewer_chunks)
        return (
            {"done": True}
            if part is None
            else {"done": False, "bodyBase64": base64.b64encode(part).decode()}
        )

    monkeypatch.setattr(module, "CdpDownloadCapture", Capture)
    monkeypatch.setattr(module, "bounded_read", read)
    monkeypatch.setattr(streaming, "bounded_read", stream_read)
    monkeypatch.setattr(
        module,
        "_resolve_page_challenge",
        lambda *a, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    return (
        module.SupplementBrowserTransport(session, doi=DOI),
        page,
        reads,
        scripts,
        captures,
    )


def fetch(adapter, tmp_path, *, max_bytes=100, timeout=0.1):
    return adapter._native_file(
        FILE,
        source_page=PAGE,
        output_dir=tmp_path,
        max_bytes=max_bytes,
        timeout=timeout,
    )


def test_normal_attachment_metadata_does_not_disable_inline_pdf_capture(
    tmp_path, monkeypatch
):
    adapter, _, reads, _, _ = native_fixture(monkeypatch)
    resource = adapter._native_file(
        FILE,
        source_page=PAGE,
        output_dir=tmp_path,
        max_bytes=100,
        timeout=0.1,
        attachment={"url": FILE, "page": PAGE, "extension": ".pdf"},
    )
    assert resource.local_path.read_bytes() == PDF
    assert reads


@pytest.mark.parametrize("file_id,allowed", [("s001", True), ("s002", False)])
def test_completed_inline_cdn_response_uses_exact_original_file_scope(
    monkeypatch, tmp_path, file_id, allowed
):
    source = "https://journals.plos.org/plosone/article/file?type=supplementary&id=10.1371/journal.pone.fixture.s001"
    target = f"https://corpus-prod.{'a' * 32}.r2.cloudflarestorage.com/10.1371/journal.pone.fixture/1/pone.fixture.{file_id}.pdf"
    adapter, _, _, _, _ = native_fixture(monkeypatch)
    response = SimpleNamespace(
        url=target,
        status=200,
        headers={"content-type": "application/pdf", "content-length": str(len(PDF))},
        body=lambda: PDF,
    )
    options = dict(
        url=source,
        source_page="https://journals.plos.org/plosone/article?id=10.1371/journal.pone.fixture",
        output_dir=tmp_path,
        max_bytes=100,
        deadline=module.time.monotonic() + 3,
        attachment={"url": source},
    )
    if allowed:
        assert (
            adapter._inline_pdf_response(response, **options).local_path.read_bytes()
            == PDF
        )
    else:
        with pytest.raises(
            module.SupplementBrowserError, match="attachment_redirect_host_not_covered"
        ):
            adapter._inline_pdf_response(response, **options)


def test_inline_pdf_response_returns_real_bytes_without_download_event(
    tmp_path, monkeypatch
):
    adapter, page, reads, scripts, captures = native_fixture(monkeypatch)
    resource = fetch(adapter, tmp_path)
    assert resource.local_path.read_bytes() == PDF and resource.http_status == 200
    assert reads == [True] and not scripts
    assert page.closed and captures[0].closed
    assert any(
        d["status"] == "BROWSER_NATIVE_PDF_RESPONSE"
        and d["reason"] == "PDF_BYTES_RECEIVED"
        for d in adapter.diagnostics
    )


@pytest.mark.parametrize("owned", [True, False])
def test_human_wait_finishes_only_for_completed_owned_download(
    tmp_path, monkeypatch, owned
):
    adapter, page, _, _, captures = native_fixture(
        monkeypatch, body=b"<h1>CAPTCHA</h1>", mime="text/html"
    )
    payload = tmp_path / "completed-native.pdf"
    payload.write_bytes(PDF)

    def resolve(target, *, completion_check, return_host, **_):
        assert (
            target is page and return_host == "chemistry-europe.onlinelibrary.wiley.com"
        )
        assert not completion_check()
        capture = captures[0]
        capture.handlers["Browser.downloadWillBegin"](
            {
                "guid": "owned-guid",
                "url": FILE,
                "frameId": "owned-frame" if owned else "another-frame",
            }
        )
        capture.handlers["Browser.downloadProgress"](
            {"guid": "owned-guid", "state": "completed"}
        )
        capture.wait = lambda *_a, **_k: (payload, FILE)
        assert completion_check() is owned
        return (
            ChallengeReport(ChallengeKind.NONE if owned else ChallengeKind.CAPTCHA),
            (),
            True,
        )

    monkeypatch.setattr(module, "_resolve_page_challenge", resolve)
    if owned:
        resource = fetch(adapter, tmp_path)
        assert resource.local_path.read_bytes() == PDF
    else:
        with pytest.raises(module.SupplementBrowserError, match="interaction_required"):
            fetch(adapter, tmp_path)


def test_inline_image_response_is_delivered_without_download_or_pdf_viewer(
    tmp_path, monkeypatch
):
    body = b"\xff\xd8\xff-local-jpeg-fixture"
    adapter, page, reads, scripts, _ = native_fixture(
        monkeypatch, body=body, mime="image/jpeg"
    )
    resource = fetch(adapter, tmp_path)
    assert resource.local_path.read_bytes() == body
    assert resource.content_type.startswith("image/jpeg")
    assert reads == [True] and not scripts and page.closed
    assert any(
        d["status"] == "BROWSER_NATIVE_FILE_RESPONSE" for d in adapter.diagnostics
    )


@pytest.mark.parametrize(
    "case", ["other-frame", "other-root", "html", "no-length", "unfinished"]
)
def test_inline_non_pdf_never_adopts_unowned_html_or_incomplete_responses(
    tmp_path, monkeypatch, case
):
    adapter, page, reads, _, _ = native_fixture(
        monkeypatch,
        body=b"\xff\xd8\xff-local-jpeg-fixture",
        mime="text/html" if case == "html" else "image/jpeg",
        declared=0 if case == "no-length" else None,
        finished=case != "unfinished",
        frame="other" if case == "other-frame" else "owned",
        root=PAGE if case == "other-root" else None,
    )
    with pytest.raises(module.SupplementBrowserError):
        fetch(adapter, tmp_path, timeout=0.001)
    assert not reads and page.closed and not list(tmp_path.iterdir())


@pytest.mark.parametrize("declared,body", [(1000, b"small"), (1, b"large" * 100)])
def test_inline_non_pdf_size_cap_is_checked_before_and_after_read(
    tmp_path, monkeypatch, declared, body
):
    adapter, page, reads, _, _ = native_fixture(
        monkeypatch, body=body, mime="image/jpeg", declared=declared
    )
    with pytest.raises(AcquisitionTooLargeError):
        fetch(adapter, tmp_path, max_bytes=100)
    assert bool(reads) == (declared == 1)
    assert page.closed and not list(tmp_path.iterdir())


@pytest.mark.parametrize("case", ["other-frame", "other-root"])
def test_same_url_from_another_frame_or_unrelated_request_is_never_adopted(
    tmp_path, monkeypatch, case
):
    adapter, page, reads, scripts, _ = native_fixture(
        monkeypatch,
        frame="other" if case == "other-frame" else "owned",
        root="https://chemistry-europe.onlinelibrary.wiley.com/unrelated"
        if case == "other-root"
        else None,
    )
    with pytest.raises(
        module.SupplementBrowserError, match="browser_attachment_delivery_not_completed"
    ):
        fetch(adapter, tmp_path, timeout=0.001)
    assert not reads and not scripts and not list(tmp_path.iterdir()) and page.closed


@pytest.mark.parametrize(
    "body,declared,expected_read", [(PDF, 1000, False), (PDF * 10, 1, True)]
)
def test_inline_pdf_byte_cap_applies_before_and_after_body_read(
    tmp_path, monkeypatch, body, declared, expected_read
):
    adapter, page, reads, _, _ = native_fixture(
        monkeypatch, body=body, declared=declared
    )
    with pytest.raises(AcquisitionTooLargeError):
        fetch(adapter, tmp_path, max_bytes=100)
    assert bool(reads) == expected_read and page.closed and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "declared,body,finished",
    [(len(SHELL), SHELL, True), (0, PDF, True), (len(PDF), PDF, False)],
)
def test_pdf_shell_unknown_length_or_loading_response_uses_bounded_owned_viewer(
    tmp_path, monkeypatch, declared, body, finished
):
    viewer = {
        "url": FILE,
        "status": 200,
        "declaredBytes": len(PDF),
        "contentType": "application/pdf",
        "bodyBase64": base64.b64encode(PDF).decode(),
    }
    adapter, page, reads, scripts, _ = native_fixture(
        monkeypatch, body=body, declared=declared, finished=finished, viewer=viewer
    )
    resource = fetch(adapter, tmp_path)
    assert resource.local_path.read_bytes() == PDF and page.closed
    assert scripts[0]["maxBytes"] == 100
    assert bool(reads) is (declared > 0 and finished)


def test_bounded_viewer_stream_cap_is_not_downgraded_to_an_incomplete_event(
    tmp_path, monkeypatch
):
    adapter, page, _, _, _ = native_fixture(
        monkeypatch, body=SHELL, viewer={"reason": "STREAM_SIZE_LIMIT", "status": 200}
    )
    with pytest.raises(AcquisitionTooLargeError):
        fetch(adapter, tmp_path)
    assert page.closed and not list(tmp_path.iterdir())


def test_bounded_viewer_must_match_the_owned_observed_document_url(
    tmp_path, monkeypatch
):
    adapter, page, _, scripts, _ = native_fixture(monkeypatch)
    page.url = "https://chemistry-europe.onlinelibrary.wiley.com/different-document.pdf"
    assert (
        adapter._inline_pdf_viewer(
            page,
            url=FILE,
            expected_urls={FILE},
            source_page=PAGE,
            output_dir=tmp_path,
            max_bytes=100,
            deadline=module.time.monotonic() + 1,
        )
        is None
    )
    assert not scripts and not list(tmp_path.iterdir())


def test_readable_pdf_response_uses_core_native_save_when_body_is_a_shell(
    tmp_path, monkeypatch
):
    adapter, page, _, scripts, captures = native_fixture(monkeypatch, body=SHELL)
    path = tmp_path / "native-owned.pdf"
    path.write_bytes(PDF)
    calls = []

    def save(context, owner, **options):
        assert owner is page and options["owned_page_only"]
        assert options["native_capture"] is captures[0]
        assert options["owned_frame_ids"] == {"owned-frame"}
        assert callable(options["download_wait"])
        calls.append(True)
        return path, tmp_path

    monkeypatch.setattr(module, "trigger_pdf_viewer_save", save)
    # Positive path assertions should not depend on a 100 ms host scheduling budget.
    resource = fetch(adapter, tmp_path, timeout=5)
    assert resource.local_path.read_bytes() == PDF and page.closed
    assert calls == [True] and not scripts
    assert any(
        d["status"] == "BROWSER_NATIVE_VIEWER_SAVE"
        and d["reason"] == "PDF_BYTES_RECEIVED"
        for d in adapter.diagnostics
    )


@pytest.mark.parametrize("pending", [False, True])
def test_native_save_fallback_only_after_transfer_is_terminal(
    tmp_path, monkeypatch, pending
):
    viewer = {"url": FILE, "status": 200, "bodyBase64": base64.b64encode(PDF).decode()}
    adapter, page, _, scripts, captures = native_fixture(
        monkeypatch, body=SHELL, viewer=viewer
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def advance(milliseconds):
        clock.now += milliseconds / 1000

    page.wait_for_timeout = advance

    def save(context, owner, **options):
        capture = captures[0]
        capture.wait = lambda *args, **kwargs: None
        capture.pending_for = lambda url: pending
        capture.handlers["Browser.downloadWillBegin"](
            {"guid": "owned-empty", "url": FILE, "frameId": "owned-frame"}
        )
        capture.handlers["Browser.downloadProgress"](
            {
                "guid": "owned-empty",
                "state": "inProgress" if pending else "completed",
                "receivedBytes": 0,
            }
        )
        assert options["download_wait"](owner, 1.0) is None
        raise module.NativeViewerDownloadError("OwnedNativeDownloadIncomplete", FILE)

    monkeypatch.setattr(module, "trigger_pdf_viewer_save", save)
    if pending:
        with pytest.raises(
            module.SupplementBrowserError, match="attachment_interaction_required"
        ):
            fetch(adapter, tmp_path, timeout=1)
        assert not scripts and not page.closed
        return
    resource = fetch(adapter, tmp_path, timeout=1)

    assert resource.local_path.read_bytes() == PDF
    assert scripts and page.closed
    assert clock.now < 1


def test_opened_pdf_without_save_capability_is_retained_and_requires_manual_action(
    tmp_path, monkeypatch
):
    adapter, page, reads, _, _ = native_fixture(
        monkeypatch, body=SHELL, viewer={"reason": "HTTP_STATUS", "status": 403}
    )
    monkeypatch.setattr(module, "trigger_pdf_viewer_save", lambda *a, **kw: None)
    with pytest.raises(
        module.SupplementBrowserError, match="attachment_interaction_required"
    ):
        fetch(adapter, tmp_path)
    assert not page.closed and reads == [True] and not list(tmp_path.iterdir())
    diagnostic = adapter.diagnostics[-1]
    assert diagnostic["status"] == "BROWSER_PDF_VIEWER_MANUAL_SAVE_REQUIRED"
    assert diagnostic["page_retained"] and diagnostic["needs_manual_check"]
    assert "尚未取得可验证" in diagnostic["message"]


def test_native_viewer_save_size_failure_is_not_manual_wait_or_success(
    tmp_path, monkeypatch
):
    adapter, page, _, _, _ = native_fixture(monkeypatch, body=SHELL)

    def save(*a, **kw):
        raise module.NativeViewerDownloadError("NativeDownloadSizeLimit", FILE)

    monkeypatch.setattr(module, "trigger_pdf_viewer_save", save)
    with pytest.raises(AcquisitionTooLargeError):
        fetch(adapter, tmp_path)
    assert page.closed and not list(tmp_path.iterdir())
