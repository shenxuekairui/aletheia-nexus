import httpx
import pytest

from aletheia_nexus.acquire.metadata.exceptions import (
    MetadataNetworkError,
    MetadataParseError,
    MetadataRequestError,
    MetadataServiceError,
)
from aletheia_nexus.acquire.metadata.transport import get_json


def test_get_json_success(monkeypatch):
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return httpx.Response(200, json={"hello": "world"})

    monkeypatch.setattr(httpx, "get", fake_get)
    result = get_json(
        "https://example.com/api",
        context="test request",
        params={"q": "value"},
        mailto="test@example.com",
    )
    assert result == {"hello": "world"}
    assert captured["url"] == "https://example.com/api"
    assert captured["params"] == {"q": "value"}
    assert captured["follow_redirects"] is True
    agent = captured["headers"]["User-Agent"]
    assert agent.startswith("Aletheia-Nexus/")
    assert "test@example.com" in agent


# The batch tests exercise 403, 404, 429 and 503 through the retry layer.
@pytest.mark.parametrize(
    "status_code,expected_exception",
    [
        (400, MetadataRequestError),
        (500, MetadataServiceError),
        (302, MetadataServiceError),
    ],
)
def test_get_json_maps_http_errors(monkeypatch, status_code, expected_exception):
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(status_code))
    with pytest.raises(expected_exception, match=f"HTTP {status_code}"):
        get_json("https://example.com/api", context="test request")


def test_get_json_maps_network_errors(monkeypatch):
    def timeout(*args, **kwargs):
        raise httpx.TimeoutException("Timed out")

    monkeypatch.setattr(httpx, "get", timeout)
    with pytest.raises(MetadataNetworkError, match="Timed out"):
        get_json("https://example.com/api", context="test request")


def test_get_json_rejects_non_object_json(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **kw: httpx.Response(200, json=["unexpected"])
    )
    with pytest.raises(MetadataParseError, match="non-object"):
        get_json("https://example.com/api", context="test request")
