import hashlib
import json
import os
import socket
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from aletheia_nexus.acquire.access.browser_engine import installer, runtime

_REAL_HTTPX_CLIENT = httpx.Client


@pytest.mark.parametrize(
    "url",
    [
        "http://storage.googleapis.com/chrome-for-testing-public/155/win64/chrome-win64.zip",
        "https://evil.example/chrome-for-testing-public/155/win64/chrome-win64.zip",
        "https://storage.googleapis.com/other/155/win64/chrome-win64.zip",
        "https://storage.googleapis.com/chrome-for-testing-public/155/win64/chrome-win64.zip?secret=x",
    ],
)
def test_installer_rejects_unexpected_download_origins(url):
    with pytest.raises(ValueError, match="Unexpected"):
        installer._trusted_archive_url(url)


class _Response(BytesIO):
    def __init__(self, body, url):
        super().__init__(body)
        self.url = url

    def geturl(self):
        return self.url


@pytest.mark.skipif(installer.os.name != "nt", reason="Windows runtime provisioning")
@pytest.mark.parametrize("unsafe", [False, True])
def test_installer_provisions_only_new_private_runtime(monkeypatch, tmp_path, unsafe):
    url = "https://storage.googleapis.com/chrome-for-testing-public/155.0.1.2/win64/chrome-win64.zip"
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(
            "../escape.exe" if unsafe else "chrome-win64/chrome.exe", b"fixture binary"
        )
    archive_bytes = buffer.getvalue()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest = json.dumps(
        {
            "channels": {
                "Stable": {
                    "version": "155.0.1.2",
                    "downloads": {
                        "chrome": [
                            {"platform": "win64", "url": url, "sha256": archive_sha}
                        ]
                    },
                }
            }
        }
    ).encode()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        installer,
        "urlopen",
        lambda address, **kw: _Response(
            manifest if address == installer._MANIFEST else archive_bytes, address
        ),
    )
    monkeypatch.setattr(installer, "windows_browser_major", lambda path: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda path: 155)
    root = tmp_path / ".aletheia-nexus/browser-runtimes"
    if unsafe:
        with pytest.raises(ValueError, match="unsafe path"):
            installer.main()
        assert not (root / "chrome-155.0.1.2").exists()
        assert not (root / "escape.exe").exists()
    else:
        assert installer.main() == 0
        binary = root / "chrome-155.0.1.2/chrome-win64/chrome.exe"
        provenance_file = root / "chrome-155.0.1.2" / runtime.PROVENANCE_FILENAME
        assert binary.read_bytes() == b"fixture binary"
        assert provenance_file.is_file()
        provenance = json.loads(provenance_file.read_text(encoding="utf-8"))
        assert provenance["verification_mode"] == "manifest_sha256"
        assert provenance["archive_sha256"] == archive_sha
        assert (
            provenance["executable_sha256"]
            == hashlib.sha256(b"fixture binary").hexdigest()
        )
        assert installer.main() == 0  # Existing verified runtime is reused.
        assert binary.read_bytes() == b"fixture binary"
        assert runtime.fixed_portable_browser() == binary
    assert not list(root.glob("an-runtime-*"))


@pytest.mark.parametrize(
    ("raw_proxy", "expected"),
    [
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("http://localhost:7890", "http://localhost:7890"),
        ("https://proxy.example.edu:8443", "https://proxy.example.edu:8443"),
        ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
    ],
)
def test_installer_proxy_accepts_loopback_and_supported_schemes(raw_proxy, expected):
    assert installer._resolve_proxy(raw_proxy) == expected


def test_installer_proxy_defaults_from_env_and_rejects_bad_schemes(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    assert installer._resolve_proxy(None) == "http://127.0.0.1:7890"
    for bad in (
        "ftp://127.0.0.1:21",
        "file:///etc/passwd",
        "http://127.0.0.1:7890?a=1",
    ):
        with pytest.raises(ValueError):
            installer._resolve_proxy(bad)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://mirror.example.com/cft",
        "https://user:pass@mirror.example.com/cft",
        "https://localhost/cft",
        "https://evil.local/cft",
        "https://127.0.0.1/cft",
        "https://10.0.0.5/cft",
        "https://172.16.0.5/cft",
        "https://192.168.1.10/cft",
        "https://100.64.0.1/cft",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/cft",
        "https://[::ffff:127.0.0.1]/cft",
    ],
)
def test_installer_mirror_rejects_non_https_creds_and_ssrf_literals(bad_url):
    with pytest.raises(ValueError):
        installer._validate_mirror_base_url(bad_url)


@pytest.mark.parametrize(
    "resolved_ip",
    ["127.0.0.1", "10.1.2.3", "100.64.5.6", "169.254.169.254", "::1", "fe80::1"],
)
def test_installer_mirror_rejects_ssrf_after_dns_resolution(monkeypatch, resolved_ip):
    monkeypatch.setattr(
        installer.socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, port))
        ],
    )
    with pytest.raises(ValueError, match="non-public"):
        installer._validate_mirror_base_url("https://mirror.example.edu/cft")


@pytest.fixture
def archive_platform(monkeypatch):
    # Transport tests use synthetic archives even on hosts without provisioning.
    target = (
        ("win64", "chrome-win64/chrome.exe")
        if os.name == "nt"
        else ("linux64", "chrome-linux64/chrome")
    )
    monkeypatch.setattr(installer, "_runtime_platform", lambda: target)
    return target


@pytest.mark.usefixtures("archive_platform")
def test_installer_redirect_hop_ssrf_rejected_before_connecting(monkeypatch, tmp_path):
    mirror_base = "https://mirror.example.edu/cft"

    def fake_getaddrinfo(host, port, type=0):
        ip = "169.254.169.254" if host == "internal-meta.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(installer.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    class _RedirectResponse(BytesIO):
        def __init__(self, body, url, status=200, headers=None):
            super().__init__(body)
            self._url = url
            self.status = status
            self.headers = headers or {}

        def geturl(self):
            return self._url

    visited = []

    def fake_urlopen(address, **kw):
        visited.append(address)
        if address.endswith("last-known-good-versions-with-downloads.json"):
            return _RedirectResponse(
                b"",
                address,
                status=302,
                headers={"Location": "https://internal-meta.example/latest/meta-data"},
            )
        pytest.fail(f"Must not connect to unsafe redirect target: {address}")

    monkeypatch.setattr(installer, "urlopen", fake_urlopen)
    with pytest.raises(ValueError, match="non-public"):
        installer.main(mirror_base_url=mirror_base)
    assert visited == [f"{mirror_base}/last-known-good-versions-with-downloads.json"]


def test_installer_mirror_fail_closed_and_sha256_verification(
    monkeypatch, tmp_path, archive_platform
):
    platform_name, binary_suffix = archive_platform
    mirror_base = "https://mirror.example.edu/cft"
    archive_url = f"{mirror_base}/155.0.2.3/{platform_name}/chrome-{platform_name}.zip"
    monkeypatch.setattr(
        installer.socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if platform_name == "win64":
        monkeypatch.setattr(installer, "windows_browser_major", lambda path: 155)
    else:
        monkeypatch.setattr(installer, "_runtime_major", lambda path, plat: 155)

    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(binary_suffix, b"mirror binary payload")
    good_bytes = buffer.getvalue()
    good_sha = hashlib.sha256(good_bytes).hexdigest()

    def make_manifest(include_sha=None):
        entry = {"platform": platform_name, "url": archive_url}
        if include_sha is not None:
            entry["sha256"] = include_sha
        return json.dumps(
            {
                "channels": {
                    "Stable": {"version": "155.0.2.3", "downloads": {"chrome": [entry]}}
                }
            }
        ).encode("utf-8")

    # 1. Custom mirror WITHOUT independent trust (--sha256 or Windows Authenticode) -> MUST FAIL CLOSED
    def missing_sha_open(address, **kw):
        if address.endswith(".json"):
            return _Response(make_manifest(), address)
        if address.endswith(".sha256"):
            raise OSError("404 Not Found")
        return _Response(good_bytes, address)

    monkeypatch.setattr(installer, "urlopen", missing_sha_open)
    with pytest.raises(ValueError, match="Authenticode|--sha256"):
        installer.main(mirror_base_url=mirror_base)
    assert not (tmp_path / ".aletheia-nexus/browser-runtimes/chrome-155.0.2.3").exists()

    # 2. Malformed --sha256 rejected immediately
    with pytest.raises(ValueError, match="Malformed"):
        installer.main(mirror_base_url=mirror_base, expected_sha256="not-a-sha256")

    # 3. SHA-256 mismatch fails closed
    monkeypatch.setattr(
        installer,
        "urlopen",
        lambda address, **kw: _Response(
            make_manifest(include_sha="0" * 64)
            if address.endswith(".json")
            else good_bytes,
            address,
        ),
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        installer.main(mirror_base_url=mirror_base, expected_sha256="0" * 64)
    assert not (tmp_path / ".aletheia-nexus/browser-runtimes/chrome-155.0.2.3").exists()

    # 4. Self-attested companion .sha256 from untrusted mirror WITHOUT independent trust fails closed;
    #    providing independent --sha256 succeeds and installs cleanly.
    def companion_sha_open(address, **kw):
        if address.endswith(".json"):
            return _Response(make_manifest(), address)
        if address.endswith(".sha256"):
            return _Response(
                f"{good_sha}  chrome-{platform_name}.zip\n".encode("utf-8"), address
            )
        return _Response(good_bytes, address)

    monkeypatch.setattr(installer, "urlopen", companion_sha_open)
    with pytest.raises(ValueError, match="Authenticode|--sha256"):
        installer.main(mirror_base_url=mirror_base)
    assert not (tmp_path / ".aletheia-nexus/browser-runtimes/chrome-155.0.2.3").exists()

    assert installer.main(mirror_base_url=mirror_base, expected_sha256=good_sha) == 0
    installed = (
        tmp_path / f".aletheia-nexus/browser-runtimes/chrome-155.0.2.3/{binary_suffix}"
    )
    assert installed.read_bytes() == b"mirror binary payload"


def test_installer_authenticode_helper_rejects_non_pe_tampered_and_non_google_pe(
    tmp_path,
):
    non_pe = tmp_path / "fixture.exe"
    non_pe.write_bytes(b"fixture binary")
    with pytest.raises(ValueError, match="Authenticode"):
        installer._verify_windows_authenticode(non_pe)

    if os.name == "nt":
        # A malformed/truncated MZ file must fail closed under WinVerifyTrust
        fake_mz = tmp_path / "bad_pe.exe"
        fake_mz.write_bytes(b"MZ" + b"\x00" * 128)
        with pytest.raises(ValueError, match="Authenticode"):
            installer._verify_windows_authenticode(fake_mz)

        # Signed non-Google system binary (e.g., Edge or Notepad) must fail closed on publisher check
        for signed_non_google in (
            Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
            Path("C:/Windows/System32/notepad.exe"),
        ):
            if signed_non_google.is_file():
                with pytest.raises(ValueError, match="Google publisher"):
                    installer._verify_windows_authenticode(signed_non_google)
                break


@pytest.mark.parametrize("fake_ip", ["198.18.0.1", "2001:2::1"])
def test_installer_fake_ip_requires_opt_in_while_private_ips_remain_blocked(
    monkeypatch, fake_ip
):
    family = socket.AF_INET6 if ":" in fake_ip else socket.AF_INET
    monkeypatch.setattr(
        installer.socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (family, socket.SOCK_STREAM, 6, "", (fake_ip, port))
        ],
    )
    # Blocked by default
    with pytest.raises(ValueError, match="non-public"):
        installer._validate_https_public_url(
            "https://googlechromelabs.github.io/chrome-for-testing/x.json"
        )

    # Permitted when allow_fake_ip=True
    assert (
        installer._validate_https_public_url(
            "https://googlechromelabs.github.io/chrome-for-testing/x.json",
            allow_fake_ip=True,
        )
        == "https://googlechromelabs.github.io/chrome-for-testing/x.json"
    )
    literal_host = f"[{fake_ip}]" if ":" in fake_ip else fake_ip
    assert (
        installer._validate_https_public_url(
            f"https://{literal_host}/cft",
            resolve_dns=False,
            allow_fake_ip=True,
        )
        == f"https://{literal_host}/cft"
    )

    # Loopback, RFC1918, CGNAT, link-local, metadata, and ULA remain strictly blocked even with allow_fake_ip=True
    for blocked in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
    ):
        b_host = f"[{blocked}]" if ":" in blocked else blocked
        with pytest.raises(ValueError, match="non-public"):
            installer._validate_https_public_url(
                f"https://{b_host}/cft",
                resolve_dns=False,
                allow_fake_ip=True,
            )


def test_installer_proxy_delegates_dns_while_blocking_literal_ssrf_and_redirects(
    monkeypatch, tmp_path, archive_platform
):
    platform_name, binary_suffix = archive_platform
    mirror_base = "https://mirror.example.edu/cft"
    archive_url = f"{mirror_base}/155.0.2.3/{platform_name}/chrome-{platform_name}.zip"

    # Simulate TUN/proxy environment where local DNS returns fake IP or would fail
    def fail_local_dns(*args, **kwargs):
        raise AssertionError("proxy mode must delegate hostname DNS to the proxy")

    monkeypatch.setattr(installer.socket, "getaddrinfo", fail_local_dns)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # Literal blocked IPs and local hostnames are STILL rejected in proxy mode even with allow_fake_ip=True
    for bad_mirror in (
        "https://127.0.0.1/cft",
        "https://169.254.169.254/cft",
        "https://localhost/cft",
        "https://internal.local/cft",
    ):
        with pytest.raises(ValueError):
            installer.main(
                proxy="http://127.0.0.1:7890",
                mirror_base_url=bad_mirror,
                allow_fake_ip=True,
            )

    # Unsafe redirect to literal metadata IP is still rejected before connecting
    class _RedirectResponse(BytesIO):
        def __init__(self, body, url, status=200, headers=None):
            super().__init__(body)
            self._url = url
            self.status = status
            self.headers = headers or {}

        def geturl(self):
            return self._url

    visited = []

    def redirect_to_metadata(address, **kw):
        visited.append(address)
        if address.endswith(".json"):
            return _RedirectResponse(
                b"",
                address,
                status=302,
                headers={"Location": "https://169.254.169.254/latest/meta-data"},
            )
        pytest.fail(f"Must not connect to metadata IP: {address}")

    monkeypatch.setattr(installer, "urlopen", redirect_to_metadata)
    with pytest.raises(ValueError, match="non-public"):
        installer.main(
            proxy="http://127.0.0.1:7890",
            mirror_base_url=mirror_base,
            allow_fake_ip=True,
        )
    assert visited == [f"{mirror_base}/last-known-good-versions-with-downloads.json"]

    # Valid proxy download succeeds without local DNS blocking
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(binary_suffix, b"proxied binary")
    good_bytes = buffer.getvalue()
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    manifest_bytes = json.dumps(
        {
            "channels": {
                "Stable": {
                    "version": "155.0.2.3",
                    "downloads": {
                        "chrome": [
                            {
                                "platform": platform_name,
                                "url": archive_url,
                                "sha256": good_sha,
                            }
                        ]
                    },
                }
            }
        }
    ).encode("utf-8")

    monkeypatch.setattr(
        installer,
        "urlopen",
        lambda address, **kw: _Response(
            manifest_bytes if address.endswith(".json") else good_bytes,
            address,
        ),
    )
    if platform_name == "win64":
        monkeypatch.setattr(installer, "windows_browser_major", lambda path: 155)
    else:
        monkeypatch.setattr(installer, "_runtime_major", lambda path, plat: 155)

    assert (
        installer.install_browser(
            proxy="http://127.0.0.1:7890",
            mirror_base_url=mirror_base,
            expected_sha256=good_sha,
            allow_fake_ip=True,
        )
        == 0
    )
    assert (
        tmp_path / f".aletheia-nexus/browser-runtimes/chrome-155.0.2.3/{binary_suffix}"
    ).read_bytes() == b"proxied binary"


def _patch_httpx_mock(monkeypatch, handler):
    transport = httpx.MockTransport(handler)

    def _client_factory(**kwargs):
        filtered = {k: v for k, v in kwargs.items() if k != "proxy"}
        return _REAL_HTTPX_CLIENT(transport=transport, **filtered)

    monkeypatch.setattr(installer.httpx, "Client", _client_factory)


@pytest.mark.usefixtures("archive_platform")
def test_installer_httpx_mock_transport_redirect_hop_ssrf_rejected(
    monkeypatch, tmp_path
):
    """P2-M3-01: Per-hop redirect SSRF validation blocks private/metadata targets under httpx.MockTransport."""
    mirror_base = "https://mirror.example.edu/cft"

    def fake_getaddrinfo(host, port, type=0):
        ip = "169.254.169.254" if host == "internal-meta.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(installer.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if str(request.url).endswith("last-known-good-versions-with-downloads.json"):
            return httpx.Response(
                302,
                headers={"Location": "https://internal-meta.example/latest/meta-data"},
            )
        pytest.fail(f"Must not connect to SSRF redirect target: {request.url}")

    _patch_httpx_mock(monkeypatch, handler)
    with pytest.raises(ValueError, match="non-public"):
        installer.main(mirror_base_url=mirror_base)
    assert seen_urls == [f"{mirror_base}/last-known-good-versions-with-downloads.json"]


@pytest.mark.parametrize("use_content_length", [True, False])
def test_installer_httpx_mock_transport_rejects_oversize_archive(
    monkeypatch, tmp_path, archive_platform, use_content_length
):
    """P2-M3-01: Rejects archives exceeding _MAX_ARCHIVE via Content-Length or streamed body."""
    platform_name, _ = archive_platform
    mirror_base = "https://mirror.example.edu/cft"
    archive_url = f"{mirror_base}/155.0.2.3/{platform_name}/chrome-{platform_name}.zip"

    monkeypatch.setattr(
        installer.socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(installer, "_MAX_ARCHIVE", 1024)

    oversized = b"A" * 2048
    archive_sha = hashlib.sha256(oversized).hexdigest()
    manifest_bytes = json.dumps(
        {
            "channels": {
                "Stable": {
                    "version": "155.0.2.3",
                    "downloads": {
                        "chrome": [
                            {
                                "platform": platform_name,
                                "url": archive_url,
                                "sha256": archive_sha,
                            }
                        ]
                    },
                }
            }
        }
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith(".json"):
            return httpx.Response(200, content=manifest_bytes)
        headers = {"Content-Length": str(len(oversized))} if use_content_length else {}
        return httpx.Response(200, content=oversized, headers=headers)

    _patch_httpx_mock(monkeypatch, handler)
    with pytest.raises(ValueError, match="exceeds size limit"):
        installer.main(mirror_base_url=mirror_base, expected_sha256=archive_sha)

    root = tmp_path / ".aletheia-nexus/browser-runtimes"
    assert not (root / "chrome-155.0.2.3").exists()
    assert not list(root.glob("an-runtime-*"))


def test_installer_httpx_mock_transport_rejects_corrupted_zip_testzip(
    monkeypatch, tmp_path, archive_platform
):
    """P2-M3-01: Corrupted ZIP payload failing ZipFile.testzip() fails closed without leaving staging files."""
    platform_name, binary_suffix = archive_platform
    mirror_base = "https://mirror.example.edu/cft"
    archive_url = f"{mirror_base}/155.0.2.3/{platform_name}/chrome-{platform_name}.zip"

    monkeypatch.setattr(
        installer.socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(binary_suffix, b"0123456789ABCDEF" * 4)
    corrupted = bytearray(buffer.getvalue())
    idx = bytes(corrupted).find(b"0123456789ABCDEF")
    assert idx != -1
    corrupted[idx] ^= 0xFF
    corrupted_bytes = bytes(corrupted)
    corrupted_sha = hashlib.sha256(corrupted_bytes).hexdigest()

    manifest_bytes = json.dumps(
        {
            "channels": {
                "Stable": {
                    "version": "155.0.2.3",
                    "downloads": {
                        "chrome": [
                            {
                                "platform": platform_name,
                                "url": archive_url,
                                "sha256": corrupted_sha,
                            }
                        ]
                    },
                }
            }
        }
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith(".json"):
            return httpx.Response(200, content=manifest_bytes)
        return httpx.Response(200, content=corrupted_bytes)

    _patch_httpx_mock(monkeypatch, handler)
    with pytest.raises(ValueError, match="Corrupted browser archive entry"):
        installer.main(mirror_base_url=mirror_base, expected_sha256=corrupted_sha)

    root = tmp_path / ".aletheia-nexus/browser-runtimes"
    assert not (root / "chrome-155.0.2.3").exists()
    assert not list(root.glob("an-runtime-*"))
