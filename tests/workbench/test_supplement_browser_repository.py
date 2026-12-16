"""Browser repository metadata remains bounded and narrowly scoped."""

import hashlib
import io
import json
import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import BrowserAccessConfig, BrowserSession
from aletheia_nexus.workbench import (
    standalone_supplements,
    supplement_figshare,
)
from aletheia_nexus.workbench import (
    supplement_browser_repository as module,
)
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.workbench.supplement_figshare import (
    API,
    MAX_JSON_BYTES,
    MAX_RECORDS,
)

DOI = "10.1021/browser-fixture"
SEARCH = {"resource_doi": DOI, "page": 1, "page_size": MAX_RECORDS + 1}


@pytest.fixture
def browser(monkeypatch):
    state = {
        "text": '[{"id":123}]',
        "status": 200,
        "mime": "application/json",
        "size": "12",
    }

    class Page:
        closed = False

        def route(self, _, guard):
            self.guard = guard

        def goto(self, url, **_):
            state["url"] = url
            self.url = state.get("redirect", url)
            self.guard(
                SimpleNamespace(
                    request=SimpleNamespace(url=self.url),
                    abort=lambda _: state.update(blocked=True),
                    fallback=lambda: None,
                )
            )
            return SimpleNamespace(
                status=state["status"],
                headers={
                    "content-type": state["mime"],
                    "content-length": state["size"],
                },
            )

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    page = Page()
    state["page"] = page
    monkeypatch.setattr(module, "bounded_read", lambda *_a, **_k: state["text"])
    value = SimpleNamespace(
        doi=DOI,
        diagnostics=[],
        session=SimpleNamespace(
            _ensure_started=lambda: SimpleNamespace(new_page=lambda: page)
        ),
    )
    return value, state


def test_browser_search_uses_documented_get_filter_and_hashes_observed_json(browser):
    value, state = browser
    data, digest = module.read_public_manifest(
        value, API + "/search", search=SEARCH, timeout=2
    )
    assert (
        data == [{"id": 123}]
        and digest == hashlib.sha256(state["text"].encode()).hexdigest()
    )
    assert "resource_doi=10.1021%2Fbrowser-fixture" in state["url"]
    assert "/search" not in state["url"] and state["page"].closed
    assert value.diagnostics[0]["status"] == "BROWSER_PUBLIC_MANIFEST"


@pytest.mark.parametrize(
    "case", ["wrong-doi", "other-api", "account", "extra-filter", "bad-id"]
)
def test_browser_manifest_rejects_changed_scope_before_start(browser, case):
    value, state = browser
    url, search = API + "/search", dict(SEARCH)
    if case == "wrong-doi":
        search["resource_doi"] = "10.1021/other"
    elif case == "other-api":
        url = "https://untrusted.example/api"
    elif case == "account":
        url, search = "https://api.figshare.com/v2/account/articles/123", None
    elif case == "extra-filter":
        search["token"] = "not-allowed"
    else:
        url, search = API + "/../123", None
    with pytest.raises(ValueError, match="scope_mismatch"):
        module.read_public_manifest(value, url, search=search, timeout=2)
    assert "url" not in state


@pytest.mark.parametrize(
    "field,content",
    [
        ("redirect", "https://untrusted.example/123"),
        ("redirect", "http://127.0.0.1/private"),
        ("status", 403),
        ("mime", "text/html"),
        ("size", str(MAX_JSON_BYTES + 1)),
        ("text", None),
        ("text", "x" * (MAX_JSON_BYTES + 1)),
    ],
    ids=[
        "external-redirect",
        "local-redirect",
        "blocked",
        "html",
        "declared-size",
        "missing-body",
        "actual-size",
    ],
)
def test_browser_manifest_rejects_redirects_login_and_oversize_before_acceptance(
    browser, field, content
):
    value, state = browser
    state[field] = content
    with pytest.raises(ValueError):
        module.read_public_manifest(value, API + "/123", timeout=2)
    assert state["page"].closed and not value.diagnostics


@pytest.mark.browser_live
@pytest.mark.skipif(
    os.name != "nt",
    reason="requires isolated Windows Edge; all public responses are locally fulfilled",
)
@pytest.mark.parametrize(
    "wrong_file,article_available",
    [(False, True), (False, False), (True, False)],
)
def test_edge_manifest_cdn_final_url_is_bound_to_exact_file_and_owned_frame(
    tmp_path, monkeypatch, wrong_file, article_available
):
    pytest.importorskip("playwright.sync_api")
    doi = "10.1021/edge-manifest-fixture"
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=171, height=120)
    writer.write(buffer)
    body = buffer.getvalue()
    file = "https://ndownloader.figshare.com/files/456"
    cdn = (
        "https://s3-eu-west-1.amazonaws.com/pstorage-acs-6854636/"
        + ("457" if wrong_file else "456")
        + "/fixture_si.pdf"
    )
    record = {
        "id": 123,
        "doi": doi + ".s001",
        "resource_doi": doi,
        "resource_title": "Edge public repository fixture",
        "url_public_html": "https://acs.figshare.com/articles/journal_contribution/SI/123",
        "is_public": True,
        "is_confidential": False,
        "is_embargoed": False,
        "status": "public",
        "version": 1,
        "files": [
            {
                "id": 456,
                "name": "fixture_si.pdf",
                "size": len(body),
                "computed_md5": hashlib.md5(body).hexdigest(),
                "is_link_only": False,
                "download_url": file,
            }
        ],
    }

    def blocked(*_a, **_k):
        raise OSError("local HTTP failure fixture")

    monkeypatch.setattr(supplement_figshare, "_read_json", blocked)
    monkeypatch.setattr(standalone_supplements, "_retrieve_official_file", blocked)
    unexpected, observed = [], []
    config = BrowserAccessConfig(
        channel="msedge",
        launch_mode="managed",
        headless=True,
        interactive=False,
        direct_connection=True,
        profile_root=tmp_path / "profiles",
        profile_name="edge-only",
        auto_challenge_grace=0,
    )
    with BrowserSession(config) as session:
        context = session._ensure_started()
        context.set_offline(True)

        def fixture(route):
            request = route.request
            observed.append(request.url)
            parsed = urlsplit(request.url)
            if parsed.netloc == "api.figshare.com" and parsed.path == "/v2/articles":
                assert parse_qs(parsed.query)["resource_doi"] == [doi]
                route.fulfill(
                    content_type="application/json", body=json.dumps([record])
                )
            elif request.url == supplement_figshare.API + "/123":
                route.fulfill(content_type="application/json", body=json.dumps(record))
            elif request.url == "https://doi.org/" + doi:
                # The shared acquisition workflow now considers the original
                # DOI seed as well as repository metadata. Keep that optional
                # article lookup offline and scoped to this exact identifier.
                if article_available:
                    route.fulfill(
                        content_type="text/html",
                        body=f"<script>location.replace('https://pubs.acs.org/doi/{doi}')</script>",
                    )
                else:
                    route.fulfill(
                        status=404, content_type="text/html", body="No article page"
                    )
            elif article_available and request.url == "https://pubs.acs.org/doi/" + doi:
                route.fulfill(
                    content_type="text/html",
                    body=f'<meta name="citation_doi" content="{doi}"><h1>Edge public repository fixture</h1>',
                )
            elif request.url == file:
                # A local same-frame navigation fixture reproduces a native
                # event carrying only the final CDN URL, without URL adoption.
                route.fulfill(
                    content_type="text/html",
                    body=f"<script>setTimeout(() => location.replace('{cdn}'), 150)</script>",
                )
            elif request.url == cdn:
                route.fulfill(
                    content_type="application/pdf",
                    headers={
                        "content-disposition": "attachment; filename=fixture_si.pdf",
                        "content-length": str(len(body)),
                    },
                    body=body,
                )
            elif request.url == "https://www.nature.com/unrelated-user-tab":
                route.fulfill(
                    content_type="text/html", body="<h1>Preserve this fixture</h1>"
                )
            else:
                unexpected.append(request.url)
                route.abort()

        context.route("**/*", fixture)
        user = context.new_page()
        user.goto("https://www.nature.com/unrelated-user-tab")
        user.evaluate("window.originalFixture=123")
        service = StandaloneSupplementService(LibraryService(tmp_path / "library"))
        result = service.acquire(
            doi,
            pmc_lookup=lambda *_: None,
            page_fetch=blocked,
            browser_session=session,
            # Empty article pages need the full five-second hydration window.
            timeout=10 if article_available else 4,
        )
        if wrong_file:
            assert result["status"] == "FAILED" and not service.list()["items"]
        else:
            assert result["si_count"] == 1 and result["saved_count"] == 1, json.dumps(
                result
            )
            discovery = result["inventory"]["discovery"]
            if article_available:
                assert result["status"] == "COMPLETED", json.dumps(result)
                assert discovery["status"] == "CHECKED"
            else:
                # A verified repository file does not prove article coverage.
                assert result["status"] == "PARTIAL", json.dumps(result)
                assert result["discovery_incomplete"]
                assert discovery["status"] == "INCOMPLETE"
                assert {
                    "source": "article",
                    "reason": "BROWSER_PAGE_UNAVAILABLE",
                } in discovery["issues"]
            saved = service.get(result["items"][0]["id"])
            assert saved["record"]["transport"] == "browser_session"
            assert saved["record"]["sha256"] == hashlib.sha256(body).hexdigest()
            assert saved["record"]["association_evidence"]["file_id"] == 456
            assert any(
                d["status"] == "BROWSER_NATIVE_COMPLETED" for d in result["diagnostics"]
            )
        assert not service.library.scan()["items"]
        assert not user.is_closed() and user.evaluate("window.originalFixture") == 123
        assert file in observed and cdn in observed and not unexpected
