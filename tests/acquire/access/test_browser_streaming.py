import base64

import pytest

from aletheia_nexus.acquire.access.browser_engine import streaming
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError


@pytest.mark.parametrize(
    "defect", [None, "partial", "truncated", "too_large", "redirect", "html"]
)
def test_full_browser_stream_requires_complete_allowed_response_and_cleans_up(
    tmp_path, monkeypatch, defect
):
    url = "https://publisher.example/file.mp4"
    chunks = iter([b"first", b"second", None])
    closed = []

    def read(_page, operation, script, options, **kwargs):
        if script is streaming._START:
            return {
                "status": 206 if defect == "partial" else 200,
                "url": "https://unrelated.example/x" if defect == "redirect" else url,
                "declaredBytes": 20 if defect == "truncated" else 11,
                "contentType": "video/mp4",
                **({"reason": "HTML_RESPONSE"} if defect == "html" else {}),
            }
        if script is streaming._CLOSE:
            closed.append(True)
            return None
        body = next(chunks)
        if defect == "too_large":
            return {"reason": "SIZE_LIMIT"}
        return (
            {"done": True}
            if body is None
            else {"done": False, "bodyBase64": base64.b64encode(body).decode()}
        )

    monkeypatch.setattr(streaming, "bounded_read", read)
    if defect:
        with pytest.raises(
            AcquisitionTooLargeError if defect == "too_large" else ValueError
        ):
            streaming.stream_browser_file(
                object(),
                url,
                output_dir=tmp_path,
                max_bytes=100,
                timeout=1,
                allowed_url=lambda final: final == url,
            )
        assert not list(tmp_path.iterdir())
    else:
        result = streaming.stream_browser_file(
            object(),
            url,
            output_dir=tmp_path,
            max_bytes=100,
            timeout=1,
            allowed_url=lambda final: final == url,
        )
        assert result.local_path.read_bytes() == b"firstsecond"
        assert result.size_bytes == 11
    assert closed == [True]


def test_stream_browser_file_raises_cors_stream_blocked_and_cleans_up(
    tmp_path, monkeypatch
):
    url = "https://publisher.example/media.mp4"
    closed = []

    def read(_page, operation, script, options, **kwargs):
        if script is streaming._START:
            return {
                "ok": False,
                "reason": "CORS_STREAM_BLOCKED",
                "errorType": "TypeError",
                "message": "Failed to fetch",
            }
        if script is streaming._CLOSE:
            closed.append(True)
            return None
        pytest.fail("must not pull chunks when start was CORS blocked")

    monkeypatch.setattr(streaming, "bounded_read", read)
    with pytest.raises(streaming.BrowserStreamBlockedError) as exc_info:
        streaming.stream_browser_file(
            object(),
            url,
            output_dir=tmp_path,
            max_bytes=100,
            timeout=1,
            allowed_url=lambda final: final == url,
        )
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.code == "CORS_STREAM_BLOCKED"
    assert str(exc_info.value) == "CORS_STREAM_BLOCKED"
    assert closed == [True]
    assert not list(tmp_path.iterdir())
    assert "CORS_STREAM_BLOCKED" in streaming._START
    assert "TypeError" in streaming._START
