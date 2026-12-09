"""Owned byte progress can extend a download; stalls and unrelated events cannot."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.workbench import supplements_browser as module

FILE = "https://www.nature.com/supplement.docx"


@pytest.mark.parametrize(
    "mode,success",
    [
        ("progress", True),
        ("progress_pdf", True),
        ("stalled", False),
        ("unrelated", False),
        ("never_finishes", False),
    ],
)
def test_native_transfer_has_an_idle_budget_and_a_bounded_total_budget(
    tmp_path, monkeypatch, mode, success
):
    clock, captures = [0.0], []

    class Capture:
        active = True
        _context_params = {}

        def __init__(self, _context, directory):
            self.handlers = {}
            self.session = SimpleNamespace(
                on=self.handlers.__setitem__, send=lambda *_: None
            )
            self.staging_dir = Path(directory) / "native"
            self.staging_dir.mkdir()
            self.file = self.staging_dir / "owned"
            self.file.write_bytes(b"completed owned transport fixture")
            captures.append(self)

        def wait(self, _page, _seconds, **_):
            return (
                (self.file, FILE)
                if mode in {"progress", "progress_pdf"} and clock[0] >= 25
                else None
            )

        def close(self, **_):
            pass

    class Page:
        main_frame = object()
        url = FILE
        handlers = {}

        def route(self, *_):
            pass

        def on(self, name, handler):
            self.handlers[name] = handler

        def goto(self, *_a, **_k):
            captures[0].handlers["Browser.downloadWillBegin"](
                {"url": FILE, "guid": "owned", "frameId": "our-frame"}
            )
            if mode == "progress_pdf":
                request = SimpleNamespace(
                    url=FILE,
                    redirected_from=None,
                    frame=self.main_frame,
                    timing={"responseEnd": 0},
                )
                self.handlers["response"](
                    SimpleNamespace(
                        status=200,
                        headers={"content-type": "application/pdf"},
                        request=request,
                        url=FILE,
                    )
                )

        def is_closed(self):
            return False

        def close(self):
            pass

        def wait_for_timeout(self, _):
            clock[0] += 2
            if (
                mode in {"progress", "progress_pdf", "never_finishes", "unrelated"}
                or clock[0] <= 4
            ):
                captures[0].handlers["Browser.downloadProgress"](
                    {
                        "guid": "other" if mode == "unrelated" else "owned",
                        "receivedBytes": clock[0],
                        "totalBytes": 80,
                        "state": "inProgress",
                    }
                )

    context = SimpleNamespace(
        new_page=Page,
        new_cdp_session=lambda _: SimpleNamespace(
            send=lambda _: {"frameTree": {"frame": {"id": "our-frame"}}},
            on=lambda *_: None,
            detach=lambda: None,
        ),
    )
    adapter = module.SupplementBrowserTransport(
        SimpleNamespace(_context=context, config=BrowserAccessConfig()),
        doi="10.1000/progress",
    )
    monkeypatch.setattr(module, "CdpDownloadCapture", Capture)
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    if mode == "progress_pdf":
        monkeypatch.setattr(adapter, "_inline_pdf_response", lambda *_a, **_k: None)
        monkeypatch.setattr(
            adapter,
            "_inline_pdf_viewer",
            lambda *_a, **_k: pytest.fail(
                "An owned native transfer must finish before viewer fallback"
            ),
        )
    if success:
        resource = adapter._native_file(
            FILE, source_page=FILE, output_dir=tmp_path, max_bytes=100, timeout=10
        )
        assert resource.local_path.read_bytes() == b"completed owned transport fixture"
        assert clock[0] > 10
    else:
        with pytest.raises(
            module.SupplementBrowserError,
            match="browser_attachment_delivery_not_completed",
        ):
            adapter._native_file(
                FILE, source_page=FILE, output_dir=tmp_path, max_bytes=100, timeout=10
            )
        assert clock[0] <= (40 if mode == "never_finishes" else 16)


def test_inline_pdf_viewer_records_cors_stream_blocked_and_leaves_no_temp_files(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    adapter = module.SupplementBrowserTransport(
        SimpleNamespace(config=BrowserAccessConfig()),
        doi="10.1000/inline-cors",
    )
    page = SimpleNamespace(url="https://www.nature.com/articles/s123/si.pdf")

    def read(_page, _op, script, _params, **_kw):
        if script is streaming._START:
            return {
                "ok": False,
                "reason": "CORS_STREAM_BLOCKED",
                "errorType": "TypeError",
                "message": "Failed to fetch",
            }
        return None

    monkeypatch.setattr(streaming, "bounded_read", read)
    result = adapter._inline_pdf_viewer(
        page,
        url=page.url,
        expected_urls={page.url},
        source_page="https://www.nature.com/articles/s123",
        output_dir=tmp_path,
        max_bytes=1024,
        deadline=module.time.monotonic() + 5,
    )
    assert result is None
    assert adapter.diagnostics[-1]["reason"] == "CORS_STREAM_BLOCKED"
    assert not list(tmp_path.iterdir())
