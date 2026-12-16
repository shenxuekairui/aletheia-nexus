"""Comprehensive regression tests for Issue 08 (Browser Integrity) and P2-M3-01."""

from __future__ import annotations

import hashlib
import io
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest

from aletheia_nexus import cli
from aletheia_nexus.acquire.access.browser_engine import installer, runtime

_REAL_HTTPX_CLIENT = httpx.Client


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _manifest_bytes(
    *,
    version: str,
    platform: str,
    url: str,
    sha256: str | None = None,
) -> bytes:
    row: dict[str, str] = {"platform": platform, "url": url}
    if sha256 is not None:
        row["sha256"] = sha256
    payload = {
        "channels": {
            "Stable": {
                "version": version,
                "downloads": {"chrome": [row]},
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def _install_mock_httpx(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    *,
    expected_proxy: str | None = None,
    resolve_ip: str = "93.184.216.34",
) -> list[dict[str, object]]:
    """Patch installer.httpx.Client to use httpx.MockTransport and stub DNS."""
    client_calls: list[dict[str, object]] = []
    transport = httpx.MockTransport(handler)

    def _client_factory(**kwargs):
        client_calls.append(dict(kwargs))
        if expected_proxy is not None:
            assert kwargs.get("proxy") == expected_proxy
        assert kwargs.get("follow_redirects") is False
        assert kwargs.get("trust_env") is False
        filtered = {k: v for k, v in kwargs.items() if k != "proxy"}
        return _REAL_HTTPX_CLIENT(transport=transport, **filtered)

    monkeypatch.setattr(installer.httpx, "Client", _client_factory)
    if expected_proxy is None:
        monkeypatch.setattr(
            installer.socket,
            "getaddrinfo",
            lambda host, port, type=0: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolve_ip, port))
            ],
        )
    return client_calls


def test_r1_08_official_install_creates_provenance_and_validates_cached_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Official SHA-256 install persists an-runtime-provenance.json and both installer & runtime reuse it."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    version = "155.0.1.2"
    archive_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip"
    exe_payload = b"verified-official-win64-binary"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": exe_payload})
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256=archive_sha
    )

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == installer._MANIFEST:
            return httpx.Response(200, content=manifest)
        if url == archive_url:
            return httpx.Response(200, content=archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, handler)

    assert installer.main() == 0
    runtime_dir = fake_home / ".aletheia-nexus/browser-runtimes" / f"chrome-{version}"
    exe = runtime_dir / "chrome-win64/chrome.exe"
    prov_path = runtime_dir / runtime.PROVENANCE_FILENAME
    assert exe.read_bytes() == exe_payload
    assert prov_path.is_file()

    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    assert prov["format"] == runtime.PROVENANCE_FORMAT
    assert prov["provenance_version"] == 1
    assert prov["version"] == version
    assert prov["platform"] == "win64"
    assert prov["executable_relpath"] == "chrome-win64/chrome.exe"
    assert prov["executable_sha256"] == hashlib.sha256(exe_payload).hexdigest()
    assert prov["archive_sha256"] == archive_sha
    assert prov["verification_mode"] == "manifest_sha256"
    assert prov["source_type"] == "official"
    assert prov["proxy_used"] is False
    assert prov["proxy_dns_boundary"] == "local_dns_and_hop_ssrf_validated"

    # Both fixed_portable_browser() and installer reuse must accept the valid provenance.
    assert runtime.fixed_portable_browser() == exe

    requested_urls.clear()
    assert installer.main() == 0
    assert requested_urls == [installer._MANIFEST]


def test_r1_08_mirror_install_and_explicit_sha256_mismatch_fails_unconditionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit --sha256 mismatch MUST fail unconditionally even when Windows signature & PE version pass."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda p: True)
    monkeypatch.setattr(installer, "windows_browser_version", lambda p: (155, 0, 1, 2))
    monkeypatch.setattr(installer, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    version = "155.0.1.2"
    official_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip"
    exe_payload = b"signed-binary-payload"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": exe_payload})
    manifest = _manifest_bytes(
        version=version, platform="win64", url=official_url, sha256=None
    )

    def official_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == installer._MANIFEST:
            return httpx.Response(200, content=manifest)
        if url == official_url:
            return httpx.Response(200, content=archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, official_handler)

    # Even with Authenticode=True and matching 4-part PE version, wrong --sha256 must fail.
    wrong_sha = "f" * 64
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        installer.main(expected_sha256=wrong_sha)

    root = fake_home / ".aletheia-nexus/browser-runtimes"
    assert not (root / f"chrome-{version}").exists()
    assert not list(root.glob("an-runtime-*"))

    # Positive mirror install via .sha256 file succeeds and is discovered by runtime.
    mirror_base = "https://mirror.example.edu/cft"
    mirror_archive = f"{mirror_base}/{version}/win64/chrome-win64.zip"
    mirror_manifest = _manifest_bytes(
        version=version, platform="win64", url=mirror_archive, sha256=None
    )
    good_sha = hashlib.sha256(archive_bytes).hexdigest()

    def mirror_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{mirror_base}/last-known-good-versions-with-downloads.json":
            return httpx.Response(200, content=mirror_manifest)
        if url == f"{mirror_archive}.sha256":
            return httpx.Response(200, text=f"{good_sha}  chrome-win64.zip\n")
        if url == mirror_archive:
            return httpx.Response(200, content=archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, mirror_handler)
    assert installer.main(mirror_base_url=mirror_base) == 0

    installed = root / f"chrome-{version}/chrome-win64/chrome.exe"
    prov = json.loads(
        (root / f"chrome-{version}" / runtime.PROVENANCE_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert prov["verification_mode"] == "windows_authenticode_and_pe_version"
    assert prov["authenticode_verified"] is True
    assert prov["source_type"] == "mirror"
    assert runtime.fixed_portable_browser() == installed

    # Calling installer again with wrong --sha256 on an already-installed runtime fails closed.
    with pytest.raises(RuntimeError, match="SHA-256"):
        installer.main(mirror_base_url=mirror_base, expected_sha256=wrong_sha)


@pytest.mark.parametrize(
    ("auth_behavior", "pe_version", "error_pattern"),
    [
        ("none", (155, 0, 1, 2), "Authenticode"),
        ("raise_publisher", (155, 0, 1, 2), "Google publisher"),
        ("true", (155, 0, 1, 99), "PE version"),
        ("true", None, "PE version"),
    ],
)
def test_r1_08_windows_without_sha_rejects_unsigned_untrusted_and_pe_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_behavior: str,
    pe_version: tuple[int, int, int, int] | None,
    error_pattern: str,
) -> None:
    """Windows fallback without SHA-256 must verify Google Authenticode AND 4-part PE version."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )

    if auth_behavior == "none":
        monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda p: None)
    elif auth_behavior == "raise_publisher":

        def _fail_publisher(p: Path) -> bool:
            raise ValueError(
                "Browser binary Authenticode publisher 'Contoso Ltd' is not an expected Google publisher"
            )

        monkeypatch.setattr(installer, "_verify_windows_authenticode", _fail_publisher)
    else:
        monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda p: True)

    monkeypatch.setattr(installer, "windows_browser_version", lambda p: pe_version)

    version = "155.0.1.2"
    archive_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": b"pe-payload"})
    manifest = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256=None
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == installer._MANIFEST:
            return httpx.Response(200, content=manifest)
        return httpx.Response(200, content=archive_bytes)

    _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ValueError, match=error_pattern):
        installer.main()

    root = fake_home / ".aletheia-nexus/browser-runtimes"
    assert not (root / f"chrome-{version}").exists()
    assert not list(root.glob("an-runtime-*"))


def test_r1_08_windows_without_sha_accepts_google_authenticode_and_4part_pe_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control: Windows official without SHA-256 succeeds when Google Authenticode + 4-part PE match."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda p: True)
    monkeypatch.setattr(installer, "windows_browser_version", lambda p: (155, 0, 1, 2))
    monkeypatch.setattr(installer, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    version = "155.0.1.2"
    archive_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": b"signed-google-pe"})
    manifest = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256=None
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == installer._MANIFEST:
            return httpx.Response(200, content=manifest)
        return httpx.Response(200, content=archive_bytes)

    _install_mock_httpx(monkeypatch, handler)
    assert installer.main() == 0

    runtime_dir = fake_home / ".aletheia-nexus/browser-runtimes" / f"chrome-{version}"
    prov = json.loads(
        (runtime_dir / runtime.PROVENANCE_FILENAME).read_text(encoding="utf-8")
    )
    assert prov["verification_mode"] == "windows_authenticode_and_pe_version"
    assert prov["authenticode_verified"] is True
    assert runtime.fixed_portable_browser() == runtime_dir / "chrome-win64/chrome.exe"


def test_r1_08_linux_without_sha_fails_closed_before_archive_or_runtime_major_and_succeeds_with_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux without SHA-256 fails closed before download/execution; with --sha256 it installs & verifies."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("linux64", "chrome-linux64/chrome")
    )

    major_calls: list[Path] = []
    monkeypatch.setattr(
        installer,
        "_runtime_major",
        lambda exe, plat: (major_calls.append(exe), 155)[1],
    )

    version = "155.0.3.4"
    archive_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/linux64/chrome-linux64.zip"
    archive_bytes = _zip_bytes(
        {"chrome-linux64/chrome": b"#!/bin/sh\necho 155.0.3.4\n"}
    )
    manifest_no_sha = _manifest_bytes(
        version=version, platform="linux64", url=archive_url, sha256=None
    )

    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        fetched.append(url)
        if url == installer._MANIFEST:
            return httpx.Response(200, content=manifest_no_sha)
        if url == archive_url:
            return httpx.Response(200, content=archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ValueError, match="--sha256"):
        installer.main()
    assert fetched == [installer._MANIFEST]
    assert major_calls == []

    # With explicit --sha256, Linux install verifies archive SHA-256 first and persists provenance.
    good_sha = hashlib.sha256(archive_bytes).hexdigest()
    assert installer.main(expected_sha256=good_sha) == 0
    assert len(major_calls) == 1

    # Simulate Linux runtime discovery: fixed_portable_browser verifies provenance+SHA without executing.
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="linux"))
    expected_exe = (
        fake_home
        / ".aletheia-nexus/browser-runtimes"
        / f"chrome-{version}"
        / "chrome-linux64/chrome"
    )
    assert runtime.fixed_portable_browser() == expected_exe

    # Tampering executable on Linux causes fixed_portable_browser() to reject it without running it.
    expected_exe.write_bytes(b"tampered-linux-binary")
    assert runtime.fixed_portable_browser() is None


def test_r1_08_tampered_or_provenanceless_cache_rejected_and_prior_runtime_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tampered or provenance-less runtimes are rejected by both installer and runtime; prior valid runtime stays intact."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    root = fake_home / ".aletheia-nexus/browser-runtimes"
    # 1. Install valid prior runtime 155.0.1.2
    v1 = "155.0.1.2"
    url_v1 = f"https://storage.googleapis.com/chrome-for-testing-public/{v1}/win64/chrome-win64.zip"
    payload_v1 = b"prior-valid-runtime-v1"
    zip_v1 = _zip_bytes({"chrome-win64/chrome.exe": payload_v1})
    sha_v1 = hashlib.sha256(zip_v1).hexdigest()

    v2 = "156.0.0.1"
    url_v2 = f"https://storage.googleapis.com/chrome-for-testing-public/{v2}/win64/chrome-win64.zip"
    zip_v2 = _zip_bytes({"chrome-win64/chrome.exe": b"candidate-v2"})

    current_manifest = _manifest_bytes(
        version=v1, platform="win64", url=url_v1, sha256=sha_v1
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == installer._MANIFEST:
            return httpx.Response(200, content=current_manifest)
        if url == url_v1:
            return httpx.Response(200, content=zip_v1)
        if url == url_v2:
            return httpx.Response(200, content=zip_v2)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, handler)
    assert installer.main() == 0

    exe_v1 = root / f"chrome-{v1}/chrome-win64/chrome.exe"
    prov_v1_path = root / f"chrome-{v1}" / runtime.PROVENANCE_FILENAME
    prov_v1_bytes = prov_v1_path.read_bytes()
    assert runtime.fixed_portable_browser() == exe_v1

    # 2. Attempt upgrade to v2 with mismatched SHA-256 -> fails and leaves v1 completely intact.
    current_manifest = _manifest_bytes(
        version=v2, platform="win64", url=url_v2, sha256="0" * 64
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        installer.main()

    assert not (root / f"chrome-{v2}").exists()
    assert not list(root.glob("an-runtime-*"))
    assert exe_v1.read_bytes() == payload_v1
    assert prov_v1_path.read_bytes() == prov_v1_bytes
    assert runtime.fixed_portable_browser() == exe_v1

    # 3. Create a provenance-less newer directory chrome-156.0.0.2 -> rejected by both runtime and installer.
    v_noprove = "156.0.0.2"
    noprove_dir = root / f"chrome-{v_noprove}"
    noprove_exe = noprove_dir / "chrome-win64/chrome.exe"
    noprove_exe.parent.mkdir(parents=True)
    noprove_exe.write_bytes(b"unverified-cache")
    assert runtime.fixed_portable_browser() == exe_v1

    current_manifest = _manifest_bytes(
        version=v_noprove,
        platform="win64",
        url=f"https://storage.googleapis.com/chrome-for-testing-public/{v_noprove}/win64/chrome-win64.zip",
        sha256=sha_v1,
    )
    with pytest.raises(RuntimeError, match="provenance"):
        installer.main()
    assert noprove_exe.read_bytes() == b"unverified-cache"

    # 4. Add valid-looking provenance for v_noprove but tamper executable bytes -> rejected by both!
    tampered_prov = runtime.build_runtime_provenance(
        version=v_noprove,
        platform_name="win64",
        executable_relpath="chrome-win64/chrome.exe",
        executable_sha256=hashlib.sha256(b"original-bytes").hexdigest(),
        archive_sha256=sha_v1,
        verification_mode="manifest_sha256",
        source_type="official",
        manifest_url=installer._MANIFEST,
        archive_url=url_v1,
        proxy_used=False,
        allow_fake_ip=False,
    )
    (noprove_dir / runtime.PROVENANCE_FILENAME).write_text(
        json.dumps(tampered_prov), encoding="utf-8"
    )
    assert runtime.fixed_portable_browser() == exe_v1
    with pytest.raises(RuntimeError, match="provenance"):
        installer.main()

    # 5. Tamper verification_mode to claim authenticode without authenticode_verified=True -> rejected!
    tampered_prov["executable_sha256"] = hashlib.sha256(b"unverified-cache").hexdigest()
    tampered_prov["verification_mode"] = "windows_authenticode_and_pe_version"
    tampered_prov["authenticode_verified"] = False
    (noprove_dir / runtime.PROVENANCE_FILENAME).write_text(
        json.dumps(tampered_prov), encoding="utf-8"
    )
    assert runtime.fixed_portable_browser() == exe_v1


def test_r1_08_system_installed_browser_discovery_remains_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """System-installed browser discovery via fixed_installed_browser() does not require managed provenance."""
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    fake_chrome = tmp_path / "Google/Chrome/Application/chrome.exe"
    fake_chrome.parent.mkdir(parents=True)
    fake_chrome.write_bytes(b"system-chrome")
    monkeypatch.setattr(
        runtime, "installed_browser_candidates", lambda: [("chrome", fake_chrome)]
    )
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    assert runtime.fixed_installed_browser() == ("chrome", fake_chrome)


def test_r1_08_proxy_dns_trust_boundary_documented_and_offline_fails_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Proxy DNS trust boundary is enforced, recorded in provenance + CLI --help, and offline fails cleanly."""
    with pytest.raises(SystemExit) as exc_info:
        cli.entrypoint(["browser-install", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "should_resolve_dns=False" in help_text
    assert "delegated to the proxy" in help_text
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in help_text)

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    def fail_local_dns(*args, **kwargs):
        raise AssertionError("Proxy mode must delegate hostname DNS to the proxy")

    monkeypatch.setattr(installer.socket, "getaddrinfo", fail_local_dns)

    # Offline error under httpx.MockTransport fails cleanly with no leftovers.
    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    _install_mock_httpx(
        monkeypatch, offline_handler, expected_proxy="http://127.0.0.1:7890"
    )
    with pytest.raises(httpx.ConnectError):
        installer.main(proxy="http://127.0.0.1:7890")
    root = fake_home / ".aletheia-nexus/browser-runtimes"
    assert not list(root.glob("chrome-*"))
    assert not list(root.glob("an-runtime-*"))

    # Successful proxy install records proxy_dns_boundary in provenance.
    version = "155.0.4.5"
    archive_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": b"proxied-exe"})
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256=archive_sha
    )

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == installer._MANIFEST:
            return httpx.Response(200, content=manifest)
        return httpx.Response(200, content=archive_bytes)

    _install_mock_httpx(monkeypatch, ok_handler, expected_proxy="http://127.0.0.1:7890")
    assert installer.main(proxy="http://127.0.0.1:7890", allow_fake_ip=True) == 0

    prov = json.loads(
        (root / f"chrome-{version}" / runtime.PROVENANCE_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert prov["proxy_used"] is True
    assert (
        prov["proxy_dns_boundary"]
        == "delegated_to_proxy_with_literal_ip_origin_and_redirect_validation"
    )
    assert prov["allow_fake_ip"] is True
