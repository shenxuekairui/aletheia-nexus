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
    paths = [root / f"chrome-{v}/chrome-win64/chrome.exe" for v in (153, 155, 156)]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.touch()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        browser_engine,
        "windows_browser_major",
        lambda p: {paths[0]: 153, paths[1]: 155, paths[2]: None}[p],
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

    routed_callbacks = []

    class GuardedContext:
        def __init__(self):
            self.pages = []
            self.closed = False

        def set_default_timeout(self, value):
            self.timeout = value

        def route(self, pattern, callback):
            assert pattern == "**/*"
            routed_callbacks.append(callback)

        def on(self, event, callback):
            pass

    class GuardedChromium:
        def __init__(self, context):
            self.browser = _AttachedBrowser(context)

        def connect_over_cdp(self, endpoint, **kwargs):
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
    monkeypatch.setattr(browser, "_load_playwright", lambda: lambda: GuardedManager(ctx))

    with browser.BrowserSession(
        BrowserAccessConfig(
            profile_root=tmp_path / "p1",
            cdp_endpoint="http://127.0.0.1:9222",
            allow_fake_ip=False,
        )
    ) as session:
        session._ensure_started()
        assert len(routed_callbacks) == 1
        guard = routed_callbacks[0]
        for bad in (
            "file:///etc/passwd",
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
            "https://publisher.example/article",
        ):
            r = Route(safe)
            guard(r)
            assert r.continued is True and r.aborted is None

    routed_callbacks.clear()
    with browser.BrowserSession(
        BrowserAccessConfig(
            profile_root=tmp_path / "p2",
            cdp_endpoint="http://127.0.0.1:9222",
            allow_fake_ip=True,
        )
    ) as session:
        session._ensure_started()
        guard = routed_callbacks[0]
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
    blocked = browser_route._install_browser_request_guard(fake_page, allow_fake_ip=True)
    r_file = Route("file:///etc/shadow")
    page_routes[0](r_file)
    assert r_file.aborted == "blockedbyclient"
    assert blocked == ["file:///etc/shadow"]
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

    from aletheia_nexus.acquire.access.browser_engine import pages as engine_pages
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

    ref_section_ctrl = FakeControl(
        "Download PDF", href="/files/ref1.pdf", in_ref=True
    )
    cited_doi_ctrl = FakeControl(
        "Download PDF", href="/doi/pdf/10.1000/cited-reference"
    )
    target_ctrl = FakeControl(
        "View PDF", href="/doi/pdf/10.1000/target-article"
    )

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
