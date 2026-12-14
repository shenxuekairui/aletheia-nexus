import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access import browser
from aletheia_nexus.acquire.access.browser_engine import runtime as browser_engine
from aletheia_nexus.acquire.access.models import BrowserAccessConfig


@pytest.mark.parametrize("version", ["152.0.1", "153.0.8010.12", "154.0.4258.62"])
def test_known_crashing_download_versions_are_rejected(version):
    with pytest.raises(browser.BrowserCapabilityUnavailable, match="556160935"):
        browser._require_safe_download_browser(SimpleNamespace(version=version))


@pytest.mark.parametrize("version", ["151.0.1", "155.0.8059.39", "156.0.1"])
def test_versions_outside_regression_are_not_rejected(version):
    browser._require_safe_download_browser(SimpleNamespace(version=version))


@pytest.mark.skipif(browser_engine.os.name != "nt", reason="Windows PE discovery")
def test_default_channel_skips_unfixed_stable_browser(monkeypatch):
    edge, chrome = Path("edge.exe"), Path("chrome.exe")
    monkeypatch.setattr(
        browser_engine,
        "installed_browser_candidates",
        lambda: [("msedge", edge), ("chrome", chrome)],
    )
    monkeypatch.setattr(
        browser_engine, "windows_browser_major", lambda p: 154 if p == edge else 155
    )
    assert browser_engine.fixed_installed_browser() == ("chrome", chrome)


@pytest.mark.skipif(browser_engine.os.name != "nt", reason="Windows PE discovery")
def test_portable_runtime_ignores_affected_and_unknown_versions(monkeypatch, tmp_path):
    root = tmp_path / ".aletheia-nexus/browser-runtimes"
    versions = ("153.0.0.0", "155.0.0.0", "156.0.0.0")
    paths = [root / f"chrome-{v}/chrome-win64/chrome.exe" for v in versions]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture-browser")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        browser_engine,
        "windows_browser_major",
        lambda p: {paths[0]: 153, paths[1]: 155, paths[2]: None}[p],
    )
    # Without an-runtime-provenance.json, managed portable runtimes are rejected.
    assert browser_engine.fixed_portable_browser() is None

    for version, path in zip(versions, paths, strict=True):
        provenance = browser_engine.build_runtime_provenance(
            version=version,
            platform_name="win64",
            executable_relpath="chrome-win64/chrome.exe",
            executable_sha256=browser_engine.sha256_file(path),
            archive_sha256="a" * 64,
            verification_mode="manifest_sha256",
            source_type="official",
            manifest_url="https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json",
            archive_url=f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip",
            proxy_used=False,
            allow_fake_ip=False,
        )
        (path.parents[1] / browser_engine.PROVENANCE_FILENAME).write_text(
            json.dumps(provenance), encoding="utf-8"
        )
    assert browser_engine.fixed_portable_browser() == paths[1]


def test_explicit_executable_config_rejects_conflicting_channel(tmp_path):
    config = BrowserAccessConfig(
        executable_path=tmp_path / "chrome.exe", channel="msedge"
    )
    with pytest.raises(ValueError, match="executable_path"):
        browser._validate_config(config)


def test_external_cdp_context_installs_ssrf_and_file_guard(monkeypatch, tmp_path):
    from an_testkit.browser_fakes import _AttachedBrowser

    from aletheia_nexus.acquire.access import browser_route
    from aletheia_nexus.acquire.access.browser_engine import cdp_relay

    monkeypatch.setattr(cdp_relay, "existing_browser_relay", lambda *a, **kw: None)
    monkeypatch.setattr(
        browser.BrowserSession, "_start_popup_guard", lambda self, *a, **kw: None
    )

    routed_callbacks = []

    class GuardedPage:
        def __init__(self):
            self.routes = []
            self.unroutes = []
            self.closed = False

        def is_closed(self):
            return self.closed

        def route(self, pattern, callback):
            assert pattern == "**/*"
            self.routes.append(callback)

        def unroute(self, pattern, callback):
            self.unroutes.append(callback)

        def on(self, event, callback):
            pass

    class GuardedContext:
        def __init__(self):
            self.user_page = GuardedPage()
            self.pages = [self.user_page]
            self.closed = False

        def set_default_timeout(self, value):
            self.timeout = value

        def route(self, pattern, callback):
            assert pattern == "**/*"
            routed_callbacks.append(callback)

        def new_page(self):
            page = GuardedPage()
            self.pages.append(page)
            return page

        def on(self, event, callback):
            pass

    class GuardedChromium:
        def __init__(self, context):
            self.browser = _AttachedBrowser(context)
            self.connect_kwargs = []

        def connect_over_cdp(self, endpoint, **kwargs):
            self.connect_kwargs.append(kwargs)
            return self.browser

    class GuardedManager:
        def __init__(self, context):
            self.playwright = SimpleNamespace(chromium=GuardedChromium(context))

        def __enter__(self):
            return self.playwright

        def __exit__(self, *args):
            return False

    class Route:
        def __init__(self, url):
            self.request = SimpleNamespace(url=url)
            self.continued = False
            self.aborted = None

        def continue_(self):
            self.continued = True

        def abort(self, reason):
            self.aborted = reason

    ctx = GuardedContext()
    monkeypatch.setattr(
        browser, "_load_playwright", lambda: lambda: GuardedManager(ctx)
    )

    with browser.BrowserSession(
        BrowserAccessConfig(
            profile_root=tmp_path / "p1",
            cdp_endpoint="http://127.0.0.1:9222",
            allow_fake_ip=False,
        )
    ) as session:
        session._ensure_started()
        assert routed_callbacks == []  # no global context route on external CDP
        assert ctx.user_page.routes == []  # pre-existing unrelated tab untouched
        owned = ctx.new_page()
        session.register_controlled_page(owned)
        assert len(owned.routes) == 1
        guard = owned.routes[0]
        for bad in (
            "file:///etc/passwd",
            "chrome://settings/",
            "chrome://version/",
            "chrome://resources.attacker.test/script.js",
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data",
            "http://10.0.0.1/internal",
            "https://198.18.0.5/article",
            "http://198.18.0.5/article",
        ):
            r = Route(bad)
            guard(r)
            assert r.aborted == "blockedbyclient" and r.continued is False

        for safe in (
            "about:blank",
            "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html",
            "chrome://resources/js/load_time_data.js",
            "chrome://pdf/index.html",
            "https://publisher.example/article",
        ):
            r = Route(safe)
            guard(r)
            assert r.continued is True and r.aborted is None

    routed_callbacks.clear()
    ctx2 = GuardedContext()
    monkeypatch.setattr(
        browser, "_load_playwright", lambda: lambda: GuardedManager(ctx2)
    )
    with browser.BrowserSession(
        BrowserAccessConfig(
            profile_root=tmp_path / "p2",
            cdp_endpoint="http://127.0.0.1:9222",
            allow_fake_ip=True,
        )
    ) as session:
        session._ensure_started()
        assert routed_callbacks == []
        assert ctx2.user_page.routes == []
        owned2 = ctx2.new_page()
        session.register_controlled_page(owned2)
        guard = owned2.routes[0]
        ok_fake = Route("https://198.18.0.5/article")
        guard(ok_fake)
        assert ok_fake.continued is True

        for still_bad in (
            "http://198.18.0.5/article",
            "file:///C:/Windows/win.ini",
            "http://169.254.169.254/latest/meta-data",
            "https://127.0.0.1/admin",
        ):
            r = Route(still_bad)
            guard(r)
            assert r.aborted == "blockedbyclient" and r.continued is False

    # Page-level guard in browser_route.py also blocks file:// and respects allow_fake_ip.
    page_routes = []
    fake_page = SimpleNamespace(route=lambda pat, cb: page_routes.append(cb))
    blocked = browser_route._install_browser_request_guard(
        fake_page, allow_fake_ip=True
    )
    r_file = Route("file:///etc/shadow")
    page_routes[0](r_file)
    assert r_file.aborted == "blockedbyclient"
    assert blocked == ["file:///etc/shadow"]
    for internal in ("chrome://resources/css/text_defaults_md.css", "chrome://pdf/"):
        route = Route(internal)
        page_routes[0](route)
        assert route.continued and route.aborted is None
    for forbidden in ("chrome://settings/", "chrome://resources.attacker.test/x"):
        route = Route(forbidden)
        page_routes[0](route)
        assert route.aborted == "blockedbyclient" and not route.continued
    r_http_fake = Route("http://198.18.0.9/a")
    page_routes[0](r_http_fake)
    assert r_http_fake.aborted == "blockedbyclient"
    r_https_fake = Route("https://198.18.0.9/a")
    page_routes[0](r_https_fake)
    assert r_https_fake.continued is True


def test_cdp_session_never_hijacks_unrelated_tabs_and_uses_background_page(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import (
        _AttachedContext,
        _AttachedManager,
        _AttachedPage,
        _Page,
    )

    from aletheia_nexus.acquire.access.browser_engine import cdp_relay
    from aletheia_nexus.acquire.access.browser_engine import pages as engine_pages

    monkeypatch.setattr(cdp_relay, "existing_browser_relay", lambda *a, **kw: None)
    monkeypatch.setattr(
        browser.BrowserSession, "_start_popup_guard", lambda self, *a, **kw: None
    )
    from aletheia_nexus.acquire.access.models import (
        BrowserAccessAttempt,
        BrowserAttemptStatus,
    )
    from aletheia_nexus.acquire.discovery.models import FullTextCandidate

    mail_tab = _AttachedPage("https://mail.example/inbox", title="Inbox")
    other_pdf_tab = _AttachedPage(
        "https://other.example/unrelated.pdf", title="Other PDF"
    )
    other_doi_tab = _AttachedPage(
        "https://publisher.example/doi/10.1000/other-cited",
        title="Other Cited Article",
    )
    context = _AttachedContext(mail_tab, other_pdf_tab, other_doi_tab)
    created = []

    def new_bg(_ctx, **_kw):
        p = _Page()
        created.append(p)
        return p

    monkeypatch.setattr(engine_pages, "new_background_page", new_bg)
    monkeypatch.setattr(
        browser, "_load_playwright", lambda: lambda: _AttachedManager(context)
    )
    observed = []

    def fake_attempt(_ctx, page_value, *, source, **kwargs):
        observed.append((page_value, source.url, kwargs["_navigate_source"]))
        return BrowserAccessAttempt(
            source_candidate=source,
            final_url=source.url,
            status=BrowserAttemptStatus.NO_FILE_CANDIDATES,
        )

    monkeypatch.setattr(browser, "attempt_browser_route", fake_attempt)

    with browser.BrowserSession(
        BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            cdp_endpoint="http://127.0.0.1:9222",
            cdp_resume_existing_page=True,
        )
    ) as session:
        session.acquire(
            doi="10.1000/target-paper",
            routes=[
                FullTextCandidate(
                    doi="10.1000/target-paper",
                    url="https://publisher.example/doi/10.1000/target-paper",
                    provenance=(),
                )
            ],
            output_dir=tmp_path / "out",
            expected_title="Target Paper Title",
        )

    assert len(created) == 1
    assert observed == [
        (created[0], "https://publisher.example/doi/10.1000/target-paper", True)
    ]
    assert mail_tab.closed is False and other_pdf_tab.closed is False


def test_semantic_pdf_control_excludes_reference_sections_and_other_dois():
    from aletheia_nexus.acquire.access import browser_route

    class FakeControl:
        def __init__(self, text, *, href="", data_doi="", in_ref=False):
            self.text = text
            self.href = href
            self.data_doi = data_doi
            self.in_ref = in_ref
            self.clicked = False

        def is_visible(self):
            return True

        def inner_text(self, timeout=0):
            return self.text

        def get_attribute(self, name, timeout=0):
            return {"href": self.href, "data-doi": self.data_doi}.get(name)

        def evaluate(self, expr, timeout=0):
            if "reference" in expr:
                return self.in_ref
            return False

        def click(self, timeout=0):
            self.clicked = True

    class FakeLocator:
        def __init__(self, items):
            self.items = items

        def count(self):
            return len(self.items)

        def nth(self, idx):
            return self.items[idx]

    ref_section_ctrl = FakeControl("Download PDF", href="/files/ref1.pdf", in_ref=True)
    cited_doi_ctrl = FakeControl(
        "Download PDF", href="/doi/pdf/10.1000/cited-reference"
    )
    target_ctrl = FakeControl("View PDF", href="/doi/pdf/10.1000/target-article")

    assert (
        browser_route._click_semantic_pdf_control_from_locator(
            FakeLocator([ref_section_ctrl, cited_doi_ctrl]),
            target_doi="10.1000/target-article",
        )
        is False
    )
    assert ref_section_ctrl.clicked is False
    assert cited_doi_ctrl.clicked is False

    assert (
        browser_route._click_semantic_pdf_control_from_locator(
            FakeLocator([ref_section_ctrl, cited_doi_ctrl, target_ctrl]),
            target_doi="10.1000/target-article",
        )
        is True
    )
    assert ref_section_ctrl.clicked is False
    assert cited_doi_ctrl.clicked is False
    assert target_ctrl.clicked is True


def test_allow_fake_ip_validation_and_service_passthrough(monkeypatch, tmp_path):
    from aletheia_nexus.acquire.access import service as access_service
    from aletheia_nexus.acquire.access.security import validate_browser_network_url
    from aletheia_nexus.acquire.fulltext.models import RetrievedResource
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        FullTextAcquisitionStatus,
        MultiRouteAcquisitionResult,
    )

    with pytest.raises(ValueError):
        validate_browser_network_url("https://198.18.0.10/article")
    assert (
        validate_browser_network_url("https://198.18.0.10/article", allow_fake_ip=True)
        == "https://198.18.0.10/article"
    )
    with pytest.raises(ValueError):
        validate_browser_network_url("http://198.18.0.10/article", allow_fake_ip=True)
    for blocked in (
        "https://127.0.0.1/a",
        "https://10.0.0.1/a",
        "https://169.254.169.254/a",
        "https://localhost/a",
        "https://printer.local/a",
    ):
        with pytest.raises(ValueError):
            validate_browser_network_url(blocked, allow_fake_ip=True)

    seen = []

    def fake_acquire(doi, **kwargs):
        seen.append(kwargs.get("allow_fake_ip", False))
        return MultiRouteAcquisitionResult(
            doi=doi,
            status=FullTextAcquisitionStatus.EXHAUSTED,
            discovery=SimpleNamespace(doi=doi, candidates=(), providers=()),
        )

    monkeypatch.setattr(access_service, "acquire_full_text", fake_acquire)
    res = access_service.acquire_full_text_maximized(
        "10.1000/fake-ip-test",
        output_dir=tmp_path,
        public_only=True,
        allow_fake_ip=True,
    )
    assert res.status is not None
    assert seen == [True]
    assert isinstance(RetrievedResource, type)


@pytest.mark.browser_live
def test_external_cdp_guard_scopes_to_owned_adopted_and_popup_pages_real_chromium(
    monkeypatch, tmp_path
):
    import socket
    import subprocess
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    from playwright.sync_api import sync_playwright

    from aletheia_nexus.acquire.access import security
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        fixed_portable_browser,
    )
    from aletheia_nexus.acquire.access.models import BrowserAttemptStatus
    from aletheia_nexus.cli import _cdp_ready

    forbidden_hits = []

    class ForbiddenHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            forbidden_hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"PRIVATE_TARGET_REACHED")

        def log_message(self, *_):
            pass

    class PublisherHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/app":
                body = b"<title>Local User App</title><body>User App</body>"
                ctype = "text/html"
            elif self.path == "/article":
                body = (
                    b"<html><head><title>Target Article</title>"
                    b'<meta name="citation_doi" content="10.1000/owned-cdp">'
                    b"</head><body>"
                    b'<button id="pop_bad" onclick="window.open(\'/redir-unsafe\')">pop</button>'
                    b'<button id="pop_ok" onclick="window.open(\'/safe-popup\')">ok</button>'
                    b"</body></html>"
                )
                ctype = "text/html"
            elif self.path == "/safe-popup":
                body = b"<title>Safe Popup</title><p>ok</p>"
                ctype = "text/html"
            elif self.path == "/redir-unsafe":
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{forbidden_srv.server_port}/from-redir",
                )
                self.end_headers()
                return
            elif self.path == "/sub-check":
                body = f'<title>Sub</title><img src="http://127.0.0.1:{forbidden_srv.server_port}/sub.png">'.encode(
                    "utf-8"
                )
                ctype = "text/html"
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

    forbidden_srv = ThreadingHTTPServer(("127.0.0.1", 0), ForbiddenHandler)
    pub_srv = ThreadingHTTPServer(("127.0.0.1", 0), PublisherHandler)
    threading.Thread(target=forbidden_srv.serve_forever, daemon=True).start()
    threading.Thread(target=pub_srv.serve_forever, daemon=True).start()
    pub_base = f"http://127.0.0.1:{pub_srv.server_port}"
    forbidden_base = f"http://127.0.0.1:{forbidden_srv.server_port}"

    real_validate = security.validate_browser_network_url

    def allow_only_pub_srv(url, *, allow_fake_ip=False):
        parsed = urlsplit(str(url))
        if (
            parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
            and parsed.port == pub_srv.server_port
        ):
            return str(url)
        return (
            real_validate(url, allow_fake_ip=True)
            if allow_fake_ip
            else real_validate(url)
        )

    monkeypatch.setattr(browser, "validate_browser_network_url", allow_only_pub_srv)
    monkeypatch.setattr(security, "validate_browser_network_url", allow_only_pub_srv)

    executable = fixed_portable_browser()
    if executable is None:
        with sync_playwright() as p:
            executable = Path(p.chromium.executable_path)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    profile_dir = tmp_path / "ext-profile"
    proc = subprocess.Popen(
        [
            str(executable),
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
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

        preexisting_route_hits = []
        session = browser.BrowserSession(
            BrowserAccessConfig(
                profile_root=tmp_path / "an-config",
                profile_name="ext-probe",
                cdp_endpoint=endpoint,
                navigation_timeout=5,
            )
        )
        try:
            context = session._ensure_started()
            user_tab = context.pages[0]
            user_tab.route(
                "**/user-mock",
                lambda route: (
                    preexisting_route_hits.append(route.request.url),
                    route.fulfill(
                        status=200, content_type="text/plain", body="MOCK_OK"
                    ),
                ),
            )
            assert user_tab.goto(pub_base + "/app").status == 200
            assert user_tab.goto(forbidden_base + "/user-local").status == 200
            assert user_tab.goto(pub_base + "/user-mock").text() == "MOCK_OK"
            assert preexisting_route_hits

            # User-opened tab while AN is attached must also remain unblocked.
            user_new_tab = context.new_page()
            assert user_new_tab.goto(forbidden_base + "/user-new-tab").status == 200

            # AN-owned background page blocks direct, 3xx redirect, and subresource SSRF.
            owned = session.new_background_page()
            with pytest.raises(Exception):
                owned.goto(forbidden_base + "/owned-direct")
            owned_redir = session.new_background_page()
            with pytest.raises(Exception):
                owned_redir.goto(pub_base + "/redir-unsafe")
            owned_sub = session.new_background_page()
            owned_sub.goto(pub_base + "/sub-check")
            owned_sub.wait_for_timeout(150)

            # Controlled popup initial 3xx redirect race is blocked before hitting target!
            owned_pop = session.new_background_page()
            owned_pop.goto(pub_base + "/article")
            with context.expect_page() as pop_bad_info:
                owned_pop.click("#pop_bad")
            pop_bad = pop_bad_info.value
            pop_bad.wait_for_timeout(250)
            assert "PRIVATE_TARGET_REACHED" not in pop_bad.content()

            with context.expect_page() as pop_ok_info:
                owned_pop.click("#pop_ok")
            pop_ok = pop_ok_info.value
            pop_ok.wait_for_load_state("domcontentloaded")
            assert pop_ok.title() == "Safe Popup"

            # AN-adopted page is guarded while acquired, then released on close without closing tab.
            adopted_tab = context.new_page()
            adopted_tab.goto(pub_base + "/article")
            from aletheia_nexus.acquire.access import browser_route

            monkeypatch.setattr(
                browser_route,
                "attempt_browser_route",
                lambda *a, **kw: SimpleNamespace(
                    source_candidate=kw["source"],
                    final_url=adopted_tab.url,
                    status=BrowserAttemptStatus.NO_FILE_CANDIDATES,
                    challenge_history=(),
                    file_attempts=(),
                    result=None,
                ),
            )
            monkeypatch.setattr(
                browser,
                "attempt_browser_route",
                lambda *a, **kw: SimpleNamespace(
                    source_candidate=kw["source"],
                    final_url=adopted_tab.url,
                    status=BrowserAttemptStatus.NO_FILE_CANDIDATES,
                    challenge_history=(),
                    file_attempts=(),
                    result=None,
                ),
            )
            session._register_controlled_page(adopted_tab, adopted=True)
            with pytest.raises(Exception):
                adopted_tab.goto(forbidden_base + "/adopted-blocked")

            assert not any(
                p in forbidden_hits
                for p in (
                    "/owned-direct",
                    "/from-redir",
                    "/sub.png",
                    "/adopted-blocked",
                )
            )
        finally:
            session.close()

        # After BrowserSession.close(), adopted & user tabs remain alive and unguarded.
        with sync_playwright() as p:
            reattached = p.chromium.connect_over_cdp(endpoint)
            ctx = reattached.contexts[0]
            assert any(not pg.is_closed() and "/article" in pg.url for pg in ctx.pages)
            assert ctx.pages[0].goto(forbidden_base + "/after-close").status == 200
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        forbidden_srv.shutdown()
        forbidden_srv.server_close()
        pub_srv.shutdown()
        pub_srv.server_close()


@pytest.mark.browser_live
def test_external_cdp_host_resolver_popup_3xx_redirect_to_loopback_blocked_without_monkeypatch(
    tmp_path,
):
    import socket
    import subprocess
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from playwright.sync_api import sync_playwright

    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        CdpDownloadCapture,
    )
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        fixed_portable_browser,
    )
    from aletheia_nexus.cli import _cdp_ready

    secret_hits = []
    attachment_bytes = b"%PDF-1.4\nHOST_RESOLVER_ATTACHMENT"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/app":
                body = b"<title>Local App</title><body>Unrelated App</body>"
                ctype = "text/html"
            elif self.path == "/opener":
                body = (
                    b"<html><head><title>Mapped Public Host</title></head><body>"
                    b'<a id="link_bad" target="_blank" href="/redir-private">link</a>'
                    b'<button id="win_bad" onclick="window.open(\'/redir-private\')">win</button>'
                    b"</body></html>"
                )
                ctype = "text/html"
            elif self.path == "/redir-private":
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{srv.server_port}/secret"
                )
                self.end_headers()
                return
            elif self.path == "/secret":
                secret_hits.append(self.path)
                body = b"PRIVATE_SECRET_REACHED"
                ctype = "text/plain"
            elif self.path == "/owned-attachment.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="owned.pdf"'
                )
                self.send_header("Content-Length", str(len(attachment_bytes)))
                self.end_headers()
                self.wfile.write(attachment_bytes)
                return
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
    port_srv = srv.server_port

    executable = fixed_portable_browser()
    if executable is None:
        with sync_playwright() as p:
            executable = Path(p.chromium.executable_path)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cdp_port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{cdp_port}"
    proc = subprocess.Popen(
        [
            str(executable),
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={tmp_path / 'cdp-host-map'}",
            "--host-resolver-rules=MAP an-probe.example 127.0.0.1",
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

        route_hits = []
        session = browser.BrowserSession(
            BrowserAccessConfig(
                profile_root=tmp_path / "an-config",
                profile_name="host-map-probe",
                cdp_endpoint=endpoint,
                navigation_timeout=5,
            )
        )
        try:
            context = session._ensure_started()
            user_tab = context.pages[0]
            user_tab.route(
                "**/unrelated-route",
                lambda route: (
                    route_hits.append(route.request.url),
                    route.fulfill(
                        status=200, content_type="text/plain", body="USER_ROUTE_OK"
                    ),
                ),
            )
            assert user_tab.goto(f"http://127.0.0.1:{port_srv}/app").status == 200
            assert (
                user_tab.goto(f"http://127.0.0.1:{port_srv}/unrelated-route").text()
                == "USER_ROUTE_OK"
            )
            assert route_hits

            owned = session.new_background_page()
            assert (
                owned.goto(f"http://an-probe.example:{port_srv}/opener").status == 200
            )

            with context.expect_page() as link_pop_info:
                owned.click("#link_bad")
            link_pop = link_pop_info.value
            link_pop.wait_for_timeout(250)
            assert "PRIVATE_SECRET_REACHED" not in link_pop.content()

            with context.expect_page() as win_pop_info:
                owned.click("#win_bad")
            win_pop = win_pop_info.value
            win_pop.wait_for_timeout(250)
            assert "PRIVATE_SECRET_REACHED" not in win_pop.content()

            assert secret_hits == []

            capture = CdpDownloadCapture(context, tmp_path / "dl", page=owned)
            try:
                assert capture.active is True
                try:
                    owned.goto(
                        f"http://an-probe.example:{port_srv}/owned-attachment.pdf"
                    )
                except Exception:
                    pass
                saved = capture.wait(owned, 2)
                assert saved is not None
                assert saved[0].read_bytes() == attachment_bytes
            finally:
                capture.close()
        finally:
            session.close()

        with sync_playwright() as p:
            reattached = p.chromium.connect_over_cdp(endpoint)
            assert (
                reattached.contexts[0]
                .pages[0]
                .goto(f"http://127.0.0.1:{port_srv}/app")
                .status
                == 200
            )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        srv.shutdown()
        srv.server_close()
