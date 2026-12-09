"""Browser repository metadata remains bounded and narrowly scoped."""

import hashlib
from types import SimpleNamespace

import pytest

from aletheia_nexus.workbench import supplement_browser_repository as module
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
