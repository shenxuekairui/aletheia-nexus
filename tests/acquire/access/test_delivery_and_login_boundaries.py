"""Generic regressions for native PDF shells and recoverable purchase pages."""

from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import browser_route
from aletheia_nexus.acquire.access.browser_engine.viewer import (
    is_native_pdf_placeholder,
)
from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    BrowserAttemptStatus,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.acquire.discovery.models import FullTextCandidate

SHELL = b"""<!doctype html><html><body><embed name="random-id"
    src="about:blank" type="application/pdf" internalid="random-id"></body></html>"""


def test_native_shell_is_delivery_signal_not_a_corrupt_pdf(tmp_path):
    from an_testkit.browser_fakes import _pdf_bytes, _Response

    assert is_native_pdf_placeholder(SHELL)
    assert is_native_pdf_placeholder(SHELL.replace(b"random-id", b"another-length"))
    assert not is_native_pdf_placeholder(_pdf_bytes())
    assert not is_native_pdf_placeholder(b"<html>Sign in to access</html>")
    assert not is_native_pdf_placeholder(SHELL.replace(b"about:blank", b"/real.pdf"))
    attempt = browser_route._browser_response_to_file_attempt(
        _Response(SHELL),
        parent=FullTextCandidate(
            doi="10.1000/example", url="https://example.org/a", provenance=()
        ),
        source_page_url="https://example.org/a",
        output_dir=tmp_path,
        expected_title="Target article",
        config=BrowserAccessConfig(),
    )
    assert attempt.result is None
    assert attempt.error.startswith("NativePdfViewerPlaceholder:")
    assert not list(tmp_path.rglob("*.pdf"))


@pytest.mark.parametrize("matches", [True, False])
@pytest.mark.parametrize("url_source", ["frame", "plugin"])
def test_generic_pdf_filename_requires_matching_browser_frame(matches, url_source):
    import json

    from aletheia_nexus.acquire.access.browser_engine.viewer import (
        _viewer_for_document_url,
    )

    expected = "https://cdn.example/documents/unique-article/main.pdf?signature=one"
    targets = [
        {
            "targetId": key,
            "type": "webview",
            "title": "main.pdf",
            "url": "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html",
        }
        for key in ("unrelated", "owned")
    ]

    class Session:
        detached = []

        def on(self, event, callback):
            self.callback = callback

        def remove_listener(self, event, callback):
            assert callback is self.callback

        def send(self, method, params):
            if method == "Target.attachToTarget":
                return {"sessionId": params["targetId"]}
            if method == "Target.detachFromTarget":
                self.detached.append(params["sessionId"])
            if method == "Target.sendMessageToTarget":
                command = json.loads(params["message"])
                document = (
                    expected
                    if matches and params["sessionId"] == "owned"
                    else "https://cdn.example/other/main.pdf"
                )
                result = (
                    {"result": {"value": document if url_source == "plugin" else None}}
                    if command["method"] == "Runtime.evaluate"
                    else {
                        "frameTree": {
                            "frame": {"url": targets[0]["url"]},
                            "childFrames": [{"frame": {"url": document}}]
                            if url_source == "frame"
                            else [],
                        }
                    }
                )
                self.callback(
                    {
                        "sessionId": params["sessionId"],
                        "message": json.dumps(
                            {
                                "id": command["id"],
                                "result": result,
                            }
                        ),
                    }
                )

    session = Session()
    page = SimpleNamespace(url=expected)
    result = _viewer_for_document_url(session, page, targets, timeout=1)
    assert result == (targets[1] if matches else None)
    assert session.detached == ["unrelated", "owned"]


class Control:
    def __init__(self, text, href, visible=True):
        self.text, self.href, self.visible = text, href, visible
        self.clicked = False

    def inner_text(self, **kwargs):
        return self.text

    def get_attribute(self, name, **kwargs):
        return self.href if name == "href" else None

    def is_visible(self):
        return self.visible

    def click(self, **kwargs):
        self.clicked = True


class Controls:
    def __init__(self, items):
        self.items = items

    def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]


class LoginPage:
    url = "https://publisher.example/article"
    frames = []

    def __init__(self, controls):
        self.controls = controls

    def get_by_role(self, role, name):
        return Controls(
            [c for c in self.controls if role == "link" and name.search(c.text)]
        )


@pytest.mark.parametrize(
    "label", ["Publisher Library login", "Sign in with your account", "读者登录"]
)
def test_branded_login_at_purchase_boundary_is_recoverable(monkeypatch, label):
    control = Control(label, "https://publisher.example/signin")
    page = LoginPage([control])
    monkeypatch.setattr(
        browser_route,
        "_page_snapshot",
        lambda p: (
            "Target article",
            p.url,
            "Purchase this article Login",
            "<main>Access options</main>",
        ),
    )
    report = browser_route._report_for_page(page)
    assert report.kind == ChallengeKind.AUTHENTICATION
    assert browser_route._PURCHASE_LOGIN_OPTION in report.evidence
    assert not control.clicked
    assert browser_route._click_reader_login_link(page)
    assert control.clicked


@pytest.mark.parametrize(
    "text,visible,label,href,expected",
    [
        ("Article abstract", True, "Publisher login", "/login", ChallengeKind.NONE),
        (
            "Purchase this article",
            False,
            "Publisher login",
            "/login",
            ChallengeKind.ENTITLEMENT,
        ),
        (
            "Purchase this article",
            True,
            "Sign in or purchase",
            "/purchase",
            ChallengeKind.ENTITLEMENT,
        ),
        (
            "Your institution does not have access. Purchase this article",
            True,
            "Publisher login",
            "/login",
            ChallengeKind.ENTITLEMENT,
        ),
        (
            "Purchase this article",
            True,
            "Publisher login",
            "javascript:openLogin()",
            ChallengeKind.ENTITLEMENT,
        ),
        (
            "Verify you are human. Purchase this article",
            True,
            "Publisher login",
            "/login",
            ChallengeKind.CAPTCHA,
        ),
    ],
)
def test_login_rule_requires_recoverable_boundary_and_visible_safe_action(
    monkeypatch, text, visible, label, href, expected
):
    control = Control(label, href, visible)
    page = LoginPage([control])
    monkeypatch.setattr(
        browser_route, "_page_snapshot", lambda p: ("Article", p.url, text, "<main/>")
    )
    assert browser_route._report_for_page(page).kind == expected
    assert not control.clicked


def test_purchase_login_is_followed_before_waiting(monkeypatch, tmp_path):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    page = _RoutePage("https://publisher.example/article")
    context = _RouteContext(page)
    boundary = ChallengeReport(
        ChallengeKind.AUTHENTICATION, (browser_route._PURCHASE_LOGIN_OPTION,)
    )
    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: boundary)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: False
    )
    clicks = []
    monkeypatch.setattr(
        browser_route, "_click_reader_login_link", lambda p: clicks.append(p) or True
    )

    def wait(p, **kwargs):
        assert clicks == [page]
        return boundary, (boundary,), True

    monkeypatch.setattr(browser_route, "_resolve_external_auth_page", wait)
    result = browser_route._run_institution_handoff(
        context, page, config=BrowserAccessConfig()
    )
    assert result[0] and result[2] and result[3] == boundary


@pytest.mark.parametrize(
    "matching_article,pdf_visible,same_query",
    [
        (True, True, True),
        (True, True, False),
        (False, True, True),
        (True, False, True),
    ],
)
def test_existing_article_tab_can_complete_login_but_unrelated_tab_cannot(
    monkeypatch, tmp_path, matching_article, pdf_visible, same_query
):
    from an_testkit.browser_fakes import _RoutePage

    auth = _RoutePage("https://idp.example/login")
    article = _RoutePage(
        "https://publisher.example/article/"
        + ("target" if matching_article else "other")
        + ("?article=one" if same_query else "?article=other")
    )
    context = SimpleNamespace(pages=[auth, article])
    gate = ChallengeReport(ChallengeKind.AUTHENTICATION)
    clear = ChallengeReport(ChallengeKind.NONE)
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: gate if p is auth else clear
    )
    monkeypatch.setattr(
        browser_route, "_has_visible_pdf_control", lambda p: pdf_visible
    )
    returned = []
    result, _, _ = browser_route._resolve_external_auth_page(
        auth,
        source_host="publisher.example",
        context=context,
        existing_page_ids={id(auth), id(article)},
        origin_url="https://publisher.example/article/target/pdf?article=one",
        config=BrowserAccessConfig(interactive=False),
        returned_pages=returned,
    )
    if matching_article and pdf_visible and same_query:
        assert result.kind == ChallengeKind.NONE
        assert returned == [article]
    else:
        assert result.kind != ChallengeKind.NONE
        assert returned == []


def test_handoff_resumes_observed_article_instead_of_stale_login_tab(monkeypatch):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    page = _RoutePage("https://publisher.example/article/target/pdf")
    article = _RoutePage("https://publisher.example/article/target")
    context = _RouteContext(page)
    context.pages.append(article)
    boundary = ChallengeReport(
        ChallengeKind.AUTHENTICATION, (browser_route._PURCHASE_LOGIN_OPTION,)
    )
    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: boundary)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: False
    )

    def click(p):
        p.url = "https://idp.example/login"
        return True

    monkeypatch.setattr(browser_route, "_click_reader_login_link", click)

    def resolve(p, returned_pages, **kwargs):
        returned_pages.append(article)
        return ChallengeReport(ChallengeKind.NONE), (), True

    monkeypatch.setattr(browser_route, "_resolve_external_auth_page", resolve)
    result = browser_route._run_institution_handoff(
        context, page, config=BrowserAccessConfig()
    )
    assert result[3].kind == ChallengeKind.NONE
    assert page.goto_calls == [article.url]


@pytest.mark.parametrize("popup_mode", [False, True])
@pytest.mark.parametrize(
    "gate", [ChallengeKind.NONE, ChallengeKind.CAPTCHA, ChallengeKind.ENTITLEMENT]
)
def test_post_click_viewer_is_saved_before_closing_but_access_gate_is_preserved(
    monkeypatch, tmp_path, popup_mode, gate
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    title = "Electrochemical reduction of carboxylic acids"
    page = _RoutePage("https://publisher.example/article")
    popup = _RoutePage("https://cdn.example/target.pdf")
    closed = []
    popup.close = lambda: closed.append(True)
    popup.is_closed = lambda: bool(closed)
    context = _RouteContext(page)
    clicked = []
    clear = ChallengeReport(ChallengeKind.NONE)

    def report(p):
        return (
            ChallengeReport(gate)
            if clicked and (not popup_mode or p is popup)
            else clear
        )

    monkeypatch.setattr(browser_route, "_report_for_page", report)
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **k: (report(p), (report(p),), False),
    )
    monkeypatch.setattr(browser_route, "_auth_wait_report", lambda p, r, **k: r)
    monkeypatch.setattr(
        browser_route,
        "_observe_pdf_popups",
        lambda *a, **k: ((), (ChallengeReport(gate),), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda h: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **k: SimpleNamespace(status=SimpleNamespace(value="MATCH"), evidence=()),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **k: ())
    monkeypatch.setattr(
        browser_route, "_trigger_embedded_pdf_frame_fetch", lambda *a, **k: None
    )
    monkeypatch.setattr(
        browser_route, "_trigger_pdf_viewer_same_origin_fetch", lambda *a, **k: False
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a: None
    )
    monkeypatch.setattr(
        browser_route,
        "_run_institution_handoff",
        lambda *a, **k: (False, (), False, clear),
    )

    def click(p):
        clicked.append(True)
        if popup_mode:
            context.pages.append(popup)
        else:
            page.url = "https://cdn.example/target.pdf"
        return True

    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", click)
    saved = []

    def save(c, p, **k):
        if not clicked or popup_mode and p is page:
            return None
        assert gate == ChallengeKind.NONE
        assert not closed
        saved.append(p)
        stage = tmp_path / "stage"
        stage.mkdir()
        path = stage / "native.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        writer.add_metadata({"/Title": title})
        writer.write(path)
        return path, stage

    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", save)
    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(doi="10.1000/example", url=page.url, provenance=()),
        output_dir=tmp_path / "output",
        expected_title=title,
        config=BrowserAccessConfig(),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )
    assert (result.status == BrowserAttemptStatus.VERIFIED) == (
        gate == ChallengeKind.NONE
    )
    assert len(saved) == (1 if gate == ChallengeKind.NONE else 0)
    if popup_mode:
        assert bool(closed) == (gate == ChallengeKind.NONE)


def test_institution_wait_does_not_fallback_to_personal_reader_login(monkeypatch):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    page = _RoutePage("https://publisher.example/article")
    context = _RouteContext(page)
    sso = ChallengeReport(ChallengeKind.SSO, ("Institutional sign in",))
    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: sso)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: True
    )
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda p: False
    )
    monkeypatch.setattr(
        browser_route,
        "_click_reader_login_link",
        lambda p: pytest.fail("Personal reader login fallback must never be invoked"),
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_external_auth_page",
        lambda p, **kwargs: (sso, (sso,), True),
    )

    clicked, history, used, report = browser_route._run_institution_handoff(
        context, page, config=BrowserAccessConfig()
    )
    assert clicked is True and used is True
    assert report == sso
    assert history == (sso,)
    assert (
        browser_route._status_from_challenge(report)
        == BrowserAttemptStatus.INTERACTION_REQUIRED
    )


def test_async_rendered_institution_control_is_caught_by_bounded_wait(monkeypatch):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    page = _RoutePage("https://publisher.example/article")
    context = _RouteContext(page)
    wait_calls = []
    page.wait_for_timeout = lambda ms: wait_calls.append(ms)
    sso = ChallengeReport(ChallengeKind.SSO, ("Institutional sign in",))
    click_attempts = 0

    def delayed_click(target_page):
        nonlocal click_attempts
        assert target_page is page
        click_attempts += 1
        return click_attempts >= 3

    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: sso)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", delayed_click
    )
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda p: False
    )
    monkeypatch.setattr(browser_route, "_has_visible_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route,
        "_resolve_external_auth_page",
        lambda p, **kwargs: (sso, (sso,), True),
    )

    clicked, history, used, report = browser_route._run_institution_handoff(
        context,
        page,
        config=BrowserAccessConfig(interactive=True, interaction_timeout=0.05),
    )
    assert clicked is True
    assert used is True
    assert click_attempts == 3
    assert wait_calls == [250.0, 250.0, 1000]
    assert report == sso
    assert history == (sso,)

    # Closed page must abort bounded wait immediately without retrying.
    closed_page = _RoutePage("https://publisher.example/closed")
    closed_page.is_closed = lambda: True
    closed_waits = []
    closed_page.wait_for_timeout = lambda ms: closed_waits.append(ms)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: False
    )
    assert browser_route._wait_for_institution_control(closed_page) is False
    assert closed_waits == []


@pytest.mark.parametrize(
    "interactive,timeout,expected_status",
    [
        (True, 0.05, BrowserAttemptStatus.INTERACTION_REQUIRED),
        (False, 0.0, BrowserAttemptStatus.NO_FILE_CANDIDATES),
    ],
)
def test_missing_institution_control_hands_off_only_when_interactive(
    monkeypatch, tmp_path, interactive, timeout, expected_status
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    page = _RoutePage("https://publisher.example/article")
    context = _RouteContext(page)
    callback_events = []

    monkeypatch.setattr(
        browser_route, "validate_browser_network_url", lambda value, **kw: value
    )
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_has_visible_pdf_control", lambda p: False)
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: False
    )
    monkeypatch.setattr(
        browser_route,
        "_click_reader_login_link",
        lambda p, **kw: pytest.fail(
            "_click_reader_login_link must not run when purchase login option is absent"
        ),
    )
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda p: False
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )

    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.1000/manual-takeover",
            url="https://publisher.example/article",
            provenance=(),
        ),
        output_dir=tmp_path,
        expected_title="Target article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=interactive,
            interaction_timeout=timeout,
            poll_interval=0.01,
            interaction_callback=lambda report, url: callback_events.append(
                (report, url)
            ),
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert result.status == expected_status
    if interactive:
        assert result.interaction_used is True
        assert callback_events
        assert callback_events[0][0].kind == ChallengeKind.AUTHENTICATION
        assert any("manual takeover" in ev for ev in callback_events[0][0].evidence)
        assert result.challenge_history[-1].kind == ChallengeKind.AUTHENTICATION
    else:
        assert callback_events == []


def test_allow_fake_ip_passthrough_for_runtime_pdf_and_reader_login(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    # Part A: _click_reader_login_link forwards allow_fake_ip through _run_institution_handoff.
    fake_ip_login = Control("Publisher login", "https://198.18.0.5/reader-login")
    login_page = LoginPage([fake_ip_login])
    login_page.url = "https://198.18.0.5/article"
    login_page.wait_for_timeout = lambda ms: None
    login_context = _RouteContext(login_page)

    assert browser_route._click_reader_login_link(login_page) is False
    assert fake_ip_login.clicked is False
    assert (
        browser_route._click_reader_login_link(login_page, allow_fake_ip=True) is True
    )
    assert fake_ip_login.clicked is True

    fake_ip_login.clicked = False
    purchase_auth = ChallengeReport(
        ChallengeKind.AUTHENTICATION, (browser_route._PURCHASE_LOGIN_OPTION,)
    )
    monkeypatch.setattr(browser_route, "_report_for_page", lambda p: purchase_auth)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: False
    )
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda p: False
    )
    monkeypatch.setattr(browser_route, "_has_visible_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route,
        "_resolve_external_auth_page",
        lambda p, **kwargs: (purchase_auth, (purchase_auth,), True),
    )

    clicked, _, used, report = browser_route._run_institution_handoff(
        login_context,
        login_page,
        config=BrowserAccessConfig(profile_root=tmp_path, allow_fake_ip=True),
    )
    assert clicked is True and used is True
    assert fake_ip_login.clicked is True
    assert report == purchase_auth

    # Part B: runtime publisher PDF promotion passes allow_fake_ip=True to _runtime_publisher_pdf_candidate.
    article_page = _RoutePage("https://198.18.0.5/article/10.1000/fake-ip")
    article_context = _RouteContext(article_page)
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route,
        "canonical_pdf_route",
        lambda doi, page_url: ("https://198.18.0.5/article.pdf", "publisher-pdf"),
    )

    runtime_calls = []
    orig_runtime_pdf = browser_route._runtime_publisher_pdf_candidate

    def spied_runtime_pdf(parent, page_url, **kwargs):
        runtime_calls.append((page_url, kwargs))
        if len(runtime_calls) == 1:
            return None
        return orig_runtime_pdf(parent, page_url, **kwargs)

    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", spied_runtime_pdf
    )

    def goto_spy(target_url, **kwargs):
        article_page.goto_calls.append(target_url)
        article_page.url = target_url
        return SimpleNamespace(status=200, headers={}, url=target_url)

    article_page.goto = goto_spy

    result = browser_route.attempt_browser_route(
        article_context,
        article_page,
        source=FullTextCandidate(
            doi="10.1000/fake-ip",
            url="https://198.18.0.5/article/10.1000/fake-ip",
            provenance=(),
        ),
        output_dir=tmp_path / "articles",
        expected_title="Fake IP Article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            allow_fake_ip=True,
            interactive=False,
            interaction_timeout=0.0,
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert len(runtime_calls) >= 2
    assert runtime_calls[1][1].get("allow_fake_ip") is True
    assert "https://198.18.0.5/article.pdf" in article_page.goto_calls
    assert result.status == BrowserAttemptStatus.RETRIEVAL_FAILED


def _fake_link_locator(links):
    class _LinkItem:
        def __init__(self, spec):
            self._spec = spec

        def is_visible(self):
            return self._spec.get("visible", True)

        def inner_text(self, **kw):
            return self._spec.get("text", "")

        def text_content(self, **kw):
            return self._spec.get("text", "")

        def get_attribute(self, attr, **kw):
            return self._spec.get(attr)

        def evaluate(self, script, **kw):
            return False

    class _LinkLocator:
        def count(self):
            return len(links)

        def nth(self, idx):
            return _LinkItem(links[idx])

    return _LinkLocator()


def test_doaj_index_page_follows_read_online_without_manual_takeover(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    doaj_url = "https://doaj.org/article/5de6633f63e746af90b11b2e0f848897"
    publisher_url = (
        "https://zjdl.cbpt.cnki.net/WKE/WebPublication/wkTextContent.aspx?colType=4"
    )
    page = _RoutePage(doaj_url)
    page.locator = lambda selector: (
        _fake_link_locator(
            [
                {"text": "Login", "href": "https://doaj.org/account/login"},
                {"text": "READ ONLINE", "href": publisher_url},
            ]
        )
        if selector == "a[href]"
        else _fake_link_locator([])
    )
    context = _RouteContext(page)

    def goto_spy(target_url, **kwargs):
        page.goto_calls.append(target_url)
        page.url = target_url
        return SimpleNamespace(status=200, headers={}, url=target_url)

    page.goto = goto_spy

    monkeypatch.setattr(
        browser_route, "validate_browser_network_url", lambda value, **kw: value
    )
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_has_visible_pdf_control", lambda p: False)
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        browser_route,
        "_run_institution_handoff",
        lambda *a, **kw: pytest.fail(
            "DOAJ public index follow must never enter institutional login / manual takeover"
        ),
    )

    callback_events = []
    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.19585/j.zjdl.202512007",
            url=doaj_url,
            provenance=(),
        ),
        output_dir=tmp_path / "articles",
        expected_title="Zhejiang Electric Power Article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=True,
            interaction_timeout=0.1,
            poll_interval=0.01,
            interaction_callback=lambda report, url: callback_events.append(
                (report, url)
            ),
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert publisher_url in page.goto_calls
    assert result.status == BrowserAttemptStatus.NO_FILE_CANDIDATES
    assert result.interaction_used is False
    assert callback_events == []
    assert "Followed visible full-text landing link" in result.evidence


def test_doaj_index_page_without_pdf_or_landing_link_returns_no_file_candidates(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    doaj_url = "https://doaj.org/article/5de6633f63e746af90b11b2e0f848897"
    page = _RoutePage(doaj_url)
    page.locator = lambda selector: _fake_link_locator([])
    context = _RouteContext(page)

    monkeypatch.setattr(
        browser_route, "validate_browser_network_url", lambda value, **kw: value
    )
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )

    callback_events = []
    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.19585/j.zjdl.202512007",
            url=doaj_url,
            provenance=(),
        ),
        output_dir=tmp_path / "articles",
        expected_title="Zhejiang Electric Power Article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=True,
            interaction_timeout=0.1,
            poll_interval=0.01,
            interaction_callback=lambda report, url: callback_events.append(
                (report, url)
            ),
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert result.status == BrowserAttemptStatus.NO_FILE_CANDIDATES
    assert result.interaction_used is False
    assert callback_events == []


@pytest.mark.parametrize(
    "unsafe_href",
    [
        "http://127.0.0.1/secret",
        "javascript:alert(1)",
    ],
)
def test_read_online_landing_link_rejects_unsafe_ssrf_or_script_urls(
    monkeypatch, tmp_path, unsafe_href
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    doaj_url = "https://doaj.org/article/5de6633f63e746af90b11b2e0f848897"
    page = _RoutePage(doaj_url)
    page.locator = lambda selector: (
        _fake_link_locator([{"text": "READ ONLINE", "href": unsafe_href}])
        if selector == "a[href]"
        else _fake_link_locator([])
    )
    context = _RouteContext(page)

    def fake_validate(value, *, allow_fake_ip=False):
        if "127.0.0.1" in str(value) or str(value).lower().startswith("javascript:"):
            raise ValueError(f"Blocked unsafe URL: {value}")
        return value

    monkeypatch.setattr(browser_route, "validate_browser_network_url", fake_validate)
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )

    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.19585/j.zjdl.202512007",
            url=doaj_url,
            provenance=(),
        ),
        output_dir=tmp_path / "articles",
        expected_title="Zhejiang Electric Power Article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=True,
            interaction_timeout=0.1,
            poll_interval=0.01,
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert page.goto_calls == []
    assert result.status == BrowserAttemptStatus.NO_FILE_CANDIDATES


def test_chndoi_resolver_landing_skips_manual_takeover_and_returns_no_file_candidates(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    doi_url = "https://doi.org/10.19585/j.zjdl.202512007"
    chndoi_url = (
        "https://www.chndoi.org/Resolution/Handler?doi=10.19585/j.zjdl.202512007"
    )
    page = _RoutePage(chndoi_url)
    page.locator = lambda selector: (
        _fake_link_locator(
            [
                {
                    "text": "https://link.cnki.net/doi/10.19585/j.zjdl.202512007",
                    "href": "https://link.cnki.net/doi/10.19585/j.zjdl.202512007",
                },
                {
                    "text": "https://link.oversea.cnki.net/doi/10.19585/j.zjdl.202512007",
                    "href": "https://link.oversea.cnki.net/doi/10.19585/j.zjdl.202512007",
                },
            ]
        )
        if selector == "a[href]"
        else _fake_link_locator([])
    )
    context = _RouteContext(page)

    monkeypatch.setattr(
        browser_route, "validate_browser_network_url", lambda value, **kw: value
    )
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        browser_route,
        "_run_institution_handoff",
        lambda *a, **kw: pytest.fail(
            "chndoi.org resolver page must never trigger institutional login or manual takeover"
        ),
    )

    callback_events = []
    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.19585/j.zjdl.202512007",
            url=doi_url,
            provenance=(),
        ),
        output_dir=tmp_path / "articles",
        expected_title="Zhejiang Electric Power Article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=True,
            interaction_timeout=0.1,
            poll_interval=0.01,
            interaction_callback=lambda report, url: callback_events.append(
                (report, url)
            ),
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert result.status == BrowserAttemptStatus.NO_FILE_CANDIDATES
    assert result.interaction_used is False
    assert callback_events == []


def test_doi_resolver_redirected_to_publisher_still_allows_institutional_handoff(
    monkeypatch, tmp_path
):
    from an_testkit.browser_fakes import _RouteContext, _RoutePage

    doi_url = "https://doi.org/10.1002/cey2.608"
    wiley_url = "https://onlinelibrary.wiley.com/doi/10.1002/cey2.608"
    page = _RoutePage(wiley_url)
    context = _RouteContext(page)

    monkeypatch.setattr(
        browser_route, "validate_browser_network_url", lambda value, **kw: value
    )
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **kw: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kw: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kw: ())
    monkeypatch.setattr(browser_route, "_has_visible_pdf_control", lambda p: False)
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda p: False
    )
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda p: False
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a, **kw: None
    )

    callback_events = []
    result = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.1002/cey2.608",
            url=doi_url,
            provenance=(),
        ),
        output_dir=tmp_path / "articles",
        expected_title="Wiley Article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=True,
            interaction_timeout=0.05,
            poll_interval=0.01,
            interaction_callback=lambda report, url: callback_events.append(
                (report, url)
            ),
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _navigate_source=False,
    )

    assert result.status == BrowserAttemptStatus.INTERACTION_REQUIRED
    assert result.interaction_used is True
    assert callback_events
    assert callback_events[0][0].kind == ChallengeKind.AUTHENTICATION
