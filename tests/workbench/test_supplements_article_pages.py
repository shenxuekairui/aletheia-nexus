"""Missing official HTML is recovered in owned tabs, never the user's tabs."""

import base64
import hashlib
import io
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import BrowserSession
from aletheia_nexus.acquire.access.browser_engine.runtime import fixed_portable_browser
from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.content.gate import validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench import supplements, supplements_browser
from aletheia_nexus.workbench.supplements import _validate_attachment
from aletheia_nexus.workbench.supplements_browser import (
    SupplementBrowserError,
    SupplementBrowserTransport,
)

DOI = "10.1021/ja0659323"
PAGE = "https://pubs.acs.org/jacsat/article/128/51/16414/3525402/Local"
FILE = "https://pubs.acs.org/jacsat/article-supplement/3525402/pdf/ja0659323_si_001/"
RESOLVER = "https://doi.org/" + DOI
HTML = f'<title>Local parent</title><meta name="citation_doi" content="{DOI}"><a href="{FILE}">suppl-mat1</a>'


def test_browser_rendered_article_does_not_treat_hidden_challenge_widget_as_gate():
    html = HTML + '<div style="display:none">Cloudflare CAPTCHA security check</div>'
    assert (
        supplements.discover_attachments(html, PAGE, doi=DOI)["status"]
        == "INTERACTION_REQUIRED"
    )
    result = supplements.discover_attachments(
        html,
        PAGE,
        doi=DOI,
        visible_text="Local parent Supporting information",
        browser_access_clear=True,
    )
    assert result["status"] == "DISCOVERED" and len(result["items"]) == 1


def test_real_clear_abstract_with_main_purchase_banner_can_expose_public_si():
    html = HTML + "<p>Access through your institution</p>"
    assert (
        supplements.discover_attachments(html, PAGE, doi=DOI)["status"]
        == "INTERACTION_REQUIRED"
    )
    assert (
        supplements.discover_attachments(
            html,
            PAGE,
            doi=DOI,
            visible_text="Access through your institution",
            browser_access_clear=True,
        )["status"]
        == "DISCOVERED"
    )
    assert (
        supplements.discover_attachments(
            html,
            PAGE,
            doi="10.1021/other",
            visible_text="Access through your institution",
            browser_access_clear=True,
        )["status"]
        != "DISCOVERED"
    )


class Page:
    def __init__(self, context, *, url="about:blank", html="", closed=False):
        self.context, self.url, self.html = context, url, html
        self.closed = closed
        self.routes = []
        self.gotos = []
        self.main_frame = object()

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def route(self, pattern, handler):
        self.routes.append(handler)

    def unroute(self, pattern, handler):
        self.routes.remove(handler)

    def goto(self, url, **kwargs):
        self.gotos.append(url)
        self.context.navigations.append(url)
        plan = self.context.plans[url]
        self.url, self.html = plan.get("final", url), plan.get("html", HTML)
        self.challenge = plan.get("challenge", ChallengeKind.NONE)
        for target in plan.get("requests", [self.url]):
            request = SimpleNamespace(
                url=target,
                frame=self.main_frame,
                is_navigation_request=lambda: True,
            )
            for guard in self.routes:
                guard(
                    SimpleNamespace(
                        request=request,
                        fallback=lambda: None,
                        abort=lambda _: self.context.blocked.append(target),
                    )
                )
        return SimpleNamespace(
            status=plan.get("status", 200), headers=plan.get("headers", {})
        )


class Context:
    def __init__(self, plans):
        self.plans, self.pages, self.created = plans, [], []
        self.navigations, self.blocked = [], []

    def new_page(self):
        page = Page(self)
        self.created.append(page)
        self.pages.append(page)
        return page


def session(plans):
    context = Context(plans)
    return SimpleNamespace(
        _context=context,
        _ensure_started=lambda: context,
        pump_events=lambda _: None,
        config=BrowserAccessConfig(
            auto_challenge_grace=0,
            interaction_callback=lambda *a: pytest.fail(
                "main callback must not be used for SI"
            ),
            interaction_poll_callback=lambda *a: pytest.fail(
                "main poll must not be used for SI"
            ),
        ),
    )


@pytest.fixture(autouse=True)
def observations(monkeypatch, request):
    if request.node.get_closest_marker("browser_live") is not None:
        return

    def read(page, operation, *args, **kwargs):
        assert not page.closed
        if operation == "content":
            return page.html
        pytest.fail("unexpected operation: " + operation)

    def resolve(page, *, config, **_):
        assert not config.interactive and not config.wait_for_interaction
        assert config.interaction_callback is config.interaction_poll_callback is None
        return ChallengeReport(page.challenge), (), False

    monkeypatch.setattr(supplements_browser, "bounded_read", read)
    monkeypatch.setattr(supplements_browser, "_resolve_page_challenge", resolve)


def test_post_sso_empty_article_is_retained_until_manual_recheck(monkeypatch):
    empty = f'<title>Article loading</title><meta name="citation_doi" content="{DOI}">'
    current = session({PAGE: {"html": empty}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *_a, **_k: (
            ChallengeReport(ChallengeKind.NONE),
            (ChallengeReport(ChallengeKind.SSO), ChallengeReport(ChallengeKind.NONE)),
            True,
        ),
    )
    with pytest.raises(
        supplements_browser.SupplementBrowserError,
        match="attachment_interaction_required",
    ):
        adapter.page_fetch(PAGE)
    owned = current._context.created[0]
    adapter.close()
    assert not owned.closed
    assert adapter.diagnostics[-1]["reason"] == "POST_AUTH_INVENTORY_UNCONFIRMED"
    # A later user-driven recheck still verifies the article and its SI links.
    owned.html = HTML
    assert adapter.page_fetch(PAGE).text == HTML
    adapter.close()
    # The previous close relinquished ownership of the retained manual page.
    assert not owned.closed


def test_late_attachment_controls_are_observed_before_empty_result(monkeypatch):
    current = session({})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    clock = [0.0]
    page = SimpleNamespace(
        _impl_obj=object(),
        url=PAGE,
        wait_for_timeout=lambda ms: clock.__setitem__(0, clock[0] + ms / 1000),
    )
    monkeypatch.setattr(supplements_browser.time, "monotonic", lambda: clock[0])
    htmls = iter(["loading", HTML])
    monkeypatch.setattr(adapter, "_confirmed_html", lambda *_a, **_k: next(htmls))
    monkeypatch.setattr(
        adapter,
        "_rendered_discovery",
        lambda _p, html: {"status": "DISCOVERED" if html == HTML else "NOT_FOUND"},
    )
    assert (
        adapter._settled_article_html(page, "loading", deadline=20, max_bytes=10000)
        == HTML
    )
    assert clock[0] == 0.5

    # The verification widget can disappear before the new document has
    # published its DOI. A document that never confirms must stay unverified.
    monkeypatch.setattr(supplements_browser, "bounded_read", lambda *a, **k: "loading")
    returned = iter([None, HTML])
    monkeypatch.setattr(adapter, "_confirmed_html", lambda *_a, **_k: next(returned))
    assert (
        adapter._settled_article_html(page, None, deadline=5, max_bytes=10000) == HTML
    )
    monkeypatch.setattr(adapter, "_confirmed_html", lambda *_a, **_k: None)
    assert (
        adapter._settled_article_html(page, None, deadline=1.5, max_bytes=10000) is None
    )
    assert clock[0] <= 1.501

    monkeypatch.setattr(supplements_browser, "bounded_read", lambda *a, **k: "complete")
    monkeypatch.setattr(adapter, "_confirmed_html", lambda *_a, **_k: HTML)
    assert (
        adapter._settled_article_html(page, None, deadline=2, max_bytes=10000) == HTML
    )


def test_auth_page_is_retained_before_callback_control_signal(monkeypatch):
    from aletheia_nexus.workbench.supplement_interaction import SIWaitStopped

    current = session({PAGE: {}})
    page = current._context.new_page()

    def callback(*_):
        raise SIWaitStopped()

    interaction = SimpleNamespace(
        config=lambda config, *_: replace(config, interaction_callback=callback)
    )
    adapter = supplements_browser.SupplementBrowserTransport(
        current, doi=DOI, interaction=interaction
    )
    adapter._owned_pages.append(page)
    config = adapter._challenge_config(100, "si_article_page", page)
    with pytest.raises(SIWaitStopped):
        config.interaction_callback(ChallengeReport(ChallengeKind.SSO), PAGE)
    adapter.close()
    assert not page.closed


@pytest.mark.parametrize("valid", [True, False])
def test_auth_return_in_another_tab_requires_exact_doi_and_four_clear_observations(
    monkeypatch, valid
):
    current = session({})
    original = Page(current._context, url="https://pubs.acs.org/institutional-login")
    other = Page(
        current._context,
        url=PAGE,
        html=HTML if valid else HTML.replace(DOI, "10.1021/other"),
    )
    current._context.pages.extend([original, other])
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    checked = []

    def resolve(page, *, completion_check, **_):
        assert page is original
        checked.extend(completion_check() for _ in range(4))
        return (
            ChallengeReport(ChallengeKind.NONE if valid else ChallengeKind.SSO),
            (),
            True,
        )

    monkeypatch.setattr(supplements_browser, "_resolve_page_challenge", resolve)
    monkeypatch.setattr(
        supplements_browser,
        "_report_for_page",
        lambda _: ChallengeReport(ChallengeKind.NONE),
    )
    result = adapter._resolve_article_challenge(
        original,
        deadline=supplements_browser.time.monotonic() + 30,
        return_host="pubs.acs.org",
        max_bytes=10000,
    )
    assert checked == ([False, False, False, True] if valid else [False] * 4)
    assert result[3] is (other if valid else None)
    assert not original.closed and not other.closed
    assert not current._context.navigations


@pytest.mark.parametrize("old_main_closed", [False, True])
def test_missing_or_closed_main_page_uses_owned_article_lifecycle(
    old_main_closed, monkeypatch
):
    current = session({PAGE: {}})
    unrelated = Page(
        current._context,
        url="https://pubs.acs.org/unrelated",
        html=HTML.replace(DOI, "10.1021/other"),
    )
    current._context.pages.append(unrelated)
    if old_main_closed:
        current._context.pages.append(
            Page(current._context, url=PAGE, html=HTML, closed=True)
        )
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    if old_main_closed:
        # The publisher tab is initially unreadable, then replaces the DOM
        # mid-read. The unrelated tab must not consume the injected failure.
        read = supplements_browser.bounded_read
        resolve = supplements_browser._resolve_page_challenge
        waits = []
        monkeypatch.setattr(
            Page, "wait_for_timeout", lambda p, ms: waits.append(ms), raising=False
        )

        def initially_unknown(page, **kwargs):
            if not waits:
                unavailable = ChallengeReport(
                    ChallengeKind.UNKNOWN,
                    (supplements_browser._OBSERVATION_UNAVAILABLE,),
                )
                return unavailable, (unavailable,), False
            return resolve(page, **kwargs)

        monkeypatch.setattr(
            supplements_browser, "_resolve_page_challenge", initially_unknown
        )

        class Error(Exception):
            pass

        failures = ["Execution context was destroyed"]

        def transitioning(page, operation, *args, **kwargs):
            if operation == "content" and page in current._context.created and failures:
                raise Error(failures.pop())
            return read(page, operation, *args, **kwargs)

        monkeypatch.setattr(supplements_browser, "bounded_read", transitioning)
    else:
        # A blocked page resource can delay DOMContentLoaded even after the
        # correct DOI and link are present. Keep time for the actual DOM read.
        clock = [0.0]
        original_goto = Page.goto
        read = supplements_browser.bounded_read
        monkeypatch.setattr(
            supplements_browser, "time", SimpleNamespace(monotonic=lambda: clock[0])
        )

        def slow_navigation(page, url, **kwargs):
            original_goto(page, url, **kwargs)
            clock[0] += kwargs["timeout"] / 1000
            raise TimeoutError("waiting for DOMContentLoaded")

        def bounded(page, operation, *args, **kwargs):
            if page in current._context.created and kwargs["timeout"] < 0.1:
                raise TimeoutError("no read budget")
            return read(page, operation, *args, **kwargs)

        monkeypatch.setattr(Page, "goto", slow_navigation)
        monkeypatch.setattr(supplements_browser, "bounded_read", bounded)
    found = adapter.page_fetch(PAGE, timeout=10)
    if old_main_closed:
        assert not failures and len(waits) == 2
        assert [
            d["reason"]
            for d in adapter.diagnostics
            if d["status"] == "BROWSER_ARTICLE_OBSERVATION_RETRY"
        ] == ["OBSERVATION_UNAVAILABLE", "DOCUMENT_CHANGED"]
    owned = current._context.created[0]
    assert found.transport == "browser_owned_article_DOM"
    assert found.text == HTML and not owned.closed
    assert current._context.navigations == [PAGE] and not unrelated.gotos
    assert adapter.pages[PAGE] is owned
    adapter.close()
    assert owned.closed and not unrelated.closed and not unrelated.gotos


@pytest.mark.parametrize(
    "pdf",
    [
        "https://pubs.acs.org/doi/pdf/" + DOI,
        "https://pdf.sciencedirectassets.com/signed/main.pdf?token=not-recorded",
    ],
)
def test_pdf_source_uses_doi_landing_without_requesting_main_pdf(pdf):
    current = session({RESOLVER: {"final": PAGE}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    found = adapter.page_fetch(pdf)
    assert found.final_url == PAGE and current._context.navigations == [RESOLVER]
    adapter.close()


def test_existing_unique_doi_page_needs_no_navigation_and_is_never_closed():
    current = session({})
    existing = Page(current._context, url=PAGE, html=HTML)
    current._context.pages.append(existing)
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    assert adapter.page_fetch(RESOLVER).transport == "browser_existing_DOM"
    adapter.close()
    assert not current._context.created and not existing.closed and not existing.gotos


@pytest.mark.parametrize("changed_doi", [False, True])
def test_existing_doi_page_waits_and_rechecks_identity(monkeypatch, changed_doi):
    current = session({})
    existing = Page(current._context, url=PAGE, html=HTML)
    current._context.pages.append(existing)
    waited = []

    def cleared(page, *, config, **_):
        waited.append(page)
        if changed_doi:
            page.html = HTML.replace(DOI, "10.1021/other")
        return ChallengeReport(ChallengeKind.NONE), (), True

    monkeypatch.setattr(supplements_browser, "_resolve_page_challenge", cleared)
    adapter = supplements_browser.SupplementBrowserTransport(
        current, doi=DOI, interaction=SimpleNamespace(config=lambda c, *_: c)
    )
    if changed_doi:
        # No source route is planned: the old tab cannot be accepted merely
        # because it matched before human verification changed its document.
        with pytest.raises(supplements_browser.SupplementBrowserError):
            adapter.page_fetch(PAGE)
        assert not adapter.pages
    else:
        assert adapter.page_fetch(PAGE).transport == "browser_existing_DOM"
        assert not current._context.created
    assert waited == [existing] and not existing.gotos and not existing.closed


def test_interactive_entitlement_page_is_retained_without_alternate_routes():
    current = session({PAGE: {"challenge": ChallengeKind.ENTITLEMENT}})
    adapter = supplements_browser.SupplementBrowserTransport(
        current,
        doi=DOI,
        interaction=SimpleNamespace(config=lambda c, *_: replace(c, interactive=False)),
    )
    with pytest.raises(
        supplements_browser.SupplementBrowserError, match="entitlement_required"
    ):
        adapter.page_fetch(PAGE)
    adapter.close()
    assert not current._context.created[0].closed
    assert current._context.navigations == [PAGE]
    assert any(d.get("needs_manual_check") for d in adapter.diagnostics)


@pytest.mark.parametrize(
    "html",
    [
        HTML.replace(DOI, "10.1021/other"),
        HTML + '<meta name="citation_doi" content="10.1021/other">',
    ],
)
def test_wrong_or_ambiguous_doi_is_rejected_and_owned_pages_closed(html):
    current = session({PAGE: {"html": html}, RESOLVER: {"final": PAGE, "html": html}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(
        supplements_browser.SupplementBrowserError,
        match="browser_parent_page_not_available",
    ):
        adapter.page_fetch(PAGE)
    assert all(page.closed for page in current._context.created)
    assert not adapter.pages
    assert (
        sum(d.get("identity") == "IDENTITY_NOT_CONFIRMED" for d in adapter.diagnostics)
        == 2
    )


def test_nonofficial_redirect_is_not_adopted_even_when_doi_matches():
    current = session(
        {RESOLVER: {"final": "https://untrusted.example/paper", "html": HTML}}
    )
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError):
        adapter.page_fetch(RESOLVER)
    assert not adapter.pages and current._context.created[0].closed


@pytest.mark.parametrize(
    "challenge",
    [
        ChallengeKind.CAPTCHA,
        ChallengeKind.AUTHENTICATION,
        ChallengeKind.SSO,
        ChallengeKind.MFA,
        ChallengeKind.BOT_CHALLENGE,
    ],
)
def test_article_gate_is_retained_without_calling_main_wait_or_opening_other_routes(
    challenge,
):
    current = session({PAGE: {"challenge": challenge}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(
        supplements_browser.SupplementBrowserError,
        match="attachment_interaction_required",
    ):
        adapter.page_fetch(PAGE)
    adapter.close()
    assert current._context.navigations == [PAGE]
    assert not current._context.created[0].closed and not adapter.pages
    gate = adapter.diagnostics[-1]
    assert (
        gate["stage"] == "si_article_page"
        and gate["page_retained"]
        and gate["needs_manual_check"]
    )


@pytest.mark.parametrize(
    "challenge,code",
    [
        (ChallengeKind.ACCESS_DENIED, "attachment_access_denied"),
        (ChallengeKind.ENTITLEMENT, "attachment_entitlement_required"),
    ],
)
def test_hard_access_boundary_does_not_try_alternate_route(challenge, code):
    current = session({PAGE: {"challenge": challenge}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError, match=code):
        adapter.page_fetch(PAGE)
    assert current._context.created[0].closed and current._context.navigations == [PAGE]


@pytest.mark.parametrize(
    "target", ["http://127.0.0.1/private", "https://pubs.acs.org/doi/pdf/" + DOI]
)
def test_navigation_guards_refuse_ssrf_or_main_pdf_redirect(target):
    current = session({RESOLVER: {"final": PAGE, "requests": [target]}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError):
        adapter.page_fetch(RESOLVER)
    assert current._context.blocked == [target]
    assert not adapter.pages and current._context.created[0].closed


def pdf_bytes(width):
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    writer.write(buffer)
    return buffer.getvalue()


def test_service_keeps_owned_article_until_attachment_saved_then_releases_it(
    tmp_path, monkeypatch
):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf_bytes(100))
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Local parent")
    sidecar = validate_parser_input(main).sidecar_path
    before = main.read_bytes(), sidecar.read_bytes()
    current = session({PAGE: {}})

    def blocked(*a, **kw):
        raise RuntimeError("local HTTP fixture failure")

    from aletheia_nexus.acquire.access.browser_engine import streaming

    body = pdf_bytes(120)
    chunks = iter([body, None])

    def stream_read(page, operation, script, params, **kwargs):
        assert operation == "evaluate"
        assert not page.closed and page is current._context.created[0]
        if script is streaming._START:
            return {
                "url": FILE,
                "status": 200,
                "declaredBytes": len(body),
                "contentType": "application/pdf",
            }
        if script is streaming._CLOSE:
            return None
        part = next(chunks)
        return (
            {"done": True}
            if part is None
            else {"done": False, "bodyBase64": base64.b64encode(part).decode()}
        )

    monkeypatch.setattr(streaming, "bounded_read", stream_read)
    monkeypatch.setattr(supplements, "_retrieve_official_file", blocked)
    result = supplements.acquire_supplements(
        main, page_urls=[PAGE], page_fetch=blocked, browser_session=current
    )
    assert result["status"] == "COMPLETED" and result["items"][0]["status"] == "SAVED"
    assert result["items"][0]["sha256"] == hashlib.sha256(body).hexdigest()
    assert current._context.created[0].closed and result["main_status_unchanged"]
    assert (main.read_bytes(), sidecar.read_bytes()) == before


def test_service_exposes_parent_gate_as_si_interaction_without_changing_main(tmp_path):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf_bytes(100))
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Local parent")
    before = main.read_bytes(), validate_parser_input(main).sidecar_path.read_bytes()
    current = session({PAGE: {"challenge": ChallengeKind.CAPTCHA}})

    def blocked(*a, **kw):
        raise RuntimeError("local HTTP fixture failure")

    result = supplements.acquire_supplements(
        main, page_urls=[PAGE], page_fetch=blocked, browser_session=current
    )
    assert result["status"] == "INTERACTION_REQUIRED" and not result["items"]
    assert result["errors"][-1]["status"] == "INTERACTION_REQUIRED"
    assert not current._context.created[0].closed
    # P2-04: Zero SI attachment files delivered, while SI/json/*.si-inventory.json
    # explicitly records the unresolved discovery gate instead of leaving no record.
    si_dir = tmp_path / "SI"
    assert [
        p.relative_to(si_dir).as_posix() for p in si_dir.rglob("*") if p.is_file()
    ] == ["json/main.si-inventory.json"]
    inv_payload = json.loads(
        (si_dir / "json" / "main.si-inventory.json").read_text("utf-8")
    )
    assert inv_payload["schema"] == "aletheia-nexus/supplement-inventory/v1"
    assert inv_payload["article_completeness"] == "UNCONFIRMED"
    assert inv_payload["discovery"]["status"] == "INCOMPLETE"
    assert inv_payload["counts"]["delivered_candidates"] == 0
    assert (
        main.read_bytes(),
        validate_parser_input(main).sidecar_path.read_bytes(),
    ) == before


def test_source_page_candidates_recover_article_instead_of_extensionless_main_pdf():
    assert supplements._source_page_candidates(
        {
            "access": {
                "source_page_url": "https://pubs.rsc.org/en/content/articlepdf/2022/cy/example.pdf"
            },
            "candidate": {
                "url": "https://www.sciencedirect.com/science/article/pii/FILE/pdf",
                "host_type": "publisher",
                "url_type": "landing_page",
            },
        },
        DOI,
    ) == ["https://www.sciencedirect.com/science/article/pii/FILE", RESOLVER]


def test_official_resolver_refresh_reuses_core_routes_and_final_doi_gate():
    doi = "10.1016/j.elecom.2022.107204"
    resolver = "https://doi.org/" + doi
    wrapper = "https://linkinghub.elsevier.com/retrieve/pii/S1388248122000066"
    article = (
        "https://www.sciencedirect.com/science/article/pii/S1388248122000066?via%3Dihub"
    )
    # Minimal public-page signal only; no real key, IP address or auth state.
    refresh = '<meta http-equiv="refresh" content="2; url=\'/retrieve/articleSelectSinglePerm?Redirect=https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2FS1388248122000066%3Fvia%253Dihub&amp;key=fixture-secret-key\'">'
    current = session(
        {
            resolver: {"final": wrapper, "html": refresh},
            article: {"html": HTML.replace(DOI, doi)},
        }
    )
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=doi)
    found = adapter.page_fetch(resolver)
    assert found.final_url == article
    assert current._context.navigations == [resolver, article]
    assert not current._context.created[-1].closed
    assert current._context.created[0].closed
    assert any(d.get("method") == "REDIRECT_TARGET" for d in adapter.diagnostics)
    assert "fixture-secret-key" not in json.dumps(adapter.diagnostics)
    adapter.close()


@pytest.mark.parametrize(
    "target",
    [
        "https://untrusted.example/article",
        "http://127.0.0.1/article",
        "https://pubs.acs.org/download.pdf",
    ],
)
def test_article_expansion_does_not_follow_foreign_private_or_pdf_targets(target):
    html = f'<link rel="canonical" href="{target}">'
    current = session({RESOLVER: {"final": PAGE, "html": html}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError):
        adapter.page_fetch(RESOLVER)
    assert current._context.navigations == [RESOLVER]


def test_article_route_expansion_rejects_wrong_metadata_before_following_links():
    target = "https://pubs.acs.org/other-article"
    html = (
        HTML.replace(DOI, "10.1021/other") + f'<link rel="canonical" href="{target}">'
    )
    current = session({RESOLVER: {"final": PAGE, "html": html}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError):
        adapter.page_fetch(RESOLVER)
    assert current._context.navigations == [RESOLVER] and not adapter.pages


def test_official_wrapper_cannot_smuggle_nonofficial_embedded_target():
    html = '<meta http-equiv="refresh" content="1; url=/redirect?Redirect=https%3A%2F%2Funtrusted.example%2Farticle">'
    current = session({RESOLVER: {"final": PAGE, "html": html}})
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError):
        adapter.page_fetch(RESOLVER)
    assert current._context.navigations == [RESOLVER]


def test_owned_article_following_respects_global_route_budget_and_closes_rejects():
    targets = [f"https://pubs.acs.org/landing/{index}" for index in range(6)]
    plans = {
        target: {"html": f'<link rel="canonical" href="{targets[index + 1]}">'}
        for index, target in enumerate(targets[:-1])
    }
    current = session(plans)
    current.config = replace(current.config, max_source_routes=3)
    adapter = supplements_browser.SupplementBrowserTransport(current, doi=DOI)
    with pytest.raises(supplements_browser.SupplementBrowserError):
        adapter.page_fetch(targets[0])
    assert current._context.navigations == targets[:3]
    assert all(page.closed for page in current._context.created)


@pytest.mark.browser_live
def test_real_browser_si_article_page_observation_and_dormant_css(tmp_path):
    import os

    from aletheia_nexus.acquire.access import BrowserSession
    from aletheia_nexus.acquire.access.browser_engine.runtime import (
        fixed_portable_browser,
    )

    pytest.importorskip("playwright.sync_api")

    clear_html = (
        f"<!doctype html><html><head><title>Local parent</title>"
        f'<meta name="citation_doi" content="{DOI}">'
        "<style>.dormant { display: none; }</style></head>"
        f'<body><main><p>Supporting information section.</p><a href="{FILE}">suppl-mat1</a></main>'
        '<div class="dormant"><iframe src="about:blank#recaptcha/api2/anchor" width="250" height="100"></iframe></div>'
        "</body></html>"
    )
    visible_gate_html = (
        f"<!doctype html><html><head><title>Local parent</title>"
        f'<meta name="citation_doi" content="{DOI}"></head>'
        f'<body><main><a href="{FILE}">suppl-mat1</a></main>'
        '<div><iframe src="about:blank#recaptcha/api2/anchor" width="250" height="100"></iframe></div>'
        "</body></html>"
    )
    active_html = [clear_html]
    config = BrowserAccessConfig(
        profile_root=tmp_path / "isolated",
        profile_name="si-article-observation",
        launch_mode="managed",
        executable_path=(
            os.environ.get("AN_TEST_BROWSER_EXECUTABLE") or fixed_portable_browser()
        ),
        headless=True,
        interactive=False,
        auto_challenge_grace=0.0,
    )
    with BrowserSession(config) as browser_session:
        context = browser_session._ensure_started()
        context.set_offline(True)
        context.route(
            "**/*",
            lambda route: (
                route.fulfill(content_type="text/html", body=active_html[0])
                if route.request.url == PAGE
                else route.abort()
            ),
        )
        # Real unpatched _page_snapshot, _report_for_page, bounded_read path.
        adapter = supplements_browser.SupplementBrowserTransport(
            browser_session, doi=DOI
        )
        try:
            fetched = adapter.page_fetch(PAGE)
            assert fetched.access_clear is True
            assert FILE in fetched.text
        finally:
            adapter.close()

        active_html[0] = visible_gate_html
        gated_adapter = supplements_browser.SupplementBrowserTransport(
            browser_session, doi=DOI
        )
        try:
            with pytest.raises(
                supplements_browser.SupplementBrowserError,
                match="attachment_interaction_required",
            ):
                gated_adapter.page_fetch(PAGE)
        finally:
            gated_adapter.close()


_LIVE_DOI = "10.1021/ja0659323"
_LIVE_PAGE = "https://pubs.acs.org/jacsat/article/128/51/16414/3525402/Local"
_LIVE_OTHER = "https://pubs.acs.org/user-tab"
_LIVE_FILE = (
    "https://pubs.acs.org/jacsat/article-supplement/3525402/pdf/ja0659323_si_001/"
)
_LIVE_PDF_SOURCE = "https://pubs.acs.org/doi/pdf/" + _LIVE_DOI
_LIVE_RESOLVER = "https://doi.org/" + _LIVE_DOI
_LIVE_HTML = f'<title>Local parent</title><h1>Local parent</h1><meta name="citation_doi" content="{_LIVE_DOI}"><a href="{_LIVE_FILE}">suppl-mat1</a>'


def _live_config(tmp_path, *, grace=0):
    return BrowserAccessConfig(
        profile_root=tmp_path / "isolated-owned-article-profile",
        profile_name="local-si-article-only",
        executable_path=os.environ.get("AN_TEST_BROWSER_EXECUTABLE")
        or fixed_portable_browser(),
        launch_mode="managed",
        headless=True,
        interactive=False,
        navigation_timeout=10,
        auto_challenge_grace=grace,
        poll_interval=0.025,
        interaction_callback=lambda *a: pytest.fail("SI must not enter main wait"),
        interaction_poll_callback=lambda *a: pytest.fail("SI must not emit main poll"),
    )


@pytest.mark.browser_live
@pytest.mark.parametrize("manual_continue", [False, True])
@pytest.mark.parametrize("image", [False, True])
def test_independent_service_real_browser_delivery_and_same_task_continue(
    tmp_path, monkeypatch, manual_continue, image
):
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.workbench import standalone_supplements
    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.standalone_supplements import (
        StandaloneSupplementService,
    )

    pytest.importorskip("playwright.sync_api")
    doi = "10.1000/independent-browser"
    parent = "https://www.nature.com/articles/local-independent-si"
    file = "https://www.nature.com/si/local-independent-si" + (
        ".png" if image else ".pdf"
    )
    title = "Local independent SI fixture"
    html = f'<title>{title}</title><h1>{title}</h1><meta name="citation_doi" content="{doi}"><a href="{file}">Supplementary Information</a>'
    out = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=137, height=110)
    writer.write(out)
    body = out.getvalue()
    if image:
        body = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6V8AAAAASUVORK5CYII="
        )
    requests, waits, unexpected = [], [], []

    def blocked(*_a, **_k):
        raise OSError("local fixture: public HTTP unavailable")

    monkeypatch.setattr(standalone_supplements, "_retrieve_official_file", blocked)
    with BrowserSession(_live_config(tmp_path)) as session_obj:
        browser_context = session_obj._ensure_started()
        browser_context.set_offline(True)

        def fixture(route):
            url = route.request.url
            requests.append(url)
            if url == parent:
                route.fulfill(
                    content_type="text/html",
                    body="<title>Local verification fixture</title><h1>Please verify you are human. CAPTCHA security check.</h1>"
                    if manual_continue
                    else html,
                )
            elif url == file:
                if image and route.request.resource_type == "fetch":
                    route.fulfill(
                        status=403, content_type="text/html", body="Local fetch denied"
                    )
                else:
                    route.fulfill(
                        content_type="image/png" if image else "application/pdf",
                        headers={"content-length": str(len(body))},
                        body=body,
                    )
            elif url == _LIVE_OTHER:
                route.fulfill(content_type="text/html", body="<h1>User fixture</h1>")
            else:
                unexpected.append(url)
                route.abort()

        browser_context.route("**/*", fixture)
        user = browser_context.new_page()
        user.goto(_LIVE_OTHER)
        user.evaluate("window.localMarker='preserved'")

        def wait(details, *, timeout, pump):
            assert timeout == 10 and callable(pump)
            waits.append(details)
            retained = next(p for p in browser_context.pages if p.url == parent)
            # Replace only a locally fulfilled test gate, never a real CAPTCHA.
            retained.set_content(html)
            return "continue"

        service = StandaloneSupplementService(LibraryService(tmp_path / "library"))
        result = service.acquire(
            doi,
            metadata_lookup=lambda _: PaperMetadata(
                doi,
                title,
                (),
                None,
                (),
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                parent,
            ),
            pmc_lookup=lambda *_: None,
            page_fetch=blocked,
            browser_session=session_obj,
            context=SimpleNamespace(wait_interaction=wait, checkpoint=lambda **_: None),
            interaction_timeout=10,
            timeout=10,
        )
        assert result["status"] == "COMPLETED" and result["si_count"] == 1
        item = result["items"][0]
        assert Path(item["path"]).read_bytes() == body
        receipt = json.loads(Path(item["source_record"]).read_text("utf-8"))
        assert receipt["sha256"] == sha256_file(Path(item["path"]))
        assert receipt["transport"] == "browser_session"
        if image:
            assert any(
                d["status"] == "BROWSER_NATIVE_FILE_RESPONSE"
                for d in receipt["transport_diagnostics"]
            )
        assert (
            receipt["main_pdf"] is None and receipt["association_status"] == "DOI_ONLY"
        )
        assert not service.library.scan()["items"]
        assert len(waits) == int(manual_continue)
        assert not user.is_closed() and user.url == _LIVE_OTHER
        assert user.evaluate("window.localMarker") == "preserved"
        assert requests.count(parent) == 1 and file in requests and not unexpected
        assert not list(service.library.root.rglob("*.part"))


@pytest.mark.browser_live
@pytest.mark.parametrize(
    "source",
    [_LIVE_PAGE, _LIVE_PDF_SOURCE],
    ids=["closed-main-page", "pdf-source-via-doi"],
)
def test_owned_article_survives_until_real_pdf_fetch_and_preserves_user_tab(
    tmp_path, source
):
    pytest.importorskip("playwright.sync_api")
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=123, height=100)
    writer.write(buffer)
    body = buffer.getvalue()
    requests, unexpected = [], []
    with BrowserSession(_live_config(tmp_path)) as session_obj:
        context = session_obj._ensure_started()
        # Browser routing may not intercept the remaining hops of a fulfilled
        # HTTP redirect. Offline mode is the outer guarantee against any real
        # publisher request; this fixture uses a routed new document navigation.
        context.set_offline(True)

        def fixture(route):
            url = route.request.url
            requests.append(url)
            if url == _LIVE_RESOLVER:
                route.fulfill(
                    content_type="text/html",
                    body=f"<script>location.replace('{_LIVE_PAGE}')</script>",
                )
            elif url == _LIVE_PAGE:
                route.fulfill(content_type="text/html", body=_LIVE_HTML)
            elif url == _LIVE_FILE:
                route.fulfill(content_type="application/pdf", body=body)
            elif url == _LIVE_OTHER:
                route.fulfill(
                    content_type="text/html",
                    body="<title>User-owned local fixture</title><h1>Preserve this tab</h1>",
                )
            else:
                unexpected.append(url)
                route.abort()

        context.route("**/*", fixture)
        old_main = context.new_page()
        old_main.goto(_LIVE_PAGE)
        old_main.close()  # Match the established successful-main cleanup.
        user = context.new_page()
        user.goto(_LIVE_OTHER)
        user.evaluate("window.fixtureMarker='original'")
        baseline = set(context.pages)
        adapter = SupplementBrowserTransport(session_obj, doi=_LIVE_DOI)
        page_res = adapter.page_fetch(source, timeout=10)
        assert (
            page_res.transport == "browser_owned_article_DOM"
            and page_res.final_url == _LIVE_PAGE
        )
        owned = adapter.pages[_LIVE_PAGE]
        assert owned not in baseline and not owned.is_closed()
        resource = adapter.file_fetch(
            _LIVE_FILE,
            source_page=page_res.final_url,
            extension=".pdf",
            output_dir=tmp_path / "files",
            max_bytes=1024 * 1024,
            timeout=10,
        )
        assert resource.local_path.read_bytes() == body
        assert _validate_attachment(resource.local_path, ".pdf")["parseable"]
        adapter.close()
        assert owned.is_closed() and all(not p.is_closed() for p in baseline)
        assert (
            user.url == _LIVE_OTHER
            and user.evaluate("window.fixtureMarker") == "original"
        )
        assert _LIVE_FILE in requests and _LIVE_PDF_SOURCE not in requests
        assert (_LIVE_RESOLVER in requests) == (source == _LIVE_PDF_SOURCE)
        assert not unexpected


@pytest.mark.browser_live
def test_owned_article_gate_is_retained_for_manual_si_retry_without_main_wait(tmp_path):
    pytest.importorskip("playwright.sync_api")
    requests = []
    with BrowserSession(_live_config(tmp_path)) as session_obj:
        context = session_obj._ensure_started()
        context.set_offline(True)

        def fixture(route):
            requests.append(route.request.url)
            route.fulfill(
                status=403,
                content_type="text/html",
                body="<title>Local verification fixture</title><main>Please verify you are human. CAPTCHA security check.</main>",
            )

        context.route("**/*", fixture)
        baseline = set(context.pages)
        adapter = SupplementBrowserTransport(session_obj, doi=_LIVE_DOI)
        with pytest.raises(
            SupplementBrowserError, match="attachment_interaction_required"
        ):
            adapter.page_fetch(_LIVE_PAGE, timeout=10)
        adapter.close()
        gate = adapter.diagnostics[-1]
        assert gate["stage"] == "si_article_page" and gate["page_retained"]
        assert gate["challenge"] in {"CAPTCHA", "BOT_CHALLENGE"}
        assert requests == [_LIVE_PAGE]
        assert len(context.pages) == len(baseline) + 1
        assert all(not p.is_closed() for p in baseline)
        assert any(p.url == _LIVE_PAGE for p in context.pages)


@pytest.mark.browser_live
def test_local_temporary_gate_uses_core_stable_clearance_before_accepting_article(
    tmp_path,
):
    pytest.importorskip("playwright.sync_api")
    requests = []
    with BrowserSession(_live_config(tmp_path, grace=3)) as session_obj:
        context = session_obj._ensure_started()
        context.set_offline(True)

        def fixture(route):
            requests.append(route.request.url)
            # Ordinary local HTML simulates completion; no real challenge widget
            # is loaded or operated by this fixture.
            route.fulfill(
                content_type="text/html",
                body=f"""<title>Local verification fixture</title><main>Please verify you are human. CAPTCHA security check.</main>
                <script>setTimeout(() => {{document.title='Local parent';
                document.body.innerHTML='<h1>Local parent ready</h1>';
                const meta=document.createElement('meta');meta.name='citation_doi';
                meta.content='{_LIVE_DOI}';document.head.appendChild(meta);}}, 300);</script>""",
            )

        context.route("**/*", fixture)
        adapter = SupplementBrowserTransport(session_obj, doi=_LIVE_DOI)
        result = adapter.page_fetch(_LIVE_PAGE, timeout=10)
        assert (
            _LIVE_DOI in result.text and result.transport == "browser_owned_article_DOM"
        )
        gate = next(
            d for d in adapter.diagnostics if d["status"] == "BROWSER_ARTICLE_PAGE"
        )
        assert (
            gate["challenge"] == "NONE" and gate["identity"] == "UNIQUE_DOI_CONFIRMED"
        )
        owned = adapter.pages[_LIVE_PAGE]
        adapter.close()
        assert owned.is_closed() and requests == [_LIVE_PAGE]


@pytest.mark.browser_live
def test_real_local_official_refresh_wrapper_follows_article_without_metadata(tmp_path):
    pytest.importorskip("playwright.sync_api")
    doi = "10.1016/j.elecom.2022.107204"
    wrapper = "https://linkinghub.elsevier.com/retrieve/pii/S1388248122000066"
    article = (
        "https://www.sciencedirect.com/science/article/pii/S1388248122000066?via%3Dihub"
    )
    refresh = '<meta http-equiv="refresh" content="2; url=\'/retrieve/articleSelectSinglePerm?Redirect=https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2FS1388248122000066%3Fvia%253Dihub&amp;key=local-fixture-only\'">'
    requests, unexpected = [], []
    with BrowserSession(_live_config(tmp_path)) as session_obj:
        context = session_obj._ensure_started()
        context.set_offline(True)

        def fixture(route):
            url = route.request.url
            requests.append(url)
            if url == wrapper:
                route.fulfill(content_type="text/html", body=refresh)
            elif url == article:
                route.fulfill(
                    content_type="text/html",
                    body=f'<title>Local Elsevier article</title><h1>Local article ready</h1><meta name="citation_doi" content="{doi}">',
                )
            else:
                unexpected.append(url)
                route.abort()

        context.route("**/*", fixture)
        adapter = SupplementBrowserTransport(session_obj, doi=doi)
        result = adapter.page_fetch(wrapper, timeout=10)
        assert result.final_url == article and requests == [wrapper, article]
        assert any(d.get("method") == "REDIRECT_TARGET" for d in adapter.diagnostics)
        adapter.close()
        assert not unexpected


@pytest.mark.browser_live
def test_real_local_inline_pdf_after_article_fetch_denial_is_delivered_from_owned_browser(
    tmp_path,
):
    pytest.importorskip("playwright.sync_api")
    doi = "10.1002/cctc.202201687"
    parent = "https://chemistry-europe.onlinelibrary.wiley.com/doi/" + doi
    attachment = "https://chemistry-europe.onlinelibrary.wiley.com/action/downloadSupplement?doi=10.1002%2Fcctc.202201687&file=local-fixture.pdf"
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=123, height=100)
    writer.write(buffer)
    body = buffer.getvalue()
    requests, unexpected = [], []
    # Headful isolated Chromium exercises an inline PDF webview rather than a
    # headless browser's possible forced-download policy. No user profile is used.
    with BrowserSession(replace(_live_config(tmp_path), headless=False)) as session_obj:
        context = session_obj._ensure_started()
        context.set_offline(True)

        def fixture(route):
            request = route.request
            if not request.url.startswith(("http://", "https://")):
                route.continue_()
                return
            if request.url == parent:
                route.fulfill(
                    content_type="text/html",
                    body=f'<title>Local parent</title><h1>Local parent</h1><meta name="citation_doi" content="{doi}">',
                )
            elif request.url == "https://chemistry-europe.onlinelibrary.wiley.com/":
                # Deliberately deny the optional origin-bootstrap fallback so
                # this fixture exercises delivery from the inline PDF viewer.
                route.abort("blockedbyclient")
            elif request.url == attachment:
                denied = (
                    request.resource_type == "fetch" and request.frame.url == parent
                )
                requests.append((request.resource_type, 403 if denied else 200))
                if denied:
                    route.fulfill(
                        status=403,
                        content_type="text/html",
                        body="<h1>Local request-method gate</h1>",
                    )
                else:
                    route.fulfill(
                        content_type="application/pdf",
                        headers={
                            "content-length": str(len(body)),
                            "content-disposition": 'inline; filename="local-fixture.pdf"',
                        },
                        body=body,
                    )
            else:
                unexpected.append(request.url)
                route.abort()

        context.route("**/*", fixture)
        source = context.new_page()
        source.goto(parent)
        source.evaluate("window.localMarker='untouched'")
        baseline = set(context.pages)
        adapter = SupplementBrowserTransport(session_obj, doi=doi)
        adapter.page_fetch(parent)
        try:
            resource = adapter.file_fetch(
                attachment,
                source_page=parent,
                extension=".pdf",
                output_dir=tmp_path / "files",
                max_bytes=1024 * 1024,
                timeout=15,
            )
        except SupplementBrowserError as exc:
            pytest.fail(f"{exc}; diagnostics={adapter.diagnostics}")
        assert resource.local_path.read_bytes() == body
        assert _validate_attachment(resource.local_path, ".pdf")["parseable"]
        assert ("fetch", 403) in requests and ("document", 200) in requests
        assert any(
            d["status"]
            in {"BROWSER_NATIVE_PDF_RESPONSE", "BROWSER_NATIVE_VIEWER_FETCH"}
            and d.get("reason") == "PDF_BYTES_RECEIVED"
            for d in adapter.diagnostics
        )
        assert (
            source.url == parent
            and source.evaluate("window.localMarker") == "untouched"
        )
        # Native Save can open Edge's own download flyout. Preserve every
        # original tab and reject any additional content or blank tab.
        current = set(context.pages)
        assert baseline <= current and all(not p.is_closed() for p in baseline)
        extra = current - baseline
        assert len(extra) <= 1
        assert all(p.url == "edge://downloads-hub/" for p in extra)
        assert not unexpected
        adapter.close()
        print(
            json.dumps(
                {
                    "fixture": "inline_pdf_after_article_fetch_denial",
                    "offline": True,
                    "bytes": len(body),
                    "request_types_and_status": requests,
                    "main_tab_unchanged": True,
                    "delivery": [
                        {"status": d["status"], "reason": d.get("reason")}
                        for d in adapter.diagnostics
                        if d["status"]
                        in {
                            "BROWSER_NATIVE_PDF_RESPONSE",
                            "BROWSER_NATIVE_VIEWER_FETCH",
                        }
                    ],
                }
            )
        )


@pytest.mark.parametrize("failure", ["read_error", "late_certificate"])
def test_article_technical_failure_never_requests_login(monkeypatch, failure):
    from aletheia_nexus.acquire.access import browser_route

    current = session({PAGE: {}, RESOLVER: {"final": PAGE}})
    existing = Page(current._context, url=PAGE, html=HTML)
    if failure == "read_error":
        current._context.pages.append(existing)
    adapter = SupplementBrowserTransport(
        current, doi=DOI, interaction=SimpleNamespace(config=lambda c, *_: c)
    )
    failed = []

    def gate(page, **_):
        clear = ChallengeReport(ChallengeKind.NONE)
        if failed:
            return clear, (), False
        failed.append(page)
        if failure == "read_error":
            report = ChallengeReport(
                ChallengeKind.UNKNOWN, (browser_route._OBSERVATION_UNAVAILABLE,)
            )
            return report, (report,), False
        page.html = "<title>Privacy error</title>"
        return clear, (ChallengeReport(ChallengeKind.SSO), clear), True

    monkeypatch.setattr(supplements_browser, "_resolve_page_challenge", gate)
    monkeypatch.setattr(
        browser_route,
        "_page_snapshot",
        lambda page: (
            "Privacy error",
            "chrome-error://chromewebdata/",
            "NET::ERR_CERT_COMMON_NAME_INVALID",
            "",
        ),
    )
    result = adapter.page_fetch(PAGE)
    assert result.text == HTML
    assert not any(d.get("needs_manual_check") for d in adapter.diagnostics)
    if failure == "late_certificate":
        assert any(
            d.get("error_code") == "ERR_CERT_COMMON_NAME_INVALID"
            for d in adapter.diagnostics
        )
        assert failed[0].closed
    else:
        assert not existing.closed and not existing.gotos
    adapter.close()
