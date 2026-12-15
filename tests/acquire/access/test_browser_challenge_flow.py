import base64
import time
from types import SimpleNamespace

import pytest
from an_testkit.browser_fakes import _RouteContext, _RoutePage

from aletheia_nexus.acquire.access import browser_route
from aletheia_nexus.acquire.access.browser_route import (
    _resolve_page_challenge,
    _wait_until_challenge_changes,
)
from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    BrowserAttemptStatus,
    BrowserFileAttempt,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    FullTextCandidate,
)


class _Body:
    def __init__(self, page):
        self.page = page

    def inner_text(self, timeout=0):
        return self.page.current[2]


class _Page:
    def __init__(self, states):
        self.states = states
        self.index = 0

    @property
    def current(self):
        return self.states[self.index]

    @property
    def url(self):
        return self.current[1]

    def title(self):
        return self.current[0]

    def locator(self, selector):
        assert selector == "body"
        return _Body(self)

    def content(self):
        return self.current[3]

    def wait_for_timeout(self, milliseconds):
        if self.index + 1 < len(self.states):
            self.index += 1

    def is_closed(self):
        return False


class _ClosingPage(_Page):
    def wait_for_timeout(self, milliseconds):
        raise RuntimeError("TargetClosedError")


def test_thieme_pdf_redirect_to_buy_article_is_entitlement():
    response = SimpleNamespace(
        headers={"content-type": "text/html"},
        url=(
            "https://www.thieme-connect.com/products/ejournals/abstract/"
            "10.1055/a-2508-9744"
        ),
    )
    report = browser_route._challenge_from_non_pdf_response(
        response,
        b"<html><head><title>Article</title></head><body>Buy Article</body></html>",
    )

    assert report.kind == ChallengeKind.ENTITLEMENT


def test_closed_challenge_target_preserves_last_known_challenge(tmp_path):
    page = _ClosingPage(
        [
            (
                "Are you a robot?",
                "https://publisher.example/challenge",
                "Please confirm you are a human by completing the captcha challenge below.",
                '<iframe src="https://challenges.cloudflare.com/turnstile/"></iframe>',
            )
        ]
    )

    report, history, interaction_used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            interaction_timeout=1,
            poll_interval=0.001,
        ),
    )

    assert report.kind == ChallengeKind.CAPTCHA
    assert history == (
        ChallengeReport(
            kind=ChallengeKind.CAPTCHA,
            evidence=report.evidence,
        ),
    )
    assert interaction_used is True


@pytest.fixture
def polling_page(monkeypatch):
    # The page is synthetic; advance only its polling time, rather than requiring
    # several HTML classifications to finish in 10 ms on a shared CI runner.
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        browser_route, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )

    class Page(_Page):
        def wait_for_timeout(self, milliseconds):
            clock.now += milliseconds / 1000
            super().wait_for_timeout(milliseconds)

    return Page


def test_browser_native_challenge_can_clear_without_human_interaction(
    tmp_path, polling_page
):
    page = polling_page(
        [
            (
                "Verify you are human",
                "https://publisher.example/challenge",
                "Verify you are human",
                '<div class="g-recaptcha"></div>',
            ),
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            ),
        ]
    )
    report, history, interaction_used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0.01,
            interaction_timeout=0,
            poll_interval=0.001,
        ),
    )

    assert report.kind == ChallengeKind.NONE
    assert history[0].kind == ChallengeKind.CAPTCHA
    assert history[-1].kind == ChallengeKind.NONE
    assert interaction_used is False


def test_human_wait_updates_prompt_when_captcha_reveals_institution_login(tmp_path):
    sso = (
        "Institution login",
        "https://publisher.example/institutional-login?state=private-ticket",
        "Access through your institution",
        "<button>Access through your institution</button>",
    )
    page = _Page(
        [
            (
                "Verify you are human",
                "https://publisher.example/challenge",
                "Verify you are human",
                '<div class="g-recaptcha"></div>',
            ),
            sso,
            sso,
            (
                "Article",
                "https://publisher.example/article",
                "Article text",
                "<main />",
            ),
        ]
    )
    notices = []
    report, history, used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            wait_for_interaction=True,
            poll_interval=0.001,
            interaction_callback=lambda report, url: notices.append((report.kind, url)),
        ),
    )
    assert report.kind == ChallengeKind.NONE
    assert used
    assert [kind for kind, _ in notices] == [ChallengeKind.CAPTCHA, ChallengeKind.SSO]
    assert "private-ticket" not in notices[-1][1]
    assert [item.kind for item in history] == [
        ChallengeKind.CAPTCHA,
        ChallengeKind.SSO,
        ChallengeKind.NONE,
    ]


def test_transient_blank_challenge_page_does_not_count_as_cleared():
    challenge = (
        "Verify you are human",
        "https://pubs.rsc.org/en/content/articlepdf/2026/ta/test",
        "Verify you are human",
        '<div class="cf-turnstile"></div>',
    )
    page = _Page(
        [
            challenge,
            ("", challenge[1], "", "<html></html>"),
            challenge,
            ("Article", "https://pubs.rsc.org/article", "Article text", "<main />"),
        ]
    )
    initial = browser_route._report_for_page(page)
    history = [initial]

    report = _wait_until_challenge_changes(
        page,
        initial=initial,
        seconds=0.05,
        poll_interval=0.001,
        history=history,
    )

    assert report.kind == ChallengeKind.NONE
    assert [item.kind for item in history] == [
        ChallengeKind.CAPTCHA,
        ChallengeKind.NONE,
    ]


def test_incomplete_clearance_remains_challenge_after_timeout():
    class _TimedPage(_Page):
        def wait_for_timeout(self, milliseconds):
            time.sleep(milliseconds / 1000)
            super().wait_for_timeout(milliseconds)

    page = _TimedPage(
        [
            (
                "Verify you are human",
                "https://pubs.rsc.org/challenge",
                "Verify you are human",
                "",
            ),
            ("", "https://pubs.rsc.org/challenge", "", "<html></html>"),
        ]
    )
    initial = browser_route._report_for_page(page)
    history = [initial]

    report = _wait_until_challenge_changes(
        page,
        initial=initial,
        seconds=0.006,
        poll_interval=0.003,
        history=history,
    )

    assert report.kind == ChallengeKind.CAPTCHA
    assert [item.kind for item in history] == [ChallengeKind.CAPTCHA]


def test_repeated_blank_challenge_document_never_counts_as_clearance(polling_page):
    page = polling_page(
        [
            (
                "Verify you are human",
                "https://pubs.rsc.org/challenge",
                "Verify you are human",
                "",
            ),
            # Some interstitials keep a localized waiting title while the
            # verification widget reloads on the original article URL.
            *[("请稍候…", "https://pubs.rsc.org/article", "", "<html></html>")] * 4,
            *[("Just a moment…", "https://pubs.rsc.org/article", "", "")] * 4,
            ("", "https://pubs.rsc.org/article", "", "<html></html>"),
        ]
    )
    initial = browser_route._report_for_page(page)
    history = [initial]

    report = _wait_until_challenge_changes(
        page,
        initial=initial,
        seconds=0.016,
        poll_interval=0.001,
        history=history,
    )

    assert report.kind == ChallengeKind.CAPTCHA
    assert [item.kind for item in history] == [ChallengeKind.CAPTCHA]


def test_sso_handoff_calls_user_callback_and_resumes(tmp_path, polling_page):
    events = []
    page = polling_page(
        [
            (
                "Institutional sign in",
                "https://idp.example/login?state=secret",
                "Access through your institution",
                "<main>Access through your institution</main>",
            ),
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            ),
        ]
    )

    report, history, interaction_used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            interaction_timeout=0.01,
            poll_interval=0.001,
            interaction_callback=lambda challenge, url: events.append(
                (challenge.kind, url)
            ),
        ),
    )

    assert events == [
        (
            ChallengeKind.SSO,
            "https://idp.example/login?state=%5Bredacted%5D",
        )
    ]
    assert report.kind == ChallengeKind.NONE
    assert history[0].kind == ChallengeKind.SSO
    assert interaction_used is True


def test_rsc_direct_pdf_navigates_before_any_extra_request(monkeypatch, tmp_path):
    pdf_url = "https://pubs.rsc.org/en/content/articlepdf/2026/ta/example"
    page = _RoutePage("about:blank")
    source = FullTextCandidate(
        doi="10.1039/example",
        url=pdf_url,
        provenance=(),
        url_type=CandidateUrlType.PDF,
    )
    request_calls = []

    def request_pdf(*args, **kwargs):
        request_calls.append(kwargs["candidate"].url)
        raise RuntimeError("stop after first fallback request")

    monkeypatch.setattr(browser_route, "_request_pdf_candidate", request_pdf)
    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda value: ChallengeReport(kind=ChallengeKind.NONE),
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda value, *, config, return_host=None, completion_check=None: (
            ChallengeReport(kind=ChallengeKind.NONE),
            (),
            False,
        ),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kwargs: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a: None
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kwargs: ())
    monkeypatch.setattr(
        browser_route, "_trigger_embedded_pdf_frame_fetch", lambda *a, **k: None
    )
    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", lambda *a, **k: None)

    with pytest.raises(RuntimeError, match="first fallback"):
        browser_route.attempt_browser_route(
            _RouteContext(page),
            page,
            source=source,
            output_dir=tmp_path,
            expected_title="Article",
            config=BrowserAccessConfig(profile_root=tmp_path),
            session_blocked_urls=[],
            session_pdf_responses=[],
            session_downloads=[],
        )

    assert page.goto_calls == [pdf_url]
    assert request_calls == [pdf_url]


def test_pdf_endpoint_challenge_handoff_does_not_replay_http(monkeypatch, tmp_path):
    article_url = "https://publisher.example/article"
    pdf_url = "https://publisher.example/article.pdf"
    page = _RoutePage(article_url)
    context = _RouteContext(page)
    source = FullTextCandidate(
        doi="10.1000/challenge-retry",
        url=article_url,
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )
    pdf = FullTextCandidate(
        doi=source.doi,
        url=pdf_url,
        provenance=(),
        url_type=CandidateUrlType.PDF,
    )
    challenge = ChallengeReport(kind=ChallengeKind.CAPTCHA)
    request_urls = []

    def request_pdf(context_value, *, candidate, **kwargs):
        request_urls.append(candidate.url)
        return BrowserFileAttempt(candidate=candidate, error="Challenge"), challenge

    monkeypatch.setattr(browser_route, "_request_pdf_candidate", request_pdf)
    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda value: ChallengeReport(kind=ChallengeKind.NONE),
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda value, *, config, completion_check=None, return_host=None: (
            challenge
            if pdf_url in value.goto_calls
            else ChallengeReport(kind=ChallengeKind.NONE),
            (challenge,)
            if pdf_url in value.goto_calls
            else (ChallengeReport(kind=ChallengeKind.NONE),),
            True,
        ),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kwargs: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"), evidence=()
        ),
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a: None
    )
    monkeypatch.setattr(
        browser_route,
        "derive_pdf_candidates",
        lambda **kwargs: (SimpleNamespace(candidate=pdf),),
    )
    monkeypatch.setattr(
        browser_route, "_trigger_embedded_pdf_frame_fetch", lambda *a, **k: None
    )
    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", lambda *a, **k: None)

    result = browser_route.attempt_browser_route(
        context,
        page,
        source=source,
        output_dir=tmp_path,
        expected_title="Article",
        config=BrowserAccessConfig(profile_root=tmp_path),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
    )

    assert request_urls == [pdf_url]
    assert page.goto_calls == [article_url, pdf_url]
    assert result.status == BrowserAttemptStatus.INTERACTION_REQUIRED
    assert result.challenge_history[-1].kind == ChallengeKind.CAPTCHA


@pytest.mark.parametrize(
    "host,click_pdf,native_only",
    [
        ("onlinelibrary.wiley.com", False, False),
        ("onlinelibrary.wiley.com", True, False),
        ("publisher.example", True, False),
        ("publisher.example", True, True),
    ],
)
def test_pdf_fallback_order_and_budget_include_popups(
    monkeypatch, tmp_path, host, click_pdf, native_only
):
    source = FullTextCandidate(
        doi="10.1000/fallback-budget",
        url=f"https://{host}/article",
        provenance=(),
    )
    page = _RoutePage(source.url)
    context = _RouteContext(page)
    urls = [f"https://{host}/{name}.pdf" for name in ("first", "second", "third")]
    candidates = [
        FullTextCandidate(doi=source.doi, url=url, provenance=())
        for url in [urls[0], urls[0] + "#duplicate", *urls[1:]]
    ]
    events = []
    popup = _RoutePage(urls[0])
    popup.closed = False
    popup.wait_for_load_state = lambda *a, **k: None
    popup.close = lambda: setattr(popup, "closed", True)
    popup.is_closed = lambda: popup.closed

    def click(value):
        events.append("click")
        if click_pdf:
            context.pages.append(popup)
        return click_pdf

    def request(context_value, *, candidate, **kwargs):
        events.append(candidate.url)
        return BrowserFileAttempt(candidate=candidate, error="Unavailable"), None

    monkeypatch.setattr(browser_route, "_request_pdf_candidate", request)
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", click)
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda p, **k: (ChallengeReport(ChallengeKind.NONE), (), False),
    )
    monkeypatch.setattr(browser_route, "parse_html", lambda html: object())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **k: SimpleNamespace(status=SimpleNamespace(value="MATCH"), evidence=()),
    )
    monkeypatch.setattr(
        browser_route,
        "derive_pdf_candidates",
        lambda **k: tuple(SimpleNamespace(candidate=c) for c in candidates),
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a: None
    )
    monkeypatch.setattr(
        browser_route, "_trigger_embedded_pdf_frame_fetch", lambda *a, **k: None
    )
    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", lambda *a, **k: None)
    monkeypatch.setattr(
        browser_route, "_trigger_pdf_viewer_same_origin_fetch", lambda *a, **k: False
    )

    result = browser_route.attempt_browser_route(
        context,
        page,
        source=source,
        output_dir=tmp_path,
        expected_title="Target article",
        config=BrowserAccessConfig(profile_root=tmp_path, max_pdf_candidates=2),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
        _browser_native_only=native_only,
    )

    assert result.status != BrowserAttemptStatus.VERIFIED
    assert [event for event in events if event != "click"] == (
        [] if native_only else urls[:2]
    )
    assert events[0] == (
        "click" if native_only or host == "onlinelibrary.wiley.com" else urls[0]
    )
    assert result.candidates_considered == len(result.file_attempts)
    if click_pdf:
        assert popup.closed


def test_article_route_automatically_enters_institutional_sso(
    monkeypatch,
    tmp_path,
):
    page = _RoutePage("https://publisher.example/article")
    context = _RouteContext(page)
    handoff_calls = []

    monkeypatch.setattr(
        browser_route,
        "validate_browser_network_url",
        lambda value: value,
    )
    report_calls = 0

    def page_report(value):
        nonlocal report_calls
        report_calls += 1
        return ChallengeReport(
            kind=ChallengeKind.SSO if report_calls == 1 else ChallengeKind.NONE
        )

    monkeypatch.setattr(browser_route, "_report_for_page", page_report)

    def handoff(context_value, page_value, *, config, completion_check=None):
        handoff_calls.append((context_value, page_value))
        return (
            True,
            (
                ChallengeReport(kind=ChallengeKind.SSO),
                ChallengeReport(kind=ChallengeKind.NONE),
            ),
            False,
            ChallengeReport(kind=ChallengeKind.NONE),
        )

    monkeypatch.setattr(browser_route, "_run_institution_handoff", handoff)
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda page_value, *, config, return_host=None, completion_check=None: (
            ChallengeReport(kind=ChallengeKind.NONE),
            (ChallengeReport(kind=ChallengeKind.NONE),),
            False,
        ),
    )
    monkeypatch.setattr(
        browser_route,
        "parse_html",
        lambda html: object(),
    )
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **kwargs: SimpleNamespace(
            status=SimpleNamespace(value="MATCH"),
            evidence=(),
        ),
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **kwargs: ())
    monkeypatch.setattr(
        browser_route,
        "_click_semantic_pdf_control",
        lambda page: False,
    )

    candidate = FullTextCandidate(
        doi="10.1000/institution-route",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )
    result = browser_route.attempt_browser_route(
        context,
        page,
        source=candidate,
        output_dir=tmp_path,
        expected_title="Target article",
        config=BrowserAccessConfig(
            profile_root=tmp_path / "profiles",
            interactive=False,
            auto_challenge_grace=0,
            interaction_timeout=0,
        ),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
    )

    assert handoff_calls == [(context, page)]
    assert page.goto_calls == ["https://publisher.example/article"]
    assert result.status == BrowserAttemptStatus.NO_FILE_CANDIDATES
    assert result.evidence[0] == (
        "Institutional access handoff completed; current browser page resumed"
    )
    assert [report.kind for report in result.challenge_history] == [
        ChallengeKind.SSO,
        ChallengeKind.NONE,
    ]


class _InstitutionControl:
    def __init__(self, text="", *, aria_label=None, title=None, href=None):
        self.text = text
        self.attributes = {
            "aria-label": aria_label,
            "title": title,
            "href": href,
        }
        self.clicked = False

    def inner_text(self, timeout=0):
        return self.text

    def get_attribute(self, name, timeout=0):
        return self.attributes.get(name)

    def click(self, timeout=0):
        self.clicked = True

    def is_visible(self):
        return True


class _InstitutionLocator:
    def __init__(self, control):
        self.control = control

    def count(self):
        return 1

    def nth(self, index):
        assert index == 0
        return self.control


class _InstitutionPage:
    def __init__(self, text="", **attributes):
        self.control = _InstitutionControl(text, **attributes)

    def locator(self, selector):
        assert selector == "a, button, [role='button'], [role='link']"
        return _InstitutionLocator(self.control)


def test_standard_federated_login_controls_are_clicked():
    for text in ("Sign in with Shibboleth", "Access via OpenAthens"):
        page = _InstitutionPage(text)

        assert browser_route._click_semantic_institution_control(page) is True
        assert page.control.clicked is True


def test_accessible_organization_control_is_clicked_without_visible_text():
    page = _InstitutionPage(aria_label="Access through your organization")

    assert browser_route._click_semantic_institution_control(page) is True
    assert page.control.clicked is True


def test_ieee_access_through_university_control_is_clicked():
    page = _InstitutionPage("Access Through University of Chinese Academy")

    assert browser_route._click_semantic_institution_control(page) is True
    assert page.control.clicked is True


def test_ieee_remembered_institution_is_distinguished_from_chooser():
    from aletheia_nexus.acquire.access.publisher_adapters.ieee import (
        _ACCESS_THROUGH_ATTRIBUTES,
    )

    class ControlLocator(_InstitutionLocator):
        def filter(self, *, has_text):
            assert has_text.search(self.control.text)
            return self

        def or_(self, other):
            return self

    class Modal:
        def __init__(self, label):
            self.control = _InstitutionControl(label)

        def is_visible(self):
            return True

        def locator(self, selector):
            assert selector in {
                browser_route._INTERACTIVE_CONTROL_SELECTOR,
                _ACCESS_THROUGH_ATTRIBUTES,
            }
            return ControlLocator(self.control)

    class Dialogs:
        def __init__(self, label):
            self.modal = Modal(label)

        def filter(self, *, has_text):
            assert has_text == "Full text access may be available"
            return self

        def count(self):
            return 1

        def nth(self, index):
            assert index == 0
            return self.modal

    class Page:
        url = "https://ieeexplore.ieee.org/document/5366888/"

        def __init__(self, label):
            self.dialogs = Dialogs(label)

        def locator(self, selector):
            assert selector == "dialog, [role='dialog'], .js-react-modal"
            return self.dialogs

    assert browser_route._ieee_selected_institution_available(
        Page("Access Through University of Chinese Academy")
    )
    assert not browser_route._ieee_selected_institution_available(
        Page("Access Through Your Institution")
    )


def test_ieee_remembered_institution_waits_then_returns_to_article(
    monkeypatch, tmp_path
):
    class Page:
        url = "https://ieeexplore.ieee.org/document/5366888/"

        def __init__(self):
            self.waits = []

        def wait_for_timeout(self, milliseconds):
            self.waits.append(milliseconds)

        def wait_for_load_state(self, state, timeout):
            assert state == "domcontentloaded"

        def is_closed(self):
            return False

    page = Page()
    context = SimpleNamespace(pages=[page])
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda page: True
    )
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda page: True
    )
    monkeypatch.setattr(browser_route, "_dismiss_blocking_modal", lambda page: True)
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda page, *, config, return_host=None: (
            ChallengeReport(kind=ChallengeKind.NONE),
            (ChallengeReport(kind=ChallengeKind.NONE),),
            False,
        ),
    )

    clicked, _, _, report = browser_route._run_institution_handoff(
        context,
        page,
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert clicked is True
    assert report.kind == ChallengeKind.NONE
    assert page.waits == [5000, 350, 250, 250, 250]


def test_visible_institution_text_fallback_clicks_nonsemantic_node():
    class EmptyLocator:
        def count(self):
            return 0

    class TextOnlyPage:
        def __init__(self):
            self.control = _InstitutionControl("Access through your organization")

        def locator(self, selector):
            assert selector == "a, button, [role='button'], [role='link']"
            return EmptyLocator()

        def get_by_text(self, pattern):
            assert pattern is browser_route._SEMANTIC_INSTITUTION_CONTROL
            return _InstitutionLocator(self.control)

    page = TextOnlyPage()

    assert browser_route._click_semantic_institution_control(page) is True
    assert page.control.clicked is True


def test_cross_origin_institution_popup_is_preserved_when_unclassified(
    monkeypatch,
    tmp_path,
):
    class AuthPage:
        url = "https://login.university.example/saml"

        def __init__(self):
            self.closed = False

        def wait_for_load_state(self, state, timeout=0):
            return None

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    class ArticlePage:
        url = "https://publisher.example/article"

        def wait_for_timeout(self, milliseconds):
            context.pages.append(auth_page)

    article_page = ArticlePage()
    auth_page = AuthPage()
    context = SimpleNamespace(pages=[article_page])
    monkeypatch.setattr(
        browser_route,
        "_click_semantic_institution_control",
        lambda page: True,
    )
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda page, *, config, return_host=None: (
            ChallengeReport(kind=ChallengeKind.NONE),
            (ChallengeReport(kind=ChallengeKind.NONE),),
            False,
        ),
    )

    clicked, history, interaction_used, report = browser_route._run_institution_handoff(
        context,
        article_page,
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert clicked is True
    assert interaction_used is True
    assert report.kind == ChallengeKind.SSO
    assert history[-1] == report
    assert auth_page.closed is False


def test_unbounded_handoff_waits_until_user_clears_challenge(tmp_path):
    events = []
    page = _Page(
        [
            (
                "Verify you are human",
                "https://publisher.example/challenge",
                "Complete the captcha",
                '<div class="g-recaptcha"></div>',
            ),
            (
                "Verify you are human",
                "https://publisher.example/challenge",
                "Complete the captcha",
                '<div class="g-recaptcha"></div>',
            ),
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            ),
        ]
    )

    report, history, interaction_used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            interaction_timeout=0,
            wait_for_interaction=True,
            poll_interval=0.001,
            interaction_callback=lambda challenge, url: events.append(
                (challenge.kind, url)
            ),
        ),
    )

    assert events == [(ChallengeKind.CAPTCHA, "https://publisher.example/challenge")]
    assert report.kind == ChallengeKind.NONE
    assert history[0].kind == ChallengeKind.CAPTCHA
    assert history[-1].kind == ChallengeKind.NONE
    assert interaction_used is True


def test_external_idp_transient_plain_page_does_not_finish_handoff(tmp_path):
    events = []
    page = _Page(
        [
            (
                "查找您的组织",
                "https://id.publisher.example/authorization",
                "查找您的组织",
                "<main>查找您的组织</main>",
            ),
            (
                "Redirecting",
                "https://login.university.example/saml",
                "Please wait",
                "<main>Please wait</main>",
            ),
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            ),
        ]
    )

    report, history, interaction_used = browser_route._resolve_external_auth_page(
        page,
        source_host="publisher.example",
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            wait_for_interaction=True,
            poll_interval=0.001,
            interaction_callback=lambda challenge, url: events.append(
                (challenge.kind, url)
            ),
        ),
    )

    assert events == [(ChallengeKind.SSO, "https://id.publisher.example/authorization")]
    assert report.kind == ChallengeKind.NONE
    assert history[0].kind == ChallengeKind.SSO
    assert history[-1].kind == ChallengeKind.NONE
    assert interaction_used is True


def test_pdf_redirect_already_on_unrecognized_idp_stays_in_wait(tmp_path):
    unknown = (
        "Account",
        "https://idp.example/idp/profile/SAML2/POST/SSO",
        "Continue",
        "<main>Continue</main>",
    )
    article = (
        "Article",
        "https://publisher.example/article",
        "Abstract",
        "<main>Abstract</main>",
    )
    page = _Page([unknown] * 8 + [article])
    report, history, used = _resolve_page_challenge(
        page,
        return_host="publisher.example",
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            wait_for_interaction=True,
            poll_interval=0.001,
        ),
    )
    assert used
    assert page.index == len(page.states) - 1
    assert report.kind == ChallengeKind.NONE
    assert history[0].kind == ChallengeKind.SSO


def test_idp_redirect_during_snapshot_cannot_complete_return(monkeypatch, tmp_path):
    picker = (
        "Institutional Login",
        "https://publisher.example/action/ssostart",
        "Choose your institution",
        "",
    )
    unknown = ("Account", "https://idp.example/continue", "Continue", "")
    article = ("Article", "https://publisher.example/article", "Abstract", "")
    page = _Page([picker, *([unknown] * 6), article])
    calls = 0

    def snapshot_report(page):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Reading DOM state dispatches the pending cross-origin navigation.
            page.index = 1
        return ChallengeReport(kind=ChallengeKind.NONE)

    monkeypatch.setattr(browser_route, "_report_for_page", snapshot_report)
    report, history, used = browser_route._resolve_external_auth_page(
        page,
        source_host="publisher.example",
        config=BrowserAccessConfig(
            profile_root=tmp_path, wait_for_interaction=True, poll_interval=0.001
        ),
    )
    assert used and report.kind == ChallengeKind.NONE
    assert page.index == len(page.states) - 1
    assert calls >= 10
    assert history[0].kind == ChallengeKind.SSO


@pytest.mark.parametrize("picker_host", ["publisher.example", "id.publisher.example"])
def test_handoff_tracks_late_same_tab_idp_redirect(monkeypatch, tmp_path, picker_host):
    class HandoffPage(_Page):
        def wait_for_load_state(self, state, timeout):
            pass

    article = (
        "Target article",
        "https://publisher.example/article",
        "Article abstract",
        "<main>Article abstract</main>",
    )
    picker = (
        "Institutional Login",
        f"https://{picker_host}/action/ssostart",
        "Choose your institution",
        "<main>Choose your institution</main>",
    )
    unknown_idp = (
        "Account",
        "https://accounts.university.example/idp/profile/SAML2/POST/SSO",
        "Continue",
        "<main>Continue</main>",
    )
    # More than four stable NONE observations must not clear the handoff while
    # the researcher is still on an unfamiliar IdP UI.
    page = HandoffPage([article, picker, *([unknown_idp] * 6), article])
    context = SimpleNamespace(pages=[page])
    monkeypatch.setattr(
        browser_route, "_click_semantic_institution_control", lambda page: True
    )
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda page: False
    )
    clicked, history, used, report = browser_route._run_institution_handoff(
        context,
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path, wait_for_interaction=True, poll_interval=0.001
        ),
    )
    assert clicked and used
    assert page.index == len(page.states) - 1
    assert report.kind == ChallengeKind.NONE
    assert all(item.kind == ChallengeKind.SSO for item in history[:-1])


@pytest.mark.parametrize(
    "kind",
    [
        ChallengeKind.BOT_CHALLENGE,
        ChallengeKind.CAPTCHA,
        ChallengeKind.AUTHENTICATION,
        ChallengeKind.MFA,
    ],
)
def test_incomplete_institution_popup_is_never_closed(monkeypatch, tmp_path, kind):
    class AuthPage(_Page):
        closed = False

        def wait_for_load_state(self, state, timeout):
            pass

        def close(self):
            self.closed = True

        def is_closed(self):
            return self.closed

    page = _Page([("Article", "https://publisher.example/article", "Article", "")])
    auth = AuthPage([("Account", "https://id.example/saml", "Account", "")])
    context = SimpleNamespace(pages=[page])

    def click(page):
        context.pages.append(auth)
        return True

    monkeypatch.setattr(browser_route, "_click_semantic_institution_control", click)
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda page: False
    )
    monkeypatch.setattr(
        browser_route,
        "_report_for_page",
        lambda page: ChallengeReport(kind=kind if page is auth else ChallengeKind.NONE),
    )
    clicked, _, _, report = browser_route._run_institution_handoff(
        context,
        page,
        config=BrowserAccessConfig(profile_root=tmp_path, interactive=False),
    )
    assert clicked
    assert report.kind == kind
    assert not auth.closed


def test_external_idp_can_finish_in_new_publisher_tab(tmp_path):
    publisher_page = _Page(
        [
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            )
        ]
    )
    context = SimpleNamespace(pages=[])

    class _AuthPage(_Page):
        def wait_for_timeout(self, milliseconds):
            context.pages.append(publisher_page)

    auth_page = _AuthPage(
        [
            (
                "Institutional sign in",
                "https://id.publisher.example/login",
                "Institutional sign in",
                "<main>Institutional sign in</main>",
            )
        ]
    )
    context.pages.append(auth_page)
    report, history, interaction_used = browser_route._resolve_external_auth_page(
        auth_page,
        source_host="publisher.example",
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            wait_for_interaction=True,
            poll_interval=0.001,
        ),
        context=context,
        existing_page_ids={id(auth_page)},
    )

    assert report.kind == ChallengeKind.NONE
    assert history[-1].kind == ChallengeKind.NONE
    assert interaction_used is True


def test_external_idp_blank_tab_can_return_to_existing_publisher_tab(tmp_path):
    publisher_page = _Page(
        [
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            )
        ]
    )
    auth_page = _Page(
        [
            (
                "Institutional sign in",
                "https://id.publisher.example/login",
                "Institutional sign in",
                "<main>Institutional sign in</main>",
            ),
            ("about:blank", "about:blank", "", "<html></html>"),
        ]
    )
    context = SimpleNamespace(pages=[publisher_page, auth_page])
    report, history, interaction_used = browser_route._resolve_external_auth_page(
        auth_page,
        source_host="publisher.example",
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            wait_for_interaction=True,
            poll_interval=0.001,
        ),
        context=context,
        existing_page_ids={id(publisher_page), id(auth_page)},
    )

    assert report.kind == ChallengeKind.NONE
    assert history[-1].kind == ChallengeKind.NONE
    assert interaction_used is True


def test_unbounded_handoff_stops_at_entitlement_boundary(tmp_path):
    page = _Page(
        [
            (
                "Institutional sign in",
                "https://publisher.example/login",
                "Access through your institution",
                "<main>Institutional sign in</main>",
            ),
            (
                "Purchase article",
                "https://publisher.example/article",
                "Buy this article",
                "<main>Buy this article</main>",
            ),
        ]
    )

    report, history, interaction_used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            interaction_timeout=0,
            wait_for_interaction=True,
            poll_interval=0.001,
        ),
    )

    assert report.kind == ChallengeKind.ENTITLEMENT
    assert history[-1].kind == ChallengeKind.ENTITLEMENT
    assert interaction_used is True


def test_accessible_pdf_control_is_clicked_without_visible_text():
    page = _InstitutionPage(aria_label="View PDF")

    assert browser_route._click_semantic_pdf_control(page) is True
    assert page.control.clicked is True


def test_main_pdf_link_after_hundreds_of_citation_controls_is_clicked():
    class ListLocator:
        def __init__(self, items):
            self.items = items

        def count(self):
            return len(self.items)

        def nth(self, index):
            return self.items[index]

        def filter(self, *, has_text):
            return ListLocator(
                [item for item in self.items if has_text.search(item.inner_text())]
            )

        def or_(self, other):
            return ListLocator(list(dict.fromkeys([*self.items, *other.items])))

    citations = [_InstitutionControl("Reference") for _ in range(608)]
    supplement = _InstitutionControl(
        "Supporting information PDF", href="/doi/pdf/supplement"
    )
    article = _InstitutionControl(
        "DOWNLOAD PDF", href="/doi/pdf/10.1126/science.adj7081?download=true"
    )

    class Page:
        def locator(self, selector):
            if selector == browser_route._PDF_LINK_CONTROL_SELECTOR:
                return ListLocator([supplement, article])
            assert selector == browser_route._INTERACTIVE_CONTROL_SELECTOR
            return ListLocator([*citations, supplement, article])

    assert browser_route._click_semantic_pdf_control(Page()) is True
    assert article.clicked is True
    assert supplement.clicked is False
    assert all(not citation.clicked for citation in citations)


def test_pdf_control_closes_incidental_modal_and_ignores_its_recommendations():
    class ListLocator:
        def __init__(self, items):
            self.items = items

        def count(self):
            return len(self.items)

        def nth(self, index):
            return self.items[index]

    class Control(_InstitutionControl):
        def __init__(self, page, text="", *, inside_modal=False, closes=False):
            super().__init__(text)
            self.page = page
            self.inside_modal = inside_modal
            self.closes = closes

        def evaluate(self, expression, timeout=0):
            return self.inside_modal

        def click(self, timeout=0):
            if self.closes:
                self.page.modal_open = False
                self.clicked = True
                return
            if self.page.modal_open:
                raise TimeoutError("modal intercepts pointer events")
            self.clicked = True

    class Modal:
        def __init__(self, page):
            self.page = page
            self.close = Control(page, "", inside_modal=True, closes=True)
            self.close.attributes["aria-label"] = "close window"

        def is_visible(self):
            return self.page.modal_open

        def locator(self, selector):
            assert selector == browser_route._INTERACTIVE_CONTROL_SELECTOR
            return ListLocator([self.close])

    class Page:
        def __init__(self):
            self.modal_open = True
            self.recommended = Control(self, "View PDF", inside_modal=True)
            self.article = Control(self, "View PDF")
            self.modal = Modal(self)

        def locator(self, selector):
            if selector == browser_route._INTERACTIVE_CONTROL_SELECTOR:
                return ListLocator([self.recommended, self.article])
            assert selector in browser_route._MODAL_SELECTORS
            if selector == ".js-react-modal":
                return ListLocator([self.modal])
            return ListLocator([])

        def wait_for_timeout(self, milliseconds):
            assert milliseconds == 350

    page = Page()

    assert browser_route._click_semantic_pdf_control(page) is True
    assert page.modal.close.clicked is True
    assert page.recommended.clicked is False
    assert page.article.clicked is True


def test_popup_observation_leaves_target_alive_for_response_capture(
    monkeypatch,
    tmp_path,
):
    class Popup:
        url = "about:blank"

        def __init__(self):
            self.closed = False

        def wait_for_load_state(self, state, timeout=0):
            return None

        def content(self):
            raise RuntimeError("no HTML document")

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    original = object()
    popup = Popup()
    context = SimpleNamespace(pages=[original, popup])
    monkeypatch.setattr(
        browser_route,
        "_resolve_page_challenge",
        lambda page, *, config, return_host=None: (
            ChallengeReport(kind=ChallengeKind.NONE),
            (ChallengeReport(kind=ChallengeKind.NONE),),
            False,
        ),
    )
    source = FullTextCandidate(
        doi="10.1000/defer-popup-close",
        url="https://publisher.example/article",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    browser_route._observe_pdf_popups(
        context,
        original_page=original,
        existing_page_ids={id(original)},
        source=source,
        expected_title="Target article",
        config=BrowserAccessConfig(profile_root=tmp_path),
    )

    assert popup.closed is False


def test_pdf_viewer_shell_triggers_bounded_same_origin_fetch():
    class ViewerPage:
        url = "https://cdn.example/article.pdf?signature=secret"

        def __init__(self):
            self.max_bytes = None

        def evaluate(self, script, args):
            assert "AbortController" in script
            assert "reader.read()" in script
            assert args["cache"] == "no-store"
            self.max_bytes = args["maxBytes"]
            return True

    page = ViewerPage()

    assert (
        browser_route._trigger_pdf_viewer_same_origin_fetch(
            page,
            max_bytes=12_345,
        )
        is True
    )
    assert page.max_bytes == 12_345


def test_embedded_pdf_frame_triggers_bounded_same_origin_fetch():
    class Locator:
        def count(self):
            return 1

    class Frame:
        url = "https://publisher.example/doi/pdfdirect/10.1000/target"

        def locator(self, selector):
            assert "application/pdf" in selector
            return Locator()

    class Page:
        url = "https://publisher.example/doi/pdf/10.1000/target"

        def __init__(self, frame):
            self.frames = [frame]
            self.args = None

        def evaluate(self, script, args):
            assert "fetch(url" in script
            assert args["cache"] == "force-cache"
            self.args = args
            return {
                "url": "https://publisher.example/doi/pdfdirect/10.1000/target",
                "bodyBase64": base64.b64encode(b"%PDF-test").decode("ascii"),
            }

    frame = Frame()
    page = Page(frame)

    assert browser_route._trigger_embedded_pdf_frame_fetch(
        page,
        max_bytes=54_321,
    ) == (
        "https://publisher.example/doi/pdfdirect/10.1000/target",
        b"%PDF-test",
    )
    assert page.args["url"] == "https://publisher.example/doi/pdfdirect/10.1000/target"
    assert page.args["maxBytes"] == 54_321
    assert 0 < page.args["timeoutMs"] <= 20_000
    assert page.args["returnBody"] is True


def test_pdfdirect_response_is_captured_with_generic_content_type():
    response = SimpleNamespace(
        url="https://publisher.example/doi/pdfdirect/10.1000/target",
        headers={"content-type": "application/octet-stream"},
    )

    assert browser_route._response_is_pdf_candidate(response) is True


def test_embedded_pdf_is_not_hidden_by_unrelated_or_cross_origin_frames():
    from aletheia_nexus.acquire.access.browser_engine.viewer import (
        trigger_embedded_pdf_frame_fetch,
    )

    target = "https://publisher.example/doi/pdfdirect/10.1000/target"
    frames = (
        [SimpleNamespace(url="https://ads.example/tracker.pdf") for _ in range(20)]
        + [
            SimpleNamespace(url=f"https://publisher.example/analytics/{i}")
            for i in range(20)
        ]
        + [SimpleNamespace(url=target)]
    )
    fetched = []
    validated = []

    def evaluate(script, args):
        fetched.append(args["url"])
        return {
            "url": target,
            "bodyBase64": base64.b64encode(b"%PDF-test").decode("ascii"),
        }

    def validate_url(url):
        validated.append(url)
        return url

    page = SimpleNamespace(
        url="https://publisher.example/doi/pdf/10.1000/target",
        frames=frames,
        evaluate=evaluate,
    )
    assert trigger_embedded_pdf_frame_fetch(
        page, max_bytes=1000, validate_url=validate_url
    ) == (target, b"%PDF-test")
    assert fetched == [target]
    assert all(url.startswith("https://publisher.example/") for url in validated)


def test_ieee_runtime_document_url_requires_user_operated_access():
    source = FullTextCandidate(
        doi="10.1109/ICEET.2009.450",
        url="https://doi.org/10.1109/ICEET.2009.450",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    candidate = browser_route._runtime_publisher_pdf_candidate(
        source,
        "https://ieeexplore.ieee.org/document/5366888/",
    )

    assert candidate is None


def test_nature_runtime_article_url_yields_matching_pdf_candidate():
    source = FullTextCandidate(
        doi="10.1038/nature02863",
        url="https://doi.org/10.1038/nature02863",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
    )

    candidate = browser_route._runtime_publisher_pdf_candidate(
        source, "https://www.nature.com/articles/nature02863"
    )

    assert candidate is not None
    assert candidate.url == "https://www.nature.com/articles/nature02863.pdf"
    assert candidate.url_type == CandidateUrlType.PDF
    assert (
        browser_route._runtime_publisher_pdf_candidate(
            source, "https://www.nature.com/articles/unrelated"
        )
        is None
    )


def test_select_pdf_viewer_target_matches_expected_article_title():
    targets = [
        {
            "type": "webview",
            "title": "Unrelated Paper",
            "url": (
                "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/"
                "edge_pdf/index.html"
            ),
        },
        {
            "type": "webview",
            "title": "Ceramic Fuel Cells",
            "url": (
                "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/"
                "edge_pdf/index.html"
            ),
        },
    ]

    selected = browser_route._select_pdf_viewer_target(
        targets,
        doi="10.1111/j.1151-2916.1993.tb03645.x",
        expected_title="Ceramic Fuel Cells",
        page_title=(
            "Ceramic Fuel Cells - Minh - Journal of the American Ceramic Society"
        ),
        page_url=(
            "https://ceramics.onlinelibrary.wiley.com/doi/pdf/"
            "10.1111/j.1151-2916.1993.tb03645.x"
        ),
    )

    assert selected is targets[1]


def test_select_pdf_viewer_target_rejects_unrelated_webview():
    selected = browser_route._select_pdf_viewer_target(
        [
            {
                "type": "webview",
                "title": "Completely Different Paper",
                "url": (
                    "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/"
                    "edge_pdf/index.html"
                ),
            }
        ],
        doi="10.1111/j.1151-2916.1993.tb03645.x",
        expected_title="Ceramic Fuel Cells",
        page_title="Ceramic Fuel Cells - Wiley Online Library",
        page_url=(
            "https://ceramics.onlinelibrary.wiley.com/doi/pdf/"
            "10.1111/j.1151-2916.1993.tb03645.x"
        ),
    )

    assert selected is None


def test_select_pdf_viewer_target_matches_doi_filename_on_signed_cdn():
    target = {
        "type": "webview",
        "title": "d6ta02244h.pdf",
        "url": (
            "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/edge_pdf/index.html"
        ),
    }

    selected = browser_route._select_pdf_viewer_target(
        [target],
        doi="10.1039/D6TA02244H",
        expected_title=(
            "Capacitive deionization for targeted anion removal: mechanisms, "
            "advances, and future directions"
        ),
        page_title="d6ta02244h.pdf",
        page_url=(
            "https://rsci.silverchair-cdn.com/rsci/content_public/journal/ta/"
            "14/32/10.1039_d6ta02244h/1/d6ta02244h.pdf?signature=redacted"
        ),
    )

    assert selected is target


def test_institution_chooser_is_treated_as_sso_handoff(tmp_path, monkeypatch):
    # Test page transitions, not whether a busy CI worker completes in 10 ms.
    ticks = iter(range(1000))
    monkeypatch.setattr(
        browser_route, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10000)
    )
    events = []
    page = _Page(
        [
            (
                "Choose your institution",
                "https://publisher.example/institution",
                "Choose your institution",
                "<main>Choose your institution</main>",
            ),
            (
                "Article",
                "https://publisher.example/article",
                "Article abstract",
                "<main>Article abstract</main>",
            ),
        ]
    )

    report, history, interaction_used = _resolve_page_challenge(
        page,
        config=BrowserAccessConfig(
            profile_root=tmp_path,
            auto_challenge_grace=0,
            interaction_timeout=0.01,
            poll_interval=0.001,
            interaction_callback=lambda challenge, url: events.append(
                (challenge.kind, url)
            ),
        ),
    )

    assert events == [
        (
            ChallengeKind.SSO,
            "https://publisher.example/institution",
        )
    ]
    assert report.kind == ChallengeKind.NONE
    assert history[0].kind == ChallengeKind.SSO
    assert history[-1].kind == ChallengeKind.NONE
    assert interaction_used is True


@pytest.mark.parametrize(
    "content_type,body",
    [
        (
            "text/html",
            b"<html><title>404 Not Found</title><body>Not found</body></html>",
        ),
        ("application/json", b'{"error":"not_found"}'),
    ],
)
def test_browser_route_maps_http_404_without_challenge_to_not_found(
    monkeypatch, tmp_path, content_type, body
):
    response_obj = SimpleNamespace(
        status=404,
        headers={"content-type": content_type},
        url="https://publisher.example/missing",
    )
    non_pdf_report = browser_route._challenge_from_non_pdf_response(response_obj, body)
    assert non_pdf_report.kind == ChallengeKind.NONE
    assert "HTTP_NOT_FOUND_404" in non_pdf_report.evidence

    class Nav404Page(_RoutePage):
        def goto(self, url, **kwargs):
            self.url = url
            self.goto_calls.append(url)
            return response_obj

    page = Nav404Page("about:blank")
    context = _RouteContext(page)
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(browser_route, "native_pdf_url", lambda *a, **k: None)
    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", lambda *a, **k: None)
    attempt = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.1000/missing",
            url="https://publisher.example/missing",
            provenance=(),
        ),
        output_dir=tmp_path,
        expected_title="Missing Article",
        config=BrowserAccessConfig(profile_root=tmp_path),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
    )
    assert attempt.status == BrowserAttemptStatus.NOT_FOUND
    assert attempt.error == "HTTP_NOT_FOUND_404"


def test_browser_route_ambiguous_403_tries_institution_handoff_then_surfaces_403_code(
    monkeypatch, tmp_path
):
    non_html_403 = SimpleNamespace(
        status=403,
        headers={"content-type": "text/plain"},
        url="https://publisher.example/restricted",
    )
    report_403 = browser_route._challenge_from_non_pdf_response(
        non_html_403, b"forbidden"
    )
    assert report_403.kind == ChallengeKind.ACCESS_DENIED
    assert "ACCESS_RESTRICTED_403" in report_403.evidence

    class Nav403Page(_RoutePage):
        def goto(self, url, **kwargs):
            self.url = url
            self.goto_calls.append(url)
            return non_html_403

    page = Nav403Page("about:blank")
    context = _RouteContext(page)
    handoff_called = []
    monkeypatch.setattr(
        browser_route, "_report_for_page", lambda p: ChallengeReport(ChallengeKind.NONE)
    )
    monkeypatch.setattr(browser_route, "native_pdf_url", lambda *a, **k: None)
    monkeypatch.setattr(browser_route, "_trigger_pdf_viewer_save", lambda *a, **k: None)
    monkeypatch.setattr(
        browser_route, "_trigger_embedded_pdf_frame_fetch", lambda *a, **k: None
    )
    monkeypatch.setattr(
        browser_route, "_trigger_pdf_viewer_same_origin_fetch", lambda *a, **k: False
    )
    monkeypatch.setattr(browser_route, "_click_semantic_pdf_control", lambda p: False)
    monkeypatch.setattr(
        browser_route, "_ieee_selected_institution_available", lambda p: False
    )
    monkeypatch.setattr(
        browser_route, "_runtime_publisher_pdf_candidate", lambda *a: None
    )
    monkeypatch.setattr(browser_route, "derive_pdf_candidates", lambda **k: ())
    monkeypatch.setattr(
        browser_route,
        "validate_page_identity",
        lambda **k: SimpleNamespace(
            status=SimpleNamespace(value="UNKNOWN"), evidence=()
        ),
    )
    monkeypatch.setattr(
        browser_route,
        "_run_institution_handoff",
        lambda *a, **k: (
            handoff_called.append(True)
            or (False, (), False, ChallengeReport(ChallengeKind.NONE))
        ),
    )

    attempt = browser_route.attempt_browser_route(
        context,
        page,
        source=FullTextCandidate(
            doi="10.1000/restricted",
            url="https://publisher.example/restricted",
            provenance=(),
        ),
        output_dir=tmp_path,
        expected_title="Restricted Article",
        config=BrowserAccessConfig(profile_root=tmp_path),
        session_blocked_urls=[],
        session_pdf_responses=[],
        session_downloads=[],
    )
    assert handoff_called == [True]
    assert attempt.status == BrowserAttemptStatus.ACCESS_DENIED
    assert attempt.error == "ACCESS_RESTRICTED_403"


def test_chain_a_cdp_fake_ip_carsi_revisit_capture_no_resume_and_incremental_report(
    monkeypatch, tmp_path
):
    """Chain A (WO-06 + WO-07): CDP attach + allow_fake_ip + CARSI consent >3
    observation misses + batch single revisit + CdpDownloadCapture non-reset close
    + --no-resume checkpoint preservation + incremental atomic_json --report.
    """
    import hashlib
    import json
    from pathlib import Path

    from an_testkit.pdf import write_pdf

    from aletheia_nexus import cli
    from aletheia_nexus.acquire.access import batch as batch_mod
    from aletheia_nexus.acquire.access import browser as browser_mod
    from aletheia_nexus.acquire.access import service as access_service
    from aletheia_nexus.acquire.access.browser_engine import cdp_relay
    from aletheia_nexus.acquire.access.browser_engine import downloads as downloads_mod
    from aletheia_nexus.acquire.discovery.models import DiscoveryResult, HostType
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        FullTextAcquisitionStatus,
        MultiRouteAcquisitionResult,
    )
    from aletheia_nexus.content.local import register_local_pdf
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path

    doi_prior = "10.1000/prior-verified"
    doi_p1 = "10.1000/chain-a-one"
    doi_p2 = "10.1000/chain-a-two"
    title_p1 = "Chain A Paper One"
    title_p2 = "Chain A Paper Two"

    output_dir = tmp_path / "articles"
    output_dir.mkdir(parents=True)

    # Prior verified entry already in library + checkpoint before --no-resume run.
    prior_src = tmp_path / "prior-src.pdf"
    write_pdf(prior_src, "Prior Verified Article", doi=doi_prior)
    prior_pdf = register_local_pdf(
        prior_src, output_dir=output_dir, doi=doi_prior, title="Prior Verified Article"
    )
    prior_sidecar = acquisition_sidecar_path(prior_pdf)
    prior_pdf_sha = hashlib.sha256(prior_pdf.read_bytes()).hexdigest()
    prior_sidecar_sha = hashlib.sha256(prior_sidecar.read_bytes()).hexdigest()

    checkpoint_path = output_dir / "json" / "batch-checkpoint.json"
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_path.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                "records": {
                    doi_prior: {
                        "doi": doi_prior,
                        "status": "VERIFIED",
                        "verified_path": str(prior_pdf.resolve()),
                        "sha256": prior_pdf_sha,
                        "sidecar_sha256": prior_sidecar_sha,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    p1_pdf_bytes = write_pdf(tmp_path / "src-p1.pdf", title_p1, doi=doi_p1).read_bytes()
    p2_pdf_bytes = write_pdf(tmp_path / "src-p2.pdf", title_p2, doi=doi_p2).read_bytes()

    # 1. Proxy env active; _cdp_ready must bypass proxy and refuse redirects.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    cdp_probe_handlers = []

    class _ProbeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _ProbeOpener:
        def open(self, url, timeout=None):
            assert url == "http://127.0.0.1:9222/json/version"
            return _ProbeResponse()

    def _fake_build_opener(*handlers):
        cdp_probe_handlers.extend(handlers)
        return _ProbeOpener()

    monkeypatch.setattr(cli, "build_opener", _fake_build_opener)
    monkeypatch.setattr(cdp_relay, "existing_browser_relay", lambda ep: None)

    # 2. Fake CDP browser / context / pages / download capture tracking.
    cdp_sessions = []
    capture_instances = []
    orig_capture = downloads_mod.CdpDownloadCapture

    class _TrackedCapture(orig_capture):
        def __init__(self, context, out_dir):
            super().__init__(context, out_dir)
            capture_instances.append(self)

    monkeypatch.setattr(downloads_mod, "CdpDownloadCapture", _TrackedCapture)
    monkeypatch.setattr(browser_route, "_CdpDownloadCapture", _TrackedCapture)

    class _FakeCdpSession:
        def __init__(self, *, context=None, kind="browser", target_id="target-0"):
            self.context = context
            self.kind = kind
            self.target_id = target_id
            self.handlers = {}
            self.commands = []
            self.detached = False
            self.download_path: Path | None = None

        def on(self, event, callback):
            self.handlers.setdefault(event, []).append(callback)

        def route(self, pattern, fn):
            assert pattern == "**/*"
            self.route_guard = fn
            self.installed_route_guards.append(fn)

        def unroute(self, pattern, fn):
            assert pattern == "**/*"
            self.unrouted_guards.append(fn)
            if self.route_guard is fn:
                self.route_guard = None

        def send(self, method, params=None):
            params = dict(params or {})
            self.commands.append((method, params))
            if method == "Target.getBrowserContexts":
                return {"browserContextIds": ["ctx-1"]}
            if method == "Target.getTargetInfo":
                return {
                    "targetInfo": {
                        "targetId": self.target_id,
                        "browserContextId": "ctx-1",
                    }
                }
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "frame-main"}}}
            if method == "Browser.setDownloadBehavior":
                if params.get("downloadPath"):
                    self.download_path = Path(params["downloadPath"])
                return {}
            if method == "Target.createTarget":
                tid = f"bg-{len(self.context.pages) + 1}"
                bg = _ChainAPage(context=self.context, target_id=tid)
                self.context.pages.append(bg)
                for cb in list(self.context.handlers.get("page", ())):
                    cb(bg)
                return {"targetId": tid}
            return {}

        def detach(self):
            self.detached = True

        def emit(self, event, payload):
            for cb in list(self.handlers.get(event, ())):
                cb(payload)

    class _FakeLocatorItem:
        def __init__(self, *, text, href, on_click):
            self._text = text
            self._href = href
            self._on_click = on_click

        def is_visible(self):
            return True

        def inner_text(self, timeout=0):
            return self._text

        def get_attribute(self, name, timeout=0):
            if name == "href":
                return self._href
            return None

        def evaluate(self, script, timeout=0):
            return False

        def click(self, timeout=0):
            self._on_click()

    class _FakeLocator:
        def __init__(self, page, selector, items=None):
            self._page = page
            self._selector = selector
            self._items = items

        def _resolved(self):
            if self._items is not None:
                return self._items
            return self._page.controls_for(self._selector)

        def filter(self, has_text=None):
            if has_text is None:
                return self
            matched = [it for it in self._resolved() if has_text.search(it._text)]
            return _FakeLocator(self._page, self._selector, matched)

        def or_(self, other):
            combined = list(self._resolved())
            for it in other._resolved():
                if it not in combined:
                    combined.append(it)
            return _FakeLocator(self._page, self._selector, combined)

        def count(self):
            return len(self._resolved())

        def nth(self, idx):
            return self._resolved()[idx]

        def inner_text(self, timeout=0):
            assert self._selector == "body"
            return self._page.current_visible_text()

    class _ChainAPage:
        def __init__(self, *, context, target_id="page-0"):
            self._impl_obj = object()
            self.context = context
            self.target_id = target_id
            self.url = "about:blank"
            self._closed = False
            self.handlers = {}
            self.route_guard = None
            self.installed_route_guards = []
            self.unrouted_guards = []
            self.cdp_session = _FakeCdpSession(
                context=context, kind="page", target_id=target_id
            )
            self._mode = "blank"
            self._carsi_snapshots = 0
            self._obs_fail_remaining = 0
            self._grace_polls = 0
            self._title = ""
            self._visible = ""
            self._html = "<html></html>"

        def is_closed(self):
            return self._closed

        def close(self):
            self._closed = True

        def bring_to_front(self):
            pass

        def on(self, event, callback):
            self.handlers.setdefault(event, []).append(callback)

        def route(self, pattern, fn):
            assert pattern == "**/*"
            self.route_guard = fn
            self.installed_route_guards.append(fn)

        def unroute(self, pattern, fn):
            assert pattern == "**/*"
            self.unrouted_guards.append(fn)
            if self.route_guard is fn:
                self.route_guard = None

        def wait_for_timeout(self, ms):
            if self._mode == "p2_auth":
                self._grace_polls += 1
                if self._grace_polls >= 2:
                    # Paper 2 completes domain auth AND Paper 1's CARSI consent clears!
                    self._mode = "p2_clear"
                    self.url = "https://publisher.example/article/chain-a-two"
                    self._title = title_p2
                    self._visible = f"{title_p2} full article"
                    self._html = (
                        f'<html><head><meta name="citation_doi" content="{doi_p2}">'
                        f"<title>{title_p2}</title></head>"
                        f'<body><a href="/pdf/chain-a-two.pdf">Download PDF</a></body></html>'
                    )
                    if self.context.p1_page is not None:
                        p1 = self.context.p1_page
                        p1._mode = "p1_clear"
                        p1._obs_fail_remaining = 0
                        p1.url = "https://198.18.0.5/article/chain-a-one"
                        p1._title = title_p1
                        p1._visible = f"{title_p1} full article"
                        p1._html = (
                            f'<html><head><meta name="citation_doi" content="{doi_p1}">'
                            f"<title>{title_p1}</title></head>"
                            f'<body><a href="/pdf/chain-a-one.pdf">Download PDF</a></body></html>'
                        )

        def goto(self, url, **kwargs):
            # Exercise the installed per-owned-page request guard for real URLs!
            if self.route_guard is not None:
                aborted = []

                class _CheckRoute:
                    request = SimpleNamespace(url=url)

                    @staticmethod
                    def continue_():
                        pass

                    @staticmethod
                    def abort(reason=None):
                        aborted.append(reason)

                self.route_guard(_CheckRoute())
                if aborted:
                    raise RuntimeError(f"Blocked by guard: {aborted[0]}")

            if "chain-a-one" in url:
                self.context.p1_page = self
                self._mode = "p1_carsi"
                self._carsi_snapshots = 0
                self._obs_fail_remaining = (
                    5  # >3 _OBSERVATION_UNAVAILABLE polls during wait!
                )
                self.url = "https://idp.carsi.edu.cn/idp/profile/SAML2/Redirect/SSO?execution=e1s1"
                self._title = "CARSI Attribute Release"
                self._visible = (
                    "Information to be Provided 属性释放 同意并继续 Single Sign-On"
                )
                self._html = (
                    "<html><head><title>CARSI Attribute Release</title></head>"
                    "<body><p>Information to be Provided 属性释放 同意并继续</p>"
                    '<a href="/personal-login">Sign in</a></body></html>'
                )
                return SimpleNamespace(
                    status=200, headers={"content-type": "text/html"}, url=self.url
                )

            if "chain-a-two" in url:
                self._mode = "p2_auth"
                self.url = (
                    "https://idp.publisher.example/login?next=/article/chain-a-two"
                )
                self._title = "Institutional login"
                self._visible = "Access through your institution"
                self._html = (
                    "<html><head><title>Institutional login</title></head>"
                    "<body><p>Access through your institution</p></body></html>"
                )
                return SimpleNamespace(
                    status=200, headers={"content-type": "text/html"}, url=self.url
                )

            return SimpleNamespace(
                status=404, headers={"content-type": "text/html"}, url=url
            )

        def title(self):
            if self._obs_fail_remaining > 0:
                self._obs_fail_remaining -= 1
                raise RuntimeError("Execution context was destroyed")
            return self._title

        def current_visible_text(self):
            if self._obs_fail_remaining > 0:
                self._obs_fail_remaining -= 1
                raise RuntimeError("Execution context was destroyed")
            return self._visible

        def content(self):
            if self._obs_fail_remaining > 0:
                self._obs_fail_remaining -= 1
                raise RuntimeError("Execution context was destroyed")
            return self._html

        def evaluate(self, expr, arg=None):
            if "document.documentElement" in expr:
                if self._mode == "p1_carsi":
                    self._carsi_snapshots += 1
                    if self._carsi_snapshots > 2 and self._obs_fail_remaining > 0:
                        self._obs_fail_remaining -= 1
                        raise RuntimeError("Execution context was destroyed")
                return [self._title, self.url, self._visible, self._html]
            if "document.contentType" in expr:
                return "text/html"
            return None

        def locator(self, selector):
            return _FakeLocator(self, selector)

        def controls_for(self, selector):
            if self._mode == "p1_clear":
                return [
                    _FakeLocatorItem(
                        text="Download PDF",
                        href="/pdf/chain-a-one.pdf",
                        on_click=lambda: self._emit_download(
                            "guid-p1",
                            "https://198.18.0.5/pdf/chain-a-one.pdf",
                            p1_pdf_bytes,
                        ),
                    )
                ]
            if self._mode == "p2_clear":
                return [
                    _FakeLocatorItem(
                        text="Download PDF",
                        href="/pdf/chain-a-two.pdf",
                        on_click=lambda: self._emit_download(
                            "guid-p2",
                            "https://publisher.example/pdf/chain-a-two.pdf",
                            p2_pdf_bytes,
                        ),
                    )
                ]
            if self._mode == "p1_carsi" and "sign" in selector.lower():
                return [
                    _FakeLocatorItem(
                        text="Sign in",
                        href="/personal-login",
                        on_click=lambda: pytest.fail(
                            "Personal login link must not be clicked"
                        ),
                    )
                ]
            return []

        def _emit_download(self, guid, dl_url, payload):
            # Emit on the latest active CdpDownloadCapture session and page download event.
            cap = capture_instances[-1]
            assert cap.active and cap.staging_dir is not None
            dest = cap.staging_dir / guid
            dest.write_bytes(payload)
            cap.session.emit(
                "Browser.downloadWillBegin",
                {"guid": guid, "url": dl_url, "frameId": "frame-main"},
            )
            cap.session.emit(
                "Browser.downloadProgress",
                {"guid": guid, "state": "completed", "filePath": str(dest)},
            )
            dl_obj = SimpleNamespace(
                url=dl_url,
                suggested_filename=dl_url.rsplit("/", 1)[-1],
                path=lambda: str(dest),
            )
            for cb in list(self.handlers.get("download", ())):
                cb(dl_obj)

    class _FakeContext:
        def __init__(self):
            self.pages = [_ChainAPage(context=self, target_id="initial-tab")]
            self.p1_page = None
            self.route_guard = None
            self.browser = _FakeBrowser(self)
            self.handlers = {}
            self.timeout = 0

        def set_default_timeout(self, ms):
            self.timeout = ms

        def route(self, pattern, fn):
            assert pattern == "**/*"
            self.route_guard = fn

        def on(self, event, fn):
            self.handlers.setdefault(event, []).append(fn)

        def new_cdp_session(self, page):
            return page.cdp_session

        def close(self):
            pass

    class _FakeBrowser:
        def __init__(self, context):
            self.context = context
            self.contexts = [context]
            self.version = "155.0.0.0"

        def new_browser_cdp_session(self):
            sess = _FakeCdpSession(context=self.context, kind="browser")
            cdp_sessions.append(sess)
            return sess

    class _FakePlaywright:
        def __init__(self, context):
            self.context = context
            self.connect_kwargs = []

            def _connect(endpoint, **kw):
                self.connect_kwargs.append(kw)
                return self.context.browser

            self.chromium = SimpleNamespace(connect_over_cdp=_connect)

    class _FakeManager:
        def __init__(self, context):
            self._pw = _FakePlaywright(context)

        def __enter__(self):
            return self._pw

        def __exit__(self, *args):
            return False

    fake_context = _FakeContext()
    monkeypatch.setattr(
        browser_mod, "_load_playwright", lambda: lambda: _FakeManager(fake_context)
    )
    orig_browser_config_cls = cli.BrowserAccessConfig

    def _fast_browser_config(**kw):
        kw.setdefault("auto_challenge_grace", 0.02)
        kw.setdefault("poll_interval", 0.001)
        return orig_browser_config_cls(**kw)

    monkeypatch.setattr(cli, "BrowserAccessConfig", _fast_browser_config)

    # Forbid _click_reader_login_link during CARSI consent wait.
    monkeypatch.setattr(
        browser_route,
        "_click_reader_login_link",
        lambda *a, **kw: pytest.fail(
            "_click_reader_login_link must not be called on CARSI attribute-release consent"
        ),
    )

    # Stub public HTTP fulltext + crossref fallback so acquisition routes through BrowserSession.
    def _fake_public_acquire(doi, *, output_dir, expected_title=None, **kwargs):
        url = (
            f"https://198.18.0.5/doi/{doi}"
            if doi == doi_p1
            else f"https://publisher.example/doi/{doi}"
        )
        return MultiRouteAcquisitionResult(
            doi=doi,
            status=FullTextAcquisitionStatus.EXHAUSTED,
            discovery=DiscoveryResult(
                doi=doi,
                candidates=(
                    FullTextCandidate(
                        doi=doi,
                        url=url,
                        provenance=(),
                        url_type=CandidateUrlType.LANDING_PAGE,
                        host_type=HostType.PUBLISHER,
                    ),
                ),
                providers=(),
            ),
            expected_title=expected_title,
        )

    monkeypatch.setattr(access_service, "acquire_full_text", _fake_public_acquire)
    monkeypatch.setattr(
        access_service,
        "discover_crossref_supplement",
        lambda *a, **kw: (
            SimpleNamespace(candidates=()),
            None,
        ),
    )

    # Track real end-of-batch revisit count to prove single revisit without infinite loop.
    acquire_calls = []
    orig_acquire_item = batch_mod._acquire_item

    def _tracked_acquire_item(value, **kwargs):
        doi_val = value.doi if hasattr(value, "doi") else value
        acquire_calls.append(doi_val)
        return orig_acquire_item(value, **kwargs)

    monkeypatch.setattr(batch_mod, "_acquire_item", _tracked_acquire_item)

    # Record incremental atomic_json report snapshots on every flush.
    report_path = tmp_path / "chain-a-report.json"
    report_snapshots = []
    orig_atomic_json = cli.atomic_json

    def _spy_atomic_json(path, payload):
        orig_atomic_json(path, payload)
        if Path(path) == report_path:
            report_snapshots.append(
                [
                    (
                        row["doi"],
                        row["status"],
                        tuple(
                            ch["kind"]
                            for att in (row.get("diagnostics") or {}).get(
                                "browser_attempts", ()
                            )
                            for ch in att.get("challenge_history", ())
                        ),
                    )
                    for row in payload["items"]
                ]
            )

    monkeypatch.setattr(cli, "atomic_json", _spy_atomic_json)

    dois_csv = tmp_path / "inputs.csv"
    dois_csv.write_text(
        f"doi,title\n{doi_p1},{title_p1}\n{doi_p2},{title_p2}\n",
        encoding="utf-8",
    )

    exit_code = cli.entrypoint(
        [
            "acquire",
            str(dois_csv),
            "--output-dir",
            str(output_dir),
            "--checkpoint",
            str(checkpoint_path),
            "--report",
            str(report_path),
            "--cdp-endpoint",
            "http://127.0.0.1:9222",
            "--allow-fake-ip",
            "--no-resume",
            "--no-cnki",
            "--no-elsevier-api",
            "--interaction-timeout",
            "0.08",
            "--max-item-attempts",
            "1",
            "--retry-backoff",
            "0",
        ]
    )
    assert exit_code == 0

    # Assert _cdp_ready bypassed proxy env vars & refused redirects.
    assert any(
        isinstance(h, cli.ProxyHandler) and h.proxies == {} for h in cdp_probe_handlers
    )
    assert any(isinstance(h, cli._NoRedirect) for h in cdp_probe_handlers)

    # Assert external CDP attach used no_defaults=True, never installed a
    # global context.route guard, left pre-existing user tab unguarded, and
    # used per-owned-page CDP Fetch.enable(Request) (skipping redundant
    # page.route("**/*", ...)) blocking SSRF/HTTP fake-IP while permitting
    # HTTPS fake-IP (https://198.18.0.5/...).
    assert fake_context.route_guard is None
    assert fake_context.pages[0].installed_route_guards == []
    assert not any(
        m == "Fetch.enable" for m, _ in fake_context.pages[0].cdp_session.commands
    )
    owned_page = fake_context.p1_page
    assert owned_page is not None
    assert owned_page.installed_route_guards == []
    owned_cdp = owned_page.cdp_session
    assert any(
        m == "Fetch.enable"
        and any(
            pat.get("requestStage") == "Request"
            for pat in (params or {}).get("patterns", ())
        )
        for m, params in owned_cdp.commands
    )
    assert ("Fetch.disable", {}) in owned_cdp.commands
    assert owned_cdp.detached is True

    guard_decisions = {}
    for idx, test_url in enumerate(
        (
            "file:///etc/passwd",
            "http://127.0.0.1:8080/admin",
            "http://169.254.169.254/latest/meta-data",
            "http://198.18.0.5/plain",
            "https://198.18.0.5/article.pdf",
        )
    ):
        before_len = len(owned_cdp.commands)
        req_id = f"guard-probe-{idx}"
        owned_cdp.emit(
            "Fetch.requestPaused",
            {"requestId": req_id, "request": {"url": test_url}},
        )
        emitted = owned_cdp.commands[before_len:]
        assert emitted, f"No CDP Fetch decision recorded for {test_url}"
        guard_decisions[test_url] = emitted[-1]
    assert guard_decisions["file:///etc/passwd"] == (
        "Fetch.failRequest",
        {"requestId": "guard-probe-0", "errorReason": "BlockedByClient"},
    )
    assert guard_decisions["http://127.0.0.1:8080/admin"] == (
        "Fetch.failRequest",
        {"requestId": "guard-probe-1", "errorReason": "BlockedByClient"},
    )
    assert guard_decisions["http://169.254.169.254/latest/meta-data"] == (
        "Fetch.failRequest",
        {"requestId": "guard-probe-2", "errorReason": "BlockedByClient"},
    )
    assert guard_decisions["http://198.18.0.5/plain"] == (
        "Fetch.failRequest",
        {"requestId": "guard-probe-3", "errorReason": "BlockedByClient"},
    )
    assert guard_decisions["https://198.18.0.5/article.pdf"] == (
        "Fetch.continueRequest",
        {"requestId": "guard-probe-4"},
    )

    # Assert Paper 1 was attempted once initially and revisited exactly once (no loop).
    assert acquire_calls == [doi_p1, doi_p2, doi_p1]

    # Assert CdpDownloadCapture detached WITHOUT Browser.setDownloadBehavior(behavior="default")
    # and cleaned up its staging directory.
    assert capture_instances
    for cap in capture_instances:
        assert cap.session is None
        assert cap.staging_dir is not None and not cap.staging_dir.exists()
    download_cdp_sessions = [
        s
        for s in cdp_sessions
        if any(m == "Browser.setDownloadBehavior" for m, _ in s.commands)
    ]
    assert download_cdp_sessions
    for sess in download_cdp_sessions:
        assert sess.detached is True
        assert not any(
            m == "Browser.setDownloadBehavior" and p.get("behavior") == "default"
            for m, p in sess.commands
        )

    # Assert --no-resume preserved prior verified checkpoint entry alongside new items.
    from aletheia_nexus.core.paper_request import PaperRequest

    saved_cp = json.loads(checkpoint_path.read_text(encoding="utf-8"))["records"]
    key_p1 = PaperRequest(doi=doi_p1, title=title_p1).batch_key
    key_p2 = PaperRequest(doi=doi_p2, title=title_p2).batch_key
    assert saved_cp[doi_prior]["status"] == "VERIFIED"
    assert saved_cp[doi_prior]["sha256"] == prior_pdf_sha
    assert saved_cp[key_p1]["status"] == "VERIFIED"
    assert saved_cp[key_p2]["status"] == "VERIFIED"
    assert Path(saved_cp[key_p1]["verified_path"]).is_file()
    assert Path(saved_cp[key_p2]["verified_path"]).is_file()

    # Assert --report was flushed incrementally after each item with zero leftover .part files.
    assert report_snapshots[0][0][:2] == (doi_p1, "INTERACTION_REQUIRED")
    assert "UNKNOWN" in report_snapshots[0][0][2]
    assert "SSO" in report_snapshots[0][0][2]
    assert [(d, s) for d, s, _ in report_snapshots[1]] == [
        (doi_p1, "INTERACTION_REQUIRED"),
        (doi_p2, "VERIFIED"),
    ]
    assert [(d, s) for d, s, _ in report_snapshots[-1]] == [
        (doi_p1, "VERIFIED"),
        (doi_p2, "VERIFIED"),
    ]
    final_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert final_report["schema"] == "aletheia-nexus/access-batch-report/v1"
    assert [row["status"] for row in final_report["items"]] == ["VERIFIED", "VERIFIED"]
    assert not list(tmp_path.rglob("*.part"))
