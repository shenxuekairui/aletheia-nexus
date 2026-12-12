"""Optional, offline-safe, non-blocking GitHub Releases version check."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from aletheia_nexus import __version__

DEFAULT_RELEASE_API_URL = (
    "https://api.github.com/repos/shenxuekairui/aletheia-nexus/releases/latest"
)
DEFAULT_RELEASES_PAGE_URL = "https://github.com/shenxuekairui/aletheia-nexus/releases"
_ALLOWED_RELEASE_HOSTS = frozenset({"api.github.com"})
_ALLOWED_HTML_HOSTS = frozenset({"github.com"})
_MAX_RELEASE_JSON_BYTES = 512 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_HOST_SUFFIXES = (".localhost", ".local")
_AMBIGUOUS_NUMERIC_HOST = re.compile(
    r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$",
    re.IGNORECASE,
)
_SEMVER_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:(?P<pre>(?:\.dev\d+|[-+.][0-9A-Za-z.-]+)))?$"
)


def _check_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        _check_public_ip(ip_obj.ipv4_mapped)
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


def validate_release_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = _ALLOWED_RELEASE_HOSTS,
    resolve_dns: bool = True,
) -> str:
    """Validate an HTTPS release endpoint with SSRF and host-allowlist checks."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Release URL must be a non-empty string")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        raise ValueError("Release check URL must use https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Embedded credentials are not permitted in release URL")
    if parts.fragment:
        raise ValueError("Fragments are not permitted in release URL")
    hostname = parts.hostname
    if not hostname:
        raise ValueError("Release URL must include a host")
    try:
        port = parts.port or 443
    except ValueError as exc:
        raise ValueError("Release URL contains an invalid port") from exc

    lowered = hostname.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(_LOCAL_HOST_SUFFIXES):
        raise ValueError(f"Refusing local hostname: {hostname}")
    if allowed_hosts and lowered not in allowed_hosts:
        raise ValueError(f"Untrusted release host: {hostname}")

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
        _check_public_ip(literal)
        return normalized

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(lowered, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve release host: {hostname}") from exc
        addresses = {
            item[4][0].split("%", 1)[0]
            for item in infos
            if item[4] and isinstance(item[4][0], str)
        }
        if not addresses:
            raise ValueError(f"Release host resolved to no addresses: {hostname}")
        for address in addresses:
            _check_public_ip(ipaddress.ip_address(address))

    return normalized


def parse_release_version(raw: str) -> tuple[int, int, int, bool] | None:
    """Parse a semantic version like '0.9.0' or 'v0.9.1' -> (maj, min, pat, is_pre)."""
    cleaned = str(raw or "").strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if not match:
        return None
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        bool(match.group("pre")),
    )


def is_newer_version(current: str, candidate: str) -> bool:
    """Return True only when candidate is strictly newer and stable (non-prerelease)."""
    cur = parse_release_version(current)
    cand = parse_release_version(candidate)
    if cur is None or cand is None:
        return False
    if cand[3]:
        return False
    cur_core = cur[:3]
    cand_core = cand[:3]
    if cand_core != cur_core:
        return cand_core > cur_core
    return cur[3] and not cand[3]


def _safe_html_release_url(raw_url: Any) -> str:
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            return validate_release_url(
                raw_url, allowed_hosts=_ALLOWED_HTML_HOSTS, resolve_dns=False
            )
        except ValueError:
            pass
    return DEFAULT_RELEASES_PAGE_URL


def check_latest_release(
    *,
    current_version: str = __version__,
    api_url: str = DEFAULT_RELEASE_API_URL,
    timeout_seconds: float = 4.0,
    transport: httpx.BaseTransport | None = None,
    resolve_dns: bool | None = None,
) -> dict[str, Any]:
    """Fail-safe, telemetry-free check against GitHub Releases latest endpoint."""
    do_dns = (transport is None) if resolve_dns is None else bool(resolve_dns)
    base_result: dict[str, Any] = {
        "status": "error",
        "current_version": str(current_version),
        "latest_version": None,
        "update_available": False,
        "release_url": DEFAULT_RELEASES_PAGE_URL,
        "message": "无法检查版本更新，已保留本地离线状态。",
    }
    try:
        current_url = validate_release_url(
            api_url,
            allowed_hosts=_ALLOWED_RELEASE_HOSTS,
            resolve_dns=do_dns,
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"aletheia-nexus/{current_version}",
        }
        client_kwargs: dict[str, Any] = {
            "timeout": timeout_seconds,
            "follow_redirects": False,
            "trust_env": True,
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        payload: dict[str, Any] | None = None
        with httpx.Client(**client_kwargs) as client:
            for _ in range(_MAX_REDIRECTS + 1):
                response = client.get(current_url, headers=headers)
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Redirect missing location header")
                    next_url = urljoin(current_url, location)
                    current_url = validate_release_url(
                        next_url,
                        allowed_hosts=_ALLOWED_RELEASE_HOSTS,
                        resolve_dns=do_dns,
                    )
                    continue
                response.raise_for_status()
                raw_bytes = response.content
                if len(raw_bytes) > _MAX_RELEASE_JSON_BYTES:
                    raise ValueError("Release metadata response exceeded size limit")
                decoded = json.loads(raw_bytes.decode("utf-8"))
                if not isinstance(decoded, dict):
                    raise ValueError("Release metadata must be a JSON object")
                payload = decoded
                break
            else:
                raise ValueError("Too many redirects during release check")
    except (httpx.HTTPError, OSError, ValueError, UnicodeDecodeError) as exc:
        base_result["error"] = type(exc).__name__
        return base_result

    assert payload is not None
    if payload.get("draft") or payload.get("prerelease"):
        return {
            "status": "up_to_date",
            "current_version": str(current_version),
            "latest_version": None,
            "update_available": False,
            "release_url": DEFAULT_RELEASES_PAGE_URL,
            "message": "当前已是最新稳定版本。",
        }

    tag = str(payload.get("tag_name") or "").strip()
    latest_clean = tag.lstrip("v") if tag else None
    release_url = _safe_html_release_url(payload.get("html_url"))
    update_available = bool(
        latest_clean and is_newer_version(str(current_version), tag)
    )
    if update_available:
        message = f"发现新版本 {tag}（当前 {current_version}），可在 GitHub Releases 查看并下载升级。"
        status = "update_available"
    elif latest_clean:
        message = f"当前版本 {current_version} 已是最新（远端最新 {tag}）。"
        status = "up_to_date"
    else:
        message = "未读取到有效的远端版本号。"
        status = "error"

    return {
        "status": status,
        "current_version": str(current_version),
        "latest_version": latest_clean,
        "tag_name": tag or None,
        "update_available": update_available,
        "release_url": release_url,
        "message": message,
    }


def start_non_blocking_release_check(
    on_result: Callable[[dict[str, Any]], None],
    *,
    current_version: str = __version__,
    api_url: str = DEFAULT_RELEASE_API_URL,
    timeout_seconds: float = 4.0,
    transport: httpx.BaseTransport | None = None,
) -> threading.Thread:
    """Run release check on a daemon thread so startup/UI never blocks."""

    def _worker() -> None:
        result = check_latest_release(
            current_version=current_version,
            api_url=api_url,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )
        try:
            on_result(result)
        except Exception:
            pass

    thread = threading.Thread(
        target=_worker,
        name="an-release-check",
        daemon=True,
    )
    thread.start()
    return thread
