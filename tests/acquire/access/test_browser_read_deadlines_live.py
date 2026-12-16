"""A stalled renderer must not block tab selection, content reads or controls."""

import io
import json
import os
import time

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import (
    BrowserAccessConfig,
    BrowserSession,
    cnki_runtime,
)
from aletheia_nexus.acquire.access import browser as browser_module
from aletheia_nexus.acquire.access.browser_engine import viewer
from aletheia_nexus.acquire.access.browser_engine.observation import bounded_read
from aletheia_nexus.acquire.access.browser_engine.runtime import fixed_portable_browser

pytestmark = pytest.mark.browser_live


def _pdf_and_config(profile_root, profile_name, channel):
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(buffer)
    config = BrowserAccessConfig(
        profile_root=profile_root,
        profile_name=profile_name,
        launch_mode="managed",
        channel=channel,
        executable_path=(
            os.environ.get("AN_TEST_BROWSER_EXECUTABLE") or fixed_portable_browser()
        )
        if channel is None
        else None,
        headless=False,
        interactive=False,
    )
    return buffer.getvalue(), config


@pytest.mark.parametrize("channel", [None, "msedge"])
def test_stalled_pdf_content_fetch_and_controls_end_with_unknown_not_success(
    tmp_path, channel
):
    pytest.importorskip("playwright.sync_api")
    if channel == "msedge" and os.name != "nt":
        pytest.skip("real Edge renderer-stall check requires Windows Edge")
    body, config = _pdf_and_config(tmp_path / "isolated", "read-deadlines", channel)
    with BrowserSession(config) as session:
        context = session._ensure_started()
        context.set_offline(True)
        url = "https://publisher.example/local.pdf"
        context.route(
            "**/*",
            lambda r: (
                r.fulfill(content_type="application/pdf", body=body)
                if r.request.url == url
                else r.abort()
            ),
        )
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded")
        control = context.new_cdp_session(page)
        try:
            page.evaluate("() => {setTimeout(() => {while(true){}}, 50); return true}")
            time.sleep(0.1)
            began = time.monotonic()
            with pytest.raises(TimeoutError):
                bounded_read(page, "content", timeout=0.1)
            content_elapsed = time.monotonic() - began
            began = time.monotonic()
            assert (
                viewer.trigger_pdf_viewer_same_origin_fetch(
                    page, max_bytes=1000, validate_url=lambda value: value, timeout=0.1
                )
                is False
            )
            fetch_elapsed = time.monotonic() - began
            began = time.monotonic()
            assert cnki_runtime.first_visible(page, ["input"] * 20) is None
            controls_elapsed = time.monotonic() - began
            assert content_elapsed < 1 and fetch_elapsed < 1 and controls_elapsed < 3
            assert not page.is_closed() and page.url == url
            print(
                json.dumps(
                    {
                        "fixture": "stalled_pdf_outer_content_evaluate_control_deadlines",
                        "channel": channel or "chromium",
                        "network": "offline local fulfillment only",
                        "content_timeout_seconds": content_elapsed,
                        "fetch_failed_seconds": fetch_elapsed,
                        "controls_unknown_seconds": controls_elapsed,
                        "original_page_retained": True,
                    }
                )
            )
        finally:
            control.send("Runtime.terminateExecution")
            control.detach()


@pytest.mark.parametrize("channel", [None, "msedge"])
def test_stalled_old_pdf_title_is_bounded_and_later_matching_article_survives(
    tmp_path, channel
):
    pytest.importorskip("playwright.sync_api")
    if channel == "msedge" and os.name != "nt":
        pytest.skip("real Edge deadline check requires Windows Edge")
    body, config = _pdf_and_config(
        tmp_path / "isolated-profile", "old-pdf-deadline", channel
    )
    with BrowserSession(config) as session:
        context = session._ensure_started()
        context.set_offline(True)

        def fulfill(route):
            if route.request.url == "https://old.example/stale.pdf":
                route.fulfill(content_type="application/pdf", body=body)
            elif route.request.url == "https://publisher.example/article":
                route.fulfill(
                    content_type="text/html",
                    body="<title>Exact target title</title><h1>Target article</h1>",
                )
            else:
                route.abort()

        context.route("**/*", fulfill)
        stale = context.new_page()
        stale.goto("https://old.example/stale.pdf", wait_until="domcontentloaded")
        target = context.new_page()
        target.goto("https://publisher.example/article")
        baseline = list(context.pages)
        control = context.new_cdp_session(stale)
        try:
            # Reproduce a renderer that cannot answer title(): no SDK monkey
            # patch, no unrelated browser and no network/authentication page.
            stale.evaluate(
                "() => {setTimeout(() => {while (true) {}}, 0); return true}"
            )
            target.wait_for_timeout(50)
            with pytest.raises(TimeoutError):
                bounded_read(stale, "title", timeout=0.05)
            started = time.monotonic()
            selected = browser_module._select_attached_page(
                context,
                preferred_url="https://publisher.example/doi/10.1000/target",
                expected_title="Exact target title",
                minimum_score=300,
            )
            elapsed = time.monotonic() - started
            assert selected is target and elapsed < 3.5
            assert list(context.pages) == baseline and not stale.is_closed()
            assert target.title() == "Exact target title"
            print(
                json.dumps(
                    {
                        "fixture": "same_profile_stalled_old_pdf_title",
                        "channel": channel or "chromium",
                        "network": "offline local fulfillment only",
                        "real_title_timeout_confirmed": True,
                        "selection_seconds": elapsed,
                        "same_original_title_match": True,
                        "pages_unchanged": True,
                    }
                )
            )
        finally:
            # Interrupt only the loop this test installed, then release only
            # its own temporary managed browser. A user's process is untouched.
            control.send("Runtime.terminateExecution")
            control.detach()
