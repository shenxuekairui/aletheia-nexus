import ipaddress
import socket
from urllib.parse import urlsplit

from aletheia_nexus.acquire.discovery.urls import normalize_candidate_url
from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionNetworkError,
    AcquisitionUnsafeUrlError,
)

_LOCAL_HOST_SUFFIXES = (".localhost", ".local")
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_FAKE_IPV6_NETWORK = ipaddress.ip_network("2001:2::/48")
_FAKE_IP_NETWORKS = (_FAKE_IP_NETWORK, _FAKE_IPV6_NETWORK)


def _reject_local_hostname(hostname: str) -> None:
    lowered = hostname.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(_LOCAL_HOST_SUFFIXES):
        raise AcquisitionUnsafeUrlError(f"Refusing local hostname: {hostname}")


def _validate_public_ip(
    address: str,
    *,
    scheme: str = "https",
    allow_fake_ip: bool = False,
) -> None:
    ip = ipaddress.ip_address(address)
    is_allowed_fake_ip = (
        allow_fake_ip
        and scheme == "https"
        and any(ip.version == net.version and ip in net for net in _FAKE_IP_NETWORKS)
    )
    if not ip.is_global and not is_allowed_fake_ip:
        raise AcquisitionUnsafeUrlError(
            f"Refusing non-public network address: {address}"
        )


def validate_safe_url(url: str, *, allow_fake_ip: bool = False) -> str:
    """Normalize a candidate URL and reject obvious local-network targets.

    Acquisition follows external provider URLs, so each initial request and
    redirect target is checked before network access. DNS results are also
    inspected so a public-looking hostname cannot silently resolve to loopback,
    private, link-local, multicast, reserved, or otherwise non-global space.
    When ``allow_fake_ip`` is enabled, only HTTPS URLs targeting or resolving to
    198.18.0.0/15 or 2001:2::/48 (RFC 2544 / RFC 5180 / proxy TUN fake-IP space)
    are additionally permitted.
    """

    if not isinstance(allow_fake_ip, bool):
        raise TypeError("allow_fake_ip must be a bool")

    try:
        normalized = normalize_candidate_url(url)
    except (TypeError, ValueError) as exc:
        raise AcquisitionUnsafeUrlError(str(exc)) from exc

    parts = urlsplit(normalized)
    scheme = parts.scheme.lower()
    hostname = parts.hostname
    if hostname is None:
        raise AcquisitionUnsafeUrlError("Candidate URL does not contain a host")

    _reject_local_hostname(hostname)

    try:
        _validate_public_ip(hostname, scheme=scheme, allow_fake_ip=allow_fake_ip)
        return normalized
    except ValueError:
        pass

    port = parts.port or (443 if parts.scheme == "https" else 80)

    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(
                hostname,
                port,
                type=socket.SOCK_STREAM,
            )
        }
    except socket.gaierror as exc:
        raise AcquisitionNetworkError(f"Could not resolve host: {hostname}") from exc

    if not addresses:
        raise AcquisitionNetworkError(f"Host resolved to no addresses: {hostname}")

    for address in addresses:
        _validate_public_ip(address, scheme=scheme, allow_fake_ip=allow_fake_ip)

    return normalized
