import socket

import pytest

from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionNetworkError,
    AcquisitionUnsafeUrlError,
)
from aletheia_nexus.acquire.fulltext.safety import validate_safe_url


def _public_dns(*args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


def test_public_url_is_allowed_and_normalized(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    assert validate_safe_url("HTTPS://Example.COM/paper.pdf#page=1") == (
        "https://example.com/paper.pdf"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/paper.pdf",
        "http://127.0.0.1/paper.pdf",
        "http://192.168.1.2/paper.pdf",
        "http://169.254.1.2/paper.pdf",
        "http://[::1]/paper.pdf",
    ],
)
def test_local_and_private_targets_are_rejected(url):
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url(url)


def test_hostname_resolving_to_private_ip_is_rejected(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))
        ],
    )
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("https://publisher.example/paper.pdf")


def test_dns_failure_is_network_error(monkeypatch):
    def fail(*args, **kwargs):
        raise socket.gaierror("no dns")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(AcquisitionNetworkError):
        validate_safe_url("https://publisher.example/paper.pdf")


def test_fake_ip_is_blocked_by_default_and_only_permitted_for_https_when_enabled(
    monkeypatch,
):
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("https://198.18.0.5/paper.pdf")

    assert (
        validate_safe_url("https://198.18.0.5/paper.pdf", allow_fake_ip=True)
        == "https://198.18.0.5/paper.pdf"
    )
    assert (
        validate_safe_url("https://198.19.255.254/paper.pdf", allow_fake_ip=True)
        == "https://198.19.255.254/paper.pdf"
    )

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.1.42", 443))
        ],
    )
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("https://publisher.example/paper.pdf")
    assert (
        validate_safe_url("https://publisher.example/paper.pdf", allow_fake_ip=True)
        == "https://publisher.example/paper.pdf"
    )
    # Non-HTTPS must remain rejected even when allow_fake_ip=True.
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("http://198.18.0.5/paper.pdf", allow_fake_ip=True)
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("http://publisher.example/paper.pdf", allow_fake_ip=True)


def test_ipv6_fake_ip_is_blocked_by_default_and_only_permitted_for_https_when_enabled(
    monkeypatch,
):
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("https://[2001:2::1]/paper.pdf")
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("https://[2001:2:0:ffff::42]/paper.pdf")

    assert (
        validate_safe_url("https://[2001:2::1]/paper.pdf", allow_fake_ip=True)
        == "https://[2001:2::1]/paper.pdf"
    )
    assert (
        validate_safe_url("https://[2001:2:0:ffff::42]/paper.pdf", allow_fake_ip=True)
        == "https://[2001:2:0:ffff::42]/paper.pdf"
    )

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::42", 443, 0, 0))
        ],
    )
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("https://publisher.example/paper.pdf")
    assert (
        validate_safe_url("https://publisher.example/paper.pdf", allow_fake_ip=True)
        == "https://publisher.example/paper.pdf"
    )

    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url("http://[2001:2::1]/paper.pdf", allow_fake_ip=True)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://localhost/paper.pdf",
        "https://host.localhost/paper.pdf",
        "https://lab.local/paper.pdf",
        "https://127.0.0.1/paper.pdf",
        "https://10.0.0.5/paper.pdf",
        "https://172.16.0.1/paper.pdf",
        "https://192.168.1.2/paper.pdf",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/paper.pdf",
        "https://[fe80::1]/paper.pdf",
        "https://[fc00::1]/paper.pdf",
    ],
)
def test_allow_fake_ip_still_hard_blocks_private_loopback_metadata_and_file(url):
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url(url, allow_fake_ip=True)


def test_redirect_revalidates_ssrf_with_allow_fake_ip(tmp_path):
    import httpx

    from aletheia_nexus.acquire.fulltext.resolution.transport import retrieve_page
    from aletheia_nexus.acquire.fulltext.transport import retrieve_to_temp

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://198.18.0.5/start":
            return httpx.Response(
                302, headers={"Location": "https://198.18.0.10/paper.pdf"}
            )
        if str(request.url) == "https://198.18.0.10/paper.pdf":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                content=b"%PDF-1.7\nfake-ip-body",
            )
        if str(request.url) == "https://198.18.0.5/bad-http":
            return httpx.Response(
                302, headers={"Location": "http://198.18.0.10/paper.pdf"}
            )
        if str(request.url) == "https://198.18.0.5/bad-meta":
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data"}
            )
        raise AssertionError(f"Unexpected URL: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = retrieve_to_temp(
            "https://198.18.0.5/start",
            output_dir=tmp_path,
            client=client,
            allow_fake_ip=True,
        )
        assert res.final_url == "https://198.18.0.10/paper.pdf"
        assert res.local_path.read_bytes().startswith(b"%PDF-1.7")

        with pytest.raises(AcquisitionUnsafeUrlError):
            retrieve_to_temp(
                "https://198.18.0.5/bad-http",
                output_dir=tmp_path,
                client=client,
                allow_fake_ip=True,
            )
        with pytest.raises(AcquisitionUnsafeUrlError):
            retrieve_page(
                "https://198.18.0.5/bad-meta",
                client=client,
                allow_fake_ip=True,
            )
