import httpx
import pytest

import aletheia_nexus.acquire.discovery.retry as retry_module
import aletheia_nexus.acquire.discovery.transport as transport_module
from aletheia_nexus.acquire.discovery.exceptions import (
    DiscoveryNetworkError,
    DiscoveryNotFoundError,
    DiscoveryParseError,
    DiscoveryRateLimitError,
    DiscoveryRequestError,
    DiscoveryServiceError,
)
from aletheia_nexus.acquire.discovery.retry import (
    RetryCallError,
    call_with_retry,
    validate_retry_config,
)
from aletheia_nexus.acquire.discovery.transport import (
    build_user_agent,
    get_json,
    get_text,
)


def test_build_user_agent_uses_installed_package_identity():
    user_agent = build_user_agent()

    assert user_agent.startswith("Aletheia-Nexus/")


def test_get_json_success(monkeypatch):
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return httpx.Response(200, json={"hello": "world"})

    monkeypatch.setattr(transport_module.httpx, "get", fake_get)

    result = get_json(
        "https://example.com/api",
        context="test request",
        params={"q": "value"},
    )

    assert result == {"hello": "world"}
    assert captured["url"] == "https://example.com/api"
    assert captured["params"] == {"q": "value"}
    assert captured["follow_redirects"] is True
    assert captured["headers"]["User-Agent"].startswith("Aletheia-Nexus/")


@pytest.mark.parametrize(
    ("status_code", "expected_exception"),
    [
        (404, DiscoveryNotFoundError),
        (429, DiscoveryRateLimitError),
        (400, DiscoveryRequestError),
        (403, DiscoveryRequestError),
        (500, DiscoveryServiceError),
        (503, DiscoveryServiceError),
        (302, DiscoveryServiceError),
    ],
)
def test_get_json_maps_http_errors(monkeypatch, status_code, expected_exception):
    monkeypatch.setattr(
        transport_module.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(status_code),
    )

    with pytest.raises(expected_exception):
        get_json("https://example.com/api", context="test request")


@pytest.mark.parametrize(
    "network_exception",
    [
        httpx.TimeoutException(
            "Timed out",
            request=httpx.Request("GET", "https://example.com"),
        ),
        httpx.ConnectError(
            "Connection failed",
            request=httpx.Request("GET", "https://example.com"),
        ),
    ],
)
def test_get_json_maps_network_errors(monkeypatch, network_exception):
    def fake_get(*args, **kwargs):
        raise network_exception

    monkeypatch.setattr(transport_module.httpx, "get", fake_get)

    with pytest.raises(DiscoveryNetworkError):
        get_json("https://example.com/api", context="test request")


def test_get_json_rejects_invalid_json(monkeypatch):
    monkeypatch.setattr(
        transport_module.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(200, content=b"not valid json"),
    )

    with pytest.raises(DiscoveryParseError):
        get_json("https://example.com/api", context="test request")


def test_get_json_rejects_non_object_json(monkeypatch):
    monkeypatch.setattr(
        transport_module.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(200, json=["unexpected"]),
    )

    with pytest.raises(DiscoveryParseError):
        get_json("https://example.com/api", context="test request")


def test_get_text_success(monkeypatch):
    monkeypatch.setattr(
        transport_module.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(200, text="<root />"),
    )

    assert get_text("https://example.com/list", context="test list") == "<root />"


def test_call_with_retry_recovers_from_temporary_failures(monkeypatch):
    calls = 0
    delays = []

    def flaky_call():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise DiscoveryNetworkError("temporary network failure")
        return "ok"

    monkeypatch.setattr(retry_module.time, "sleep", delays.append)

    value, attempts, elapsed_seconds = call_with_retry(
        flaky_call,
        max_attempts=3,
        backoff_base=0.25,
    )

    assert value == "ok"
    assert attempts == 3
    assert elapsed_seconds >= 0
    assert calls == 3
    assert delays == [0.25, 0.5]


def test_call_with_retry_does_not_retry_permanent_discovery_error(monkeypatch):
    calls = 0
    delays = []

    def bad_payload():
        nonlocal calls
        calls += 1
        raise DiscoveryParseError("malformed response")

    monkeypatch.setattr(retry_module.time, "sleep", delays.append)

    with pytest.raises(RetryCallError) as exc_info:
        call_with_retry(
            bad_payload,
            max_attempts=5,
            backoff_base=1.0,
        )

    assert isinstance(exc_info.value.error, DiscoveryParseError)
    assert exc_info.value.attempts == 1
    assert exc_info.value.elapsed_seconds >= 0
    assert calls == 1
    assert delays == []


def test_call_with_retry_does_not_swallow_programming_errors():
    def broken_call():
        raise ValueError("programming bug")

    with pytest.raises(ValueError, match="programming bug"):
        call_with_retry(broken_call)


@pytest.mark.parametrize(
    ("max_attempts", "backoff_base", "exception_type"),
    [
        (0, 1.0, ValueError),
        (True, 1.0, TypeError),
        (3, -1.0, ValueError),
        (3, float("inf"), ValueError),
        (3, True, TypeError),
    ],
)
def test_validate_retry_config_rejects_invalid_values(
    max_attempts,
    backoff_base,
    exception_type,
):
    with pytest.raises(exception_type):
        validate_retry_config(max_attempts, backoff_base)
