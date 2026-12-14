"""Provision official stable Chrome for Testing into AN's private runtime folder.

No system installation, profile cleanup, security changes or browser restart.
"""

from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import urlopen
from zipfile import ZipFile

import httpx

from aletheia_nexus.acquire.access.browser_engine.runtime import (
    PROVENANCE_FILENAME,
    build_runtime_provenance,
    parse_version_tuple,
    read_runtime_provenance,
    sha256_file,
    verify_portable_runtime_dir,
    windows_browser_major,
    windows_browser_version,
)
from aletheia_nexus.core.logging_utils import is_reparse_point

_STDLIB_URLOPEN = urlopen

_MANIFEST = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)
_OFFICIAL_ARCHIVE_PREFIX = "https://storage.googleapis.com/chrome-for-testing-public/"
_MAX_ARCHIVE = 700 * 1024 * 1024
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_MAX_CHECKSUM_BYTES = 4096
_MAX_REDIRECTS = 8
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_FAKE_IPV6_NETWORK = ipaddress.ip_network("2001:2::/48")
_FAKE_IP_NETWORKS = (_FAKE_IP_NETWORK, _FAKE_IPV6_NETWORK)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EXPECTED_GOOGLE_PUBLISHERS = frozenset({"google llc", "google inc", "google inc."})
_LOCAL_HOST_SUFFIXES = (".localhost", ".local")
_AMBIGUOUS_NUMERIC_HOST = re.compile(
    r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$",
    re.IGNORECASE,
)


def _runtime_platform() -> tuple[str, str]:
    if os.name == "nt":
        return "win64", "chrome-win64/chrome.exe"
    if sys.platform.startswith("linux"):
        import platform

        if platform.machine() in {"x86_64", "AMD64"}:
            return "linux64", "chrome-linux64/chrome"
    raise RuntimeError("Portable runtime provisioning supports Windows and Linux x64")


def _runtime_major(executable: Path, platform_name: str) -> int | None:
    if platform_name == "win64":
        return windows_browser_major(executable)
    result = subprocess.run(
        [str(executable), "--version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    match = re.search(r"\b(\d+)\.\d+\.\d+\.\d+", result.stdout)
    return int(match[1]) if match else None


def _extract_windows_signer_identity(wintrust, h_state_data) -> tuple[str, str, str]:
    """Read (CN, O, simple_display) from the verified WinVerifyTrust signer chain."""
    if not h_state_data:
        return "", "", ""

    class _CryptProviderCert(ctypes.Structure):
        _fields_ = [
            ("cbStruct", ctypes.wintypes.DWORD),
            ("pCert", ctypes.c_void_p),
        ]

    wt = ctypes.wintypes
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    wintrust.WTHelperProvDataFromStateData.argtypes = [wt.HANDLE]
    wintrust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvSignerFromChain.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        wt.BOOL,
        wt.DWORD,
    ]
    wintrust.WTHelperGetProvSignerFromChain.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvCertFromChain.argtypes = [ctypes.c_void_p, wt.DWORD]
    wintrust.WTHelperGetProvCertFromChain.restype = ctypes.POINTER(_CryptProviderCert)
    crypt32.CertGetNameStringW.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
        wt.LPWSTR,
        wt.DWORD,
    ]
    crypt32.CertGetNameStringW.restype = wt.DWORD

    prov_data = wintrust.WTHelperProvDataFromStateData(h_state_data)
    if not prov_data:
        return "", "", ""
    signer = wintrust.WTHelperGetProvSignerFromChain(prov_data, 0, False, 0)
    if not signer:
        return "", "", ""
    cert_ptr = wintrust.WTHelperGetProvCertFromChain(signer, 0)
    if not cert_ptr or not cert_ptr.contents.pCert:
        return "", "", ""
    pcert = cert_ptr.contents.pCert

    def _cert_attr(name_type: int, oid: bytes | None) -> str:
        buf = ctypes.create_unicode_buffer(512)
        param = ctypes.c_char_p(oid) if oid is not None else None
        count = crypt32.CertGetNameStringW(pcert, name_type, 0, param, buf, 512)
        return buf.value.strip() if count > 1 else ""

    cn = _cert_attr(3, b"2.5.4.3")
    org = _cert_attr(3, b"2.5.4.10")
    simple = _cert_attr(4, None)
    return cn, org, simple


def _verify_windows_authenticode(executable: Path) -> bool:
    """Strictly verify a Windows PE Authenticode signature from Google/Chrome."""
    if os.name != "nt":
        raise ValueError("Windows Authenticode verification requires Windows")
    if not executable.is_file() or is_reparse_point(executable):
        raise ValueError("Downloaded browser executable is missing or unsafe")
    try:
        with executable.open("rb") as handle:
            if handle.read(2) != b"MZ":
                raise ValueError(
                    "Browser binary is not a Windows PE executable; Authenticode verification failed"
                )
    except OSError as exc:
        raise ValueError("Unable to inspect downloaded browser executable") from exc

    import ctypes.wintypes as wt

    class _Guid(ctypes.Structure):
        _fields_ = [
            ("Data1", wt.DWORD),
            ("Data2", wt.WORD),
            ("Data3", wt.WORD),
            ("Data4", wt.BYTE * 8),
        ]

    class _WinTrustFileInfo(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wt.DWORD),
            ("pcwszFilePath", wt.LPCWSTR),
            ("hFile", wt.HANDLE),
            ("pgKnownSubject", ctypes.c_void_p),
        ]

    class _WinTrustData(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wt.DWORD),
            ("pPolicyCallbackData", ctypes.c_void_p),
            ("pSIPClientData", ctypes.c_void_p),
            ("dwUIChoice", wt.DWORD),
            ("fdwRevocationChecks", wt.DWORD),
            ("dwUnionChoice", wt.DWORD),
            ("pFile", ctypes.POINTER(_WinTrustFileInfo)),
            ("dwStateAction", wt.DWORD),
            ("hWVTStateData", wt.HANDLE),
            ("pwszURLReference", wt.LPCWSTR),
            ("dwProvFlags", wt.DWORD),
            ("dwUIContext", wt.DWORD),
            ("pSignatureSettings", ctypes.c_void_p),
        ]

    action_guid = _Guid(
        0x00AAC56B,
        0xCD44,
        0x11D0,
        (wt.BYTE * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
    )
    file_info = _WinTrustFileInfo(
        ctypes.sizeof(_WinTrustFileInfo), str(executable), None, None
    )
    wtd = _WinTrustData(
        ctypes.sizeof(_WinTrustData),
        None,
        None,
        2,  # WTD_UI_NONE
        0,  # WTD_REVOKE_NONE
        1,  # WTD_CHOICE_FILE
        ctypes.pointer(file_info),
        1,  # WTD_STATEACTION_VERIFY
        None,
        None,
        0x00000010,  # WTD_REVOCATION_CHECK_NONE
        0,
        None,
    )
    wintrust = ctypes.WinDLL("wintrust", use_last_error=True)
    wintrust.WinVerifyTrust.argtypes = [wt.HWND, ctypes.POINTER(_Guid), ctypes.c_void_p]
    wintrust.WinVerifyTrust.restype = ctypes.c_long
    try:
        status = int(
            wintrust.WinVerifyTrust(None, ctypes.byref(action_guid), ctypes.byref(wtd))
        )
        code = status & 0xFFFFFFFF
        if code == 0x800B0100:  # TRUST_E_NOSIGNATURE
            raise ValueError(
                "Browser binary Authenticode signature is missing (TRUST_E_NOSIGNATURE)"
            )
        if code != 0:
            raise ValueError(
                f"Browser binary Authenticode signature verification failed (0x{code:08x})"
            )
        cn, org, simple = _extract_windows_signer_identity(wintrust, wtd.hWVTStateData)
        cn_norm = cn.lower()
        org_norm = org.lower()
        simple_norm = simple.lower()
        publisher_match = (
            cn_norm in _EXPECTED_GOOGLE_PUBLISHERS
            or simple_norm in _EXPECTED_GOOGLE_PUBLISHERS
        ) and (not org_norm or org_norm in _EXPECTED_GOOGLE_PUBLISHERS)
        if not publisher_match:
            found_label = cn or org or simple or "<unknown>"
            raise ValueError(
                f"Browser binary Authenticode publisher {found_label!r} is not an expected Google publisher"
            )
        return True
    finally:
        wtd.dwStateAction = 2  # WTD_STATEACTION_CLOSE
        try:
            wintrust.WinVerifyTrust(None, ctypes.byref(action_guid), ctypes.byref(wtd))
        except Exception:
            pass


def _resolve_proxy(proxy: str | None) -> str | None:
    raw = (
        proxy
        if proxy is not None
        else (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
        )
    )
    if raw is None or not str(raw).strip():
        return None
    cleaned = str(raw).strip()
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https", "socks5"}:
        raise ValueError(
            "Unsupported proxy scheme; expected http://, https://, or socks5://"
        )
    if not parts.hostname:
        raise ValueError("Proxy URL must include a hostname")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("Proxy URL contains an invalid port") from exc
    if parts.query or parts.fragment:
        raise ValueError("Proxy URL must not contain query or fragment")
    return urlunsplit((scheme, parts.netloc, parts.path, "", ""))


def _check_public_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_fake_ip: bool = False,
) -> None:
    if not isinstance(allow_fake_ip, bool):
        raise TypeError("allow_fake_ip must be a bool")
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        raise ValueError(f"Refusing non-public network address: {ip_obj}")
    if allow_fake_ip and any(
        ip_obj.version == net.version and ip_obj in net for net in _FAKE_IP_NETWORKS
    ):
        return
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or (ip_obj.version == 4 and ip_obj in _CGNAT_NETWORK)
        or not ip_obj.is_global
    ):
        raise ValueError(f"Refusing non-public network address: {ip_obj}")


def _validate_https_public_url(
    url: str,
    *,
    resolve_dns: bool = True,
    allow_fake_ip: bool = False,
) -> str:
    if not isinstance(allow_fake_ip, bool):
        raise TypeError("allow_fake_ip must be a bool")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        raise ValueError("Browser provisioning URLs must use https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Embedded credentials are not permitted in provisioning URLs")
    if parts.fragment:
        raise ValueError("Fragments are not permitted in provisioning URLs")
    hostname = parts.hostname
    if not hostname:
        raise ValueError("Provisioning URL must include a host")
    try:
        port = parts.port or 443
    except ValueError as exc:
        raise ValueError("Provisioning URL contains an invalid port") from exc

    lowered = hostname.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(_LOCAL_HOST_SUFFIXES):
        raise ValueError(f"Refusing local hostname: {hostname}")

    normalized_netloc = f"[{lowered}]" if ":" in lowered else lowered
    if parts.port is not None:
        normalized_netloc = f"{normalized_netloc}:{parts.port}"
    normalized = urlunsplit(("https", normalized_netloc, parts.path, parts.query, ""))

    try:
        literal = ipaddress.ip_address(lowered)
    except ValueError:
        if _AMBIGUOUS_NUMERIC_HOST.fullmatch(lowered):
            raise ValueError(
                f"Refusing ambiguous numeric hostname: {hostname}"
            ) from None
    else:
        _check_public_ip(literal, allow_fake_ip=allow_fake_ip)
        return normalized

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(lowered, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve host: {hostname}") from exc
        addresses = {str(item[4][0]).split("%", 1)[0] for item in infos if item[4]}
        if not addresses:
            raise ValueError(f"Host resolved to no addresses: {hostname}")
        for address in addresses:
            _check_public_ip(ipaddress.ip_address(address), allow_fake_ip=allow_fake_ip)

    return normalized


def _validate_mirror_base_url(
    mirror_base_url: str,
    *,
    resolve_dns: bool = True,
    allow_fake_ip: bool = False,
) -> str:
    validated = _validate_https_public_url(
        mirror_base_url,
        resolve_dns=resolve_dns,
        allow_fake_ip=allow_fake_ip,
    )
    parts = urlsplit(validated)
    if parts.query:
        raise ValueError("Mirror base URL must not contain query parameters")
    return validated.rstrip("/")


def _trusted_manifest_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme.lower() != "https"
        or parts.netloc.lower() != "googlechromelabs.github.io"
        or not parts.path.startswith("/chrome-for-testing/")
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Unexpected Chrome for Testing manifest URL")
    return url


def _trusted_archive_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "storage.googleapis.com"
        or not parts.path.startswith("/chrome-for-testing-public/")
        or not any(
            parts.path.endswith(f"/{kind}/chrome-{kind}.zip")
            for kind in ("win64", "linux64")
        )
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Unexpected Chrome for Testing archive URL")
    return url


def _validate_sha256_hex(raw: str | None, *, label: str = "SHA-256") -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"Malformed {label} checksum")
    cleaned = raw.strip()
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise ValueError(f"Malformed {label} checksum; expected 64 hex characters")
    return cleaned.lower()


def _parse_sha256_file(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        token = stripped.split()[0]
        parsed = _validate_sha256_hex(token, label="mirror .sha256")
        if parsed is not None:
            return parsed
    raise ValueError("Mirror .sha256 checksum file is empty")


def _resolve_mirror_archive_url(raw_url: str, mirror_base: str) -> str:
    raw = str(raw_url or "").strip()
    if raw.startswith(_OFFICIAL_ARCHIVE_PREFIX):
        return f"{mirror_base}/{raw[len(_OFFICIAL_ARCHIVE_PREFIX) :]}"
    raw_parts = urlsplit(raw)
    base_parts = urlsplit(mirror_base)
    if not raw_parts.scheme and not raw_parts.netloc:
        return urljoin(mirror_base + "/", raw.lstrip("/"))
    if (
        raw_parts.scheme.lower() == "https"
        and raw_parts.netloc.lower() == base_parts.netloc.lower()
    ):
        base_prefix = base_parts.path.rstrip("/") + "/"
        if raw_parts.path.startswith(base_prefix):
            return raw
    raise ValueError("Mirror manifest archive URL points outside mirror base URL")


def _stream_url(
    url: str,
    *,
    proxy_url: str | None,
    validate_hop: Callable[[str], str],
    max_bytes: int,
    dest_path: Path | None = None,
) -> tuple[str, bytes, str]:
    """Fetch or stream a URL with per-hop validation and bounded byte reads."""
    current_url = validate_hop(url)
    digest = hashlib.sha256()

    if urlopen is not _STDLIB_URLOPEN:
        for _ in range(_MAX_REDIRECTS + 1):
            with urlopen(current_url, timeout=30) as response:
                final_hop = response.geturl() or current_url
                if final_hop != current_url:
                    validate_hop(final_hop)
                    current_url = final_hop
                status = getattr(response, "status", None)
                if status in _REDIRECT_STATUSES:
                    headers = getattr(response, "headers", None)
                    location = headers.get("Location") if headers else None
                    if not location:
                        raise ValueError(f"HTTP {status} redirect is missing Location")
                    current_url = validate_hop(urljoin(current_url, location))
                    continue
                if dest_path is not None:
                    size = 0
                    with dest_path.open("wb") as output:
                        while chunk := response.read(1024 * 1024):
                            size += len(chunk)
                            if size > max_bytes:
                                raise ValueError("Browser archive exceeds size limit")
                            digest.update(chunk)
                            output.write(chunk)
                    return current_url, b"", digest.hexdigest()
                chunks: list[bytes] = []
                size = 0
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("Downloaded payload exceeds size limit")
                    digest.update(chunk)
                    chunks.append(chunk)
                return current_url, b"".join(chunks), digest.hexdigest()
        raise ValueError("Exceeded maximum HTTP redirects")

    try:
        client = httpx.Client(
            follow_redirects=False,
            trust_env=False,
            proxy=proxy_url,
            timeout=30.0,
        )
    except ImportError as exc:
        raise RuntimeError(
            "SOCKS5 proxy requires the 'socksio' package (install httpx[socks])"
        ) from exc

    with client:
        for _ in range(_MAX_REDIRECTS + 1):
            with client.stream("GET", current_url) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise ValueError(
                            f"HTTP {response.status_code} redirect is missing Location"
                        )
                    current_url = validate_hop(urljoin(current_url, location))
                    continue
                if 300 <= response.status_code < 400:
                    raise ValueError(
                        f"Unsupported redirect response HTTP {response.status_code}"
                    )
                response.raise_for_status()
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        declared = int(content_length)
                    except ValueError:
                        declared = None
                    if declared is not None and declared > max_bytes:
                        raise ValueError("Browser archive exceeds size limit")
                if dest_path is not None:
                    size = 0
                    with dest_path.open("wb") as output:
                        for chunk in response.iter_bytes(1024 * 1024):
                            if not chunk:
                                continue
                            size += len(chunk)
                            if size > max_bytes:
                                raise ValueError("Browser archive exceeds size limit")
                            digest.update(chunk)
                            output.write(chunk)
                    return current_url, b"", digest.hexdigest()
                chunks = []
                size = 0
                for chunk in response.iter_bytes(1024 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("Downloaded payload exceeds size limit")
                    digest.update(chunk)
                    chunks.append(chunk)
                return current_url, b"".join(chunks), digest.hexdigest()
        raise ValueError("Exceeded maximum HTTP redirects")


def main(
    *,
    proxy: str | None = None,
    mirror_base_url: str | None = None,
    expected_sha256: str | None = None,
    allow_fake_ip: bool = False,
) -> int:
    platform_name, binary_suffix = _runtime_platform()
    proxy_url = _resolve_proxy(proxy)
    # When an explicit proxy is configured, httpx delegates DNS resolution to the proxy;
    # literal IPs, local hostnames, and scheme/origin rules are still enforced on every hop.
    should_resolve_dns = proxy_url is None
    explicit_sha = _validate_sha256_hex(expected_sha256, label="--sha256")
    mirror_base = (
        _validate_mirror_base_url(
            mirror_base_url,
            resolve_dns=should_resolve_dns,
            allow_fake_ip=allow_fake_ip,
        )
        if mirror_base_url is not None and str(mirror_base_url).strip()
        else None
    )
    is_real_network = urlopen is _STDLIB_URLOPEN

    def validate_manifest_hop(hop: str) -> str:
        if mirror_base is not None:
            return _validate_https_public_url(
                hop,
                resolve_dns=should_resolve_dns,
                allow_fake_ip=allow_fake_ip,
            )
        checked = _validate_https_public_url(
            hop,
            resolve_dns=is_real_network and should_resolve_dns,
            allow_fake_ip=allow_fake_ip,
        )
        return _trusted_manifest_url(checked)

    def validate_archive_hop(hop: str) -> str:
        if mirror_base is not None:
            return _validate_https_public_url(
                hop,
                resolve_dns=should_resolve_dns,
                allow_fake_ip=allow_fake_ip,
            )
        checked = _validate_https_public_url(
            hop,
            resolve_dns=is_real_network and should_resolve_dns,
            allow_fake_ip=allow_fake_ip,
        )
        return _trusted_archive_url(checked)

    manifest_url = (
        f"{mirror_base}/last-known-good-versions-with-downloads.json"
        if mirror_base is not None
        else _MANIFEST
    )
    _, manifest_bytes, _ = _stream_url(
        manifest_url,
        proxy_url=proxy_url,
        validate_hop=validate_manifest_hop,
        max_bytes=_MAX_MANIFEST_BYTES,
    )
    stable = json.loads(manifest_bytes)["channels"]["Stable"]
    version = stable["version"]
    expected_version_tuple = parse_version_tuple(version)
    if expected_version_tuple is None or expected_version_tuple[0] < 155:
        raise ValueError("Stable manifest does not contain a fixed browser >=155")

    download_row = next(
        row for row in stable["downloads"]["chrome"] if row["platform"] == platform_name
    )
    manifest_sha = _validate_sha256_hex(
        download_row.get("sha256"), label="manifest sha256"
    )
    if (
        explicit_sha is not None
        and manifest_sha is not None
        and explicit_sha != manifest_sha
    ):
        raise ValueError("Manifest sha256 does not match --sha256")

    raw_archive_url = download_row["url"]
    url = validate_archive_hop(
        _resolve_mirror_archive_url(raw_archive_url, mirror_base)
        if mirror_base is not None
        else _trusted_archive_url(raw_archive_url)
    )

    trusted_sha: str | None = None
    transport_sha: str | None = None
    require_windows_authenticode = False

    if mirror_base is not None:
        if explicit_sha is not None:
            trusted_sha = explicit_sha
            transport_sha = explicit_sha
            verification_mode = "explicit_sha256"
        elif platform_name == "win64":
            # A custom mirror is an untrusted transport and can never self-attest
            # archive integrity. Cross-check any mirror-supplied manifest SHA-256
            # for transport corruption, and ALWAYS enforce Windows Authenticode +
            # 4-part PE version verification before committing the runtime.
            if manifest_sha is not None:
                transport_sha = manifest_sha
            require_windows_authenticode = True
            verification_mode = "windows_authenticode_and_pe_version"
        else:
            raise ValueError(
                f"Refusing unverified custom mirror install on {platform_name}: "
                "a custom mirror cannot self-attest its own manifest or .sha256 digest. "
                "Supply an independent --sha256 <64-hex> checksum."
            )
    elif explicit_sha is not None:
        trusted_sha = explicit_sha
        transport_sha = explicit_sha
        verification_mode = "explicit_sha256"
    elif manifest_sha is not None:
        trusted_sha = manifest_sha
        transport_sha = manifest_sha
        verification_mode = "manifest_sha256"
    elif platform_name == "win64":
        require_windows_authenticode = True
        verification_mode = "windows_authenticode_and_pe_version"
    else:
        raise ValueError(
            f"Refusing unverified {platform_name} install: official Chrome for Testing "
            "manifest did not include a sha256 checksum. Supply --sha256 <64-hex>."
        )

    root = Path.home() / ".aletheia-nexus/browser-runtimes"
    if root.exists() and is_reparse_point(root):
        raise ValueError("AN runtime root must not be a symlink or reparse point")
    destination = root / f"chrome-{version}"
    executable = destination / binary_suffix
    if destination.exists():
        verified_existing = verify_portable_runtime_dir(
            destination,
            expected_version=version,
            platform_name=platform_name,
            major_probe=(
                (lambda exe: _runtime_major(exe, platform_name))
                if platform_name == "win64"
                else None
            ),
        )
        if verified_existing is None:
            raise RuntimeError(
                "Existing runtime failed integrity/provenance verification; refusing reuse or overwrite"
            )
        existing_provenance = read_runtime_provenance(destination)
        if existing_provenance is None:
            raise RuntimeError(
                "Existing runtime failed integrity/provenance verification; refusing reuse or overwrite"
            )
        expected_cached_sha = trusted_sha or transport_sha
        if (
            expected_cached_sha is not None
            and existing_provenance.get("archive_sha256") != expected_cached_sha
        ):
            raise RuntimeError(
                "Existing runtime checksum does not match expected SHA-256; refusing reuse or overwrite"
            )
        if existing_provenance.get("source_type") == "mirror" and (
            existing_provenance.get("verification_mode")
            not in {"explicit_sha256", "windows_authenticode_and_pe_version"}
        ):
            raise RuntimeError(
                "Existing mirror runtime lacks independent verification; refusing reuse or overwrite"
            )
        print(f"AN runtime already available: {executable}")
        return 0
    root.mkdir(parents=True, exist_ok=True)
    if is_reparse_point(root):
        raise ValueError("AN runtime root must not be a symlink or reparse point")
    with tempfile.TemporaryDirectory(prefix="an-runtime-", dir=root) as temporary:
        stage = Path(temporary)
        if is_reparse_point(stage) or stage.resolve().parent != root.resolve():
            raise ValueError("Temporary runtime directory is outside AN runtime root")
        archive = stage / "chrome.zip"
        source_label = (
            "mirror" if mirror_base is not None else "official Chrome for Testing"
        )
        print(f"Downloading {source_label} {version} for AN", flush=True)
        _, _, actual_sha = _stream_url(
            url,
            proxy_url=proxy_url,
            validate_hop=validate_archive_hop,
            max_bytes=_MAX_ARCHIVE,
            dest_path=archive,
        )
        if transport_sha is not None and actual_sha != transport_sha:
            raise ValueError("Browser archive SHA-256 mismatch")

        unpacked = stage / "unpacked"
        unpacked.mkdir()
        unpacked_resolved = unpacked.resolve()
        with ZipFile(archive) as bundle:
            total = 0
            for entry in bundle.infolist():
                if ((entry.external_attr >> 16) & 0o170000) == 0o120000:
                    raise ValueError("Browser archive contains an unsafe symlink entry")
                target = (unpacked / entry.filename).resolve()
                if not target.is_relative_to(unpacked_resolved):
                    raise ValueError("Browser archive contains an unsafe path")
                total += entry.file_size
                if total > 2 * _MAX_ARCHIVE:
                    raise ValueError("Expanded browser archive exceeds size limit")
            bad_entry = bundle.testzip()
            if bad_entry is not None:
                raise ValueError(f"Corrupted browser archive entry: {bad_entry}")
            bundle.extractall(unpacked)
            if platform_name == "linux64":
                for entry in bundle.infolist():
                    target = unpacked / entry.filename
                    if target.is_file() and not is_reparse_point(target):
                        # Restore executable bits, never set setuid/setgid bits.
                        target.chmod((entry.external_attr >> 16) & 0o777 or 0o644)
        unpacked_executable = unpacked / binary_suffix
        if (
            not unpacked_executable.is_file()
            or is_reparse_point(unpacked_executable)
            or not unpacked_executable.resolve().is_relative_to(unpacked_resolved)
        ):
            raise ValueError("Downloaded browser archive is missing its executable")
        if require_windows_authenticode:
            if platform_name != "win64":
                raise ValueError(
                    f"Refusing unverified {platform_name} binary without independent SHA-256"
                )
            if _verify_windows_authenticode(unpacked_executable) is not True:
                raise ValueError(
                    "Downloaded Windows browser binary failed Authenticode signature verification"
                )
            pe_version = windows_browser_version(unpacked_executable)
            if pe_version != expected_version_tuple:
                raise ValueError(
                    f"Downloaded Windows binary PE version {pe_version} does not match manifest version {expected_version_tuple}"
                )
        else:
            if trusted_sha is None:
                raise ValueError(
                    f"Refusing unverified {platform_name} binary without independent SHA-256"
                )
            if (
                _runtime_major(unpacked_executable, platform_name)
                != expected_version_tuple[0]
            ):
                raise ValueError("Downloaded binary version does not match manifest")
            if platform_name == "win64":
                pe_version = windows_browser_version(unpacked_executable)
                if pe_version is not None and pe_version != expected_version_tuple:
                    raise ValueError(
                        f"Downloaded Windows binary PE version {pe_version} does not match manifest version {expected_version_tuple}"
                    )

        executable_sha = sha256_file(unpacked_executable)
        provenance_payload = build_runtime_provenance(
            version=version,
            platform_name=platform_name,
            executable_relpath=binary_suffix,
            executable_sha256=executable_sha,
            archive_sha256=actual_sha,
            verification_mode=verification_mode,
            source_type="mirror" if mirror_base is not None else "official",
            manifest_url=manifest_url,
            archive_url=url,
            proxy_used=proxy_url is not None,
            allow_fake_ip=allow_fake_ip,
            authenticode_verified=require_windows_authenticode,
        )
        (unpacked / PROVENANCE_FILENAME).write_text(
            json.dumps(provenance_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        # Move only our new staging directory; never replace an existing runtime.
        if destination.exists():
            raise RuntimeError(
                "Runtime appeared during provisioning; refusing overwrite"
            )
        if (
            not unpacked.resolve().is_relative_to(stage.resolve())
            or destination.resolve().parent != root.resolve()
        ):
            raise ValueError("Runtime move would leave its validated directory")
        unpacked.rename(destination)
    print(f"AN runtime ready: {executable}")
    return 0


install_browser = main
