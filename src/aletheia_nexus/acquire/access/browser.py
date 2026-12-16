import asyncio
import json
import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from threading import get_ident
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from aletheia_nexus.acquire.access.base_provider import BaseBrowserProvider
from aletheia_nexus.acquire.access.browser_engine.connection import (
    connection_failure_diagnostic,
)
from aletheia_nexus.acquire.access.browser_engine.downloads import (
    capture_inline_pdf_from_network,
)
from aletheia_nexus.acquire.access.browser_engine.launcher import (
    NormalBrowserError,
    ProfileLease,
    normal_browser_endpoint,
)
from aletheia_nexus.acquire.access.browser_engine.observation import bounded_read
from aletheia_nexus.acquire.access.browser_engine.runtime import (
    affected_download_version,
    fixed_installed_browser,
    fixed_portable_browser,
    resolve_managed_browser_launch,
    safe_installed_browser,
)
from aletheia_nexus.acquire.access.browser_engine.viewer import is_pdf_document_url
from aletheia_nexus.acquire.access.browser_route import (
    _report_for_page,
    attempt_browser_route,
)
from aletheia_nexus.acquire.access.cnki_runtime import CNKI_RATE_LIMITED
from aletheia_nexus.acquire.access.models import (
    BrowserAccessAttempt,
    BrowserAccessConfig,
    BrowserAttemptStatus,
    BrowserRecoveryResult,
    ChallengeKind,
)
from aletheia_nexus.acquire.access.publisher_adapters import adapter_for_url
from aletheia_nexus.acquire.access.security import (
    redact_url_for_record,
    validate_browser_network_url,
)
from aletheia_nexus.acquire.discovery.hosts import refine_host_type
from aletheia_nexus.acquire.discovery.models import CandidateUrlType, FullTextCandidate
from aletheia_nexus.acquire.fulltext.models import AcquisitionResult, AcquisitionStatus
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.models import PaperMetadata

_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOGGER = logging.getLogger(__name__)
_ATTACHED_TITLE_BUDGET = 3.0
_ATTACHED_TITLE_READ_TIMEOUT = 0.5
_PROFILE_LOCK_MARKERS = (
    "lockfile",
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
)


class BrowserCapabilityUnavailable(RuntimeError):
    """Raised when the optional browser capability cannot be started."""

    def __init__(self, *args, diagnostic=None):
        super().__init__(*args)
        self.diagnostic = deepcopy(diagnostic)


def _profile_appears_locked(profile_dir: Path) -> bool:
    """Return whether Chromium left a known single-process profile marker."""

    return any((profile_dir / marker).exists() for marker in _PROFILE_LOCK_MARKERS)


@dataclass(slots=True)
class _CapturedBrowserResponse:
    """Stable PDF response bytes captured while the real browser target is alive."""

    url: str
    status: int
    headers: dict[str, str]
    _body: bytes

    def body(self) -> bytes:
        return self._body


def _validate_config(config: BrowserAccessConfig) -> None:
    if not isinstance(config, BrowserAccessConfig):
        raise TypeError("config must be a BrowserAccessConfig")
    if config.launch_mode not in ("auto", "normal", "managed"):
        raise ValueError("launch_mode must be auto, normal or managed")
    if config.headless and config.launch_mode == "normal":
        raise ValueError(
            "normal launch requires a visible browser; use auto or managed"
        )
    if not isinstance(config.profile_name, str):
        raise TypeError("profile_name must be a string")
    if not _PROFILE_RE.fullmatch(config.profile_name) or config.profile_name in {
        ".",
        "..",
    }:
        raise ValueError(
            "profile_name must be 1-64 safe characters and may not be '.' or '..'"
        )
    for name in (
        "headless",
        "interactive",
        "wait_for_interaction",
        "keep_unverified",
        "cdp_resume_existing_page",
        "cnki_refresh_retry",
        "cnki_enabled",
        "cnki_search_all_titles",
        "direct_connection",
        "allow_fake_ip",
        "cnki_context_request",
        "cnki_keep_unverified",
    ):
        if not isinstance(getattr(config, name), bool):
            raise TypeError(f"{name} must be a bool")
    if config.use_system_proxy is not None and not isinstance(
        config.use_system_proxy, bool
    ):
        raise TypeError("use_system_proxy must be a bool or None")
    if config.channel is not None:
        if not isinstance(config.channel, str):
            raise TypeError("channel must be a string or None")
        if not config.channel.strip():
            raise ValueError("channel must not be blank")
    if config.direct_connection and config.use_system_proxy:
        raise ValueError("direct_connection cannot be combined with use_system_proxy")
    if config.executable_path is not None:
        if not isinstance(config.executable_path, (str, Path)):
            raise TypeError("executable_path must be a path or None")
        if not str(config.executable_path).strip():
            raise ValueError("executable_path must not be blank")
        if config.channel is not None or config.cdp_endpoint is not None:
            raise ValueError("executable_path cannot be combined with channel or CDP")
    if config.cdp_endpoint is not None:
        if not isinstance(config.cdp_endpoint, str):
            raise TypeError("cdp_endpoint must be a string or None")
        endpoint = config.cdp_endpoint.strip()
        if not endpoint:
            raise ValueError("cdp_endpoint must not be blank")
        parsed = urlsplit(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("cdp_endpoint must use http or https")
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("cdp_endpoint must point to a loopback browser endpoint")
        if parsed.username or parsed.password:
            raise ValueError("cdp_endpoint must not contain credentials")
    if config.interaction_callback is not None and not callable(
        config.interaction_callback
    ):
        raise TypeError("interaction_callback must be callable or None")
    if config.interaction_poll_callback is not None and not callable(
        config.interaction_poll_callback
    ):
        raise TypeError("interaction_poll_callback must be callable or None")
    if config.headless and config.interactive:
        raise ValueError("headless browser mode cannot use interactive human handoff")
    for name in (
        "navigation_timeout",
        "request_timeout",
        "poll_interval",
    ):
        value = getattr(config, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{name} must be a positive number")
    for name in ("auto_challenge_grace", "interaction_timeout"):
        value = getattr(config, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"{name} must be a non-negative number")
    interval = config.cnki_paper_interval
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or not math.isfinite(interval)
        or interval < 0
    ):
        raise ValueError("cnki_paper_interval must be a finite non-negative number")
    for name in ("max_source_routes", "max_pdf_candidates", "cnki_max_results"):
        value = getattr(config, name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    if (
        not isinstance(config.max_request_redirects, int)
        or isinstance(config.max_request_redirects, bool)
        or config.max_request_redirects < 0
    ):
        raise ValueError("max_request_redirects must be a non-negative integer")
    if (
        not isinstance(config.max_bytes, int)
        or isinstance(config.max_bytes, bool)
        or config.max_bytes < 1
    ):
        raise ValueError("max_bytes must be a positive integer")


def browser_profile_dir(config: BrowserAccessConfig) -> Path:
    """Return the dedicated persistent browser profile directory."""

    _validate_config(config)
    root = (
        Path(config.profile_root).expanduser()
        if config.profile_root is not None
        else Path.home() / ".aletheia-nexus" / "browser-profiles"
    )
    return root / config.profile_name


_SAFE_INTERNAL_SCHEMES = (
    "about:",
    "blob:",
    "data:",
    "chrome-extension:",
    "chrome://resources/",
    "chrome://pdf/",
    "chrome://theme/",
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SSO_BOUNCE_HOSTS = frozenset({"id.elsevier.com"})
_SSO_BOUNCE_PATH_RE = re.compile(
    r"/(?:as/authorization\.oauth2|shibboleth\.sso|idp/profile|wayf|oauth2/authorize|saml2)(?:/|$)",
    re.IGNORECASE,
)


def is_secondary_sso_bounce_url(url: str) -> bool:
    """Identify secondary institutional OAuth/SSO/WAYF bounce targets."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    host = (parts.hostname or "").casefold()
    if not host:
        return False
    if host in _SSO_BOUNCE_HOSTS or host.startswith(
        ("wayf.", "idp.", "shibboleth.", "openathens.")
    ):
        return True
    return bool(_SSO_BOUNCE_PATH_RE.search(parts.path or ""))


def _is_cancellation_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
        return True
    return any(
        cls.__name__ in {"TaskCancelled", "AcquisitionCancelledError"}
        for cls in type(exc).__mro__
    )


def _bounded_cdp_call(session, method: str, *args) -> None:
    try:
        if getattr(session, "_impl_obj", None) is not None:
            bounded_read(session, method, *args, timeout=0.5)
        else:
            getattr(session, method)(*args)
    except BaseException as exc:
        if _is_cancellation_error(exc):
            raise
        if isinstance(exc, (TimeoutError, OSError, EOFError, AttributeError)):
            return
        if type(exc).__name__ in {"TargetClosedError", "Error", "TimeoutError"} or any(
            cls.__module__.startswith("playwright") and cls.__name__ == "Error"
            for cls in type(exc).__mro__
        ):
            return
        if isinstance(exc, RuntimeError):
            return
        raise


def _is_allowed_browser_url(request_url: str, *, allow_fake_ip: bool = False) -> bool:
    lowered = request_url.lower()
    if lowered.startswith("ws://"):
        target_url = "http://" + request_url[5:]
    elif lowered.startswith("wss://"):
        target_url = "https://" + request_url[6:]
    elif lowered.startswith(("http://", "https://")):
        target_url = request_url
    else:
        return lowered.startswith(_SAFE_INTERNAL_SCHEMES)
    try:
        if allow_fake_ip:
            validate_browser_network_url(target_url, allow_fake_ip=True)
        else:
            validate_browser_network_url(target_url)
    except (TypeError, ValueError):
        return False
    return True


def _extract_pdf_response_headers(response) -> dict[str, str] | None:
    raw_status = getattr(response, "status", None)
    if raw_status is not None:
        status_code = int(raw_status)
        if status_code < 200 or status_code >= 300:
            return None
    headers = dict(response.headers)
    lowered_headers = {str(k).lower(): str(v) for k, v in headers.items()}
    if lowered_headers.get("cf-mitigated"):
        return None
    content_type = (lowered_headers.get("content-type") or "").lower()
    disposition = (lowered_headers.get("content-disposition") or "").lower()
    path = urlsplit(str(response.url)).path.lower()
    if not (
        "application/pdf" in content_type
        or ".pdf" in disposition
        or path.endswith(".pdf")
        or "/pdfdirect/" in path
        or "/doi/pdf/" in path
    ):
        return None
    return headers


def _route_request_page(request):
    try:
        frame = request.frame
    except Exception:
        return None
    if frame is None:
        return None
    try:
        return frame.page
    except Exception:
        return None


def _allow_route(route) -> None:
    fallback = getattr(route, "fallback", None)
    if callable(fallback):
        fallback()
    else:
        route.continue_()


def _install_context_request_guard(
    context,
    *,
    allow_fake_ip: bool = False,
    is_controlled_request=None,
    max_redirects: int = 10,
    page_fetch_sessions: dict[int, object] | None = None,
    is_browser_fetch_enabled=None,
    _guard_holder: list | None = None,
) -> list[str]:
    """Protect controlled pages/popups in the context from local-network URLs."""

    blocked: list[str] = []
    if not hasattr(context, "route"):
        return blocked

    preexisting_pages = (
        {id(page) for page in (getattr(context, "pages", ()) or ())}
        if is_controlled_request is None
        else set()
    )

    def _record_blocked(url: str) -> None:
        safe_url = redact_url_for_record(url) or ""
        if safe_url not in blocked:
            blocked.append(safe_url)

    def guard(route) -> None:
        request = route.request
        pg_before = _route_request_page(request)
        was_fetch_armed = (
            page_fetch_sessions is not None
            and pg_before is not None
            and id(pg_before) in page_fetch_sessions
        )
        if is_controlled_request is not None:
            controlled = bool(is_controlled_request(request))
        else:
            try:
                frame = request.frame
            except AttributeError:
                controlled = True
            except Exception:
                controlled = True
            else:
                try:
                    pg = frame.page if frame is not None else None
                except Exception:
                    pg = None
                controlled = pg is None or id(pg) not in preexisting_pages

        if not controlled:
            _allow_route(route)
            return

        request_url = str(request.url)
        if not _is_allowed_browser_url(request_url, allow_fake_ip=allow_fake_ip):
            _record_blocked(request_url)
            route.abort("blockedbyclient")
            return

        browser_fetch_active = bool(
            callable(is_browser_fetch_enabled) and is_browser_fetch_enabled()
        )
        if (
            is_controlled_request is not None
            and not browser_fetch_active
            and page_fetch_sessions is not None
            and not was_fetch_armed
            and request_url.lower().startswith(("http://", "https://"))
            and callable(getattr(route, "fetch", None))
            and callable(getattr(route, "fulfill", None))
            and callable(getattr(request, "is_navigation_request", None))
            and request.is_navigation_request()
        ):
            cur = request_url
            method = str(getattr(request, "method", "GET") or "GET").upper()
            redirect_limit = max(0, int(max_redirects))
            hops = 0
            while True:
                resp = None
                try:
                    fetch_kwargs = {"url": cur, "max_redirects": 0}
                    if hops > 0 and method != "GET":
                        fetch_kwargs["method"] = method
                    resp = route.fetch(**fetch_kwargs)
                except Exception:
                    if resp is not None:
                        try:
                            resp.dispose()
                        except Exception:
                            pass
                    route.abort("blockedbyclient")
                    return
                try:
                    status = int(resp.status)
                    headers = getattr(resp, "headers", None)
                    loc = headers.get("location") if headers else None
                    if status in _REDIRECT_STATUSES and loc:
                        next_url = urljoin(cur, str(loc))
                        try:
                            resp.dispose()
                        except Exception:
                            pass
                        resp = None
                        if not _is_allowed_browser_url(
                            next_url, allow_fake_ip=allow_fake_ip
                        ):
                            _record_blocked(next_url)
                            route.abort("blockedbyclient")
                            return
                        if hops >= redirect_limit:
                            route.abort("blockedbyclient")
                            return
                        if status == 303 or (status in {301, 302} and method == "POST"):
                            method = "GET"
                        cur = next_url
                        hops += 1
                        continue
                    route.fulfill(response=resp)
                    return
                finally:
                    if resp is not None:
                        try:
                            resp.dispose()
                        except Exception:
                            pass

        _allow_route(route)

    if _guard_holder is not None:
        _guard_holder.append(guard)
    context.route("**/*", guard)
    return blocked


def _install_context_event_capture(
    context,
    *,
    pdf_responses: list[Any],
    downloads: list[object],
    snapshot_pdf_responses: bool = False,
    max_bytes: int | None = None,
    is_controlled_page=None,
) -> None:
    """Capture PDF responses and downloads from every controlled page, including popups."""

    if not hasattr(context, "on"):
        return

    def on_response(response, *, finished: bool = False) -> None:
        try:
            if is_controlled_page is not None:
                request = getattr(response, "request", None)
                if request is not None:
                    pg = _route_request_page(request)
                    if pg is not None and not is_controlled_page(pg):
                        return
            headers = _extract_pdf_response_headers(response)
            if headers is None:
                return

            if not snapshot_pdf_responses:
                pdf_responses.append(response)
                return

            content_length = headers.get("content-length")
            if content_length and max_bytes is not None:
                try:
                    if int(content_length) > max_bytes:
                        return
                except ValueError:
                    pass

            # A response event fires when headers arrive. Reading its body here
            # can block the event pump on an unfinished streaming response.
            request = getattr(response, "request", None)
            if (
                not finished
                and request is not None
                and request.timing.get("responseEnd", -1) < 0
            ):
                return
            body = response.body()
            if max_bytes is not None and len(body) > max_bytes:
                return

            pdf_responses.append(
                _CapturedBrowserResponse(
                    url=str(response.url),
                    status=int(response.status),
                    headers=headers,
                    _body=body,
                )
            )
        except Exception:
            return

    def attach_page(page) -> None:
        try:

            def on_page_download(download) -> None:
                if is_controlled_page is None or is_controlled_page(page):
                    downloads.append(download)

            page.on("download", on_page_download)
        except Exception:
            return

    context.on("response", on_response)
    if snapshot_pdf_responses:

        def on_finished(request) -> None:
            try:
                response = request.response()
                if response is not None:
                    on_response(response, finished=True)
            except Exception:
                pass

        context.on("requestfinished", on_finished)
    context.on("page", attach_page)
    for page in getattr(context, "pages", ()):
        attach_page(page)


def _normalized_page_title(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(str(value).casefold().split())


def _attached_page_is_pdf(url: str) -> bool:
    return is_pdf_document_url(url)


def _attached_page_has_expired_signature(url: str) -> bool:
    """Detect an expired AWS-style signed URL without retaining its secrets."""

    try:
        query = parse_qs(urlsplit(url).query)
        raw_date = query.get("X-Amz-Date", [None])[0]
        raw_expires = query.get("X-Amz-Expires", [None])[0]
        if raw_date is None or raw_expires is None:
            return False
        issued_at = datetime.strptime(raw_date, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        )
        expires = float(raw_expires)
        if expires < 0:
            return True
        return datetime.now(timezone.utc) >= issued_at + timedelta(seconds=expires)
    except (TypeError, ValueError, OverflowError):
        return False


def _preferred_document_tokens(preferred_url: str) -> tuple[str, ...]:
    """Return conservative identifier tokens usable for PDF-tab correlation."""

    try:
        suffix = urlsplit(preferred_url).path.rstrip("/").rsplit("/", 1)[-1]
    except ValueError:
        return ()
    compact = re.sub(r"[^a-z0-9]", "", suffix.casefold())
    if not compact:
        return ()
    tokens = [compact]
    # ACS article filenames abbreviate the journal but preserve article codes,
    # e.g. acsnano.5c01551 -> nn5c01551.pdf. The code is specific enough to
    # distinguish an article without guessing a publisher URL.
    tail = re.search(r"\d+[a-z]\d{4,}$", compact)
    if tail is not None and tail.group(0) != compact:
        tokens.append(tail.group(0))
    return tuple(tokens)


_DOI_IN_URL_RE = re.compile(r"10\.\d{4,9}/[^\s?#&\"'<>]+", re.IGNORECASE)
_DOI_TRAILING_SEGMENT_RE = re.compile(
    r"(?:\.(?:pdf|html?|xml)|/(?:e?pdf|full|abstract))+$",
    re.IGNORECASE,
)


def _extract_url_dois(url: str) -> set[str]:
    decoded = unquote(url)
    found: set[str] = set()
    for match in _DOI_IN_URL_RE.findall(decoded):
        cleaned = _DOI_TRAILING_SEGMENT_RE.sub("", match).rstrip(".,;:/)")
        try:
            found.add(normalize_doi(cleaned).casefold())
        except (TypeError, ValueError):
            continue
    return found


def _select_attached_page(
    context,
    *,
    preferred_url: str,
    expected_title: str | None = None,
    minimum_score: int = 300,
    doi: str | None = None,
    candidate_urls: tuple[str, ...] = (),
):
    """Choose the best existing web page from an attached real browser."""

    preferred_document_url = preferred_url.split("#", 1)[0]
    preferred_path = urlsplit(preferred_url).path.lower()
    preferred_is_pdf_route = _attached_page_is_pdf(preferred_url) or (
        "/doi/pdf/" in preferred_path or preferred_path.endswith("/pdf")
    )
    candidate_doc_urls = {preferred_document_url} | {
        item.split("#", 1)[0] for item in candidate_urls if item
    }
    candidate_hosts = {
        urlsplit(item).hostname
        for item in (preferred_url, *candidate_urls)
        if item and urlsplit(item).hostname
    }
    preferred_tokens = _preferred_document_tokens(preferred_url)
    target_doi = normalize_doi(doi).casefold() if doi else None
    pages = list(getattr(context, "pages", ()) or ())
    expected = _normalized_page_title(expected_title)
    candidates: list[tuple[int, int, Any, bool]] = []
    for index, page in enumerate(pages):
        try:
            if page.is_closed():
                continue
            url = str(page.url or "")
        except Exception:
            continue
        if not url.lower().startswith(("http://", "https://")):
            continue
        score = 0
        if url.split("#", 1)[0] in candidate_doc_urls:
            score += 500 if preferred_is_pdf_route else 200
        if target_doi is not None:
            url_dois = _extract_url_dois(url)
            if target_doi in url_dois:
                score += 400
            elif url_dois:
                score -= 700
        try:
            if urlsplit(url).hostname in candidate_hosts:
                score += 100
        except ValueError:
            pass

        pdf_page = _attached_page_is_pdf(url)
        if pdf_page:
            score += 150
            if _attached_page_has_expired_signature(url):
                score -= 700
        if is_secondary_sso_bounce_url(url):
            score -= 800

        compact_url = re.sub(r"[^a-z0-9]", "", url.casefold())
        if any(len(token) >= 6 and token in compact_url for token in preferred_tokens):
            score += 450

        candidates.append((score, index, page, pdf_page))

    title_scores: dict[int, int] = {}
    if expected:
        # Page.title has no public timeout argument. An old native PDF may
        # leave its execution context unresponsive indefinitely. Reuse the
        # existing owning-thread observation deadline, and share one budget
        # across all tabs instead of multiplying a long timeout by tab count.
        # URL scores only prioritize observations; the ranking below retains
        # exactly the original weights and original-index tie rule.
        deadline = time.monotonic() + _ATTACHED_TITLE_BUDGET
        for _score, index, page, pdf_page in sorted(
            candidates, key=lambda item: (item[0], item[1]), reverse=True
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                observed = _normalized_page_title(
                    bounded_read(
                        page,
                        "title",
                        timeout=min(_ATTACHED_TITLE_READ_TIMEOUT, remaining),
                    )
                )
            except Exception:
                observed = ""
            if observed:
                similarity = SequenceMatcher(None, expected, observed).ratio()
                if similarity >= 0.92:
                    title_scores[index] = 300 + (200 if pdf_page else 0)

    # Later pages win exact ties, as before. An unreadable/unobserved title is
    # unknown, not positive identity evidence and not permission to lower the
    # caller's minimum_score.
    ranked = [
        (score + title_scores.get(index, 0), index, page)
        for score, index, page, _pdf in candidates
    ]

    if not ranked:
        return None
    winner = max(ranked, key=lambda item: (item[0], item[1]))
    if winner[0] < minimum_score:
        return None
    return winner[2]


def _source_for_attached_page(
    routes: list[FullTextCandidate],
    *,
    page_url: str,
    allow_fake_ip: bool = False,
) -> FullTextCandidate:
    """Represent the user's current browser tab as the authoritative handoff route."""

    safe_url = (
        validate_browser_network_url(page_url, allow_fake_ip=True)
        if allow_fake_ip
        else validate_browser_network_url(page_url)
    )
    page_host = (urlsplit(safe_url).hostname or "").lower()
    parent = routes[0]
    for route in routes:
        route_host = (urlsplit(route.url).hostname or "").lower()
        if page_host and route_host == page_host:
            parent = route
            break

    url_type = (
        CandidateUrlType.PDF
        if _attached_page_is_pdf(safe_url)
        else CandidateUrlType.LANDING_PAGE
    )
    return replace(
        parent,
        url=safe_url,
        url_type=url_type,
        host_type=refine_host_type(safe_url, parent.host_type),
        source_name="External browser current page",
    )


def _load_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise BrowserCapabilityUnavailable(
            "Browser acquisition requires the optional 'browser' dependency. "
            "Install with: python -m pip install -e '.[browser]'"
        ) from exc
    return sync_playwright


def _normalize_routes(
    *,
    doi: str,
    routes: tuple[FullTextCandidate, ...] | list[FullTextCandidate],
    limit: int,
    allow_fake_ip: bool = False,
) -> tuple[str, list[FullTextCandidate], list[BrowserAccessAttempt]]:
    normalized_doi = normalize_doi(doi)
    normalized_routes: list[FullTextCandidate] = []
    preflight_attempts: list[BrowserAccessAttempt] = []
    seen: set[str] = set()

    for route in routes:
        if not isinstance(route, FullTextCandidate):
            raise TypeError("routes must contain FullTextCandidate values")
        if normalize_doi(route.doi) != normalized_doi:
            raise ValueError("all browser routes must belong to the requested DOI")

        raw_key = route.url.strip().split("#", 1)[0]
        if raw_key in seen:
            continue
        if len(seen) >= limit:
            break
        seen.add(raw_key)

        try:
            safe_url = (
                validate_browser_network_url(route.url, allow_fake_ip=True)
                if allow_fake_ip
                else validate_browser_network_url(route.url)
            )
            article_url = adapter_for_url(safe_url).article_route(urlsplit(safe_url))
            if article_url is not None:
                safe_url = (
                    validate_browser_network_url(article_url, allow_fake_ip=True)
                    if allow_fake_ip
                    else validate_browser_network_url(article_url)
                )
                route = replace(
                    route,
                    source_name="Publisher official article route from observed PII",
                    host_type=refine_host_type(safe_url, route.host_type),
                )
        except (TypeError, ValueError) as exc:
            preflight_attempts.append(
                BrowserAccessAttempt(
                    source_candidate=route,
                    final_url=None,
                    status=BrowserAttemptStatus.UNSAFE_URL,
                    error=type(exc).__name__,
                )
            )
            continue
        route = FullTextCandidate(
            doi=route.doi,
            url=safe_url,
            provenance=route.provenance,
            url_type=route.url_type,
            access_type=route.access_type,
            version=route.version,
            host_type=route.host_type,
            license=route.license,
            source_name=route.source_name,
            is_best=route.is_best,
        )
        normalized_routes.append(route)

    return normalized_doi, normalized_routes, preflight_attempts


def _default_browser_channel() -> str | None:
    selected = fixed_installed_browser() or safe_installed_browser()
    return selected[0] if selected else None


def _require_safe_download_browser(browser) -> None:
    version = getattr(browser, "version", None)
    if isinstance(version, str) and affected_download_version(version):
        raise BrowserCapabilityUnavailable(
            f"Chromium-family browser {version} has the persistent-download "
            "history crash (Chromium issue 556160935). Use Edge/Chrome >=155 "
            "or a fixed Chrome for Testing via executable_path/--executable-path. "
            "AN will not clear your profile or retry a potentially started download."
        )


class BrowserSession:
    """Reusable persistent browser context for one sequential acquisition batch.

    The session starts lazily on the first browser recovery. Keeping it alive
    across DOI-level acquisitions preserves session cookies and temporary
    institutional/challenge state that may disappear when a browser closes.
    The object is intentionally sequential; callers should not share one session
    across concurrent acquisition tasks.
    """

    def __init__(self, config: BrowserAccessConfig | None = None) -> None:
        self.config = config or BrowserAccessConfig()
        _validate_config(self.config)
        self._use_system_proxy = self.config.resolved_use_system_proxy
        self.profile_dir = browser_profile_dir(self.config)
        self._manager = None
        self._event_thread_id: int | None = None
        self._context = None
        self._attached_browser = None
        self._attached_external = False
        self._normal_lease: ProfileLease | None = None
        self._blocked_unsafe_urls: list[str] = []
        self._pdf_responses: list[Any] = []
        self._downloads: list[object] = []
        self._context_closed = False
        self._pending_pages: dict[str, Any] = {}
        self._pending_hosts: dict[str, str | None] = {}
        self._cnki_finished_at: float | None = None
        self._cnki_rate_limit: BrowserAccessAttempt | None = None
        self._connection_failure: tuple[str, dict[str, Any]] | None = None
        self._cdp_relay = None
        self._controlled_pages: set[int] = set()
        self._adopted_pages: set[int] = set()
        self._controlled_page_refs: dict[int, object] = {}
        self._controlled_target_ids: set[str] = set()
        self._controlled_frame_ids: set[str] = set()
        self._pending_popup_tids: set[str] = set()
        self._page_fetch_sessions: dict[int, object] = {}
        self._page_route_handlers: dict[int, tuple[object, object]] = {}
        self._page_network_pdfs: dict[int, deque[tuple[str, str, int | None]]] = {}
        self._popup_guarded_tids: set[str] = set()
        self._popup_guard: Callable[[], None] | None = None
        self._confirmed_article_pages: dict[str, str] = {}
        self._checkpoint_callback = None
        self._browser_target_session = None
        self._browser_fetch_enabled: bool = False
        self._browser_target_handlers: list[tuple[str, object]] = []
        self._context_listeners: list[tuple[str, object]] = []
        self._browser_listeners: list[tuple[str, object]] = []
        self._page_listeners: dict[int, tuple[object, list[tuple[str, object]]]] = {}
        self._guard_handler = None
        self._runtime_selection: dict[str, Any] | None = None

    @property
    def runtime_selection(self) -> dict[str, Any] | None:
        """Selected managed browser runtime and PDF viewer capability metadata."""
        return (
            deepcopy(self._runtime_selection)
            if self._runtime_selection is not None
            else None
        )

    @property
    def connection_recovery(self):
        relay = self._cdp_relay
        if relay is not None and relay.ignored:
            return {
                "code": "browser_internal_empty_target_ignored",
                "ignored_targets": relay.ignored,
                "user_pages_preserved": True,
            }
        return None

    @property
    def connection_diagnostic(self) -> dict | None:
        """Safe connection failure details, without endpoint or target identities."""
        return (
            deepcopy(self._connection_failure[1]) if self._connection_failure else None
        )

    def interaction_ready(self, doi: str) -> bool:
        """True only when this session's retained challenge has visibly cleared."""
        doi = normalize_doi(doi)
        page = self._pending_pages.get(doi)
        try:
            return (
                page is not None
                and not page.is_closed()
                and (_report_for_page(page).kind == ChallengeKind.NONE)
                and urlsplit(page.url).hostname == self._pending_hosts.get(doi)
            )
        except Exception:
            return False

    @property
    def active(self) -> bool:
        return self._context is not None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def confirm_article_page(self, doi: str, url: str) -> None:
        """Record a confirmed official canonical article URL without overwriting on SSO bounces."""
        normalized_doi = normalize_doi(doi)
        if not url or is_secondary_sso_bounce_url(url):
            return
        self._confirmed_article_pages[normalized_doi] = url

    def confirmed_article_url(self, doi: str) -> str | None:
        return self._confirmed_article_pages.get(normalize_doi(doi))

    def pump_events(self, seconds: float = 0.25) -> None:
        """Service browser events during a caller's cooperative human wait.

        Keep request guards and download callbacks responsive on Playwright's
        owning thread. This never starts a browser, navigates, reloads, clicks,
        or decides that authentication has succeeded.
        """
        if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("browser event wait must be finite and nonnegative")
        if self._context is None:
            time.sleep(seconds)
            return
        if self._event_thread_id != get_ident():
            raise RuntimeError("Browser events must be processed on the owning thread")
        pages = [
            page
            for page in (getattr(self._context, "pages", None) or ())
            if not page.is_closed()
        ]
        if not pages:
            time.sleep(seconds)
            return
        try:
            pages[0].wait_for_timeout(seconds * 1000)
        except Exception as exc:
            if type(exc).__name__ == "TargetClosedError" or pages[0].is_closed():
                time.sleep(seconds)
                return
            raise

    def _is_controlled_page(self, page) -> bool:
        if page is None:
            return False
        if not self._attached_external:
            return True
        if id(page) in self._controlled_pages:
            return True
        try:
            opener = page.opener() if callable(getattr(page, "opener", None)) else None
        except Exception:
            opener = None
        if opener is not None and id(opener) in self._controlled_pages:
            self._register_controlled_page(page)
            return True
        return False

    def _is_controlled_request(self, request) -> bool:
        try:
            frame = request.frame
        except AttributeError:
            return True
        except Exception:
            pg = None
        else:
            try:
                pg = frame.page if frame is not None else None
            except Exception:
                pg = None
        if pg is None:
            is_nav = (
                callable(getattr(request, "is_navigation_request", None))
                and request.is_navigation_request()
            )
            return bool(is_nav and self._pending_popup_tids)
        return self._is_controlled_page(pg)

    def register_controlled_page(self, page, *, adopted: bool = False) -> None:
        """Register an AN-owned or AN-adopted page for isolated guard/capture."""
        self._register_controlled_page(page, adopted=adopted)

    def _install_page_request_guard(self, page) -> None:
        if page is None or not callable(getattr(page, "route", None)):
            return
        pid = id(page)
        if pid in self._page_route_handlers:
            return
        allow_fake_ip = bool(self.config.allow_fake_ip)
        max_redirects = max(0, int(self.config.max_request_redirects))
        blocked_urls = self._blocked_unsafe_urls

        def _record_blocked(url: str) -> None:
            safe_url = redact_url_for_record(url) or ""
            if safe_url not in blocked_urls:
                blocked_urls.append(safe_url)

        def guard(route) -> None:
            request = route.request
            request_url = str(request.url)
            if not _is_allowed_browser_url(request_url, allow_fake_ip=allow_fake_ip):
                _record_blocked(request_url)
                route.abort("blockedbyclient")
                return

            was_fetch_armed = pid in self._page_fetch_sessions
            if (
                not was_fetch_armed
                and request_url.lower().startswith(("http://", "https://"))
                and callable(getattr(route, "fetch", None))
                and callable(getattr(route, "fulfill", None))
                and callable(getattr(request, "is_navigation_request", None))
                and request.is_navigation_request()
            ):
                cur = request_url
                method = str(getattr(request, "method", "GET") or "GET").upper()
                hops = 0
                while True:
                    resp = None
                    try:
                        fetch_kwargs = {"url": cur, "max_redirects": 0}
                        if hops > 0 and method != "GET":
                            fetch_kwargs["method"] = method
                        resp = route.fetch(**fetch_kwargs)
                    except Exception:
                        if resp is not None:
                            try:
                                resp.dispose()
                            except Exception:
                                pass
                        route.abort("blockedbyclient")
                        return
                    try:
                        status = int(resp.status)
                        headers = getattr(resp, "headers", None)
                        loc = headers.get("location") if headers else None
                        if status in _REDIRECT_STATUSES and loc:
                            next_url = urljoin(cur, str(loc))
                            try:
                                resp.dispose()
                            except Exception:
                                pass
                            resp = None
                            if not _is_allowed_browser_url(
                                next_url, allow_fake_ip=allow_fake_ip
                            ):
                                _record_blocked(next_url)
                                route.abort("blockedbyclient")
                                return
                            if hops >= max_redirects:
                                route.abort("blockedbyclient")
                                return
                            if status == 303 or (
                                status in {301, 302} and method == "POST"
                            ):
                                method = "GET"
                            cur = next_url
                            hops += 1
                            continue
                        route.fulfill(response=resp)
                        return
                    finally:
                        if resp is not None:
                            try:
                                resp.dispose()
                            except Exception:
                                pass

            _allow_route(route)

        try:
            page.route("**/*", guard)
            self._page_route_handlers[pid] = (page, guard)
        except Exception:
            pass

    def _is_page_or_context_closed(
        self, page=None, *, target_closed: bool = False, browser=None
    ) -> bool:
        if target_closed or self._context_closed:
            return True
        effective_browser = browser if browser is not None else self._attached_browser
        if effective_browser is not None:
            is_connected = getattr(effective_browser, "is_connected", None)
            if callable(is_connected):
                try:
                    if not is_connected():
                        return True
                except Exception:
                    return True
        if page is not None:
            page_is_closed = getattr(page, "is_closed", None)
            if callable(page_is_closed):
                try:
                    if page_is_closed():
                        return True
                except Exception:
                    return True
        return False

    def _register_controlled_page(self, page, *, adopted: bool = False) -> None:
        if page is None:
            return
        if self._is_page_or_context_closed(page):
            self._unregister_controlled_page(page, target_closed=True)
            return
        pid = id(page)
        self._controlled_pages.add(pid)
        self._controlled_page_refs[pid] = page
        if adopted:
            self._adopted_pages.add(pid)
        if pid not in self._page_listeners and callable(getattr(page, "on", None)):
            listeners: list[tuple[str, object]] = []
            max_bytes = self.config.max_bytes
            pdf_responses = self._pdf_responses
            downloads = self._downloads

            def on_popup(popup) -> None:
                self._register_controlled_page(popup)

            def on_close(*_) -> None:
                self._unregister_controlled_page(page, target_closed=True)

            def on_page_download(download) -> None:
                if self._is_controlled_page(page):
                    downloads.append(download)

            def on_page_response(response, *, finished: bool = False) -> None:
                try:
                    headers = _extract_pdf_response_headers(response)
                    if headers is None:
                        return
                    content_length = next(
                        (
                            v
                            for k, v in headers.items()
                            if str(k).lower() == "content-length"
                        ),
                        None,
                    )
                    if content_length and max_bytes is not None:
                        try:
                            if int(content_length) > max_bytes:
                                return
                        except ValueError:
                            pass
                    request = getattr(response, "request", None)
                    if (
                        not finished
                        and request is not None
                        and request.timing.get("responseEnd", -1) < 0
                    ):
                        return
                    body = response.body()
                    if max_bytes is not None and len(body) > max_bytes:
                        return
                    pdf_responses.append(
                        _CapturedBrowserResponse(
                            url=str(response.url),
                            status=int(response.status),
                            headers=headers,
                            _body=body,
                        )
                    )
                except Exception:
                    return

            def on_page_finished(request) -> None:
                try:
                    response = request.response()
                    if response is not None:
                        on_page_response(response, finished=True)
                except Exception:
                    pass

            try:
                page.on("popup", on_popup)
                listeners.append(("popup", on_popup))
                page.on("close", on_close)
                listeners.append(("close", on_close))
                if self._attached_external:
                    page.on("download", on_page_download)
                    listeners.append(("download", on_page_download))
                    page.on("response", on_page_response)
                    listeners.append(("response", on_page_response))
                    page.on("requestfinished", on_page_finished)
                    listeners.append(("requestfinished", on_page_finished))
                self._page_listeners[pid] = (page, listeners)
            except Exception:
                pass

        context = self._context
        if (
            self._attached_external
            and context is not None
            and pid not in self._page_fetch_sessions
            and callable(getattr(context, "new_cdp_session", None))
        ):
            fetch_session = None
            try:
                fetch_session = context.new_cdp_session(page)
                tid = None
                try:
                    info = fetch_session.send("Target.getTargetInfo").get(
                        "targetInfo", {}
                    )
                    tid = info.get("targetId")
                    if isinstance(tid, str) and tid:
                        self._controlled_target_ids.add(tid)
                        self._controlled_frame_ids.add(tid)
                        self._pending_popup_tids.discard(tid)
                except Exception:
                    pass

                allow_fake_ip = bool(self.config.allow_fake_ip)
                blocked_urls = self._blocked_unsafe_urls

                def on_request_paused(event) -> None:
                    request_id = event.get("requestId")
                    if not request_id:
                        return
                    req = event.get("request") or {}
                    req_url = str(req.get("url") or "")
                    if _is_allowed_browser_url(req_url, allow_fake_ip=allow_fake_ip):
                        try:
                            fetch_session.send(
                                "Fetch.continueRequest", {"requestId": request_id}
                            )
                        except Exception:
                            pass
                    else:
                        safe_url = redact_url_for_record(req_url) or ""
                        if safe_url not in blocked_urls:
                            blocked_urls.append(safe_url)
                        try:
                            fetch_session.send(
                                "Fetch.failRequest",
                                {
                                    "requestId": request_id,
                                    "errorReason": "BlockedByClient",
                                },
                            )
                        except Exception:
                            pass

                # Skip duplicate Fetch.enable if _ControlledPopupGuard already
                # armed Request interception for this popup target before start.
                if tid not in self._popup_guarded_tids:
                    fetch_session.on("Fetch.requestPaused", on_request_paused)
                    fetch_session.send(
                        "Fetch.enable",
                        {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                    )
                self._page_fetch_sessions[pid] = fetch_session

                def _record_frame_tree(tree_node) -> None:
                    if not isinstance(tree_node, dict):
                        return
                    frame = tree_node.get("frame") or {}
                    fid = frame.get("id")
                    if isinstance(fid, str) and fid:
                        self._controlled_frame_ids.add(fid)
                    for child in tree_node.get("childFrames") or ():
                        _record_frame_tree(child)

                try:
                    tree = fetch_session.send("Page.getFrameTree")
                    _record_frame_tree(tree.get("frameTree"))
                except Exception:
                    pass

                try:

                    def on_frame_attached(event) -> None:
                        fid = event.get("frameId")
                        if isinstance(fid, str) and fid:
                            self._controlled_frame_ids.add(fid)

                    def on_frame_navigated(event) -> None:
                        fid = (event.get("frame") or {}).get("id")
                        if isinstance(fid, str) and fid:
                            self._controlled_frame_ids.add(fid)

                    fetch_session.on("Page.frameAttached", on_frame_attached)
                    fetch_session.on("Page.frameNavigated", on_frame_navigated)
                    fetch_session.send("Page.enable")
                except Exception:
                    pass

                if not adopted:
                    # With connect_over_cdp(..., no_defaults=True), Playwright skips
                    # default focus emulation; background targets need it for click/rAF.
                    try:
                        fetch_session.send(
                            "Emulation.setFocusEmulationEnabled", {"enabled": True}
                        )
                    except Exception:
                        pass

                def _set_focus_emulation(enabled: bool) -> None:
                    fetch_session.send(
                        "Emulation.setFocusEmulationEnabled",
                        {"enabled": bool(enabled)},
                    )

                try:
                    page._an_set_focus_emulation = _set_focus_emulation
                except Exception:
                    pass

                # Track per-owned-page Network PDF responses for normal-mode
                # inline PDF recovery without touching Browser.setDownloadBehavior.
                network_pdfs: deque[tuple[str, str, int | None]] = deque(maxlen=16)
                self._page_network_pdfs[pid] = network_pdfs
                try:

                    def on_network_response(event) -> None:
                        resp = event.get("response") or {}
                        mime = (
                            str(resp.get("mimeType") or "")
                            .split(";", 1)[0]
                            .strip()
                            .casefold()
                        )
                        if mime not in {"application/pdf", "application/x-pdf"}:
                            return
                        status_code = int(resp.get("status") or 0)
                        if status_code < 200 or status_code >= 300:
                            return
                        req_id = event.get("requestId")
                        resp_url = str(resp.get("url") or "")
                        if not req_id or not resp_url:
                            return
                        headers_map = resp.get("headers") or {}
                        declared = None
                        for k, v in headers_map.items():
                            if str(k).casefold() == "content-length":
                                try:
                                    declared = int(v)
                                except (TypeError, ValueError):
                                    declared = None
                                break
                        network_pdfs.append((str(req_id), resp_url, declared))

                    fetch_session.on("Network.responseReceived", on_network_response)
                    fetch_session.send("Network.enable")

                    def _capture_inline_pdf(*, output_dir, max_bytes):
                        for req_id, resp_url, declared in reversed(list(network_pdfs)):
                            if declared is not None and declared > max_bytes:
                                raise ValueError(
                                    "Inline PDF response exceeds max_bytes"
                                )
                            try:
                                result = capture_inline_pdf_from_network(
                                    fetch_session,
                                    req_id,
                                    resp_url,
                                    output_dir,
                                    max_bytes=max_bytes,
                                    declared_bytes=declared,
                                )
                            except ValueError:
                                raise
                            except Exception:
                                continue
                            if result is not None:
                                return result
                        return None

                    try:
                        page._an_capture_inline_pdf = _capture_inline_pdf
                    except Exception:
                        pass
                except Exception:
                    pass

                self._page_fetch_sessions[pid] = fetch_session
            except Exception:
                self._page_fetch_sessions.pop(pid, None)
                self._page_network_pdfs.pop(pid, None)
                if hasattr(page, "_an_set_focus_emulation"):
                    try:
                        delattr(page, "_an_set_focus_emulation")
                    except Exception:
                        pass
                if fetch_session is not None:
                    _bounded_cdp_call(fetch_session, "detach")

        if self._attached_external and pid not in self._page_fetch_sessions:
            self._install_page_request_guard(page)

    def _unregister_controlled_page(self, page, *, target_closed: bool = False) -> None:
        if page is None:
            return
        pid = id(page)
        is_closed = self._is_page_or_context_closed(page, target_closed=target_closed)
        self._controlled_pages.discard(pid)
        self._adopted_pages.discard(pid)
        self._controlled_page_refs.pop(pid, None)
        self._page_network_pdfs.pop(pid, None)
        for attr_name in ("_an_capture_inline_pdf", "_an_set_focus_emulation"):
            if hasattr(page, attr_name):
                try:
                    delattr(page, attr_name)
                except Exception:
                    pass
        route_entry = self._page_route_handlers.pop(pid, None)
        if route_entry is not None and not is_closed:
            target_page, guard = route_entry
            unroute = getattr(target_page, "unroute", None)
            if callable(unroute):
                try:
                    unroute("**/*", guard)
                except Exception:
                    pass
        entry = self._page_listeners.pop(pid, None)
        if entry is not None:
            target_page, listeners = entry
            remove = getattr(target_page, "remove_listener", None)
            if callable(remove):
                ordered_listeners = sorted(
                    listeners, key=lambda item: 0 if item[0] == "close" else 1
                )
                for event_name, callback in ordered_listeners:
                    try:
                        remove(event_name, callback)
                    except Exception:
                        pass
        fetch_session = self._page_fetch_sessions.pop(pid, None)
        if fetch_session is not None and not is_closed:
            _bounded_cdp_call(fetch_session, "send", "Fetch.disable")
            _bounded_cdp_call(fetch_session, "send", "Network.disable")
            _bounded_cdp_call(fetch_session, "detach")

    def _setup_external_target_tracking(
        self, browser, context, *, endpoint: str | None = None
    ) -> None:
        # Never install browser-wide Fetch.enable or global context.route on an
        # external/normal CDP context; only observe popup creation for owned pages.
        if callable(getattr(context, "on", None)):

            def on_page(page) -> None:
                try:
                    opener = (
                        page.opener()
                        if callable(getattr(page, "opener", None))
                        else None
                    )
                except Exception:
                    opener = None
                if opener is not None and id(opener) in self._controlled_pages:
                    self._register_controlled_page(page)

            try:
                context.on("page", on_page)
                self._context_listeners.append(("page", on_page))
            except Exception:
                pass
            try:
                context.on("close", self._on_context_closed)
                self._context_listeners.append(("close", self._on_context_closed))
            except Exception:
                pass

        if browser is not None and callable(getattr(browser, "on", None)):
            try:
                browser.on("disconnected", self._on_context_closed)
                self._browser_listeners.append(
                    ("disconnected", self._on_context_closed)
                )
            except Exception:
                pass

        if endpoint and context is not None:
            try:
                context._an_cdp_endpoint = endpoint
            except Exception:
                pass
        if endpoint:
            self._start_popup_guard(endpoint)

    def _start_popup_guard(self, endpoint: str) -> None:
        from .browser_engine.cdp_relay import _browser_websocket

        try:
            ws_url = (
                endpoint
                if endpoint.startswith(("ws://", "wss://"))
                else _browser_websocket(endpoint)
            )
        except Exception:
            return
        if not ws_url:
            return
        try:
            from websockets.sync.client import connect
        except Exception:
            return

        ready = threading.Event()
        stop = threading.Event()
        allow_fake_ip = bool(self.config.allow_fake_ip)
        blocked_urls = self._blocked_unsafe_urls
        guarded_sessions: dict[str, str] = {}
        ws_holder: list[Any] = []

        def run() -> None:
            seq = 0

            def next_id() -> int:
                nonlocal seq
                seq += 1
                return seq

            try:
                with connect(
                    ws_url,
                    proxy=None,
                    open_timeout=2,
                    close_timeout=0.2,
                    max_size=None,
                    ping_interval=None,
                ) as ws:
                    ws_holder.append(ws)
                    init_id = next_id()
                    ws.send(
                        json.dumps(
                            {
                                "id": init_id,
                                "method": "Target.setAutoAttach",
                                "params": {
                                    "autoAttach": True,
                                    "waitForDebuggerOnStart": True,
                                    "flatten": True,
                                    "filter": [{"type": "page", "exclude": False}],
                                },
                            }
                        )
                    )
                    while not stop.is_set():
                        raw = ws.recv()
                        if not raw:
                            continue
                        msg = json.loads(raw)
                        if msg.get("id") == init_id:
                            ready.set()
                            continue
                        method = msg.get("method")
                        params = msg.get("params") or {}
                        if method == "Target.attachedToTarget":
                            sid = params.get("sessionId")
                            info = params.get("targetInfo") or {}
                            tid = info.get("targetId")
                            opener_id = info.get("openerId")
                            opener_frame = info.get("openerFrameId")
                            waiting = bool(params.get("waitingForDebugger"))
                            if not sid:
                                continue
                            is_owned_popup = (
                                isinstance(tid, str)
                                and bool(tid)
                                and (
                                    opener_id in self._controlled_target_ids
                                    or opener_frame in self._controlled_frame_ids
                                )
                            )
                            if is_owned_popup and isinstance(tid, str):
                                guarded_sessions[sid] = tid
                                self._popup_guarded_tids.add(tid)
                                self._controlled_target_ids.add(tid)
                                self._controlled_frame_ids.add(tid)
                                ws.send(
                                    json.dumps(
                                        {
                                            "id": next_id(),
                                            "sessionId": sid,
                                            "method": "Fetch.enable",
                                            "params": {
                                                "patterns": [
                                                    {
                                                        "urlPattern": "*",
                                                        "requestStage": "Request",
                                                    }
                                                ]
                                            },
                                        }
                                    )
                                )
                                if waiting:
                                    ws.send(
                                        json.dumps(
                                            {
                                                "id": next_id(),
                                                "sessionId": sid,
                                                "method": "Runtime.runIfWaitingForDebugger",
                                            }
                                        )
                                    )
                            else:
                                if waiting:
                                    ws.send(
                                        json.dumps(
                                            {
                                                "id": next_id(),
                                                "sessionId": sid,
                                                "method": "Runtime.runIfWaitingForDebugger",
                                            }
                                        )
                                    )
                                ws.send(
                                    json.dumps(
                                        {
                                            "id": next_id(),
                                            "method": "Target.detachFromTarget",
                                            "params": {"sessionId": sid},
                                        }
                                    )
                                )
                        elif method == "Target.detachedFromTarget":
                            sid = params.get("sessionId")
                            if isinstance(sid, str):
                                tid = guarded_sessions.pop(sid, None)
                                if tid:
                                    self._popup_guarded_tids.discard(tid)
                        elif method == "Fetch.requestPaused":
                            sid = msg.get("sessionId")
                            if sid not in guarded_sessions:
                                continue
                            request_id = params.get("requestId")
                            if not request_id:
                                continue
                            req = params.get("request") or {}
                            req_url = str(req.get("url") or "")
                            if _is_allowed_browser_url(
                                req_url, allow_fake_ip=allow_fake_ip
                            ):
                                ws.send(
                                    json.dumps(
                                        {
                                            "id": next_id(),
                                            "sessionId": sid,
                                            "method": "Fetch.continueRequest",
                                            "params": {"requestId": request_id},
                                        }
                                    )
                                )
                            else:
                                safe_url = redact_url_for_record(req_url) or ""
                                if safe_url not in blocked_urls:
                                    blocked_urls.append(safe_url)
                                ws.send(
                                    json.dumps(
                                        {
                                            "id": next_id(),
                                            "sessionId": sid,
                                            "method": "Fetch.failRequest",
                                            "params": {
                                                "requestId": request_id,
                                                "errorReason": "BlockedByClient",
                                            },
                                        }
                                    )
                                )
            except Exception:
                pass
            finally:
                ready.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        ready.wait(timeout=2.0)

        def close_guard() -> None:
            stop.set()
            for ws in ws_holder:
                try:
                    ws.close()
                except Exception:
                    pass
            thread.join(timeout=1.0)

        self._popup_guard = close_guard

    def _teardown_external_guards(self, context, *, browser=None) -> None:
        effective_browser = browser if browser is not None else self._attached_browser
        context_or_browser_closed = self._is_page_or_context_closed(
            browser=effective_browser
        )
        popup_guard = self._popup_guard
        self._popup_guard = None
        if callable(popup_guard):
            try:
                popup_guard()
            except Exception:
                pass
        self._popup_guarded_tids.clear()
        if context is not None and hasattr(context, "_an_cdp_endpoint"):
            try:
                delattr(context, "_an_cdp_endpoint")
            except Exception:
                pass

        guard_handler = self._guard_handler
        self._guard_handler = None
        if (
            not context_or_browser_closed
            and context is not None
            and guard_handler is not None
            and callable(getattr(context, "unroute", None))
        ):
            try:
                context.unroute("**/*", guard_handler)
            except Exception:
                pass

        tracked_pids = list(
            dict.fromkeys(
                [
                    *self._controlled_page_refs.keys(),
                    *self._page_listeners.keys(),
                    *self._page_route_handlers.keys(),
                    *self._page_fetch_sessions.keys(),
                    *self._controlled_pages,
                ]
            )
        )
        for pid in tracked_pids:
            page = self._controlled_page_refs.get(pid)
            if page is None and pid in self._page_listeners:
                page = self._page_listeners[pid][0]
            if page is None and pid in self._page_route_handlers:
                page = self._page_route_handlers[pid][0]
            if page is not None:
                self._unregister_controlled_page(
                    page,
                    target_closed=self._is_page_or_context_closed(
                        page,
                        target_closed=context_or_browser_closed,
                        browser=effective_browser,
                    ),
                )
            else:
                self._controlled_pages.discard(pid)
                self._adopted_pages.discard(pid)
                self._page_network_pdfs.pop(pid, None)
                fetch_session = self._page_fetch_sessions.pop(pid, None)
                if fetch_session is not None and not context_or_browser_closed:
                    _bounded_cdp_call(fetch_session, "send", "Fetch.disable")
                    _bounded_cdp_call(fetch_session, "send", "Network.disable")
                    _bounded_cdp_call(fetch_session, "detach")

        self._controlled_page_refs.clear()
        self._page_route_handlers.clear()
        self._page_network_pdfs.clear()
        self._page_fetch_sessions.clear()
        self._page_listeners.clear()

        if context is not None and callable(getattr(context, "remove_listener", None)):
            for event_name, callback in list(self._context_listeners):
                try:
                    context.remove_listener(event_name, callback)
                except Exception:
                    pass
        self._context_listeners.clear()

        if effective_browser is not None and callable(
            getattr(effective_browser, "remove_listener", None)
        ):
            for event_name, callback in list(self._browser_listeners):
                try:
                    effective_browser.remove_listener(event_name, callback)
                except Exception:
                    pass
        self._browser_listeners.clear()

        target_session = self._browser_target_session
        self._browser_target_session = None
        browser_fetch_enabled = self._browser_fetch_enabled
        self._browser_fetch_enabled = False
        handlers = list(self._browser_target_handlers)
        self._browser_target_handlers.clear()
        if target_session is not None:
            remove = getattr(target_session, "remove_listener", None)
            if callable(remove):
                for event_name, callback in handlers:
                    try:
                        remove(event_name, callback)
                    except Exception:
                        pass
            if not context_or_browser_closed:
                if browser_fetch_enabled:
                    _bounded_cdp_call(target_session, "send", "Fetch.disable")
                _bounded_cdp_call(
                    target_session,
                    "send",
                    "Target.setDiscoverTargets",
                    {"discover": False},
                )
                _bounded_cdp_call(target_session, "detach")

        self._controlled_pages.clear()
        self._adopted_pages.clear()
        self._controlled_target_ids.clear()
        self._controlled_frame_ids.clear()
        self._pending_popup_tids.clear()

    def new_background_page(self):
        from .browser_engine.pages import BackgroundTabTimeout, new_background_page

        context = self._ensure_started()
        deadline = time.monotonic() + self.config.navigation_timeout
        try:
            page = new_background_page(
                context, timeout=min(5.0, self.config.navigation_timeout)
            )
        except BackgroundTabTimeout:
            # Retry once only when the unused target was positively closed.
            # A failed route or a started download must never be replayed here.
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._context_closed:
                raise
            page = new_background_page(context, timeout=min(5.0, remaining))
        self._register_controlled_page(page)
        return page

    def _ensure_started(self):
        _validate_config(self.config)
        if self.config.resolved_use_system_proxy != self._use_system_proxy:
            raise BrowserCapabilityUnavailable(
                "Browser network mode cannot change during a session. "
                "Create a new BrowserSession for a different network mode."
            )
        if self._context is not None:
            return self._context
        if self._connection_failure is not None:
            message, diagnostic = self._connection_failure
            raise BrowserCapabilityUnavailable(message, diagnostic=diagnostic)

        self.profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.profile_dir.chmod(0o700)
        except OSError:
            # Windows and some mounted filesystems may not implement POSIX modes.
            pass

        sync_playwright = _load_playwright()
        manager = sync_playwright()
        try:
            playwright = manager.__enter__()
        except Exception as exc:
            raise BrowserCapabilityUnavailable(
                f"Playwright could not start: {type(exc).__name__}"
            ) from exc

        endpoint = self.config.cdp_endpoint
        normal_launch = (
            endpoint is None
            and not self.config.headless
            and self.config.launch_mode != "managed"
        )
        if normal_launch:
            try:
                self._normal_lease = ProfileLease(self.profile_dir)
                endpoint = normal_browser_endpoint(
                    playwright.chromium,
                    self.profile_dir,
                    channel=self.config.channel,
                    executable_path=self.config.executable_path,
                    use_system_proxy=self._use_system_proxy,
                    timeout=min(20.0, self.config.navigation_timeout),
                )
            except Exception as exc:
                if self._normal_lease is not None:
                    self._normal_lease.close()
                    self._normal_lease = None
                manager.__exit__(type(exc), exc, exc.__traceback__)
                message = (
                    str(exc)
                    if isinstance(exc, NormalBrowserError)
                    else (f"Normal browser could not start: {type(exc).__name__}")
                )
                raise BrowserCapabilityUnavailable(message) from exc

        if endpoint is not None:
            from .browser_engine.cdp_relay import existing_browser_relay

            self._cdp_relay = existing_browser_relay(endpoint)
            connection_endpoint = (
                self._cdp_relay.endpoint
                if self._cdp_relay is not None
                else endpoint.strip()
            )
            connection_started = time.monotonic()
            connection_stage = "cdp_attach"
            context = None
            try:
                browser = playwright.chromium.connect_over_cdp(
                    connection_endpoint,
                    timeout=self.config.navigation_timeout * 1000,
                    no_defaults=True,
                )
                connection_stage = "context_setup"
                _require_safe_download_browser(browser)
                contexts = list(browser.contexts)
                if not contexts:
                    raise RuntimeError("attached browser exposed no BrowserContext")
                context = contexts[0]
                context.set_default_timeout(self.config.navigation_timeout * 1000)
                # External CDP contexts MUST NOT install global context.route
                # or browser-wide Fetch.enable or download hijackers; guards &
                # event capture attach strictly per AN-owned/adopted page.
                self._context_closed = False
                self._blocked_unsafe_urls = []
                self._guard_handler = None
                self._setup_external_target_tracking(
                    browser, context, endpoint=endpoint
                )
            except Exception as exc:
                self._teardown_external_guards(context, browser=locals().get("browser"))
                failure_diagnostic: dict[str, Any] | None = None
                if not isinstance(exc, BrowserCapabilityUnavailable):
                    failure_diagnostic = connection_failure_diagnostic(
                        exc,
                        endpoint=endpoint,
                        stage=connection_stage,
                        timeout_seconds=self.config.navigation_timeout,
                        elapsed_seconds=time.monotonic() - connection_started,
                    )
                try:
                    manager.__exit__(type(exc), exc, exc.__traceback__)
                except Exception as cleanup_exc:
                    if failure_diagnostic is not None:
                        failure_diagnostic["disconnect_error_type"] = type(
                            cleanup_exc
                        ).__name__
                finally:
                    if self._cdp_relay is not None:
                        self._cdp_relay.close()
                        self._cdp_relay = None
                    if self._normal_lease is not None:
                        self._normal_lease.close()
                        self._normal_lease = None
                if (
                    isinstance(exc, BrowserCapabilityUnavailable)
                    or failure_diagnostic is None
                ):
                    raise
                self._connection_failure = (
                    failure_diagnostic["message"],
                    failure_diagnostic,
                )
                raise BrowserCapabilityUnavailable(
                    failure_diagnostic["message"], diagnostic=failure_diagnostic
                ) from exc

            self._manager = manager
            self._event_thread_id = get_ident()
            self._context = context
            self._attached_browser = browser
            self._attached_external = True
            self._context_closed = False
            return context

        selected_launch, selection_meta = resolve_managed_browser_launch(
            playwright.chromium,
            headless=self.config.headless,
            channel=self.config.channel,
            executable_path=self.config.executable_path,
            default_channel_fn=_default_browser_channel,
            portable_browser_fn=fixed_portable_browser,
        )
        self._runtime_selection = selection_meta
        launch_kwargs: dict[str, object] = {
            **selected_launch,
            "accept_downloads": True,
            "service_workers": "allow",
            # Follow the OS by default; freeze the selected mode for this
            # session, including reconnects. Never modify the OS proxy settings.
            "args": [] if self._use_system_proxy else ["--no-proxy-server"],
        }

        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=self.profile_dir,
                **launch_kwargs,
            )
        except Exception as exc:
            manager.__exit__(type(exc), exc, exc.__traceback__)
            if _profile_appears_locked(self.profile_dir):
                message = (
                    "Playwright browser could not start because the browser profile "
                    "appears to be in use by another browser. "
                    "Attach to that browser with --cdp-endpoint, close only the "
                    "dedicated AN browser, or choose a different --profile. "
                    f"Error type: {type(exc).__name__}."
                )
            else:
                message = (
                    "Playwright browser could not start. Install a browser with "
                    "'python -m playwright install chromium' or configure an "
                    f"available channel. Error type: {type(exc).__name__}."
                )
            raise BrowserCapabilityUnavailable(message) from exc

        try:
            _require_safe_download_browser(getattr(context, "browser", None))
        except BrowserCapabilityUnavailable as exc:
            try:
                context.close()
            finally:
                manager.__exit__(type(exc), exc, exc.__traceback__)
            raise

        context.set_default_timeout(self.config.navigation_timeout * 1000)
        guard_holder: list = []
        self._blocked_unsafe_urls = _install_context_request_guard(
            context,
            allow_fake_ip=bool(self.config.allow_fake_ip),
            is_controlled_request=lambda _req: True,
            _guard_holder=guard_holder,
        )
        self._guard_handler = guard_holder[0] if guard_holder else None
        _install_context_event_capture(
            context,
            pdf_responses=self._pdf_responses,
            downloads=self._downloads,
            max_bytes=self.config.max_bytes,
        )
        self._manager = manager
        self._event_thread_id = get_ident()
        self._context = context
        self._context_closed = False
        if hasattr(context, "on"):
            context.on("close", self._on_context_closed)
            self._context_listeners.append(("close", self._on_context_closed))
        managed_browser = getattr(context, "browser", None)
        if managed_browser is not None and callable(
            getattr(managed_browser, "on", None)
        ):
            try:
                managed_browser.on("disconnected", self._on_context_closed)
                self._browser_listeners.append(
                    ("disconnected", self._on_context_closed)
                )
            except Exception:
                pass
        return context

    def _on_context_closed(self, *_):
        self._context_closed = True

    def wait_until_closed(self) -> None:
        """Keep a caller-owned visible session alive without retrying downloads.

        Used by the interactive CNKI CLI after an unresolved handoff. A popup
        closing must not terminate the remaining browser or release its profile.
        """
        if self._context is None or self._attached_external:
            return
        while not self._context_closed:
            pages = [page for page in self._context.pages if not page.is_closed()]
            if not pages:
                return
            try:
                pages[0].wait_for_timeout(self.config.poll_interval * 1000)
            except Exception as exc:
                if self._context_closed:
                    return
                if type(exc).__name__ == "TargetClosedError" and pages[0].is_closed():
                    continue
                raise

    def close(self) -> None:
        context = self._context
        manager = self._manager
        attached_external = self._attached_external
        attached_browser = self._attached_browser
        normal_lease, self._normal_lease = self._normal_lease, None
        relay, self._cdp_relay = self._cdp_relay, None

        try:
            self._teardown_external_guards(context, browser=attached_browser)
        finally:
            self._context = None
            self._manager = None
            self._event_thread_id = None
            self._attached_browser = None
            self._attached_external = False
            self._blocked_unsafe_urls = []
            self._pdf_responses = []
            self._downloads = []
            self._pending_pages = {}
            self._pending_hosts = {}
            self._confirmed_article_pages = {}
            self._connection_failure = None

        try:
            if context is not None and not attached_external:
                try:
                    if not self._context_closed:
                        try:
                            context.close()
                        except Exception as exc:
                            if type(exc).__name__ != "TargetClosedError":
                                raise
                finally:
                    if manager is not None:
                        manager.__exit__(None, None, None)
            elif manager is not None:
                # Ordinary and explicit CDP browsers retain their windows/login.
                manager.__exit__(None, None, None)
        finally:
            if relay is not None:
                relay.close()
            if normal_lease is not None:
                normal_lease.close()

    def acquire(
        self,
        *,
        doi: str,
        routes: tuple[FullTextCandidate, ...] | list[FullTextCandidate],
        output_dir: str | Path,
        expected_title: str | None = None,
    ) -> BrowserRecoveryResult:
        """Recover one DOI while preserving this session for later DOI calls."""

        if expected_title is not None and not isinstance(expected_title, str):
            raise TypeError("expected_title must be a string or None")

        normalized_doi, normalized_routes, preflight_attempts = _normalize_routes(
            doi=doi,
            routes=routes,
            limit=self.config.max_source_routes,
            **({"allow_fake_ip": True} if self.config.allow_fake_ip else {}),
        )
        started_at = time.perf_counter()
        attempts: list[BrowserAccessAttempt] = list(preflight_attempts)
        if not normalized_routes:
            return BrowserRecoveryResult(
                doi=normalized_doi,
                attempts=tuple(attempts),
                profile_dir=self.profile_dir,
                elapsed_seconds=time.perf_counter() - started_at,
            )

        context = self._ensure_started()
        verified: AcquisitionResult | None = None

        def retain_interaction(attempt, original_page, source):
            current_pages = getattr(context, "pages", ())
            matching = [
                p
                for p in current_pages
                if not p.is_closed() and getattr(p, "url", None) == attempt.final_url
            ]
            retained = matching[-1] if matching else original_page
            # An HTTP-only endpoint challenge may leave the article tab clear.
            # That is not an observed human handoff that subsequently cleared.
            if _report_for_page(retained).kind == ChallengeKind.NONE:
                return
            if (
                normalized_doi in self._confirmed_article_pages
                and is_secondary_sso_bounce_url(str(getattr(retained, "url", "") or ""))
                and attempt.status != BrowserAttemptStatus.ACCESS_DENIED
            ):
                # Do not overwrite confirmed canonical article state with a
                # secondary institutional OAuth/SSO bounce.
                return
            self._register_controlled_page(retained, adopted=self._attached_external)
            self._pending_pages[normalized_doi] = retained
            original_host = urlsplit(source.url).hostname
            current_url = str(getattr(original_page, "url", "") or "")
            self._pending_hosts[normalized_doi] = (
                urlsplit(current_url).hostname
                if adapter_for_url(current_url).name != "generic"
                else original_host
            )

        attached_page = self._pending_pages.pop(normalized_doi, None)
        if attached_page is not None and attached_page.is_closed():
            attached_page = None
        if self._attached_external and attached_page is None:
            attached_page = _select_attached_page(
                context,
                preferred_url=normalized_routes[0].url,
                expected_title=expected_title,
                # Require strong DOI/route/title identity evidence; never fall
                # back to arbitrary unrelated open tabs even when resuming.
                minimum_score=300,
                doi=normalized_doi,
                candidate_urls=tuple(route.url for route in normalized_routes),
            )

        if attached_page is not None:
            page = attached_page
            self._register_controlled_page(page, adopted=True)
            try:
                source = _source_for_attached_page(
                    normalized_routes,
                    page_url=page.url,
                    **({"allow_fake_ip": True} if self.config.allow_fake_ip else {}),
                )
            except (TypeError, ValueError) as exc:
                self._unregister_controlled_page(page)
                attempts.append(
                    BrowserAccessAttempt(
                        source_candidate=normalized_routes[0],
                        final_url=redact_url_for_record(getattr(page, "url", None)),
                        status=BrowserAttemptStatus.UNSAFE_URL,
                        error=type(exc).__name__,
                    )
                )
                return BrowserRecoveryResult(
                    doi=normalized_doi,
                    attempts=tuple(attempts),
                    profile_dir=self.profile_dir,
                    elapsed_seconds=time.perf_counter() - started_at,
                )

            self._blocked_unsafe_urls.clear()
            self._pdf_responses.clear()
            self._downloads.clear()
            attempt = attempt_browser_route(
                context,
                page,
                source=source,
                output_dir=output_dir,
                expected_title=expected_title,
                config=self.config,
                session_blocked_urls=self._blocked_unsafe_urls,
                session_pdf_responses=self._pdf_responses,
                session_downloads=self._downloads,
                _navigate_source=False,
                _browser_native_only=True,
            )
            attempts.append(attempt)
            if (
                attempt.result is not None
                and attempt.result.status == AcquisitionStatus.VERIFIED
            ):
                verified = attempt.result
                self.confirm_article_page(
                    normalized_doi, attempt.final_url or source.url
                )
            elif "UNIQUE_DOI_CONFIRMED" in attempt.evidence and attempt.final_url:
                self.confirm_article_page(normalized_doi, attempt.final_url)

            self._blocked_unsafe_urls.clear()
            self._pdf_responses.clear()
            self._downloads.clear()
            if attempt.status == BrowserAttemptStatus.INTERACTION_REQUIRED:
                retain_interaction(attempt, page, normalized_routes[0])
            else:
                self._unregister_controlled_page(page)
            if (
                verified is not None
                or attempt.download_started
                or attempt.status
                in {
                    BrowserAttemptStatus.INTERACTION_REQUIRED,
                    BrowserAttemptStatus.ENTITLEMENT_REQUIRED,
                    BrowserAttemptStatus.ACCESS_DENIED,
                    BrowserAttemptStatus.UNSAFE_URL,
                    BrowserAttemptStatus.PAGE_MISMATCH,
                }
            ):
                return BrowserRecoveryResult(
                    doi=normalized_doi,
                    attempts=tuple(attempts),
                    verified_result=verified,
                    profile_dir=self.profile_dir,
                    elapsed_seconds=time.perf_counter() - started_at,
                )
            # Recover a stale viewer/capture failure through the supplied
            # official routes in new owned tabs, without closing the user's tab.

        for source in normalized_routes:
            if (
                normalized_doi in self._confirmed_article_pages
                and is_secondary_sso_bounce_url(source.url)
            ):
                continue
            # Context-wide handlers append into these reusable lists. Clear them
            # per route so a long batch preserves authentication state without
            # retaining response/download objects from earlier papers.
            self._blocked_unsafe_urls.clear()
            self._pdf_responses.clear()
            self._downloads.clear()

            page = self.new_background_page()
            attempt = None
            try:
                attempt = attempt_browser_route(
                    context,
                    page,
                    source=source,
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=self.config,
                    session_blocked_urls=self._blocked_unsafe_urls,
                    session_pdf_responses=self._pdf_responses,
                    session_downloads=self._downloads,
                    _navigate_source=True,
                )
            finally:
                preserve_interaction_page = (
                    attempt is not None
                    and attempt.status == BrowserAttemptStatus.INTERACTION_REQUIRED
                )
                if preserve_interaction_page:
                    retain_interaction(attempt, page, source)
                if not preserve_interaction_page:
                    already_closed = (
                        callable(getattr(page, "is_closed", None)) and page.is_closed()
                    )
                    self._unregister_controlled_page(page, target_closed=already_closed)
                    if not already_closed and not page.is_closed():
                        try:
                            page.close()
                        except Exception as exc:
                            # An auto-closing document can disappear between the
                            # checks above and close(). Preserve the actual attempt.
                            if _is_cancellation_error(exc) or not page.is_closed():
                                raise
                self._blocked_unsafe_urls.clear()
                self._pdf_responses.clear()
                self._downloads.clear()

            attempts.append(attempt)
            if (
                attempt.result is not None
                and attempt.result.status == AcquisitionStatus.VERIFIED
            ):
                verified = attempt.result
                self.confirm_article_page(
                    normalized_doi, attempt.final_url or source.url
                )
                break
            if "UNIQUE_DOI_CONFIRMED" in attempt.evidence and attempt.final_url:
                self.confirm_article_page(normalized_doi, attempt.final_url)

            # An unresolved interactive challenge is a terminal state for this
            # recovery pass. Continuing through alternate resolver/publisher
            # routes after the user has closed or abandoned the challenge can
            # repeat the same prompt and may operate on an invalidated context.
            # A CNKI order is a side effect even if no usable bytes arrived.
            if (
                attempt.download_started
                or attempt.status == BrowserAttemptStatus.INTERACTION_REQUIRED
            ):
                break

        return BrowserRecoveryResult(
            doi=normalized_doi,
            attempts=tuple(attempts),
            verified_result=verified,
            profile_dir=self.profile_dir,
            elapsed_seconds=time.perf_counter() - started_at,
        )

    def acquire_provider(
        self,
        provider: BaseBrowserProvider,
        *,
        doi: str,
        output_dir: str | Path,
        metadata: PaperMetadata | None = None,
        expected_title: str | None = None,
        metadata_mailto: str | None = None,
    ) -> BrowserAccessAttempt:
        """Run one registered provider in this reusable authenticated context."""

        if not isinstance(provider, BaseBrowserProvider):
            raise TypeError("provider must be a BaseBrowserProvider")
        is_cnki = provider.name == "cnki"
        if is_cnki and self._cnki_rate_limit is not None:
            previous = self._cnki_rate_limit
            return BrowserAccessAttempt(
                source_candidate=replace(previous.source_candidate, doi=doi),
                final_url=None,
                status=BrowserAttemptStatus.ACCESS_DENIED,
                challenge_history=previous.challenge_history,
                evidence=("CNKI requests paused for this session after a rate limit",),
                error=CNKI_RATE_LIMITED,
            )
        if is_cnki:
            self._wait_for_cnki_interval()
        try:
            attempt = self._acquire_provider(
                provider,
                doi=doi,
                output_dir=output_dir,
                metadata=metadata,
                expected_title=expected_title,
                metadata_mailto=metadata_mailto,
            )
            if is_cnki and attempt.error == CNKI_RATE_LIMITED:
                self._cnki_rate_limit = attempt
                _LOGGER.warning(
                    "CNKI reported a rate limit; further CNKI requests in this "
                    "session are paused. Resume later in a new run."
                )
            return attempt
        finally:
            if is_cnki:
                self._cnki_finished_at = time.monotonic()

    def _wait_for_cnki_interval(self):
        if self._cnki_finished_at is not None:
            remaining = self.config.cnki_paper_interval - (
                time.monotonic() - self._cnki_finished_at
            )
            if remaining > 0:
                _LOGGER.info(
                    "CNKI: waiting %.1f seconds before the next paper", remaining
                )
                checkpoint = getattr(self, "_checkpoint_callback", None)
                if self._context is None and checkpoint is None:
                    self.pump_events(remaining)
                    return
                deadline = time.monotonic() + remaining
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    if callable(checkpoint):
                        checkpoint(pump=self.pump_events)
                    self.pump_events(min(0.2, left))

    def _acquire_provider(
        self,
        provider: BaseBrowserProvider,
        **options,
    ) -> BrowserAccessAttempt:
        """Run one provider, with at most one safe context reconnection."""
        for retry in range(2):
            page = None
            attempt = None
            target_closed = False
            try:
                context = self._ensure_started()
                self._pdf_responses.clear()
                self._downloads.clear()
                page = self.new_background_page()
                attempt = provider.fetch(
                    context=context,
                    page=page,
                    config=self.config,
                    **options,
                )
                target_closed = (
                    attempt.status == BrowserAttemptStatus.ERROR
                    and "CNKI browser target closed" in attempt.evidence
                    and not attempt.challenge_history
                    and not attempt.file_attempts
                    and not attempt.download_started
                )
                if not target_closed or retry:
                    if retry:
                        attempt = replace(
                            attempt,
                            evidence=(
                                "Browser context reconnected once after target closure",
                                *attempt.evidence,
                            ),
                        )
                    return attempt
            except Exception as exc:
                if type(exc).__name__ != "TargetClosedError" or retry:
                    raise
                target_closed = True
            finally:
                self._pdf_responses.clear()
                self._downloads.clear()
                preserve_interaction_page = (
                    attempt is not None
                    and attempt.status == BrowserAttemptStatus.INTERACTION_REQUIRED
                )
                if page is not None and not preserve_interaction_page:
                    already_closed = False
                    try:
                        already_closed = bool(
                            callable(getattr(page, "is_closed", None))
                            and page.is_closed()
                        )
                    except Exception:
                        already_closed = True
                    self._unregister_controlled_page(page, target_closed=already_closed)
                    if not already_closed:
                        try:
                            if not page.is_closed():
                                page.close()
                        except Exception:
                            pass
            if target_closed:
                # A fresh connection/context uses the same local profile. Never
                # restart after a manual handoff or repeat an acquired download.
                self.close()
                if provider.name == "cnki":
                    self._cnki_finished_at = time.monotonic()
                    self._wait_for_cnki_interval()
        raise RuntimeError("Unreachable provider retry state")


def acquire_with_browser(
    *,
    doi: str,
    routes: tuple[FullTextCandidate, ...] | list[FullTextCandidate],
    output_dir: str | Path,
    expected_title: str | None = None,
    config: BrowserAccessConfig | None = None,
) -> BrowserRecoveryResult:
    """Recover one DOI with a temporary persistent-browser session wrapper.

    For batch acquisition, use :class:`BrowserSession` directly so the live
    browser context remains open across multiple DOI-level calls.
    """

    with BrowserSession(config) as session:
        return session.acquire(
            doi=doi,
            routes=routes,
            output_dir=output_dir,
            expected_title=expected_title,
        )


def acquire_with_browser_provider(
    provider: BaseBrowserProvider,
    *,
    doi: str,
    output_dir: str | Path,
    metadata: PaperMetadata | None = None,
    expected_title: str | None = None,
    metadata_mailto: str | None = None,
    config: BrowserAccessConfig | None = None,
) -> BrowserAccessAttempt:
    """Run a site-specific provider with a temporary persistent browser session."""

    with BrowserSession(config) as session:
        return session.acquire_provider(
            provider,
            doi=doi,
            output_dir=output_dir,
            metadata=metadata,
            expected_title=expected_title,
            metadata_mailto=metadata_mailto,
        )
