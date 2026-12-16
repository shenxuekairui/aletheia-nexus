"""Pre-fix regression tests for Turnstile/Cloudflare challenge hygiene & inline PDF capture."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from io import BytesIO
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import browser, browser_route
from aletheia_nexus.acquire.access.browser_engine import downloads, launcher, runtime
from aletheia_nexus.acquire.access.challenge import ChallengeKind, ChallengeReport
from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    BrowserAttemptStatus,
)
from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    DiscoveryProvider,
    FullTextCandidate,
    HostType,
)


def _valid_pdf_bytes(
    *, min_bytes: int = 0, title: str = "AIP Remediation PDF"
) -> bytes:
    buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    meta = {"/Title": title}
    if min_bytes > 0:
        meta["/Subject"] = "P" * min_bytes
    writer.add_metadata(meta)
    writer.write(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Browser selection prefers safe installed Edge/Chrome over Chrome for Testing
# ---------------------------------------------------------------------------


def test_launcher_prefers_safe_installed_edge_or_chrome_over_portable_and_bundled(
    monkeypatch, tmp_path
):
    edge_exe = tmp_path / "msedge.exe"
    chrome_exe = tmp_path / "chrome.exe"
    portable_exe = tmp_path / "portable-cft.exe"
    bundled_exe = tmp_path / "bundled-cft.exe"
    for exe in (edge_exe, chrome_exe, portable_exe, bundled_exe):
        exe.write_bytes(b"MZ")

    monkeypatch.setattr(launcher, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        launcher,
        "installed_browser_candidates",
        lambda: [("msedge", edge_exe), ("chrome", chrome_exe)],
    )
    monkeypatch.setattr(
        runtime,
        "installed_browser_candidates",
        lambda: [("msedge", edge_exe), ("chrome", chrome_exe)],
    )
    monkeypatch.setattr(
        runtime,
        "windows_browser_major",
        lambda p: {edge_exe: 151, chrome_exe: None, portable_exe: 155}.get(p),
    )
    if hasattr(launcher, "windows_browser_major"):
        monkeypatch.setattr(
            launcher,
            "windows_browser_major",
            lambda p: {edge_exe: 151, chrome_exe: None, portable_exe: 155}.get(p),
        )
    monkeypatch.setattr(launcher, "fixed_installed_browser", lambda: None)
    monkeypatch.setattr(launcher, "fixed_portable_browser", lambda: portable_exe)

    selected = launcher._executable(
        SimpleNamespace(executable_path=bundled_exe),
        channel=None,
        executable_path=None,
    )
    assert selected == edge_exe.resolve()

    # Affected major (153 in {152,153,154}) must be skipped in favor of safe Chrome (151)
    monkeypatch.setattr(
        runtime,
        "windows_browser_major",
        lambda p: {edge_exe: 153, chrome_exe: 151, portable_exe: 155}.get(p),
    )
    if hasattr(launcher, "windows_browser_major"):
        monkeypatch.setattr(
            launcher,
            "windows_browser_major",
            lambda p: {edge_exe: 153, chrome_exe: 151, portable_exe: 155}.get(p),
        )
    selected2 = launcher._executable(
        SimpleNamespace(executable_path=bundled_exe),
        channel=None,
        executable_path=None,
    )
    assert selected2 == chrome_exe.resolve()


@pytest.mark.parametrize("provisioned", [False, True])
def test_linux_default_runtime_uses_provisioned_browser_before_unversioned_path(
    monkeypatch, tmp_path, provisioned
):
    installed = tmp_path / "google-chrome"
    portable = tmp_path / "chrome"
    installed.touch()
    if provisioned:
        portable.touch()

    def which(name):
        return str(installed) if name == "google-chrome" else None

    for module in (runtime, launcher):
        monkeypatch.setattr(module, "os", SimpleNamespace(name="posix"))
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(module, "shutil", SimpleNamespace(which=which))
        monkeypatch.setattr(
            module, "fixed_portable_browser", lambda: portable if provisioned else None
        )

    chromium = SimpleNamespace(executable_path=str(tmp_path / "bundled"))
    assert (
        launcher._executable(chromium, channel=None, executable_path=None)
        == (portable if provisioned else installed).resolve()
    )
    assert browser._default_browser_channel() == (None if provisioned else "chrome")
    assert (
        launcher._executable(chromium, channel="chrome", executable_path=None)
        == installed.resolve()
    )
    assert (
        launcher._executable(chromium, channel=None, executable_path=installed)
        == installed.resolve()
    )


def test_default_browser_channel_respects_safe_installed_browser_below_155(
    monkeypatch, tmp_path
):
    edge_exe = tmp_path / "msedge.exe"
    chrome_exe = tmp_path / "chrome.exe"
    edge_exe.write_bytes(b"MZ")

    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        runtime,
        "installed_browser_candidates",
        lambda: [("msedge", edge_exe), ("chrome", chrome_exe)],
    )
    monkeypatch.setattr(
        runtime,
        "windows_browser_major",
        lambda p: 151 if p == edge_exe else None,
    )
    monkeypatch.setattr(browser, "fixed_installed_browser", lambda: None)

    assert browser._default_browser_channel() == "msedge"


# ---------------------------------------------------------------------------
# 2. External CDP _register_controlled_page hygiene, wss:// SSRF, HITL focus
# ---------------------------------------------------------------------------


def test_is_allowed_browser_url_allows_public_wss_and_blocks_private_ws():
    assert (
        browser._is_allowed_browser_url(
            "wss://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/w"
        )
        is True
    )
    assert browser._is_allowed_browser_url("wss://127.0.0.1/socket") is False
    assert browser._is_allowed_browser_url("ws://169.254.169.254/ws") is False
    assert browser._is_allowed_browser_url("wss://lab.local/ws") is False


def test_register_controlled_page_skips_redundant_page_route_with_cdp_and_falls_back(
    tmp_path,
):
    class FakeCdpSession:
        def __init__(self, target_id: str) -> None:
            self.target_id = target_id
            self.sent: list[tuple[str, dict | None]] = []
            self.handlers: dict[str, list] = {}

        def on(self, event: str, cb) -> None:
            self.handlers.setdefault(event, []).append(cb)

        def send(self, method: str, params: dict | None = None):
            self.sent.append((method, params))
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"targetId": self.target_id}}
            if method == "Page.getFrameTree":
                return {
                    "frameTree": {"frame": {"id": self.target_id}, "childFrames": []}
                }
            return {}

        def detach(self) -> None:
            pass

    class FakePage:
        def __init__(self, name: str) -> None:
            self.name = name
            self.url = "https://pubs.aip.org/article"
            self.routes: list[tuple[str, object]] = []
            self.listeners: dict[str, list] = {}

        def is_closed(self) -> bool:
            return False

        def on(self, event: str, cb) -> None:
            self.listeners.setdefault(event, []).append(cb)

        def route(self, pattern: str, cb) -> None:
            self.routes.append((pattern, cb))

    page_with_cdp = FakePage("cdp-ok")
    page_without_cdp = FakePage("no-cdp")

    class FakeContext:
        def __init__(self) -> None:
            self.sessions: dict[int, FakeCdpSession] = {}

        def new_cdp_session(self, page):
            if page is page_without_cdp:
                raise RuntimeError("CDP unsupported on this page")
            sess = FakeCdpSession("target-cdp-1")
            self.sessions[id(page)] = sess
            return sess

    ctx = FakeContext()
    cfg = BrowserAccessConfig(
        profile_name="ext-hygiene",
        profile_root=tmp_path / "profiles",
        launch_mode="normal",
        allow_fake_ip=True,
    )
    session = browser.BrowserSession(cfg)
    session._attached_external = True
    session._context = ctx

    session._register_controlled_page(page_with_cdp)
    assert id(page_with_cdp) in session._page_fetch_sessions
    assert any(m == "Fetch.enable" for m, _ in ctx.sessions[id(page_with_cdp)].sent)
    # Redundant page.route("**/*") must NOT be installed when CDP Fetch is armed
    assert page_with_cdp.routes == []

    # Fallback: when new_cdp_session fails, page.route("**/*") IS installed
    session._register_controlled_page(page_without_cdp)
    assert any(pattern == "**/*" for pattern, _ in page_without_cdp.routes)


def test_resolve_page_challenge_disables_focus_emulation_on_interactive_handoff(
    monkeypatch,
):
    cdp_calls: list[tuple[str, dict | None]] = []

    class FakeCdpSession:
        def send(self, method: str, params: dict | None = None):
            cdp_calls.append((method, params))
            return {}

        def detach(self) -> None:
            pass

    class FakeContext:
        def new_cdp_session(self, _page):
            return FakeCdpSession()

    class FakePage:
        url = "https://pubs.aip.org/aip/adv/article"
        context = FakeContext()

        def is_closed(self) -> bool:
            return False

        def bring_to_front(self) -> None:
            pass

        def title(self) -> str:
            return "Article" if state["cleared"] else "Just a moment..."

        def evaluate(self, *_args, **_kwargs):
            return "Article body" if state["cleared"] else ""

        def wait_for_timeout(self, ms: int) -> None:
            time.sleep(ms / 1000.0)

    page = FakePage()
    state = {"cleared": False}

    def fake_report(_page):
        if state["cleared"]:
            return ChallengeReport(kind=ChallengeKind.NONE)
        return ChallengeReport(
            kind=ChallengeKind.BOT_CHALLENGE,
            evidence=("turnstile",),
        )

    monkeypatch.setattr(browser_route, "_report_for_page", fake_report)
    monkeypatch.setattr(
        browser_route,
        "_page_snapshot",
        lambda p: (
            ("Article", p.url, "Article body", "")
            if state["cleared"]
            else ("Just a moment...", p.url, "Verify", "")
        ),
    )

    callback_observed_calls: list[tuple[str, dict | None]] = []

    def on_interaction(_report, _url: str) -> None:
        callback_observed_calls.extend(cdp_calls)
        state["cleared"] = True

    cfg = BrowserAccessConfig(
        interactive=True,
        interaction_timeout=1.0,
        auto_challenge_grace=0.0,
        poll_interval=0.01,
        interaction_callback=on_interaction,
    )
    final_report, _history, used = browser_route._resolve_page_challenge(
        page, config=cfg
    )
    assert used is True
    assert final_report.kind == ChallengeKind.NONE
    assert (
        "Emulation.setFocusEmulationEnabled",
        {"enabled": False},
    ) in callback_observed_calls


# ---------------------------------------------------------------------------
# 3. CdpDownloadCapture Fetch(Response) scope + off-callback 5 MiB WS capture
# ---------------------------------------------------------------------------


def _make_mock_playwright_page_and_session(target_id: str = "main-target"):
    fetch_calls: list[tuple[str, dict | None]] = []
    fetch_handlers: dict[str, list] = {}

    class MockFetchSession:
        def on(self, event: str, cb) -> None:
            fetch_handlers.setdefault(event, []).append(cb)

        def off(self, event: str, cb) -> None:
            if event in fetch_handlers and cb in fetch_handlers[event]:
                fetch_handlers[event].remove(cb)

        def send(self, method: str, params: dict | None = None):
            fetch_calls.append((method, params))
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": target_id}, "childFrames": []}}
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"targetId": target_id}}
            return {}

        def detach(self) -> None:
            pass

    class MockPage:
        url = "https://pubs.aip.org/aip/adv/article"
        _listeners: dict[str, list] = {}

        def on(self, event: str, cb) -> None:
            self._listeners.setdefault(event, []).append(cb)

        def off(self, event: str, cb) -> None:
            if event in self._listeners and cb in self._listeners[event]:
                self._listeners[event].remove(cb)

        def wait_for_timeout(self, ms: int) -> None:
            time.sleep(ms / 1000.0)

    return MockPage(), MockFetchSession(), fetch_calls, fetch_handlers


def test_cdp_download_capture_fetch_response_patterns_exclude_subframe_and_wildcard(
    tmp_path,
):
    page, fetch_session, fetch_calls, _handlers = (
        _make_mock_playwright_page_and_session()
    )
    ctx = SimpleNamespace(
        _impl_obj=SimpleNamespace(_options={"acceptDownloads": "deny"}),
        pages=[page],
        new_cdp_session=lambda _p: fetch_session,
    )

    cap = downloads.CdpDownloadCapture(ctx, tmp_path, page=page, track_popups=False)
    try:
        enable_calls = [p for m, p in fetch_calls if m == "Fetch.enable"]
        assert enable_calls, "Expected Fetch.enable on fetch session"
        patterns = enable_calls[0].get("patterns") or []
        assert patterns
        resource_types = {pat.get("resourceType") for pat in patterns}
        for pat in patterns:
            if pat.get("requestStage") == "Response":
                assert pat.get("resourceType") in {"Document", "Other"}, (
                    f"Unsafe/unscoped Fetch.enable Response pattern: {pat!r}"
                )
        assert "SubFrame" not in resource_types
        assert {"Document", "Other"}.issubset(resource_types)
    finally:
        cap.close()


def test_cdp_download_capture_ws_session_streams_5mib_inline_pdf_off_callback(
    tmp_path,
):
    pdf_bytes = _valid_pdf_bytes(min_bytes=5 * 1024 * 1024, title="5MiB Inline PDF")
    assert len(pdf_bytes) > 4 * 1024 * 1024
    expected_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    chunk_size = len(pdf_bytes) // 25
    chunks = [
        pdf_bytes[i : i + chunk_size] for i in range(0, len(pdf_bytes), chunk_size)
    ]
    assert len(chunks) >= 25

    pdf_url = (
        "https://pubs.aip.org/aip/adv/article-pdf/doi/10.1063/5.0345451/085043.pdf"
    )
    ws_fetch_enable_patterns: list[list[dict]] = []
    ws_stream_started = threading.Event()
    ws_allow_finish = threading.Event()
    ws_lock = threading.Lock()
    read_idx = {"idx": 0}
    ws_sessions: list[str] = []

    def ws_handler(websocket) -> None:
        while True:
            try:
                raw = websocket.recv()
            except Exception:
                break
            msg = json.loads(raw)
            msg_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}
            sid = msg.get("sessionId")

            if method == "Target.setAutoAttach":
                websocket.send(json.dumps({"id": msg_id, "result": {}}))
            elif method == "Target.attachToTarget":
                new_sid = "ws-main-sid"
                ws_sessions.append(new_sid)
                websocket.send(
                    json.dumps({"id": msg_id, "result": {"sessionId": new_sid}})
                )
                websocket.send(
                    json.dumps(
                        {
                            "method": "Target.attachedToTarget",
                            "params": {
                                "sessionId": new_sid,
                                "targetInfo": {
                                    "targetId": params.get("targetId", "main-target"),
                                    "type": "page",
                                },
                                "waitingForDebugger": False,
                            },
                        }
                    )
                )
            elif method == "Fetch.enable":
                ws_fetch_enable_patterns.append(params.get("patterns") or [])
                websocket.send(json.dumps({"id": msg_id, "result": {}}))
                websocket.send(
                    json.dumps(
                        {
                            "method": "Fetch.requestPaused",
                            "sessionId": sid or "ws-main-sid",
                            "params": {
                                "requestId": "req-inline-5mib",
                                "request": {"url": pdf_url, "method": "GET"},
                                "frameId": "main-target",
                                "resourceType": "Document",
                                "responseStatusCode": 200,
                                "responseHeaders": [
                                    {
                                        "name": "Content-Type",
                                        "value": "application/pdf",
                                    },
                                    {
                                        "name": "Content-Length",
                                        "value": str(len(pdf_bytes)),
                                    },
                                ],
                            },
                        }
                    )
                )
            elif method == "Fetch.takeResponseBodyAsStream":
                websocket.send(
                    json.dumps({"id": msg_id, "result": {"stream": "stream-5mib"}})
                )
            elif method == "IO.read":
                with ws_lock:
                    idx = read_idx["idx"]
                    read_idx["idx"] += 1
                if idx == 1:
                    ws_stream_started.set()
                    ws_allow_finish.wait(timeout=5.0)
                if idx < len(chunks):
                    payload = base64.b64encode(chunks[idx]).decode("ascii")
                    eof = idx == len(chunks) - 1
                    websocket.send(
                        json.dumps(
                            {
                                "id": msg_id,
                                "result": {
                                    "data": payload,
                                    "base64Encoded": True,
                                    "eof": eof,
                                },
                            }
                        )
                    )
                else:
                    websocket.send(
                        json.dumps(
                            {
                                "id": msg_id,
                                "result": {
                                    "data": "",
                                    "base64Encoded": False,
                                    "eof": True,
                                },
                            }
                        )
                    )
            else:
                websocket.send(json.dumps({"id": msg_id, "result": {}}))

    from websockets.sync.server import serve as ws_serve

    with ws_serve(ws_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            page, fetch_session, fetch_calls, _handlers = (
                _make_mock_playwright_page_and_session("main-target")
            )
            ctx = SimpleNamespace(
                _impl_obj=SimpleNamespace(_options={"acceptDownloads": "deny"}),
                _an_cdp_endpoint=f"ws://127.0.0.1:{port}/devtools/browser/test",
                pages=[page],
                new_cdp_session=lambda _p: fetch_session,
            )
            cap = downloads.CdpDownloadCapture(
                ctx,
                tmp_path,
                page=page,
                max_bytes=10 * 1024 * 1024,
                timeout=5.0,
                track_popups=True,
            )
            try:
                # Expect _WsCdpSession to stream the inline PDF off Playwright's callback thread
                assert ws_stream_started.wait(timeout=2.0), (
                    "Expected _WsCdpSession background worker to start inline PDF streaming"
                )
                assert getattr(cap, "inline_pdf_in_progress", None) is True
                assert not any(
                    m in {"Fetch.takeResponseBodyAsStream", "IO.read"}
                    for m, _ in fetch_calls
                )
                for pats in ws_fetch_enable_patterns:
                    for pat in pats:
                        if pat.get("requestStage") == "Response":
                            assert pat.get("resourceType") in {"Document", "Other"}
                            assert pat.get("resourceType") != "SubFrame"

                ws_allow_finish.set()
                saved = cap.wait_inline_pdf(page, timeout=2.0)
                assert saved is not None
                saved_path, saved_url = saved
                assert saved_url == pdf_url
                assert saved_path.stat().st_size == len(pdf_bytes)
                assert cap.inline_pdf_sha256(saved_path) == expected_sha256
                assert getattr(cap, "inline_pdf_in_progress", False) is False
            finally:
                ws_allow_finish.set()
                cap.close()
        finally:
            server.shutdown()


def test_check_verified_delivery_waits_for_inline_pdf_in_progress(
    monkeypatch, tmp_path
):
    pdf_bytes = _valid_pdf_bytes(title="Delayed Inline PDF")
    staging_dir = tmp_path / "_browser-downloads" / "staged"
    staging_dir.mkdir(parents=True)
    staged_pdf = staging_dir / "inline-1.pdf"
    staged_pdf.write_bytes(pdf_bytes)
    pdf_url = (
        "https://pubs.aip.org/aip/adv/article-pdf/doi/10.1063/5.0345451/085043.pdf"
    )

    class StreamingInlineCapture:
        active = True
        started = False
        uses_browser_download_behavior = False
        supports_native_viewer_save = False
        inline_pdf_started = True
        inline_pdf_in_progress = True

        def __init__(self) -> None:
            self.wait_timeouts: list[float] = []

        def wait(self, _page, _timeout, expected_url=None):
            return None

        def wait_inline_pdf(self, _page, timeout: float = 0.0):
            self.wait_timeouts.append(float(timeout))
            if timeout <= 0.0:
                return None
            self.inline_pdf_in_progress = False
            return staged_pdf, pdf_url

        def close(self) -> None:
            pass

    capture = StreamingInlineCapture()

    class FakePage:
        url = "https://pubs.aip.org/aip/adv/article"
        context = SimpleNamespace(pages=[])

        def is_closed(self) -> bool:
            return False

        def on(self, _event: str, _cb) -> None:
            pass

        def off(self, _event: str, _cb) -> None:
            pass

        def bring_to_front(self) -> None:
            pass

        def title(self) -> str:
            return "Just a moment..."

        def evaluate(self, *_args, **_kwargs):
            return ""

        def wait_for_timeout(self, ms: int) -> None:
            time.sleep(ms / 1000.0)

        def goto(self, _url: str, **_kwargs):
            return SimpleNamespace(
                status=200, url=_url, headers={"content-type": "text/html"}
            )

    page = FakePage()
    page.context.pages = [page]

    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda p: ChallengeReport(
            kind=ChallengeKind.BOT_CHALLENGE,
            evidence=("turnstile",),
        ),
    )
    monkeypatch.setattr(
        browser_route,
        "_page_snapshot",
        lambda p: ("Just a moment...", p.url, "Verify you are human", ""),
    )

    cfg = BrowserAccessConfig(
        interactive=True,
        interaction_timeout=0.3,
        auto_challenge_grace=0.0,
        poll_interval=0.05,
        request_timeout=2,
        interaction_callback=lambda _r, _u: None,
    )
    source = FullTextCandidate(
        doi="10.1063/5.0345451",
        url="https://pubs.aip.org/aip/adv/article",
        provenance=(DiscoveryProvider.OPENALEX,),
        host_type=HostType.PUBLISHER,
        url_type=CandidateUrlType.LANDING_PAGE,
        source_name="pubs.aip.org",
    )
    attempt = browser_route.attempt_browser_route(
        page.context,
        page,
        source=source,
        output_dir=tmp_path,
        expected_title="Delayed Inline PDF",
        config=cfg,
        _navigate_source=False,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=capture,
    )
    assert any(t > 0.0 for t in capture.wait_timeouts)
    assert attempt.status == BrowserAttemptStatus.VERIFIED


# ---------------------------------------------------------------------------
# 4. 403 challenge HTML & 307 redirect on .pdf URL rejected by all 3 filters
# ---------------------------------------------------------------------------


def test_pdf_response_filters_reject_403_challenge_html_and_307_redirect(tmp_path):
    pdf_url = "https://pubs.aip.org/aip/adv/article-pdf/doi/10.1063/5.0345451/21122034/085043_1_5.0345451.pdf"
    valid_pdf = _valid_pdf_bytes()

    def make_resp(url: str, status: int, headers: dict[str, str], body: bytes):
        req = SimpleNamespace(timing={"responseEnd": 10}, frame=None)
        return SimpleNamespace(
            url=url,
            status=status,
            headers=headers,
            body=lambda: body,
            request=req,
        )

    cf_403_mitigated = make_resp(
        pdf_url,
        403,
        {"content-type": "text/html; charset=utf-8", "cf-mitigated": "challenge"},
        b"<html>Just a moment...</html>",
    )
    cf_403_plain = make_resp(
        pdf_url,
        403,
        {"content-type": "text/html; charset=utf-8"},
        b"<html>Access denied</html>",
    )
    cf_200_mitigated = make_resp(
        pdf_url,
        200,
        {"content-type": "text/html; charset=utf-8", "cf-mitigated": "challenge"},
        b"<html>Just a moment...</html>",
    )
    redirect_307 = make_resp(
        pdf_url,
        307,
        {
            "content-type": "text/html",
            "location": "https://watermark02.silverchair.com/x.pdf",
        },
        b"",
    )
    ok_pdf = make_resp(
        pdf_url,
        200,
        {"content-type": "application/pdf"},
        valid_pdf,
    )
    ok_octet_pdf = make_resp(
        pdf_url,
        200,
        {"content-type": "application/octet-stream"},
        valid_pdf,
    )

    # Filter 1: browser_route._response_is_pdf_candidate
    assert browser_route._response_is_pdf_candidate(cf_403_mitigated) is False
    assert browser_route._response_is_pdf_candidate(cf_403_plain) is False
    assert browser_route._response_is_pdf_candidate(cf_200_mitigated) is False
    assert browser_route._response_is_pdf_candidate(redirect_307) is False
    assert browser_route._response_is_pdf_candidate(ok_pdf) is True
    assert browser_route._response_is_pdf_candidate(ok_octet_pdf) is True

    # Filter 2: BrowserSession._register_controlled_page -> on_page_response
    class FakeExtPage:
        url = "https://pubs.aip.org/"

        def __init__(self) -> None:
            self.handlers: dict[str, list] = {}

        def is_closed(self) -> bool:
            return False

        def on(self, event: str, cb) -> None:
            self.handlers.setdefault(event, []).append(cb)

        def route(self, _pattern: str, _cb) -> None:
            pass

    ext_page = FakeExtPage()
    session = browser.BrowserSession(
        BrowserAccessConfig(
            profile_name="filter-check",
            profile_root=tmp_path / "profiles",
            launch_mode="normal",
        )
    )
    session._attached_external = True
    session._context = SimpleNamespace()
    session._register_controlled_page(ext_page)
    on_page_response = ext_page.handlers["response"][0]

    for bad in (cf_403_mitigated, cf_403_plain, cf_200_mitigated, redirect_307):
        on_page_response(bad)
    assert session._pdf_responses == []

    on_page_response(ok_pdf)
    on_page_response(ok_octet_pdf)
    assert len(session._pdf_responses) == 2

    # Filter 3: browser._install_context_event_capture -> on_response
    class FakeEventContext:
        pages = ()

        def __init__(self) -> None:
            self.handlers: dict[str, list] = {}

        def on(self, event: str, cb) -> None:
            self.handlers.setdefault(event, []).append(cb)

    ev_ctx = FakeEventContext()
    captured_pdfs: list[object] = []
    browser._install_context_event_capture(
        ev_ctx,
        pdf_responses=captured_pdfs,
        downloads=[],
        snapshot_pdf_responses=True,
        max_bytes=10 * 1024 * 1024,
    )
    on_ctx_response = ev_ctx.handlers["response"][0]

    for bad in (cf_403_mitigated, cf_403_plain, cf_200_mitigated, redirect_307):
        on_ctx_response(bad)
    assert captured_pdfs == []

    on_ctx_response(ok_pdf)
    on_ctx_response(ok_octet_pdf)
    assert len(captured_pdfs) == 2


@pytest.mark.parametrize("allow_popups", [True, False])
def test_ws_fetch_worker_handles_attached_event_before_attach_reply(
    tmp_path, allow_popups
):
    """Edge emits Target.attachedToTarget before Target.attachToTarget RPC reply."""
    detached_sids: list[str | None] = []
    fetch_enabled_sids: list[str | None] = []
    fetch_ready = threading.Event()

    def ws_handler(websocket) -> None:
        while True:
            try:
                raw = websocket.recv()
            except Exception:
                break
            msg = json.loads(raw)
            msg_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}
            sid = msg.get("sessionId")

            if method == "Target.attachToTarget":
                new_sid = "ws-main-sid"
                # Edge protocol order: emit Target.attachedToTarget BEFORE the attach RPC reply.
                websocket.send(
                    json.dumps(
                        {
                            "method": "Target.attachedToTarget",
                            "params": {
                                "sessionId": new_sid,
                                "targetInfo": {
                                    "targetId": params.get("targetId", "main-target-1"),
                                    "type": "page",
                                },
                                "waitingForDebugger": False,
                            },
                        }
                    )
                )
                time.sleep(0.02)
                websocket.send(
                    json.dumps({"id": msg_id, "result": {"sessionId": new_sid}})
                )
            elif method == "Target.detachFromTarget":
                detached_sids.append(params.get("sessionId"))
                websocket.send(json.dumps({"id": msg_id, "result": {}}))
            elif method == "Target.setAutoAttach" and not allow_popups:
                websocket.send(json.dumps({"id": msg_id, "error": {"code": -1}}))
            elif method == "Fetch.enable":
                fetch_enabled_sids.append(sid)
                websocket.send(json.dumps({"id": msg_id, "result": {}}))
                fetch_ready.set()
            else:
                websocket.send(json.dumps({"id": msg_id, "result": {}}))

    from websockets.sync.server import serve as ws_serve

    with ws_serve(ws_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            page, fetch_session, fetch_calls, _handlers = (
                _make_mock_playwright_page_and_session("main-target-1")
            )
            ctx = SimpleNamespace(
                _impl_obj=SimpleNamespace(_options={"acceptDownloads": "deny"}),
                _an_cdp_endpoint=f"ws://127.0.0.1:{port}/devtools/browser/test",
                pages=[page],
                new_cdp_session=lambda _p: fetch_session,
            )
            cap = downloads.CdpDownloadCapture(
                ctx,
                tmp_path,
                page=page,
                max_bytes=10 * 1024 * 1024,
                timeout=5.0,
                track_popups=True,
            )
            try:
                assert fetch_ready.wait(timeout=2.0)
                assert cap._popup_watcher_close is not None
                assert cap.popup_capture_ready is allow_popups
                assert "ws-main-sid" in fetch_enabled_sids
                assert "ws-main-sid" not in detached_sids
                assert not any(m == "Fetch.enable" for m, _ in fetch_calls)
            finally:
                cap.close()
        finally:
            server.shutdown()


def test_attempt_browser_route_failure_and_response_normalizes_chrome_error_url(
    monkeypatch, tmp_path
):
    article_url = "https://pubs.aip.org/aip/adv/article/10.1063/5.0345451"
    pdf_url = (
        "https://pubs.aip.org/aip/adv/article-pdf/doi/10.1063/5.0345451/085043.pdf"
    )
    referrer_url = "https://pubs.aip.org/aip/adv/issue/1"
    source = FullTextCandidate(
        doi="10.1063/5.0345451",
        url=article_url,
        provenance=(DiscoveryProvider.OPENALEX,),
        host_type=HostType.PUBLISHER,
        url_type=CandidateUrlType.LANDING_PAGE,
        source_name="pubs.aip.org",
    )

    class FailingGotoPage:
        def __init__(self) -> None:
            self.url = article_url
            self.context = SimpleNamespace(pages=[self])
            self._listeners: dict[str, list] = {}

        def is_closed(self) -> bool:
            return False

        def on(self, event: str, cb) -> None:
            self._listeners.setdefault(event, []).append(cb)

        def off(self, event: str, cb) -> None:
            if event in self._listeners and cb in self._listeners[event]:
                self._listeners[event].remove(cb)

        def wait_for_timeout(self, _ms: int) -> None:
            pass

        def goto(self, _url: str, **_kwargs):
            self.url = "chrome-error://chromewebdata/"
            raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")

    class FailingCapture:
        active = True
        started = True
        uses_browser_download_behavior = False
        supports_native_viewer_save = False
        too_large_detected = False

        def wait(self, _page, _timeout, expected_url=None):
            return None

        def close(self) -> None:
            pass

    cfg = BrowserAccessConfig(
        interactive=False,
        navigation_timeout=2,
        request_timeout=2,
    )

    # 1. Navigation failure after Fetch.failRequest(BlockedByClient) leaves page.url
    # at chrome-error://chromewebdata/; finish_route must normalize final_url.
    goto_page = FailingGotoPage()
    attempt_with_ref = browser_route.attempt_browser_route(
        goto_page.context,
        goto_page,
        source=source,
        output_dir=tmp_path / "nav_ref",
        expected_title="AIP Error Guard",
        config=cfg,
        _navigate_source=True,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=FailingCapture(),
        _navigation_referrer=referrer_url,
    )
    assert attempt_with_ref.status == BrowserAttemptStatus.NAVIGATION_ERROR
    assert attempt_with_ref.final_url == referrer_url
    assert not str(attempt_with_ref.final_url or "").startswith("chrome-error://")

    goto_page_no_ref = FailingGotoPage()
    attempt_without_ref = browser_route.attempt_browser_route(
        goto_page_no_ref.context,
        goto_page_no_ref,
        source=source,
        output_dir=tmp_path / "nav_noref",
        expected_title="AIP Error Guard",
        config=cfg,
        _navigate_source=True,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=FailingCapture(),
    )
    assert attempt_without_ref.status == BrowserAttemptStatus.NAVIGATION_ERROR
    assert attempt_without_ref.final_url == article_url
    assert not str(attempt_without_ref.final_url or "").startswith("chrome-error://")

    # 2. Post-click failure path where page.url becomes chrome-error://chromewebdata/
    # and pending_browser_responses() feeds _browser_response_to_file_attempt (~line 4441).
    class PostClickErrorPage:
        def __init__(self) -> None:
            self.url = article_url
            self.context = SimpleNamespace(pages=[self])
            self._listeners: dict[str, list] = {}

        def is_closed(self) -> bool:
            return False

        def on(self, event: str, cb) -> None:
            self._listeners.setdefault(event, []).append(cb)

        def off(self, event: str, cb) -> None:
            if event in self._listeners and cb in self._listeners[event]:
                self._listeners[event].remove(cb)

        def wait_for_timeout(self, _ms: int) -> None:
            pass

        def content(self) -> str:
            return (
                "<html><head>"
                '<meta name="citation_doi" content="10.1063/5.0345451">'
                "<title>AIP Error Guard</title>"
                "</head><body><h1>AIP Error Guard</h1></body></html>"
            )

        def title(self) -> str:
            return "AIP Error Guard"

        def evaluate(self, *_args, **_kwargs):
            return ""

    click_page = PostClickErrorPage()
    resolve_calls = {"count": 0}

    def fake_resolve_page_challenge(*_args, **_kwargs):
        resolve_calls["count"] += 1
        if resolve_calls["count"] == 2:
            click_page.url = "chrome-error://chromewebdata/"
            bad_resp = SimpleNamespace(
                url=pdf_url,
                status=200,
                headers={"content-type": "application/pdf"},
                body=lambda: b"<html>blocked</html>",
                request=SimpleNamespace(timing={"responseEnd": 10}, frame=None),
            )
            for cb in click_page._listeners.get("response", []):
                cb(bad_resp)
        return ChallengeReport(kind=ChallengeKind.NONE), (), False

    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda _p: ChallengeReport(kind=ChallengeKind.NONE),
    )
    monkeypatch.setattr(
        browser_route, "_wait_for_ieee_article_controls", lambda _p: None
    )
    monkeypatch.setattr(
        browser_route, "_resolve_page_challenge", fake_resolve_page_challenge
    )
    monkeypatch.setattr(
        browser_route, "_trigger_embedded_pdf_frame_fetch", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        browser_route, "_trigger_pdf_viewer_same_origin_fetch", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        browser_route, "_trigger_pdf_viewer_save", lambda *_a, **_k: None
    )
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda _p: True)
    monkeypatch.setattr(
        browser_route, "_observe_pdf_popups", lambda *_a, **_k: ([], [], False)
    )
    monkeypatch.setattr(browser_route, "native_pdf_url", lambda *_a, **_k: None)

    click_attempt = browser_route.attempt_browser_route(
        click_page.context,
        click_page,
        source=source,
        output_dir=tmp_path / "post_click",
        expected_title="AIP Error Guard",
        config=cfg,
        _navigate_source=False,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=FailingCapture(),
        _navigation_referrer=referrer_url,
    )
    assert click_attempt.status == BrowserAttemptStatus.RETRIEVAL_FAILED
    assert click_attempt.final_url == referrer_url
    assert not str(click_attempt.final_url or "").startswith("chrome-error://")
    assert len(click_attempt.file_attempts) >= 1
    assert click_attempt.file_attempts[0].method == "browser_response"
    assert click_attempt.file_attempts[0].source_page_url == pdf_url
    assert all(
        not str(fa.source_page_url or "").startswith("chrome-error://")
        for fa in click_attempt.file_attempts
    )

    # 3. Immediate post-click response path (~line 4263): _click_semantic_pdf_control
    # sets page.url to chrome-error://chromewebdata/ and emits a response consumed
    # BEFORE _observe_pdf_popups / _resolve_page_challenge #2.
    immediate_page = PostClickErrorPage()

    def immediate_click(page_obj) -> bool:
        page_obj.url = "chrome-error://chromewebdata/"
        bad_resp = SimpleNamespace(
            url=pdf_url,
            status=200,
            headers={"content-type": "application/pdf"},
            body=lambda: b"<html>blocked</html>",
            request=SimpleNamespace(timing={"responseEnd": 10}, frame=None),
        )
        for cb in page_obj._listeners.get("response", []):
            cb(bad_resp)
        return True

    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", immediate_click)
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda *_a, **_k: (ChallengeReport(kind=ChallengeKind.NONE), (), False),
    )

    immediate_attempt = browser_route.attempt_browser_route(
        immediate_page.context,
        immediate_page,
        source=source,
        output_dir=tmp_path / "immediate_post_click",
        expected_title="AIP Error Guard",
        config=cfg,
        _navigate_source=False,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=FailingCapture(),
        _navigation_referrer=referrer_url,
    )
    assert immediate_attempt.status == BrowserAttemptStatus.RETRIEVAL_FAILED
    assert immediate_attempt.final_url == referrer_url
    assert not str(immediate_attempt.final_url or "").startswith("chrome-error://")
    assert len(immediate_attempt.file_attempts) >= 1
    assert immediate_attempt.file_attempts[0].method == "browser_response"
    assert immediate_attempt.file_attempts[0].source_page_url == pdf_url
    assert all(
        not str(fa.source_page_url or "").startswith("chrome-error://")
        for fa in immediate_attempt.file_attempts
    )

    # 4. save_current_pdf_viewer failure + recover_pdf_endpoint when page.url is
    # chrome-error://chromewebdata/: _navigation_referrer must be normalized so
    # _validate_url(_navigation_referrer) never raises ValueError, and no
    # chrome-error:// leaks into final_url or file_attempts.source_page_url.
    viewer_page = PostClickErrorPage()
    recorded_referers: list[str | None] = []

    def viewer_goto(url: str, **kwargs):
        recorded_referers.append(kwargs.get("referer"))
        viewer_page.url = "chrome-error://chromewebdata/"
        raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")

    viewer_page.goto = viewer_goto  # type: ignore[method-assign]

    def resolve_setting_chrome_error(*_args, **_kwargs):
        viewer_page.url = "chrome-error://chromewebdata/"
        return ChallengeReport(kind=ChallengeKind.NONE), (), False

    def fail_viewer_save(*_args, **_kwargs):
        raise browser_route.NativeViewerDownloadError(
            "viewer save blocked", url=pdf_url
        )

    monkeypatch.setattr(
        browser_route, "_resolve_page_challenge", resolve_setting_chrome_error
    )
    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", fail_viewer_save)
    monkeypatch.setattr(
        browser_route, "_create_download_capture", lambda *_a, **_k: FailingCapture()
    )

    viewer_attempt = browser_route.attempt_browser_route(
        viewer_page.context,
        viewer_page,
        source=source,
        output_dir=tmp_path / "viewer_recover",
        expected_title="AIP Error Guard",
        config=cfg,
        _navigate_source=False,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=FailingCapture(),
        _navigation_referrer=referrer_url,
    )
    assert viewer_attempt.status == BrowserAttemptStatus.NAVIGATION_ERROR
    assert recorded_referers == [referrer_url]
    assert viewer_attempt.final_url == referrer_url
    assert not str(viewer_attempt.final_url or "").startswith("chrome-error://")
    assert any(
        fa.method == "browser_viewer_save" for fa in viewer_attempt.file_attempts
    )
    assert all(
        not str(fa.source_page_url or "").startswith("chrome-error://")
        for fa in viewer_attempt.file_attempts
    )

    # 5. data: URL on a NAVIGATION_ERROR failure path is normalized away from final_url.
    class DataUrlGotoPage(FailingGotoPage):
        def goto(self, _url: str, **_kwargs):
            self.url = "data:text/html,<h1>blocked</h1>"
            raise RuntimeError("net::ERR_FAILED")

    data_page = DataUrlGotoPage()
    data_attempt = browser_route.attempt_browser_route(
        data_page.context,
        data_page,
        source=source,
        output_dir=tmp_path / "nav_data",
        expected_title="AIP Error Guard",
        config=cfg,
        _navigate_source=True,
        _allow_access_handoff=False,
        _allow_runtime_pdf_handoff=False,
        _native_download_capture=FailingCapture(),
        _navigation_referrer=referrer_url,
    )
    assert data_attempt.status == BrowserAttemptStatus.NAVIGATION_ERROR
    assert data_attempt.final_url == referrer_url
    assert not str(data_attempt.final_url or "").startswith("data:")

    # 6. _browser_response_to_file_attempt fallback except normalizes non-HTTP(S) URLs.
    bad_resp_non_http = SimpleNamespace(
        url="chrome-error://chromewebdata/",
        status=200,
        headers={"content-type": "application/pdf"},
        body=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        request=SimpleNamespace(timing={"responseEnd": 10}, frame=None),
    )
    fallback_attempt = browser_route._browser_response_to_file_attempt(
        bad_resp_non_http,
        parent=source,
        source_page_url="chrome-error://chromewebdata/",
        output_dir=tmp_path / "resp_fallback",
        expected_title="AIP Error Guard",
        config=cfg,
    )
    assert fallback_attempt.candidate.url == article_url
    assert fallback_attempt.source_page_url == article_url
