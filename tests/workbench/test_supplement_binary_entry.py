"""Explicit SI directories can return files; discovery must not read their bodies."""

import time
from types import SimpleNamespace

import httpx
import pytest

from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.workbench import supplement_pages, supplements_browser

DOI = "10.1000/binary-entry"
PAGE = "https://www.nature.com/articles/binary-entry"
ENTRY = "https://www.nature.com/s1"
DISCOVERY = {
    "page_url": PAGE,
    "items": [
        {
            "kind": "page",
            "url": ENTRY,
            "label": "Supplementary material",
            "extension": "",
            "role": "SUPPLEMENT",
        }
    ],
}


def test_http_directory_classification_closes_before_reading_any_binary_body(
    monkeypatch,
):
    closed = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Discovery must not transfer a large SI body")

        def close(self):
            closed.append(True)

    init = httpx.Client.__init__

    def client_init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={
                    "content-type": "application/zip",
                    "content-length": str(120 * 1024**2),
                },
                stream=Body(),
            )
        )
        init(self, *args, **kwargs)

    checks = []

    def check_url(url, *, allow_fake_ip=False):
        checks.append(allow_fake_ip)
        return url

    monkeypatch.setattr(httpx.Client, "__init__", client_init)
    monkeypatch.setattr(
        "aletheia_nexus.acquire.fulltext.resolution.transport.validate_safe_url",
        check_url,
    )
    result = supplement_pages.expand_supplement_pages(
        DISCOVERY, fetch=supplement_pages.retrieve_page, doi=DOI, title=None, timeout=1
    )
    assert not result["errors"]
    assert result["items"][0]["extension"] == ".zip"
    assert result["items"][0]["expected_size"] == 120 * 1024**2
    assert result["items"][0]["page"] == PAGE
    assert closed
    assert checks and not any(checks)
    checks.clear()
    statuses = [503, 200]

    def respond(request):
        return httpx.Response(
            statuses.pop(0), headers={"content-type": "application/zip"}, stream=Body()
        )

    def with_transient(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_transient)
    result = supplement_pages.expand_supplement_pages(
        DISCOVERY,
        fetch=supplement_pages.retrieve_page,
        doi=DOI,
        title=None,
        timeout=1,
        allow_fake_ip=True,
    )
    assert not result["errors"] and checks and all(checks)
    assert not statuses and result["items"][0]["extension"] == ".zip"


@pytest.mark.parametrize("final", [ENTRY, "https://untrusted.example/private.zip"])
def test_binary_hint_preserves_parent_association_and_cannot_authorize_other_host(
    final,
):
    page = SimpleNamespace(
        final_url=final,
        download_hint={"extension": ".zip"},
        redirects=(),
        transport="browser_download_headers",
    )
    result = supplement_pages.expand_supplement_pages(
        DISCOVERY, fetch=lambda *_a, **_k: page, doi=DOI, title=None, timeout=1
    )
    assert bool(result["items"]) == (final == ENTRY)
    if final == ENTRY:
        assert result["items"][0]["page"] == PAGE
        assert result["sources"][0]["attempts"][-1]["status"] == "DISCOVERED"
    else:
        assert result["errors"][0]["status"] == "SUPPLEMENT_PAGE_FAILED"


def test_browser_download_probe_is_distinct_from_parent_and_is_cancelled(monkeypatch):
    events, cancelled, navigated = {}, [], []
    context = SimpleNamespace(pages=[])

    def new_page():
        page = SimpleNamespace(
            url="about:blank",
            main_frame=object(),
            closed=False,
            route=lambda *_: None,
            on=lambda key, callback: events.__setitem__(key, callback),
            remove_listener=lambda key, _: events.pop(key),
            wait_for_timeout=lambda _: None,
            is_closed=lambda: page.closed,
            close=lambda: setattr(page, "closed", True),
        )

        def goto(url, **_):
            navigated.append(url)
            events["download"](
                SimpleNamespace(
                    url=url,
                    suggested_filename="supplement.zip",
                    cancel=lambda: cancelled.append(True),
                )
            )
            raise RuntimeError("Download is starting")

        page.goto = goto
        context.pages.append(page)
        return page

    context.new_page = new_page
    session = SimpleNamespace(
        _context=context,
        _ensure_started=lambda: context,
        pump_events=lambda _: None,
        config=BrowserAccessConfig(),
    )
    adapter = supplements_browser.SupplementBrowserTransport(session, doi=DOI)
    # An already-open parent with the same DOI must not stand in for /s1.
    parent = SimpleNamespace(url=PAGE, is_closed=lambda: False)
    context.pages.append(parent)
    result = adapter.supplement_page_fetch(ENTRY)
    assert result.download_hint == {"extension": ".zip"}
    assert navigated == [ENTRY] and cancelled == [True]
    assert context.pages[-1].closed


def test_public_si_resolution_does_not_assert_main_authentication(monkeypatch):
    from aletheia_nexus.acquire.access.challenge import classify_access_challenge
    from aletheia_nexus.workbench.supplements_browser import SupplementBrowserTransport

    html = f'<meta name="citation_doi" content="{DOI}"><a href="/files/si.pdf">Supplementary information</a>'
    page = SimpleNamespace(_impl_obj=object(), url=PAGE)
    session = SimpleNamespace()
    adapter = SupplementBrowserTransport(session, doi=DOI)
    monkeypatch.setattr(adapter, "_confirmed_html", lambda *_a, **_k: html)
    monkeypatch.setattr(
        supplements_browser,
        "_report_for_page",
        lambda _: ChallengeReport(ChallengeKind.AUTHENTICATION),
    )
    monkeypatch.setattr(
        supplements_browser,
        "bounded_read",
        lambda *_a, **_k: "Subscription required Supporting Information",
    )
    monkeypatch.setattr(
        supplements_browser,
        "_resolve_page_challenge",
        lambda *_a, **_k: pytest.fail("Public SI does not require a main-text login"),
    )
    report, _, waited, returned = adapter._resolve_article_challenge(
        page,
        deadline=time.monotonic() + 10,
        return_host="www.nature.com",
        max_bytes=10000,
    )
    assert report.kind == ChallengeKind.NONE and not waited and returned is None
    assert adapter.diagnostics[-1]["main_authentication_confirmed"] is False

    # An abstract may offer both institutional access to the paper and a
    # separately downloadable supplement. A real SSO chooser must still wait.
    page.url = "https://www.nature.com/article-abstract/example"
    text = (
        "Abstract. "
        + "Text " * 40
        + "Purchase this article. Access through your institution"
    )

    def classify():
        return classify_access_challenge(
            title="Article", url=page.url, visible_text=text, html=html
        )

    monkeypatch.setattr(supplements_browser, "_report_for_page", lambda _: classify())
    assert classify().kind == ChallengeKind.SSO
    report, _, waited, _ = adapter._resolve_article_challenge(
        page,
        deadline=time.monotonic() + 10,
        return_host="www.nature.com",
        max_bytes=10000,
    )
    assert report.kind == ChallengeKind.NONE and not waited
    assert adapter.diagnostics[-1]["main_authentication_confirmed"] is False
    text += " Choose your institution"
    assert supplements_browser._si_article_kind(page) == ChallengeKind.SSO


def test_manifest_coverage_probe_defers_only_additional_article_wait(monkeypatch):
    interaction = SimpleNamespace(
        config=lambda *_: pytest.fail(
            "Optional article coverage must not hold independently authorized SI"
        )
    )
    session = SimpleNamespace(config=BrowserAccessConfig())
    adapter = supplements_browser.SupplementBrowserTransport(
        session, doi=DOI, interaction=interaction
    )

    def fetch(*_a, **_k):
        config = adapter._challenge_config(time.monotonic() + 10, "si_article_page")
        assert not config.interactive and config.interaction_callback is None
        raise RuntimeError("unresolved article is retained by normal transport")

    monkeypatch.setattr(adapter, "page_fetch", fetch)
    with pytest.raises(RuntimeError):
        adapter.inventory_page_fetch(PAGE)
    assert adapter._optional_article_check is False
    # The flag cannot leak to file delivery or the next required article.
    interaction.config = lambda config, *_: config
    assert adapter._challenge_config(
        time.monotonic() + 10, "si_attachment_file"
    ).interactive
