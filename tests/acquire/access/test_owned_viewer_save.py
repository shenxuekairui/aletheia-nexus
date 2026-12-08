"""Optional SI save scope cannot select or collect another tab's PDF webview."""

import pytest
from an_testkit.browser_fakes import EXTENSION, fixture, target

from aletheia_nexus.acquire.access.browser_engine import viewer


def test_owned_selection_follows_exact_parent_target_not_matching_title_or_url():
    targets = [
        target("user-viewer", "user-page"),
        target("owned-viewer", "owned-page"),
        target("owned-pdf-child", "owned-viewer", url="https://pubs.acs.org/same.pdf"),
    ]
    assert viewer._owned_pdf_viewer_targets(
        targets, owner_target_id="owned-page", owner_frame_ids={"owned-frame"}
    ) == [targets[1]]


def test_owned_selection_refuses_unrelated_opener_or_extension_name_in_web_url():
    wrong = target("unrelated", "user-page")
    wrong["openerId"] = "owned-page"
    evil = target(
        "owned-remote",
        "owned-page",
        url="https://example.org/mhjfbmdgcfjbbpaeojofohoefgiehjai",
    )
    assert not viewer._owned_pdf_viewer_targets(
        [wrong, evil], owner_target_id="owned-page", owner_frame_ids={"owned-frame"}
    )


def test_legacy_webview_needs_explicit_owner_frame_when_parent_target_is_absent():
    owned = {
        "targetId": "legacy",
        "type": "webview",
        "parentFrameId": "owned-frame",
        "url": EXTENSION,
    }
    assert viewer._owned_pdf_viewer_targets(
        [owned], owner_target_id="owned-page", owner_frame_ids={"owned-frame"}
    ) == [owned]
    assert not viewer._owned_pdf_viewer_targets(
        [owned], owner_target_id="owned-page", owner_frame_ids={"other-frame"}
    )


def test_owned_save_reuses_capture_and_passes_only_its_frame_scope_to_waiter(tmp_path):
    targets = [target("user-viewer", "user-page"), target("owned-viewer", "owned-page")]
    context, page, capture, commands = fixture(tmp_path, targets)
    frames = set()
    saved = tmp_path / "owned.pdf"
    saved.write_bytes(b"%PDF-owned-file")
    waits = []

    def wait(owner, seconds):
        assert (
            owner is page
            and {"owned-frame", "owned-viewer-frame", "owned-pdf-frame"} <= frames
        )
        waits.append(seconds)
        return saved, page.url

    result = viewer.trigger_pdf_viewer_save(
        context,
        page,
        doi="10.1000/same",
        output_dir=tmp_path,
        expected_title=None,
        timeout=1,
        max_bytes=100,
        owned_page_only=True,
        native_capture=capture,
        owned_frame_ids=frames,
        download_wait=wait,
    )
    assert result == (saved, tmp_path) and waits
    attached = [
        params["targetId"]
        for method, params in commands
        if method == "Target.attachToTarget"
    ]
    assert attached == ["owned-viewer"]
    assert not any(method == "Browser.setDownloadBehavior" for method, _ in commands)


def test_two_owned_viewers_are_ambiguous_and_no_save_control_is_clicked(tmp_path):
    context, page, capture, commands = fixture(
        tmp_path, [target("one", "owned-page"), target("two", "owned-page")]
    )
    assert (
        viewer.trigger_pdf_viewer_save(
            context,
            page,
            doi="10.1000/same",
            output_dir=tmp_path,
            expected_title=None,
            timeout=0,
            max_bytes=100,
            owned_page_only=True,
            native_capture=capture,
            owned_frame_ids=set(),
            download_wait=lambda *a: pytest.fail("Ambiguous owner must not download"),
        )
        is None
    )
    assert not any(method == "Target.attachToTarget" for method, _ in commands)


@pytest.mark.parametrize("kind", ["budget", "cancel"])
def test_owned_wait_errors_and_control_signal_are_not_swallowed(tmp_path, kind):
    context, page, capture, _ = fixture(
        tmp_path, [target("owned-viewer", "owned-page")]
    )

    class Cancel(BaseException):
        pass

    error = ValueError("local byte budget exhausted") if kind == "budget" else Cancel()

    def wait(*_):
        raise error

    with pytest.raises(type(error)):
        viewer.trigger_pdf_viewer_save(
            context,
            page,
            doi="10.1000/same",
            output_dir=tmp_path,
            expected_title=None,
            timeout=1,
            max_bytes=100,
            owned_page_only=True,
            native_capture=capture,
            owned_frame_ids=set(),
            download_wait=wait,
        )
