"""Isolated Edge: publisher manifests and CDN downloads, all local fixtures."""

import hashlib
import io
import json
import os
from urllib.parse import parse_qs, urlsplit

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import BrowserAccessConfig, BrowserSession
from aletheia_nexus.workbench import standalone_supplements, supplement_figshare
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService

pytestmark = [
    pytest.mark.browser_live,
    pytest.mark.skipif(
        os.name != "nt",
        reason="requires isolated Windows Edge; all public responses are locally fulfilled",
    ),
]


@pytest.mark.parametrize("wrong_file", [False, True])
def test_edge_manifest_cdn_final_url_is_bound_to_exact_file_and_owned_frame(
    tmp_path, monkeypatch, wrong_file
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
                route.fulfill(
                    status=404, content_type="text/html", body="No article page"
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
            timeout=4,
        )
        if wrong_file:
            assert result["status"] == "FAILED" and not service.list()["items"]
        else:
            assert result["status"] == "COMPLETED" and result["si_count"] == 1, (
                json.dumps(result)
            )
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
