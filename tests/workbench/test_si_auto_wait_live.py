"""Real Edge, local gates only: wait beyond network deadline then save SI."""

import base64
import json
import os
from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access import BrowserAccessConfig, BrowserSession
from aletheia_nexus.core.models import PaperMetadata
from aletheia_nexus.workbench import standalone_supplements
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService

pytestmark = [
    pytest.mark.browser_live,
    pytest.mark.skipif(
        os.name != "nt",
        reason="isolated Edge fixture requires Windows",
    ),
]


@pytest.mark.parametrize("stage", ["article", "file"])
def test_edge_auto_wait_clears_and_saves_without_manual_continue_after_network_timeout(
    tmp_path, monkeypatch, stage
):
    doi, title = "10.1000/auto-si", "Local SI wait fixture"
    parent = "https://www.nature.com/articles/auto-si"
    file = "https://www.nature.com/si/auto.png"
    ready = f'<title>{title}</title><meta name="citation_doi" content="{doi}"><h1>{title}</h1><a href="{file}">Supplementary Information</a>'
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6V8AAAAASUVORK5CYII="
    )
    events, file_calls = [], []

    def blocked(*_a, **_k):
        raise OSError("local fixture native HTTP unavailable")

    monkeypatch.setattr(standalone_supplements, "_retrieve_official_file", blocked)
    config = BrowserAccessConfig(
        channel="msedge",
        launch_mode="managed",
        profile_root=tmp_path / "profiles",
        profile_name="auto-si",
        headless=False,
        interactive=True,
        direct_connection=True,
        auto_challenge_grace=0,
        poll_interval=0.05,
    )
    with BrowserSession(config) as session:
        browser_context = session._ensure_started()
        browser_context.set_offline(True)

        def fixture(route):
            if route.request.url == parent:
                content = ready
                if stage == "article":
                    content = (
                        "<title>Local verification fixture</title><h1>Please verify you are human. CAPTCHA security check.</h1>"
                        + "<script>setTimeout(() => {document.open();document.write("
                        + json.dumps(ready)
                        + ");document.close()}, 3000)</script>"
                    )
                route.fulfill(content_type="text/html", body=content)
            elif route.request.url == file:
                file_calls.append(file)
                if stage == "file" and len(file_calls) == 1:
                    route.fulfill(
                        content_type="text/html",
                        body="<title>Local verification fixture</title><h1>Please verify you are human. CAPTCHA security check.</h1><script>setTimeout(() => location.reload(),3000)</script>",
                    )
                else:
                    route.fulfill(
                        content_type="image/png",
                        headers={"content-length": str(len(image))},
                        body=image,
                    )
            else:
                route.abort()

        browser_context.route("**/*", fixture)
        context = SimpleNamespace(
            checkpoint=lambda **_: None,
            begin_interaction=lambda details: events.append(details),
            poll_interaction=lambda **_: None,
            finish_interaction=lambda result: events.append(result),
            wait_interaction=lambda *_a, **_k: pytest.fail("must automatically resume"),
        )
        result = StandaloneSupplementService(
            LibraryService(tmp_path / "library")
        ).acquire(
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
            browser_session=session,
            context=context,
            auto_resume_interaction=True,
            interaction_timeout=0,
            timeout=2,
        )
        assert result["status"] == "COMPLETED" and result["si_count"] == 1, json.dumps(
            result
        )
        assert len(events) == 2 and events[-1] == "auto_detected"
        assert events[0]["stage"] == (
            "si_article_page" if stage == "article" else "si_attachment_file"
        )
