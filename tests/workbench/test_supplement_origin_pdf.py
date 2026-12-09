"""Bounded same-origin PDF fallback preserves normal browser security and focus."""

import base64
import io
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError
from aletheia_nexus.workbench import supplements_browser as module
from aletheia_nexus.workbench.supplements import validate_downloaded_attachment

PAGE = "https://www.sciencedirect.com/science/article/pii/S1234567890123456"
FILE = "https://ars.els-cdn.com/content/image/1-s2.0-S1234567890123456-mmc1.pdf"


def test_normal_attachment_metadata_survives_both_transport_layers(
    monkeypatch, tmp_path
):
    adapter = module.SupplementBrowserTransport(
        SimpleNamespace(), doi="10.1000/metadata"
    )
    attachment = {"url": FILE, "page": PAGE, "extension": ".docx"}
    adapter.pages[PAGE] = object()
    observed = []
    monkeypatch.setattr(
        adapter, "_native_file", lambda *a, **kw: observed.append(kw) or "ok"
    )
    assert (
        adapter.file_fetch(
            FILE,
            source_page=PAGE,
            extension=".docx",
            output_dir=tmp_path,
            max_bytes=100,
            timeout=1,
            attachment=attachment,
        )
        == "ok"
    )
    assert observed[0]["attachment"] is attachment


def fixture(monkeypatch, payload, *, root_redirect=None):
    from aletheia_nexus.acquire.access.browser_engine import streaming

    page = SimpleNamespace(
        url="about:blank",
        closed=False,
        route=lambda *_: None,
        is_closed=lambda: page.closed,
        close=lambda: setattr(page, "closed", True),
        goto=lambda url, **_: setattr(page, "url", root_redirect or url),
    )
    session = SimpleNamespace(new_background_page=lambda: page, _context=object())
    adapter = module.SupplementBrowserTransport(session, doi="10.1000/origin")
    reads = []
    chunks = (
        iter([base64.b64decode(payload["bodyBase64"]), None])
        if isinstance(payload, dict) and isinstance(payload.get("bodyBase64"), str)
        else iter([None])
    )

    def read(_page, _method, script, options, **kwargs):
        reads.append(options)
        if script is streaming._CLOSE:
            return None
        if script is streaming._PULL:
            part = next(chunks)
            return (
                {"done": True}
                if part is None
                else {"done": False, "bodyBase64": base64.b64encode(part).decode()}
            )
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, dict) and payload.get("reason") == "DECLARED_SIZE_LIMIT":
            return {
                "url": FILE,
                "status": 200,
                "declaredBytes": payload.get("declaredBytes", 0),
                "reason": "SIZE_LIMIT",
            }
        return payload

    monkeypatch.setattr(streaming, "bounded_read", read)
    return adapter, page, reads


def test_pdf_delivery_uses_bounded_own_origin_and_normal_format_validation(
    monkeypatch, tmp_path
):
    writer, stream = PdfWriter(), io.BytesIO()
    writer.add_blank_page(width=200, height=200)
    writer.write(stream)
    body = stream.getvalue()
    adapter, page, reads = fixture(
        monkeypatch,
        {
            "url": FILE,
            "status": 200,
            "declaredBytes": len(body),
            "receivedBytes": len(body),
            "bodyBase64": base64.b64encode(body).decode(),
        },
    )
    resource = adapter._origin_pdf_fetch(
        FILE, source_page=PAGE, output_dir=tmp_path, max_bytes=100 * 1024**2, timeout=30
    )
    assert resource.local_path.read_bytes() == body and page.closed
    assert reads[0]["maxBytes"] == 100 * 1024**2 and reads[0]["timeoutMs"] <= 120000
    assert (
        validate_downloaded_attachment(
            resource,
            {"url": FILE, "page": PAGE, "extension": ".pdf"},
            max_bytes=100 * 1024**2,
        )["page_count"]
        == 1
    )


@pytest.mark.parametrize(
    "payload,maximum,too_large",
    [
        (
            {"reason": "DECLARED_SIZE_LIMIT", "declaredBytes": 101 * 1024**2},
            100 * 1024**2,
            True,
        ),
        ({"reason": "CORS_STREAM_BLOCKED"}, 100 * 1024**2, False),
        (TypeError("normal CORS/CSP refusal"), 100 * 1024**2, False),
        (
            {
                "url": "https://untrusted.example/x.pdf",
                "status": 200,
                "bodyBase64": base64.b64encode(b"%PDF-invalid").decode(),
            },
            100 * 1024**2,
            False,
        ),
    ],
)
def test_transport_cap_is_not_the_user_file_cap_and_failures_leave_no_artifact(
    monkeypatch, tmp_path, payload, maximum, too_large
):
    adapter, page, _ = fixture(monkeypatch, payload)
    if too_large:
        with pytest.raises(AcquisitionTooLargeError):
            adapter._origin_pdf_fetch(
                FILE,
                source_page=PAGE,
                output_dir=tmp_path,
                max_bytes=maximum,
                timeout=1,
            )
    else:
        assert (
            adapter._origin_pdf_fetch(
                FILE,
                source_page=PAGE,
                output_dir=tmp_path,
                max_bytes=maximum,
                timeout=1,
            )
            is None
        )
        if isinstance(payload, dict) and payload.get("reason") == "CORS_STREAM_BLOCKED":
            assert any(
                d.get("reason") == "CORS_STREAM_BLOCKED" for d in adapter.diagnostics
            )
    assert page.closed and not list(tmp_path.iterdir())


def test_origin_redirect_does_not_establish_a_different_fetch_origin(
    monkeypatch, tmp_path
):
    adapter, page, reads = fixture(
        monkeypatch, {}, root_redirect="https://untrusted.example/"
    )
    assert (
        adapter._origin_pdf_fetch(
            FILE, source_page=PAGE, output_dir=tmp_path, max_bytes=100, timeout=1
        )
        is None
    )
    assert not reads and page.closed
