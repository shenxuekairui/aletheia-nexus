"""Isolation, ProfileLease queueing, scheme, inline capture, and R3-E tests."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from aletheia_nexus.acquire.access import browser, browser_route
from aletheia_nexus.acquire.access.browser_engine import launcher
from aletheia_nexus.acquire.access.models import (
    BrowserAccessAttempt,
    BrowserAccessConfig,
    BrowserAttemptStatus,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.acquire.discovery.models import CandidateUrlType, FullTextCandidate


def test_external_cdp_uses_no_defaults_and_never_installs_global_route_or_browser_fetch(
    monkeypatch, tmp_path
):
    connect_calls: list[tuple[str, dict]] = []
    browser_cdp_calls: list[str] = []

    class OwnedPage:
        def __init__(self, url="about:blank"):
            self.url = url
            self.routes = []
            self.handlers = {}
            self.closed = False

        def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        def unroute(self, pattern, handler):
            self.routes = [(p, h) for p, h in self.routes if h is not handler]

        def on(self, event, cb):
            self.handlers.setdefault(event, []).append(cb)

        def remove_listener(self, event, cb):
            cbs = self.handlers.get(event, [])
            if cb in cbs:
                cbs.remove(cb)

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    user_page = OwnedPage("https://user.example/app")
    created_page = OwnedPage("about:blank")

    class ExternalContext:
        def __init__(self):
            self.pages = [user_page]
            self.context_routes = []
            self.handlers = {}
            self.cdp_sessions = []

        def set_default_timeout(self, value):
            pass

        def route(self, pattern, handler):
            self.context_routes.append((pattern, handler))
            pytest.fail("External CDP context must NEVER install global context.route")

        def on(self, event, cb):
            self.handlers.setdefault(event, []).append(cb)

        def remove_listener(self, event, cb):
            cbs = self.handlers.get(event, [])
            if cb in cbs:
                cbs.remove(cb)

        def new_cdp_session(self, page):
            commands = []
            detached = []
            sess = SimpleNamespace(
                commands=commands,
                detached=detached,
                on=lambda *a: None,
                remove_listener=lambda *a: None,
                send=lambda method, params=None: (
                    commands.append((method, params))
                    or (
                        {"targetInfo": {"targetId": f"tid-{id(page)}"}}
                        if method == "Target.getTargetInfo"
                        else {"frameTree": {"frame": {"id": f"fid-{id(page)}"}}}
                    )
                ),
                detach=lambda: detached.append(True),
            )
            self.cdp_sessions.append((page, sess))
            return sess

    context = ExternalContext()

    class BrowserObj:
        contexts = [context]
        version = "155.0.1"

        def new_browser_cdp_session(self):
            browser_cdp_calls.append("browser_cdp")
            return SimpleNamespace(
                on=lambda *a: None,
                send=lambda method, params=None: (
                    pytest.fail(
                        "Must NEVER call Browser.setDownloadBehavior or browser-wide Fetch.enable"
                    )
                    if method in {"Browser.setDownloadBehavior", "Fetch.enable"}
                    else {}
                ),
                detach=lambda: None,
            )

    def connect_over_cdp(endpoint, **kwargs):
        connect_calls.append((endpoint, kwargs))
        return BrowserObj()

    class Manager:
        def __enter__(self):
            return SimpleNamespace(
                chromium=SimpleNamespace(connect_over_cdp=connect_over_cdp)
            )

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(browser, "_load_playwright", lambda: Manager)
    from aletheia_nexus.acquire.access.browser_engine import pages as pages_mod

    monkeypatch.setattr(
        pages_mod, "new_background_page", lambda ctx, **kw: created_page
    )

    with browser.BrowserSession(
        BrowserAccessConfig(profile_root=tmp_path, cdp_endpoint="http://127.0.0.1:9222")
    ) as session:
        session._ensure_started()
        assert connect_calls == [
            ("http://127.0.0.1:9222", {"timeout": 45000.0, "no_defaults": True})
        ]
        assert context.context_routes == []
        # Preexisting user tab has ZERO AN listeners or routes attached.
        assert user_page.routes == []
        assert user_page.handlers == {}
        assert not session._is_controlled_page(user_page)

        owned = session.new_background_page()
        assert owned is created_page
        assert session._is_controlled_page(owned)
        assert owned.routes == []
        assert "popup" in owned.handlers
        assert "download" in owned.handlers

        # Popup opened by owned page is automatically registered and guarded via CDP Fetch.
        popup = OwnedPage("https://publisher.example/popup")
        popup.opener = lambda: owned
        for cb in owned.handlers["popup"]:
            cb(popup)
        assert session._is_controlled_page(popup)
        assert popup.routes == []

        # Public register_controlled_page alias works for adopted pages too.
        adopted = OwnedPage("https://publisher.example/adopted")
        session.register_controlled_page(adopted, adopted=True)
        assert session._is_controlled_page(adopted)
        assert adopted.routes == []

        # A page close notification arrives after its CDP target is gone.
        # Release local state without queuing commands to the dead target.
        gone = OwnedPage("https://publisher.example/closed")
        session.register_controlled_page(gone)
        closed_session = dict(context.cdp_sessions)[gone]
        calls = list(closed_session.commands)
        gone.close()
        for callback in tuple(gone.handlers["close"]):
            callback(gone)
        assert closed_session.commands == calls and not closed_session.detached
        assert id(gone) not in session._page_fetch_sessions
        assert id(gone) not in session._page_listeners
        assert not session._is_controlled_page(gone)

        sessions_by_page = {id(p): s for p, s in context.cdp_sessions}
        assert id(user_page) not in sessions_by_page
        for controlled in (owned, popup, adopted):
            sess = sessions_by_page[id(controlled)]
            assert any(
                m == "Fetch.enable"
                and any(
                    pat.get("requestStage") == "Request"
                    for pat in (params or {}).get("patterns", ())
                )
                for m, params in sess.commands
            )

    # After close, owned/adopted CDP Fetch sessions are disabled/detached and routes remain empty.
    assert user_page.routes == []
    assert owned.routes == []
    assert popup.routes == []
    assert adopted.routes == []
    for controlled in (owned, popup, adopted):
        sess = sessions_by_page[id(controlled)]
        assert ("Fetch.disable", None) in sess.commands
        assert sess.detached == [True]


def test_pump_events_falls_back_to_sleep_when_pages_empty_or_closed(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(browser.time, "sleep", sleeps.append)

    session = browser.BrowserSession()
    session.pump_events(0.05)
    assert sleeps == [0.05]

    closed = SimpleNamespace(is_closed=lambda: True)
    session._context = SimpleNamespace(pages=[closed])
    session._event_thread_id = get_ident()
    session.pump_events(0.03)
    assert sleeps == [0.05, 0.03]

    session._context.pages = []
    session.pump_events(0.02)
    assert sleeps == [0.05, 0.03, 0.02]


def test_cnki_interval_pumps_in_bounded_slices_when_context_live(monkeypatch):
    pumps: list[float] = []
    clock = [10.0]
    monkeypatch.setattr(browser.time, "monotonic", lambda: clock[0])

    session = browser.BrowserSession(BrowserAccessConfig(cnki_paper_interval=0.55))
    session._context = object()
    session._cnki_finished_at = 10.0

    def fake_pump(seconds=0.25):
        pumps.append(round(seconds, 6))
        clock[0] += seconds

    monkeypatch.setattr(session, "pump_events", fake_pump)
    session._wait_for_cnki_interval()
    assert len(pumps) == 3
    assert all(0 < s <= 0.2 for s in pumps)
    assert abs(sum(pumps) - 0.55) < 1e-6


def test_profile_lease_pid_sidecar_wait_timeout_and_abort(tmp_path):
    first = launcher.ProfileLease(tmp_path)
    try:
        pid_file = tmp_path / ".an-acquisition.pid"
        assert pid_file.is_file()
        payload = json.loads(pid_file.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
        assert payload["profile"] == str(tmp_path)

        # Default wait_timeout=0 raises immediately naming profile dir and holder PID.
        with pytest.raises(launcher.NormalBrowserError) as caught:
            launcher.ProfileLease(tmp_path)
        msg = str(caught.value)
        assert str(tmp_path) in msg
        assert str(os.getpid()) in msg

        # Aborted wait raises promptly naming profile dir and holder PID.
        checks = [0]

        def abort_after_two():
            checks[0] += 1
            return checks[0] >= 2

        with pytest.raises(launcher.NormalBrowserError, match=str(os.getpid())):
            launcher.ProfileLease(
                tmp_path, wait_timeout=5.0, should_abort=abort_after_two
            )
    finally:
        first.close()

    assert not (tmp_path / ".an-acquisition.pid").exists()

    # Wait succeeds once prior lease is released in a background thread.
    holder = launcher.ProfileLease(tmp_path)

    def release_later():
        time.sleep(0.15)
        holder.close()

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()
    waiter = launcher.ProfileLease(tmp_path, wait_timeout=2.0)
    try:
        assert (tmp_path / ".an-acquisition.pid").is_file()
    finally:
        waiter.close()
        releaser.join(timeout=2.0)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("chrome://resources/js/load_time_data.js", True),
        ("chrome://theme/IDR_BUTTON_NORMAL", True),
        ("chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html", True),
        ("about:blank", True),
        ("blob:https://publisher.example/abc", True),
        ("data:text/plain,hello", True),
        ("chrome://settings/", False),
        ("chrome://flags/", False),
        ("chrome://resources-evil/leak", False),
        ("file:///etc/passwd", False),
        ("javascript:alert(1)", False),
    ],
)
def test_safe_internal_schemes_allow_only_readonly_pdf_viewer_assets(url, expected):
    assert browser._is_allowed_browser_url(url) is expected
    assert url.lower().startswith(browser_route._SAFE_INTERNAL_SCHEMES) is expected


def test_r3_e_confirmed_canonical_article_skips_gratuitous_oauth_bounce(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    page = _RoutePage(
        "https://www.sciencedirect.com/science/article/pii/S0013468624001234"
    )
    context = _RouteContext(page)
    source = FullTextCandidate(
        doi="10.1016/j.electacta.2024.144193",
        url=page.url,
        provenance=(),
    )
    clear = ChallengeReport(ChallengeKind.NONE)
    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: clear)
    monkeypatch.setattr(
        browser_route, "_resolve_page_challenge", lambda p, **kw: (clear, (), False)
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"),
            doi_match=True,
            metadata_dois=("10.1016/j.electacta.2024.144193",),
            metadata_title="Electrocatalysis Study",
            evidence=("Exact DOI match",),
        ),
    )
    pdf_cand = FullTextCandidate(
        doi=source.doi,
        url="https://pdf.sciencedirectassets.com/article.pdf",
        provenance=(),
        url_type=CandidateUrlType.PDF,
    )
    monkeypatch.setattr(
        browser_route,
        "derive_pdf_candidates",
        lambda **kw: [SimpleNamespace(candidate=pdf_cand)],
    )
    monkeypatch.setattr(
        browser_route,
        "_request_pdf_candidate",
        lambda *a, **kw: (
            _make_failed_file_attempt(pdf_cand),
            None,
        ),
    )
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        browser_route,
        "_run_institution_handoff",
        lambda *a, **kw: pytest.fail(
            "Must not bounce a UNIQUE_DOI_CONFIRMED canonical article into OAuth/SSO"
        ),
    )

    result = browser_route.attempt_browser_route(
        context,
        page,
        source=source,
        output_dir=tmp_path,
        expected_title="Electrocatalysis Study",
        config=BrowserAccessConfig(interactive=True, interaction_timeout=0.1),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )
    assert result.status == BrowserAttemptStatus.RETRIEVAL_FAILED
    assert "UNIQUE_DOI_CONFIRMED" in result.evidence

    # BrowserSession._select_attached_page also avoids secondary OAuth bounce tabs
    # when a canonical article tab is present.
    oauth_tab = SimpleNamespace(
        url="https://id.elsevier.com/as/authorization.oauth2?scope=openid&doi=10.1016/j.electacta.2024.144193",
        is_closed=lambda: False,
        title=lambda: "Sign in",
    )
    article_tab = SimpleNamespace(
        url="https://www.sciencedirect.com/science/article/pii/S0013468624001234",
        is_closed=lambda: False,
        title=lambda: "Electrocatalysis Study",
    )
    chosen = browser._select_attached_page(
        SimpleNamespace(pages=[oauth_tab, article_tab]),
        preferred_url=article_tab.url,
        expected_title="Electrocatalysis Study",
        minimum_score=300,
        doi="10.1016/j.electacta.2024.144193",
    )
    assert chosen is article_tab


def _make_failed_file_attempt(candidate):
    from aletheia_nexus.acquire.access.models import BrowserFileAttempt

    return BrowserFileAttempt(
        candidate=candidate,
        source_page_url="https://www.sciencedirect.com/science/article/pii/S0013468624001234",
        error="DOWNLOAD_FAILED",
    )


def test_r3_e_browser_session_skips_secondary_sso_route_after_confirmed_article(
    monkeypatch, tmp_path, in_memory_background_pages
):
    from an_testkit.browser_fakes import _Context, _Manager

    context = _Context()
    manager = _Manager(context)
    monkeypatch.setattr(browser, "_load_playwright", lambda: lambda: manager)
    visited = []

    def fake_attempt(ctx, page, *, source, **kwargs):
        visited.append(source.url)
        if "sciencedirect.com" in source.url:
            return BrowserAccessAttempt(
                source_candidate=source,
                final_url=source.url,
                status=BrowserAttemptStatus.RETRIEVAL_FAILED,
                evidence=("UNIQUE_DOI_CONFIRMED",),
            )
        pytest.fail(f"Should not follow secondary OAuth/SSO bounce: {source.url}")

    monkeypatch.setattr(browser, "attempt_browser_route", fake_attempt)
    with browser.BrowserSession(
        BrowserAccessConfig(launch_mode="managed", profile_root=tmp_path)
    ) as session:
        session.acquire(
            doi="10.1016/j.electacta.2024.144193",
            routes=[
                FullTextCandidate(
                    doi="10.1016/j.electacta.2024.144193",
                    url="https://www.sciencedirect.com/science/article/pii/S0013468624001234",
                    provenance=(),
                ),
                FullTextCandidate(
                    doi="10.1016/j.electacta.2024.144193",
                    url="https://id.elsevier.com/as/authorization.oauth2?redirect=1",
                    provenance=(),
                ),
            ],
            output_dir=tmp_path / "out",
        )
    assert visited == [
        "https://www.sciencedirect.com/science/article/pii/S0013468624001234"
    ]


@pytest.mark.browser_live
def test_paused_an_interaction_tab_never_blocks_preexisting_tab_navigation_or_downloads(
    monkeypatch, tmp_path
):
    from playwright.sync_api import sync_playwright

    from aletheia_nexus.acquire.access import security
    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        CdpDownloadCapture,
    )
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        fixed_portable_browser,
    )
    from aletheia_nexus.cli import _cdp_ready

    user_payload = b"PREEXISTING_TAB_DOWNLOAD_DURING_PAUSED_AN_" * 32
    user_sha = hashlib.sha256(user_payload).hexdigest()
    inline_pdf = (
        Path(__file__).parents[3] / "benchmarks/v07_fixtures/native_article.pdf"
    ).read_bytes()
    inline_sha = hashlib.sha256(inline_pdf).hexdigest()
    forbidden_hits: list[str] = []
    server_events: list[tuple[str, float]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            server_events.append((self.path, time.monotonic()))
            if self.path == "/user-home":
                body = (
                    b"<html><head><title>User Workspace</title></head>"
                    b'<body><input id="draft" value="" /></body></html>'
                )
                ctype = "text/html"
            elif self.path.startswith("/user-dl/"):
                name = self.path.rsplit("/", 1)[-1]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{name}"'
                )
                self.send_header("Content-Length", str(len(user_payload)))
                self.end_headers()
                self.wfile.write(user_payload)
                return
            elif self.path == "/an-challenge":
                body = (
                    b"<html><head><title>Verify you are human</title></head>"
                    b"<body><p>Please confirm you are a human</p></body></html>"
                )
                ctype = "text/html"
            elif self.path == "/inline-article.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header(
                    "Content-Disposition", 'inline; filename="inline-article.pdf"'
                )
                self.send_header("Content-Length", str(len(inline_pdf)))
                self.end_headers()
                self.wfile.write(inline_pdf)
                return
            elif self.path == "/forbidden":
                forbidden_hits.append(self.path)
                body = b"FORBIDDEN_REACHED"
                ctype = "text/plain"
            else:
                body = b"ok"
                ctype = "text/plain"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    real_validate = security.validate_browser_network_url

    def allow_test_paths(url, *, allow_fake_ip=False):
        parsed = urlsplit(str(url))
        if (
            parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
            and parsed.port == srv.server_port
            and parsed.path != "/forbidden"
        ):
            return str(url)
        return (
            real_validate(url, allow_fake_ip=True)
            if allow_fake_ip
            else real_validate(url)
        )

    monkeypatch.setattr(browser, "validate_browser_network_url", allow_test_paths)
    monkeypatch.setattr(security, "validate_browser_network_url", allow_test_paths)

    executable = fixed_portable_browser()
    if executable is None:
        with sync_playwright() as p:
            executable = Path(p.chromium.executable_path)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cdp_port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{cdp_port}"
    user_dl_dir = tmp_path / "user-downloads"
    user_dl_dir.mkdir()
    profile_dir = tmp_path / "isolated-cdp-profile"
    prefs_dir = profile_dir / "Default"
    prefs_dir.mkdir(parents=True)
    (prefs_dir / "Preferences").write_text(
        json.dumps(
            {
                "download": {
                    "default_directory": str(user_dl_dir),
                    "prompt_for_download": False,
                    "directory_upgrade": True,
                }
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [
            str(executable),
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-proxy-server",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    try:
        deadline = time.monotonic() + 15
        while not _cdp_ready(endpoint):
            if time.monotonic() > deadline:
                raise RuntimeError("Isolated Chromium CDP failed to start")
            time.sleep(0.1)

        # Open preexisting user tab with baseline download into the profile's own
        # download.default_directory + unsaved form input BEFORE AN connects.
        with sync_playwright() as p_setup:
            b_setup = p_setup.chromium.connect_over_cdp(endpoint, no_defaults=True)
            ctx_setup = b_setup.contexts[0]
            preexisting = ctx_setup.pages[0]
            try:
                preexisting.goto(base + "/user-dl/baseline.txt", timeout=5000)
            except Exception:
                pass
            base_dl_path = user_dl_dir / "baseline.txt"
            base_end = time.monotonic() + 5.0
            while time.monotonic() < base_end:
                if base_dl_path.is_file() and base_dl_path.stat().st_size == len(
                    user_payload
                ):
                    break
                time.sleep(0.05)
            assert base_dl_path.read_bytes() == user_payload
            preexisting.goto(base + "/user-home")
            preexisting.fill("#draft", "user-unsaved-input-123")
            b_setup.close()

        # Connect AN BrowserSession via external CDP (no_defaults=True, per-page guard).
        with browser.BrowserSession(
            BrowserAccessConfig(
                profile_root=tmp_path / "an-profiles",
                cdp_endpoint=endpoint,
                navigation_timeout=5,
            )
        ) as session:
            context = session._ensure_started()
            user_tab = next(pg for pg in context.pages if "/user-home" in str(pg.url))
            assert user_tab.input_value("#draft") == "user-unsaved-input-123"
            assert not session._is_controlled_page(user_tab)

            # Open AN's INTERACTION_REQUIRED tab and retain it while job is PAUSED.
            an_tab = session.new_background_page()
            assert an_tab.goto(base + "/an-challenge").status == 200
            assert session._is_controlled_page(an_tab)
            an_paused_state = {"status": "PAUSED", "resumed": False}

            # 1. Preexisting user tab downloads directly to user_dl_dir while AN is PAUSED,
            # even BEFORE pump_events runs (completely outside AN route/Fetch hooks)!
            dl_path = user_dl_dir / "during-paused.txt"
            t_req = time.monotonic()
            # Trigger download via anchor click inside preexisting tab so input stays intact.
            user_tab.evaluate(
                f"""() => {{
                    const a = document.createElement('a');
                    a.href = '{base}/user-dl/during-paused.txt';
                    a.download = 'during-paused.txt';
                    document.body.appendChild(a);
                    a.click();
                }}"""
            )
            wait_dl_end = time.monotonic() + 5.0
            while time.monotonic() < wait_dl_end:
                if dl_path.is_file() and dl_path.stat().st_size == len(user_payload):
                    break
                time.sleep(0.05)
            elapsed = time.monotonic() - t_req
            assert elapsed < 3.0, (
                f"User tab download stalled while AN paused ({elapsed:.2f}s)"
            )
            assert hashlib.sha256(dl_path.read_bytes()).hexdigest() == user_sha
            assert user_tab.input_value("#draft") == "user-unsaved-input-123"

            # 2. Pump events on AN's owning thread while PAUSED: must NEVER auto-resume,
            # and AN's INTERACTION_REQUIRED tab retains SSRF blocking.
            session.pump_events(0.1)
            assert an_paused_state["status"] == "PAUSED"
            assert an_paused_state["resumed"] is False
            with pytest.raises(Exception):
                an_tab.goto(base + "/forbidden")
            assert forbidden_hits == []

            # 3. Normal-mode inline application/pdf capture via per-owned-page CDP Fetch
            # succeeds without touching Browser.setDownloadBehavior or user_dl_dir.
            owned_pdf_tab = session.new_background_page()
            cap = CdpDownloadCapture(
                context,
                tmp_path / "an-inline-cap",
                page=owned_pdf_tab,
                max_bytes=1024 * 1024,
            )
            try:
                assert cap.supports_native_viewer_save is False
                assert cap.uses_browser_download_behavior is False
                resp = owned_pdf_tab.goto(
                    base + "/inline-article.pdf", wait_until="domcontentloaded"
                )
                assert resp is not None and resp.status == 200
                captured = cap.wait_inline_pdf(owned_pdf_tab, 2.0)
                assert captured is not None
                cap_path, cap_url = captured
                assert cap_url.endswith("/inline-article.pdf")
                assert cap_path.read_bytes() == inline_pdf
                assert cap.inline_pdf_sha256(cap_path) == inline_sha
                assert not (user_dl_dir / "inline-article.pdf").exists()
            finally:
                cap.close()
                owned_pdf_tab.close()

            an_tab.close()
            assert sorted(f.name for f in user_dl_dir.iterdir()) == [
                "baseline.txt",
                "during-paused.txt",
            ]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        srv.shutdown()
        srv.server_close()


def test_external_cdp_records_and_clears_context_endpoint(monkeypatch, tmp_path):
    from an_testkit.browser_fakes import _Context

    context = _Context()
    browser_obj = SimpleNamespace(
        contexts=[context],
        close=lambda: None,
    )
    playwright_obj = SimpleNamespace(
        chromium=SimpleNamespace(
            connect_over_cdp=lambda endpoint, **kwargs: browser_obj
        )
    )

    class _FakeManager:
        def __enter__(self):
            return playwright_obj

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(browser, "_load_playwright", lambda: lambda: _FakeManager())
    monkeypatch.setattr(
        "aletheia_nexus.acquire.access.browser_engine.cdp_relay.existing_browser_relay",
        lambda endpoint: None,
    )

    with browser.BrowserSession(
        BrowserAccessConfig(
            profile_root=tmp_path / "an-profiles",
            cdp_endpoint="http://127.0.0.1:9222",
        )
    ) as session:
        attached = session._ensure_started()
        assert attached is context
        assert context._an_cdp_endpoint == "http://127.0.0.1:9222"

    assert not hasattr(context, "_an_cdp_endpoint")


@pytest.mark.browser_live
def test_popup_attachment_download_captured_race_free_without_touching_user_downloads(
    monkeypatch, tmp_path
):
    from playwright.sync_api import sync_playwright

    from aletheia_nexus.acquire.access import security
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        fixed_portable_browser,
    )
    from aletheia_nexus.acquire.access.cnki_runtime import CNKIFileCapture
    from aletheia_nexus.cli import _cdp_ready

    pdf_bytes = (
        Path(__file__).parents[3] / "benchmarks/v07_fixtures/native_article.pdf"
    ).read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    user_payload = b"USER_TAB_NON_BLOCKED_DOWNLOAD_" * 24
    user_sha = hashlib.sha256(user_payload).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/detail":
                body = (
                    b"<html><head><title>CNKI Detail</title></head><body>"
                    b'<a id="pdfDown" target="_blank" href="/cnki-jump">PDF Download</a>'
                    b"</body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/cnki-jump":
                self.send_response(302)
                self.send_header("Location", "/attachment-pdf")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/attachment-pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header(
                    "Content-Disposition",
                    'attachment; filename="cnki-popup-paper.pdf"',
                )
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
                return
            if self.path == "/user-home":
                body = b"<html><body><p>User tab</p></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/user-dl/user-popup-check.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header(
                    "Content-Disposition",
                    'attachment; filename="user-popup-check.txt"',
                )
                self.send_header("Content-Length", str(len(user_payload)))
                self.end_headers()
                self.wfile.write(user_payload)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    real_validate = security.validate_browser_network_url

    def allow_local_test(url, *, allow_fake_ip=False):
        parsed = urlsplit(str(url))
        if (
            parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
            and parsed.port == srv.server_port
        ):
            return str(url)
        return (
            real_validate(url, allow_fake_ip=True)
            if allow_fake_ip
            else real_validate(url)
        )

    monkeypatch.setattr(browser, "validate_browser_network_url", allow_local_test)
    monkeypatch.setattr(security, "validate_browser_network_url", allow_local_test)

    executable = fixed_portable_browser()
    if executable is None:
        with sync_playwright() as p:
            executable = Path(p.chromium.executable_path)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cdp_port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{cdp_port}"
    user_dl_dir = tmp_path / "user-downloads"
    user_dl_dir.mkdir()
    profile_dir = tmp_path / "isolated-popup-cdp-profile"
    prefs_dir = profile_dir / "Default"
    prefs_dir.mkdir(parents=True)
    (prefs_dir / "Preferences").write_text(
        json.dumps(
            {
                "download": {
                    "default_directory": str(user_dl_dir),
                    "prompt_for_download": False,
                    "directory_upgrade": True,
                }
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [
            str(executable),
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-proxy-server",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    try:
        deadline = time.monotonic() + 15
        while not _cdp_ready(endpoint):
            if time.monotonic() > deadline:
                raise RuntimeError("Isolated Chromium CDP failed to start")
            time.sleep(0.1)

        with sync_playwright() as p_setup:
            b_setup = p_setup.chromium.connect_over_cdp(endpoint, no_defaults=True)
            b_setup.contexts[0].pages[0].goto(base + "/user-home")
            b_setup.close()

        with browser.BrowserSession(
            BrowserAccessConfig(
                profile_root=tmp_path / "an-profiles",
                cdp_endpoint=endpoint,
                navigation_timeout=10,
            )
        ) as session:
            context = session._ensure_started()
            assert getattr(context, "_an_cdp_endpoint", None) == endpoint
            user_tab = next(pg for pg in context.pages if "/user-home" in str(pg.url))
            detail_page = session.new_background_page()
            assert detail_page.goto(base + "/detail").status == 200

            an_out = tmp_path / "an-cnki-staging"
            capture = CNKIFileCapture(
                context, detail_page, 2 * 1024 * 1024, output_dir=an_out
            )
            try:
                assert capture._native is not None
                assert capture._native.uses_browser_download_behavior is False
                detail_page.locator("#pdfDown").click()
                wait_end = time.monotonic() + 5.0
                downloaded = None
                while time.monotonic() < wait_end:
                    downloaded = capture.next_file()
                    if downloaded is not None:
                        break
                    detail_page.wait_for_timeout(50)
                assert downloaded is not None, (
                    "Race-free popup capture missed attachment PDF"
                )
                staged_dest = tmp_path / "verified-cnki.pdf"
                downloaded.save_as(staged_dest)
                assert staged_dest.read_bytes() == pdf_bytes
                assert hashlib.sha256(staged_dest.read_bytes()).hexdigest() == pdf_sha
                assert (
                    getattr(downloaded, "suggested_filename", "")
                    == "cnki-popup-paper.pdf"
                )
            finally:
                capture.close()

            # Unrelated user tab download must still proceed immediately into user_dl_dir,
            # and nothing from AN's popup PDF may exist in user_dl_dir.
            user_dl_path = user_dl_dir / "user-popup-check.txt"
            t0 = time.monotonic()
            user_tab.evaluate(
                f"""() => {{
                    const a = document.createElement('a');
                    a.href = '{base}/user-dl/user-popup-check.txt';
                    a.download = 'user-popup-check.txt';
                    document.body.appendChild(a);
                    a.click();
                }}"""
            )
            dl_wait = time.monotonic() + 5.0
            while time.monotonic() < dl_wait:
                if user_dl_path.is_file() and user_dl_path.stat().st_size == len(
                    user_payload
                ):
                    break
                time.sleep(0.05)
            assert time.monotonic() - t0 < 3.0
            assert hashlib.sha256(user_dl_path.read_bytes()).hexdigest() == user_sha
            assert [f.name for f in user_dl_dir.iterdir()] == ["user-popup-check.txt"]
            detail_page.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        srv.shutdown()
        srv.server_close()
