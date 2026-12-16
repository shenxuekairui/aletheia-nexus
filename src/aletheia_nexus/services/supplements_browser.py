"""Use an explicitly allowed AN session for verified-page SI delivery.

No cookies are copied to another HTTP stack. Existing article tabs are only
observed. Missing official article pages and native downloads use owned tabs;
unresolved challenges are retained for manual action without navigating any
existing authentication tab.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import re
import shutil
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import httpx

from aletheia_nexus.acquire.access.browser import BrowserCapabilityUnavailable
from aletheia_nexus.acquire.access.browser_engine.downloads import (
    CdpDownloadCapture,
    _is_attachment_download_response,
    _response_header_map,
    create_download_capture,
    stage_completed_download,
)
from aletheia_nexus.acquire.access.browser_engine.observation import bounded_read
from aletheia_nexus.acquire.access.browser_engine.streaming import (
    BrowserStreamBlockedError,
    stream_browser_file,
)
from aletheia_nexus.acquire.access.browser_engine.viewer import (
    NativeViewerDownloadError,
    is_native_pdf_placeholder,
    trigger_pdf_viewer_save,
)
from aletheia_nexus.acquire.access.browser_route import (
    _BROWSER_ERROR_DOCUMENT,
    _OBSERVATION_UNAVAILABLE,
    _SAFE_INTERNAL_SCHEMES,
    _report_for_page,
    _resolve_page_challenge,
    _resource_from_bytes,
)
from aletheia_nexus.acquire.access.challenge import INSTITUTIONAL_ACCESS_OFFER
from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport
from aletheia_nexus.acquire.access.security import validate_browser_network_url
from aletheia_nexus.acquire.discovery.models import FullTextCandidate
from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionCancelledError,
    AcquisitionTooLargeError,
)
from aletheia_nexus.acquire.fulltext.models import RetrievedResource
from aletheia_nexus.acquire.fulltext.orchestration.route_expansion import (
    _embedded_redirect_target,
    derive_route_expansions,
)
from aletheia_nexus.acquire.fulltext.resolution.identity import validate_page_identity
from aletheia_nexus.acquire.fulltext.resolution.models import (
    ResolutionStatus,
    RetrievedPage,
    RouteResolutionResult,
)
from aletheia_nexus.acquire.fulltext.resolution.parser import parse_html
from aletheia_nexus.core.urls import redact_url_for_record

# Cap single-shot whole-body CDP Base64 fallbacks (Fetch.getResponseBody /
# pre-viewer Network.getResponseBody) at 5 MiB so larger attachments always
# use chunked streaming (IO.read / stream_browser_file) or native disk capture.
_MAX_INLINE_BASE64_BYTES = 5 * 1024 * 1024


class SupplementBrowserError(ValueError):
    pass


_SSO_AUTH_PATH_RE = re.compile(
    r"/(?:as/authorization\.oauth2|oauth2?|shibboleth|wayf|idp(?:/|$)|saml(?:/|$)|login(?:/|$)|sign-?in(?:/|$)|sso(?:/|$)|authorize(?:/|$))",
    re.I,
)


def _is_sso_or_auth_url(url: str) -> bool:
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return False
    host = (parts.hostname or "").casefold()
    if host == "id.elsevier.com" or host.endswith(".id.elsevier.com"):
        return True
    return bool(_SSO_AUTH_PATH_RE.search(parts.path or ""))


def _comparable_url(raw_url: str) -> str:
    stripped = str(raw_url).split("#", 1)[0]
    try:
        parsed = httpx.URL(stripped)
        path = parsed.raw_path
        if b"?" in path:
            base_path, query = path.split(b"?", 1)
            if len(base_path) > 1 and base_path.endswith(b"/"):
                parsed = parsed.copy_with(
                    raw_path=(base_path.rstrip(b"/") or b"/") + b"?" + query
                )
        elif len(path) > 1 and path.endswith(b"/"):
            parsed = parsed.copy_with(raw_path=path.rstrip(b"/") or b"/")
        return str(parsed)
    except Exception:
        return stripped


def _root_request_url(request):
    while request.redirected_from is not None:
        request = request.redirected_from
    return _comparable_url(request.url)


def _looks_like_pdf_url(url):
    """Do not navigate a recorded main PDF merely to find its article HTML."""
    path = unquote(urlsplit(url).path).casefold().rstrip("/")
    return path.endswith(".pdf") or bool(re.search(r"/(?:e?pdf)(?:/|$)", path))


def _record_article_read_error(report, gate):
    """A technical failure cannot establish an interactive access gate."""
    if _OBSERVATION_UNAVAILABLE not in report.evidence:
        return False
    gate.update(challenge=report.kind.value, reason="OBSERVATION_UNAVAILABLE")
    if _BROWSER_ERROR_DOCUMENT in report.evidence:
        gate.update(reason="BROWSER_NETWORK_ERROR", error_code=report.evidence[-1])
    return True


def _si_article_kind(page):
    """An optional institutional button is a subscription offer for SI discovery only."""
    report = _report_for_page(page)
    if (
        report.kind == ChallengeKind.SSO
        and INSTITUTIONAL_ACCESS_OFFER in report.evidence
        and re.search(r"/article(?:-abstract)?/", urlsplit(str(page.url)).path, re.I)
        and not _is_sso_or_auth_url(page.url)
    ):
        return ChallengeKind.ENTITLEMENT
    return report.kind


def _public_si_discovery(html, page_url, *, doi, title, visible_text, challenge):
    """A main-text subscription banner need not gate explicitly public SI.

    This does not establish account authentication or main-text entitlement.
    Login forms, SSO/MFA, bot gates and pages without DOI-bound binary links
    continue through the normal access wait. Every actual file is still gated.
    """
    if challenge not in {
        ChallengeKind.AUTHENTICATION,
        ChallengeKind.ENTITLEMENT,
    }:
        return None
    if _is_sso_or_auth_url(page_url):
        return None
    from .supplements import discover_attachments

    parsed = parse_html(html)
    # Credential entry is a real handoff, even if scholarly metadata survives.
    if re.search(r"<input\b[^>]*\btype\s*=\s*[\"\']?password\b", html, re.I):
        return None
    identity = validate_page_identity(
        target_doi=doi, parsed=parsed, expected_title=title
    )
    if identity.metadata_dois != (doi,) or not identity.doi_match:
        return None
    result = discover_attachments(
        html,
        page_url,
        doi=doi,
        title=title,
        visible_text=visible_text,
        browser_access_clear=True,
    )
    if any(
        item.get("kind") == "file"
        and item.get("extension")
        and item["role"] != "PEER_REVIEW"
        for item in result.get("items", [])
    ):
        return result
    return None


def _transient_document_read(exc: Exception) -> bool:
    # Restrict retries to known page transitions. Never persist exception
    # text, which can contain signed URLs and page data.
    return type(exc).__name__ == "Error" and any(
        marker in str(exc).lower()
        for marker in (
            "execution context was destroyed",
            "page is navigating",
            "cannot find context with specified id",
            "frame was detached",
        )
    )


def _is_page_closed(page, session=None) -> bool:
    if session is not None:
        if getattr(session, "_context_closed", False):
            return True
        browser = getattr(session, "_attached_browser", None)
        if browser is not None:
            is_connected = getattr(browser, "is_connected", None)
            if callable(is_connected):
                try:
                    if not is_connected():
                        return True
                except Exception:
                    return True
    if page is None:
        return True
    is_closed = getattr(page, "is_closed", None)
    if not callable(is_closed):
        return False
    try:
        return bool(is_closed())
    except Exception:
        return True


class SupplementBrowserTransport:
    def __init__(
        self,
        session,
        *,
        doi,
        title=None,
        interaction=None,
        allow_fake_ip=None,
        cancel_check=None,
    ):
        self.session, self.doi, self.title = session, doi, title
        self.pages = {}
        self.diagnostics = []
        self._owned_pages = []
        self._retained_pages = []
        self.interaction = interaction
        self._optional_article_check = False
        self.cancel_check = cancel_check
        session_allow = bool(
            getattr(getattr(session, "config", None), "allow_fake_ip", False)
        )
        self._allow_fake_ip = (
            session_allow
            if allow_fake_ip is None
            else bool(allow_fake_ip or session_allow)
        )

    def _check_cancelled(self, cancel_check=None) -> None:
        check = (
            cancel_check
            if cancel_check is not None
            else getattr(self, "cancel_check", None)
        )
        if callable(check) and check():
            from aletheia_nexus.core.task_control import TaskCancelled

            raise TaskCancelled("cancelled_during_si_browser")

    def _validate_url(self, url: str) -> str:
        return (
            validate_browser_network_url(url, allow_fake_ip=True)
            if self._allow_fake_ip
            else validate_browser_network_url(url)
        )

    def _new_page(self, context):
        factory = getattr(self.session, "new_background_page", None)
        page = factory() if callable(factory) else context.new_page()
        register = getattr(self.session, "_register_controlled_page", None)
        if callable(register):
            register(page)
        return page

    def _unregister_page(self, page, *, target_closed: bool | None = None) -> None:
        unregister = getattr(self.session, "_unregister_controlled_page", None)
        if not callable(unregister):
            return
        if target_closed is None:
            unregister(page)
            return
        try:
            sig = inspect.signature(unregister)
            accepts_kw = "target_closed" in sig.parameters or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_kw = False
        if accepts_kw:
            unregister(page, target_closed=target_closed)
        else:
            unregister(page)

    def _close_owned_page(self, page) -> None:
        if page is None:
            return
        closed = _is_page_closed(page, self.session)
        self._unregister_page(page, target_closed=True if closed else None)
        if not closed and not _is_page_closed(page, self.session):
            page.close()

    def _challenge_config(self, deadline, stage, page=None):
        config = replace(
            self.session.config,
            interactive=False,
            wait_for_interaction=False,
            interaction_callback=None,
            interaction_poll_callback=None,
            auto_challenge_grace=min(
                self.session.config.auto_challenge_grace,
                max(0, deadline - time.monotonic()),
            ),
        )
        if self.interaction is not None and not (
            self._optional_article_check and stage == "si_article_page"
        ):
            # Respect the caller's visible/interactive setting while reusing
            # the mature stable-clearance loop and task-control callbacks.
            config = self.interaction.config(
                replace(config, interactive=self.session.config.interactive),
                self.session,
                stage,
            )
            if (
                page is not None
                and stage == "si_article_page"
                and config.interaction_callback is not None
            ):
                callback = config.interaction_callback

                def retained_handoff(report, url):
                    if not any(p is page for p in self._retained_pages):
                        self._retained_pages.append(page)
                    if callback is not None:
                        callback(report, url)

                config = replace(config, interaction_callback=retained_handoff)
        return config

    def close(self):
        """Release only our clear article tabs after every attachment is handled."""
        for page in list(self._owned_pages):
            if any(page is retained for retained in self._retained_pages):
                continue
            try:
                self._close_owned_page(page)
            except Exception as exc:
                from aletheia_nexus.core.task_control import TaskCancelled

                if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                    raise
                self.diagnostics.append(
                    {
                        "status": "BROWSER_ARTICLE_CLEANUP_FAILED",
                        "error_type": type(exc).__name__,
                    }
                )
        self._owned_pages.clear()

    def _remember_page(
        self,
        page,
        requested_url,
        html,
        *,
        transport,
        http_status=None,
        access_clear=False,
    ):
        register = getattr(self.session, "_register_controlled_page", None)
        if callable(register):
            is_owned = any(owned is page for owned in self._owned_pages)
            register(page, adopted=not is_owned)
        self.pages[str(page.url)] = page
        self.pages[redact_url_for_record(str(page.url))] = page
        self.pages[requested_url] = page
        visible_text = None
        if getattr(page, "_impl_obj", None) is not None:
            from aletheia_nexus.acquire.access.browser_route import _report_for_page

            visible_text = bounded_read(
                page, "evaluate", "document.body.innerText", timeout=3
            )
            access_clear = (
                access_clear or _report_for_page(page).kind == ChallengeKind.NONE
            )
            if not access_clear:
                access_clear = (
                    _public_si_discovery(
                        html,
                        str(page.url),
                        doi=self.doi,
                        title=self.title,
                        visible_text=visible_text,
                        challenge=_si_article_kind(page),
                    )
                    is not None
                )
        return SimpleNamespace(
            requested_url=requested_url,
            final_url=str(page.url),
            text=html,
            size_bytes=len(html.encode("utf-8")),
            http_status=http_status,
            body_truncated=False,
            transport=transport,
            visible_text=visible_text,
            access_clear=access_clear,
        )

    def _confirmed_html(self, page, *, deadline, max_bytes):
        from .supplements import _OFFICIAL_GROUPS, _under

        target = self._validate_url(str(page.url))
        host = (urlsplit(target).hostname or "").casefold()
        if not any(_under(host, d) for group in _OFFICIAL_GROUPS for d in group):
            return None
        html = bounded_read(
            page, "content", timeout=min(max(0.01, deadline - time.monotonic()), 5.0)
        )
        if len(html.encode("utf-8")) > max_bytes:
            return None
        identity = validate_page_identity(
            target_doi=self.doi,
            parsed=parse_html(html),
            expected_title=self.title,
        )
        if identity.metadata_dois != (self.doi,) or not identity.doi_match:
            return None
        return html

    def _rendered_discovery(self, page, html):
        from .supplements import discover_attachments

        visible_text, access_clear = None, False
        if getattr(page, "_impl_obj", None) is not None:
            visible_text = bounded_read(
                page, "evaluate", "document.body.innerText", timeout=3
            )
            challenge = _si_article_kind(page)
            access_clear = challenge == ChallengeKind.NONE
            public = _public_si_discovery(
                html,
                str(page.url),
                doi=self.doi,
                title=self.title,
                visible_text=visible_text,
                challenge=challenge,
            )
            if public is not None:
                return public
        return discover_attachments(
            html,
            str(page.url),
            doi=self.doi,
            title=self.title,
            visible_text=visible_text,
            browser_access_clear=access_clear,
        )

    def _resolve_article_challenge(self, page, *, deadline, return_host, max_bytes):
        """Observe a DOI-confirmed return in another tab without navigating either."""
        from .supplements import _official_link

        origin = str(page.url)
        observed, consecutive, returned = None, 0, None

        def current_public_si():
            kind = _si_article_kind(page)
            if kind not in {
                ChallengeKind.AUTHENTICATION,
                ChallengeKind.ENTITLEMENT,
            }:
                return False
            if _is_sso_or_auth_url(str(page.url)):
                return False
            html = self._confirmed_html(
                page, deadline=time.monotonic() + 3, max_bytes=max_bytes
            )
            if html is None:
                return False
            text = bounded_read(page, "evaluate", "document.body.innerText", timeout=3)
            if (
                _public_si_discovery(
                    html,
                    str(page.url),
                    doi=self.doi,
                    title=self.title,
                    visible_text=text,
                    challenge=kind,
                )
                is None
            ):
                return False
            self.diagnostics.append(
                {
                    "status": "PUBLIC_SI_ON_ARTICLE",
                    "page": redact_url_for_record(str(page.url)),
                    "identity": "UNIQUE_DOI_CONFIRMED",
                    "main_authentication_confirmed": False,
                }
            )
            return True

        def returned_article():
            nonlocal observed, consecutive, returned
            if callable(getattr(self, "cancel_check", None)) and self.cancel_check():
                return True
            if _is_page_closed(page, self.session):
                return returned is not None
            if current_public_si():
                return True
            scan_deadline = time.monotonic() + 2
            for candidate in reversed(list(self.session._context.pages)[-12:]):
                if time.monotonic() >= scan_deadline:
                    break
                if candidate is page or candidate.is_closed():
                    continue
                url = str(candidate.url)
                if _is_sso_or_auth_url(url) or not _official_link(origin, url):
                    continue
                try:
                    html = self._confirmed_html(
                        candidate, deadline=scan_deadline, max_bytes=max_bytes
                    )
                    if (
                        html is None
                        or _report_for_page(candidate).kind != ChallengeKind.NONE
                    ):
                        continue
                    if (
                        getattr(candidate, "_impl_obj", None) is not None
                        and bounded_read(
                            candidate, "evaluate", "document.readyState", timeout=2
                        )
                        != "complete"
                    ):
                        continue
                    if str(candidate.url) != url:
                        continue
                except Exception:
                    continue
                signature = (id(candidate), url)
                consecutive = consecutive + 1 if signature == observed else 1
                observed = signature
                if consecutive >= 4:
                    returned = candidate
                    return True
                return False
            observed, consecutive = None, 0
            return False

        if getattr(page, "_impl_obj", None) is not None and current_public_si():
            return (
                ChallengeReport(ChallengeKind.NONE, ("PUBLIC_SI_LINKS_AVAILABLE",)),
                (),
                False,
                None,
            )

        report, history, human_wait = _resolve_page_challenge(
            page,
            config=self._challenge_config(deadline, "si_article_page", page),
            return_host=return_host,
            completion_check=returned_article,
        )
        self._check_cancelled()
        closed = _is_page_closed(page, self.session)
        if closed:
            self._retained_pages = [p for p in self._retained_pages if p is not page]
            if human_wait and returned is None:
                self.diagnostics.append(
                    {
                        "status": "BROWSER_ARTICLE_PAGE",
                        "stage": "si_article_page",
                        "reason": "INTERACTION_TAB_CLOSED",
                        "page_retained": False,
                        "needs_manual_check": False,
                    }
                )
                raise SupplementBrowserError("browser_parent_page_not_available")
        if returned is not None:
            if not closed and not any(p is page for p in self._retained_pages):
                self._retained_pages.append(page)
            self.diagnostics.append(
                {
                    "status": "BROWSER_AUTH_RETURNED_IN_OTHER_TAB",
                    "source_page": redact_url_for_record(origin),
                    "page": redact_url_for_record(str(returned.url)),
                    "identity": "UNIQUE_DOI_CONFIRMED",
                    "stable_observations": consecutive,
                }
            )
        return report, history, human_wait, returned

    def _settled_article_html(self, page, html, *, deadline, max_bytes):
        """Allow rendered attachment controls to hydrate before empty discovery.

        This observes the same owned page, without clicking, navigating or using
        network-idle (which may never occur on publisher pages). Authentication
        is still checked by the shared challenge resolver, not inferred here.
        """
        if getattr(page, "_impl_obj", None) is None:
            return html
        end = min(deadline, time.monotonic() + 5.0)
        # The verification widget may disappear before the new document has
        # its DOI. Observe only this loading tab, without replaying the handoff.
        while html is None:
            self._check_cancelled()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            ready = bounded_read(
                page, "evaluate", "document.readyState", timeout=min(remaining, 2.0)
            )
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            if ready != "loading":
                # The DOM can finish parsing between the two reads.
                html = self._confirmed_html(page, deadline=end, max_bytes=max_bytes)
                break
            page.wait_for_timeout(min(250, remaining * 1000))
            self._check_cancelled()
            if time.monotonic() >= end:
                return None
            html = self._confirmed_html(page, deadline=end, max_bytes=max_bytes)
        while html is not None:
            self._check_cancelled()
            discovery = self._rendered_discovery(page, html)
            if discovery["status"] == "DISCOVERED":
                return html
            if discovery["status"] not in {"DISCOVERED", "NOT_FOUND"}:
                return None
            if time.monotonic() >= end:
                try:
                    ready = bounded_read(
                        page, "evaluate", "document.readyState", timeout=3
                    )
                except Exception:
                    return None
                return html if ready == "complete" else None
            page.wait_for_timeout(min(250, max(1, (end - time.monotonic()) * 1000)))
            html = self._confirmed_html(page, deadline=deadline, max_bytes=max_bytes)
        return None

    def supplement_page_fetch(self, url, *, timeout=30.0, max_bytes=5 * 1024 * 1024):
        return self.page_fetch(
            url, timeout=timeout, max_bytes=max_bytes, allow_download=True
        )

    def inventory_page_fetch(self, url, *, timeout=30.0, max_bytes=5 * 1024 * 1024):
        """Check additional article coverage after an independent manifest.

        Unresolved pages are retained and recorded as incomplete. Public files
        already authorized by that manifest can proceed to normal file gates.
        """
        previous = self._optional_article_check
        self._optional_article_check = True
        try:
            return self.page_fetch(url, timeout=timeout, max_bytes=max_bytes)
        finally:
            self._optional_article_check = previous

    def page_fetch(
        self, url, *, timeout=30.0, max_bytes=5 * 1024 * 1024, allow_download=False
    ):
        from .supplements import _OFFICIAL_GROUPS, _official_link, _under

        self._check_cancelled()
        url = str(httpx.URL(self._validate_url(url)))
        # Passing this session is an explicit caller decision. Ordinary startup
        # reuses the named profile under its existing lease; never infer CDP.
        try:
            context = self.session._ensure_started()
            recovery = getattr(self.session, "connection_recovery", None)
            if recovery:
                self.diagnostics.append(
                    {"status": "BROWSER_CONNECTION_RECOVERED", **recovery}
                )
        except BrowserCapabilityUnavailable as exc:
            diagnostic = getattr(exc, "diagnostic", None)
            self.diagnostics.append(
                {
                    "status": "BROWSER_CONNECTION_UNAVAILABLE",
                    "message": str(exc),
                    **(diagnostic or {"error_type": type(exc).__name__}),
                }
            )
            raise
        self.session.pump_events(0)
        # Route-attempt budgets do not limit the user's existing tab inventory.
        # Prefer the requested URL/family, then newest tabs (canonical publisher
        # URLs may differ completely from the DOI/PDF route we were given).
        pages = list(reversed(context.pages))
        if allow_download:
            # A directory is a distinct resource. Reusing the parent article
            # would rediscover the same link instead of inspecting its target.
            pages = [page for page in pages if str(page.url) == url]
        pages.sort(
            key=lambda page: (
                str(page.url) != url,
                not _official_link(url, str(page.url)),
            )
        )
        deadline = time.monotonic() + timeout
        # Leave time to recover a missing page; an inventory of old tabs is not
        # the entire SI source-route budget.
        scan_deadline = min(deadline, time.monotonic() + min(5.0, timeout / 3))
        for page in pages:
            self._check_cancelled()
            if time.monotonic() >= scan_deadline:
                self.diagnostics.append({"status": "BROWSER_TAB_SCAN_TRUNCATED"})
                break
            if page.is_closed():
                continue
            host = (urlsplit(str(page.url)).hostname or "").casefold()
            if not any(
                _under(host, domain) for group in _OFFICIAL_GROUPS for domain in group
            ):
                continue
            try:
                html = self._confirmed_html(
                    page, deadline=scan_deadline, max_bytes=max_bytes
                )
                if html is None:
                    continue
                if self.interaction is not None:
                    # A retained DOI-confirmed tab is also a handoff surface.
                    # Reusing it must not bypass the wait used for owned tabs.
                    wait_started = time.monotonic()
                    report, history, human_wait, returned = (
                        self._resolve_article_challenge(
                            page,
                            deadline=deadline,
                            max_bytes=max_bytes,
                            return_host=urlsplit(str(page.url)).hostname,
                        )
                    )
                    if human_wait:
                        waited = time.monotonic() - wait_started
                        deadline += waited
                        scan_deadline += waited
                    if returned is not None:
                        html = self._confirmed_html(
                            returned, deadline=deadline, max_bytes=max_bytes
                        )
                        if html is None:
                            raise SupplementBrowserError(
                                "attachment_interaction_required"
                            )
                        return self._remember_page(
                            returned,
                            url,
                            html,
                            transport="browser_authenticated_return_DOM",
                            access_clear=True,
                        )
                    self.diagnostics.append(
                        {
                            "status": "BROWSER_EXISTING_ARTICLE_PAGE",
                            "page": redact_url_for_record(str(page.url)),
                            "challenge": report.kind.value,
                        }
                    )
                    gate = self.diagnostics[-1]
                    if _record_article_read_error(report, gate):
                        continue
                    if report.kind != ChallengeKind.NONE:
                        raise SupplementBrowserError(
                            "attachment_access_denied"
                            if report.kind == ChallengeKind.ACCESS_DENIED
                            else "attachment_entitlement_required"
                            if report.kind == ChallengeKind.ENTITLEMENT
                            else "attachment_interaction_required"
                        )
                    # Verification can navigate or replace the document. Check
                    # the DOI again before reading links from the cleared tab.
                    html = self._confirmed_html(
                        page, deadline=deadline, max_bytes=max_bytes
                    )
                    if html is None and not human_wait:
                        continue
                    html = self._settled_article_html(
                        page, html, deadline=deadline, max_bytes=max_bytes
                    )
                    if (
                        human_wait
                        and html is None
                        and _record_article_read_error(_report_for_page(page), gate)
                    ):
                        continue
                    if any(
                        r.kind
                        in {
                            ChallengeKind.AUTHENTICATION,
                            ChallengeKind.SSO,
                            ChallengeKind.MFA,
                        }
                        for r in history
                    ):
                        if (
                            html is None
                            or self._rendered_discovery(page, html)["status"]
                            != "DISCOVERED"
                        ):
                            self._retained_pages.append(page)
                            self.diagnostics.append(
                                {
                                    "status": "POST_AUTH_INVENTORY_UNCONFIRMED",
                                    "page": redact_url_for_record(str(page.url)),
                                    "needs_manual_check": True,
                                    "page_retained": True,
                                }
                            )
                            raise SupplementBrowserError(
                                "attachment_interaction_required"
                            )
                    if html is None:
                        continue
                if self._rendered_discovery(page, html)["status"] == "DISCOVERED":
                    self._retained_pages = [
                        p for p in self._retained_pages if p is not page
                    ]
                return self._remember_page(
                    page, url, html, transport="browser_existing_DOM"
                )
            except SupplementBrowserError:
                raise
            except Exception as exc:
                from aletheia_nexus.core.task_control import TaskCancelled

                if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                    raise
                self.diagnostics.append(
                    {
                        "status": "BROWSER_OBSERVATION_FAILED",
                        "host": host,
                        "error": type(exc).__name__,
                    }
                )
                continue
        # Main acquisition closes its own successful article tab. Recovery must
        # not depend on a user manually reopening every paper, or download the
        # main again via BrowserSession.acquire.
        host = (urlsplit(url).hostname or "").casefold()
        candidates = []
        if not _looks_like_pdf_url(url) and any(
            _under(host, d) for group in _OFFICIAL_GROUPS for d in group
        ):
            candidates.append(url)
        if not allow_download:
            candidates.append("https://doi.org/" + self.doi)
        return self._open_article_page(
            context,
            list(dict.fromkeys(candidates)),
            requested_url=url,
            deadline=deadline,
            max_bytes=max_bytes,
            allow_download=allow_download,
            cancel_check=getattr(self, "cancel_check", None),
        )

    def _open_article_page(
        self,
        context,
        candidates,
        *,
        requested_url,
        deadline,
        max_bytes,
        allow_download=False,
        cancel_check=None,
    ):
        self._check_cancelled(cancel_check)
        if not callable(getattr(context, "new_page", None)):
            raise SupplementBrowserError("browser_parent_page_not_available")
        pending = list(candidates)
        visited: set[str] = set()
        route_limit = min(4, self.session.config.max_source_routes)
        while pending and len(visited) < route_limit and time.monotonic() < deadline:
            self._check_cancelled(cancel_check)
            candidate = pending.pop(0)
            candidate = self._validate_url(candidate)
            if candidate in visited or _is_sso_or_auth_url(candidate):
                continue
            visited.add(candidate)
            page = self._new_page(context)
            self._owned_pages.append(page)
            blocked, pdf_targets = [], []
            downloads = []
            probe_downloads: list[dict[str, Any]] = []
            probe_fetch_session = None
            probe_fetch_handler = None
            probe_owned_frame_id = None

            def _safe_probe_send(cdp_session, method, params=None):
                try:
                    if params is None:
                        return cdp_session.send(method)
                    return cdp_session.send(method, params)
                except Exception:
                    return None

            def _on_probe_fetch_paused(event):
                session = probe_fetch_session
                if session is None:
                    return
                request_id = event.get("requestId")
                if not request_id:
                    return
                resource_type = str(event.get("resourceType") or "")
                event_frame = str(event.get("frameId") or "")
                if (
                    probe_downloads
                    or resource_type not in ("", "Document", "Other")
                    or (
                        probe_owned_frame_id
                        and event_frame
                        and event_frame != probe_owned_frame_id
                    )
                ):
                    _safe_probe_send(
                        session, "Fetch.continueResponse", {"requestId": request_id}
                    )
                    return
                status = int(event.get("responseStatusCode") or 0)
                headers = _response_header_map(event)
                mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
                disposition = headers.get("content-disposition", "")
                from .supplement_formats import (
                    MIME_SUFFIXES,
                    response_filename_suffix,
                )
                from .supplements import _SUFFIXES

                suffix = response_filename_suffix(disposition)
                if suffix not in _SUFFIXES:
                    suffix = suffix or MIME_SUFFIXES.get(mime) or ""
                is_attachment = _is_attachment_download_response(event)
                is_binary_download = (
                    status == 200
                    and suffix in _SUFFIXES
                    and "html" not in mime
                    and (not mime.startswith("text/") or bool(disposition))
                )
                if is_attachment or is_binary_download:
                    req_url = str((event.get("request") or {}).get("url") or candidate)
                    probe_downloads.append(
                        {"url": req_url, "status": status, "headers": headers}
                    )
                    _safe_probe_send(
                        session,
                        "Fetch.failRequest",
                        {"requestId": request_id, "errorReason": "BlockedByClient"},
                    )
                    return
                _safe_probe_send(
                    session, "Fetch.continueResponse", {"requestId": request_id}
                )

            def download_started(download):
                downloads.append(download)
                # Discovery only observes the response, never saves an SI body.
                download.cancel()

            def guard(route):
                if (
                    not str(route.request.url)
                    .lower()
                    .startswith(("http://", "https://"))
                ):
                    route.fallback()
                    return
                try:
                    target = self._validate_url(str(route.request.url))
                except (TypeError, ValueError):
                    blocked.append(True)
                    route.abort("blockedbyclient")
                    return
                if (
                    route.request.is_navigation_request()
                    and route.request.frame == page.main_frame
                    and _looks_like_pdf_url(target)
                    and not allow_download
                ):
                    pdf_targets.append(True)
                    route.abort("blockedbyclient")
                    return
                route.fallback()

            try:
                # This also protects explicitly attached contexts where the
                # normal AN-owned context guard is intentionally unavailable.
                page.route("**/*", guard)
                if allow_download:
                    page.on("download", download_started)
                    if callable(getattr(context, "new_cdp_session", None)):
                        candidate_probe_session = None
                        try:
                            candidate_probe_session = context.new_cdp_session(page)
                            try:
                                tree = candidate_probe_session.send("Page.getFrameTree")
                                if isinstance(tree, dict):
                                    fid = (
                                        (tree.get("frameTree") or {})
                                        .get("frame", {})
                                        .get("id")
                                    )
                                    if isinstance(fid, str) and fid:
                                        probe_owned_frame_id = fid
                            except Exception:
                                pass
                            candidate_probe_session.on(
                                "Fetch.requestPaused", _on_probe_fetch_paused
                            )
                            candidate_probe_session.send(
                                "Fetch.enable",
                                {
                                    "patterns": [
                                        {
                                            "urlPattern": "*",
                                            "requestStage": "Response",
                                        }
                                    ]
                                },
                            )
                            probe_fetch_session = candidate_probe_session
                            probe_fetch_handler = _on_probe_fetch_paused
                        except Exception:
                            if candidate_probe_session is not None:
                                if probe_fetch_handler is not None:
                                    remove = getattr(
                                        candidate_probe_session,
                                        "remove_listener",
                                        None,
                                    )
                                    if callable(remove):
                                        try:
                                            remove(
                                                "Fetch.requestPaused",
                                                probe_fetch_handler,
                                            )
                                        except Exception:
                                            pass
                                if not _is_page_closed(page, self.session):
                                    try:
                                        candidate_probe_session.detach()
                                    except Exception:
                                        pass
                            probe_fetch_session = None
                            probe_fetch_handler = None
                response, error_type, error_code = None, None, None
                try:
                    try:
                        remaining = max(0.01, deadline - time.monotonic())
                        # Slow resources can delay DOMContentLoaded after a useful
                        # document has arrived. Keep time for the identity check.
                        reserve = 0.0 if allow_download else min(5.0, remaining / 4)
                        response = page.goto(
                            candidate,
                            wait_until="domcontentloaded",
                            timeout=min(
                                self.session.config.navigation_timeout,
                                remaining - reserve,
                            )
                            * 1000,
                        )
                        self._check_cancelled(cancel_check)
                    except Exception as exc:
                        from aletheia_nexus.core.task_control import TaskCancelled

                        if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                            raise
                        self._check_cancelled(cancel_check)
                        error_type = type(exc).__name__
                        match = re.search(r"net::[A-Z_]+", str(exc))
                        error_code = match.group(0) if match else None
                finally:
                    if probe_fetch_session is not None:
                        if probe_fetch_handler is not None:
                            remove = getattr(
                                probe_fetch_session, "remove_listener", None
                            )
                            if callable(remove):
                                try:
                                    remove("Fetch.requestPaused", probe_fetch_handler)
                                except Exception:
                                    pass
                        if not _is_page_closed(page, self.session):
                            _safe_probe_send(probe_fetch_session, "Fetch.disable")
                            try:
                                probe_fetch_session.detach()
                            except Exception:
                                pass
                        probe_fetch_session = None
                diagnostic = {
                    "status": "BROWSER_ARTICLE_NAVIGATION",
                    "page": redact_url_for_record(candidate),
                    "http_status": getattr(response, "status", None),
                    "error_type": error_type,
                    "error_code": error_code,
                    "pdf_target_blocked": bool(pdf_targets),
                    "unsafe_request_blocked": bool(blocked),
                }
                self.diagnostics.append(diagnostic)
                if blocked or pdf_targets:
                    continue
                if allow_download and probe_downloads:
                    from .supplement_formats import (
                        MIME_SUFFIXES,
                        response_filename_suffix,
                    )
                    from .supplements import _SUFFIXES, _official_link

                    probe = probe_downloads[0]
                    final_url = self._validate_url(probe["url"])
                    if not _official_link(candidate, final_url):
                        raise SupplementBrowserError(
                            "attachment_redirect_host_not_covered"
                        )
                    probe_headers = probe["headers"]
                    disposition = probe_headers.get("content-disposition", "")
                    mime = (
                        probe_headers.get("content-type", "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                    )
                    suffix = response_filename_suffix(disposition)
                    if not suffix:
                        suffix = (
                            MIME_SUFFIXES.get(mime)
                            or Path(unquote(urlsplit(final_url).path)).suffix.lower()
                        )
                    if suffix not in _SUFFIXES:
                        raise SupplementBrowserError(
                            "attachment_extension_not_supported"
                        )
                    return SimpleNamespace(
                        requested_url=candidate,
                        final_url=final_url,
                        text=None,
                        body_truncated=False,
                        size_bytes=0,
                        redirects=(),
                        download_hint={"extension": suffix},
                        transport="browser_download_headers",
                    )
                if allow_download and error_type and not downloads:
                    page.wait_for_timeout(100)
                if allow_download and downloads:
                    from .supplements import _SUFFIXES, _official_link

                    download = downloads[0]
                    final_url = self._validate_url(download.url)
                    if not _official_link(candidate, final_url):
                        raise SupplementBrowserError(
                            "attachment_redirect_host_not_covered"
                        )
                    suffix = Path(download.suggested_filename).suffix.lower()
                    if suffix not in _SUFFIXES:
                        raise SupplementBrowserError(
                            "attachment_extension_not_supported"
                        )
                    return SimpleNamespace(
                        requested_url=candidate,
                        final_url=final_url,
                        text=None,
                        body_truncated=False,
                        size_bytes=0,
                        redirects=(),
                        download_hint={"extension": suffix},
                        transport="browser_download_headers",
                    )
                if allow_download and response is not None and response.status == 200:
                    from .supplement_formats import (
                        MIME_SUFFIXES,
                        response_filename_suffix,
                    )
                    from .supplements import _SUFFIXES, _official_link

                    mime = (
                        response.headers.get("content-type", "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                    )
                    suffix = response_filename_suffix(
                        response.headers.get("content-disposition")
                    )
                    suffix = suffix if suffix in _SUFFIXES else MIME_SUFFIXES.get(mime)
                    if (
                        suffix
                        and "html" not in mime
                        and (
                            not mime.startswith("text/")
                            or response.headers.get("content-disposition")
                        )
                    ):
                        final_url = self._validate_url(str(page.url))
                        if not _official_link(candidate, final_url):
                            raise SupplementBrowserError(
                                "attachment_redirect_host_not_covered"
                            )
                        return SimpleNamespace(
                            requested_url=candidate,
                            final_url=final_url,
                            text=None,
                            body_truncated=False,
                            size_bytes=0,
                            redirects=(),
                            download_hint={"extension": suffix},
                            transport="browser_download_headers",
                        )
                if str(page.url).startswith("about:") or page.is_closed():
                    continue

                # A DOI redirect may replace the DOM between a clear challenge
                # observation and page.content(). Observe the same owned tab again
                # within the original budget. Never replay navigation or a handoff.
                def wait_for_document(attempt, reason):
                    if (
                        attempt >= 2
                        or blocked
                        or pdf_targets
                        or _is_page_closed(page, self.session)
                        or any(p is page for p in self._retained_pages)
                        or time.monotonic() >= deadline
                    ):
                        return False
                    self._check_cancelled(cancel_check)
                    self.diagnostics.append(
                        {
                            "status": "BROWSER_ARTICLE_OBSERVATION_RETRY",
                            "reason": reason,
                            "attempt": attempt + 2,
                        }
                    )
                    delay = min(
                        0.2 * (attempt + 1), max(0.0, deadline - time.monotonic())
                    )
                    if callable(getattr(page, "wait_for_timeout", None)):
                        page.wait_for_timeout(delay * 1000)
                    else:
                        time.sleep(delay)
                    self._check_cancelled(cancel_check)
                    return not (
                        blocked
                        or pdf_targets
                        or _is_page_closed(page, self.session)
                        or time.monotonic() >= deadline
                    )

                following = []
                for attempt in range(3):
                    human_wait = False
                    try:
                        self._validate_url(str(page.url))
                        wait_started = time.monotonic()
                        report, history, human_wait, returned = (
                            self._resolve_article_challenge(
                                page,
                                deadline=deadline,
                                max_bytes=max_bytes,
                                return_host=(
                                    urlsplit(str(page.url)).hostname
                                    if urlsplit(candidate).hostname == "doi.org"
                                    else urlsplit(candidate).hostname
                                ),
                            )
                        )
                        if human_wait:
                            deadline += time.monotonic() - wait_started
                        if returned is not None:
                            html = self._confirmed_html(
                                returned, deadline=deadline, max_bytes=max_bytes
                            )
                            if html is None:
                                raise SupplementBrowserError(
                                    "attachment_interaction_required"
                                )
                            return self._remember_page(
                                returned,
                                requested_url,
                                html,
                                transport="browser_authenticated_return_DOM",
                                access_clear=True,
                            )
                        authentication_seen = any(
                            item.kind
                            in {
                                ChallengeKind.AUTHENTICATION,
                                ChallengeKind.SSO,
                                ChallengeKind.MFA,
                            }
                            for item in history
                        )
                        gate = {
                            "status": "BROWSER_ARTICLE_PAGE",
                            "stage": "si_article_page",
                            "page": redact_url_for_record(str(page.url)),
                            "challenge": report.kind.value,
                            "page_retained": False,
                        }
                        self.diagnostics.append(gate)
                        if _BROWSER_ERROR_DOCUMENT in report.evidence:
                            _record_article_read_error(report, gate)
                            break
                        if report.kind in {
                            ChallengeKind.BOT_CHALLENGE,
                            ChallengeKind.CAPTCHA,
                            ChallengeKind.AUTHENTICATION,
                            ChallengeKind.SSO,
                            ChallengeKind.MFA,
                        }:
                            self._retained_pages.append(page)
                            gate.update(
                                page_retained=True,
                                needs_manual_check=True,
                                message="查找补充材料的官方文章页已保留，需要人工登录或验证。完成后可继续或仅补取 SI。",
                            )
                            raise SupplementBrowserError(
                                "attachment_interaction_required"
                            )
                        if report.kind == ChallengeKind.ACCESS_DENIED:
                            raise SupplementBrowserError("attachment_access_denied")
                        if report.kind == ChallengeKind.ENTITLEMENT:
                            if self.interaction is not None:
                                self._retained_pages.append(page)
                                gate.update(
                                    page_retained=True,
                                    needs_manual_check=True,
                                    message="页面提示访问权限不足，已保留供核对或使用合法机构登录；未取得附件。",
                                )
                            raise SupplementBrowserError(
                                "attachment_entitlement_required"
                            )
                        if (
                            report.kind == ChallengeKind.UNKNOWN
                            and not human_wait
                            and _OBSERVATION_UNAVAILABLE in report.evidence
                        ):
                            if wait_for_document(attempt, "OBSERVATION_UNAVAILABLE"):
                                continue
                        if report.kind != ChallengeKind.NONE:
                            break
                        if response is not None and (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .strip()
                            == "application/pdf"
                        ):
                            diagnostic["pdf_document_observed"] = True
                            break
                        html = self._confirmed_html(
                            page, deadline=deadline, max_bytes=max_bytes
                        )
                        if (
                            html is not None
                            or human_wait
                            or attempt > 0
                            or error_type == "TimeoutError"
                        ):
                            html = self._settled_article_html(
                                page, html, deadline=deadline, max_bytes=max_bytes
                            )
                        if (
                            blocked
                            or pdf_targets
                            or _is_page_closed(page, self.session)
                        ):
                            break
                        # The cleared tab can navigate to a network error while
                        # we wait for a DOI. Recheck before requesting login.
                        if (
                            human_wait
                            and html is None
                            and _record_article_read_error(_report_for_page(page), gate)
                        ):
                            break
                        if authentication_seen:
                            checked = (
                                self._rendered_discovery(page, html)
                                if html is not None
                                else {}
                            )
                            if checked.get("status") != "DISCOVERED":
                                self._retained_pages.append(page)
                                gate.update(
                                    page_retained=True,
                                    needs_manual_check=True,
                                    identity="UNIQUE_DOI_CONFIRMED"
                                    if html is not None
                                    else "IDENTITY_NOT_CONFIRMED",
                                    reason="POST_AUTH_INVENTORY_UNCONFIRMED",
                                    message="登录跳转后尚未确认附件清单，页面已保留。请完成登录并返回文章后继续检查；未将此状态判为未发现 SI。",
                                )
                                raise SupplementBrowserError(
                                    "attachment_interaction_required"
                                )
                        if html is not None:
                            if (
                                self._rendered_discovery(page, html)["status"]
                                == "DISCOVERED"
                            ):
                                self._retained_pages = [
                                    p for p in self._retained_pages if p is not page
                                ]
                            gate["identity"] = "UNIQUE_DOI_CONFIRMED"
                            return self._remember_page(
                                page,
                                requested_url,
                                html,
                                transport="browser_owned_article_DOM",
                                http_status=getattr(response, "status", None),
                                access_clear=True,
                            )
                        gate["identity"] = "IDENTITY_NOT_CONFIRMED"
                        # An official DOI resolver can expose a genuine article route
                        # without scholarly metadata of its own. Follow only the core's
                        # explicit canonical/refresh/article signals, never arbitrary
                        # links, and still require unique DOI metadata at the final page.
                        following = self._article_expansions(
                            page,
                            deadline=deadline,
                            max_bytes=max_bytes,
                            http_status=getattr(response, "status", None),
                        )
                        if (
                            human_wait
                            and not following
                            and any(
                                item.kind
                                in {ChallengeKind.BOT_CHALLENGE, ChallengeKind.CAPTCHA}
                                for item in history
                            )
                        ):
                            # The widget disappeared, but the requested DOI has not
                            # returned. Keep the original tab available for the reader.
                            if not any(p is page for p in self._retained_pages):
                                self._retained_pages.append(page)
                            gate.update(
                                page_retained=True,
                                needs_manual_check=True,
                                reason="POST_VERIFICATION_ARTICLE_UNCONFIRMED",
                                message="验证后仍未确认目标论文。已保留页面，请在看到论文后继续检查。",
                            )
                            raise SupplementBrowserError(
                                "attachment_interaction_required"
                            )
                        break
                    except Exception as exc:
                        if (
                            human_wait
                            or not _transient_document_read(exc)
                            or not wait_for_document(attempt, "DOCUMENT_CHANGED")
                        ):
                            raise
                for target, method in reversed(following):
                    if target not in visited and target not in pending:
                        pending.insert(0, target)
                        self.diagnostics.append(
                            {
                                "status": "BROWSER_ARTICLE_ROUTE_FOLLOWED",
                                "page": redact_url_for_record(str(page.url)),
                                "target": redact_url_for_record(target),
                                "method": method,
                            }
                        )
            except SupplementBrowserError:
                raise
            except Exception as exc:
                from aletheia_nexus.core.task_control import TaskCancelled

                if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                    raise
                self.diagnostics.append(
                    {
                        "status": "BROWSER_ARTICLE_OBSERVATION_FAILED",
                        "error_type": type(exc).__name__,
                        "reason": "DOCUMENT_CHANGED"
                        if _transient_document_read(exc)
                        else "OBSERVATION_ERROR",
                    }
                )
            finally:
                unroute = getattr(page, "unroute", None)
                if callable(unroute):
                    try:
                        unroute("**/*", guard)
                    except Exception:
                        pass
                if allow_download:
                    remove_listener = getattr(page, "remove_listener", None)
                    if callable(remove_listener):
                        try:
                            remove_listener("download", download_started)
                        except Exception:
                            pass
                # A valid page stays alive through all file_fetch calls. Every
                # rejected clear page can be released immediately.
                remembered = any(value is page for value in self.pages.values())
                retained = any(value is page for value in self._retained_pages)
                if not remembered and not retained:
                    self._close_owned_page(page)
        raise SupplementBrowserError("browser_parent_page_not_available")

    def _article_expansions(self, page, *, deadline, max_bytes, http_status):
        from .supplements import _OFFICIAL_GROUPS, _official_link, _under

        current = self._validate_url(str(page.url))
        host = (urlsplit(current).hostname or "").casefold()
        if not any(_under(host, d) for group in _OFFICIAL_GROUPS for d in group):
            return []
        html = bounded_read(
            page, "content", timeout=min(5.0, max(0.01, deadline - time.monotonic()))
        )
        if len(html.encode("utf-8")) > max_bytes:
            return []
        identity = validate_page_identity(target_doi=self.doi, parsed=parse_html(html))
        if identity.metadata_dois and identity.metadata_dois != (self.doi,):
            return []
        parent = FullTextCandidate(doi=self.doi, url=current, provenance=())
        resolution = RouteResolutionResult(
            source_candidate=parent,
            status=ResolutionStatus.NO_FILE_CANDIDATES,
            page=RetrievedPage(
                requested_url=current,
                final_url=current,
                http_status=http_status,
                content_type="text/html",
                text=html,
                size_bytes=len(html.encode("utf-8")),
            ),
        )
        output = []
        for item in derive_route_expansions(
            parent=parent, resolution=resolution, max_candidates=4
        ):
            target = self._validate_url(item.candidate.url)
            embedded = _embedded_redirect_target(target)
            if (
                _official_link(current, target)
                and not _looks_like_pdf_url(target)
                and not _is_sso_or_auth_url(target)
                and (
                    embedded is None
                    or (
                        _official_link(current, embedded)
                        and not _is_sso_or_auth_url(embedded)
                    )
                )
            ):
                output.append((target, item.method.value))
        return output

    def file_fetch(
        self,
        url,
        *,
        source_page,
        extension,
        output_dir,
        max_bytes,
        timeout,
        diagnostics=None,
        attachment=None,
        cancel_check=None,
    ):
        effective_cancel = (
            cancel_check
            if cancel_check is not None
            else getattr(self, "cancel_check", None)
        )
        self._check_cancelled(effective_cancel)
        start = len(self.diagnostics)
        try:
            if attachment is not None:
                from .supplement_repositories import _BASIS as PMC_BASIS
                from .supplement_repositories import (
                    file_url_allowed as pmc_file_allowed,
                )

                if attachment.get("association_basis") == PMC_BASIS:
                    if (attachment.get("evidence") or {}).get(
                        "doi"
                    ) != self.doi or not pmc_file_allowed(url, attachment):
                        raise SupplementBrowserError("attachment_host_not_covered")
                    return self._native_file(
                        url,
                        source_page=source_page,
                        output_dir=output_dir,
                        max_bytes=max_bytes,
                        timeout=timeout,
                        attachment=attachment,
                        cancel_check=effective_cancel,
                    )
            if attachment is not None:
                from .supplement_figshare import (
                    BASIS,
                    PUBLISHER_BASIS,
                    file_url_allowed,
                )

                if attachment.get("association_basis") in {BASIS, PUBLISHER_BASIS}:
                    if (attachment.get("evidence") or {}).get(
                        "resource_doi"
                    ) != self.doi or not file_url_allowed(url, attachment):
                        raise SupplementBrowserError("attachment_host_not_covered")
                    return self._native_file(
                        url,
                        source_page=source_page,
                        output_dir=output_dir,
                        max_bytes=max_bytes,
                        timeout=timeout,
                        attachment=attachment,
                        cancel_check=effective_cancel,
                    )
            return self._file_fetch(
                url,
                source_page=source_page,
                extension=extension,
                output_dir=output_dir,
                max_bytes=max_bytes,
                timeout=timeout,
                attachment=attachment,
                cancel_check=effective_cancel,
            )
        finally:
            if diagnostics is not None:
                diagnostics.extend(self.diagnostics[start:])

    def _file_fetch(
        self,
        url,
        *,
        source_page,
        extension,
        output_dir,
        max_bytes,
        timeout,
        attachment=None,
        cancel_check=None,
    ):
        from .supplements import _attachment_url_allowed

        url = str(httpx.URL(self._validate_url(url)))
        if not _attachment_url_allowed(source_page, url, attachment):
            raise SupplementBrowserError("attachment_host_not_covered")
        if source_page not in self.pages:
            self.page_fetch(source_page, timeout=timeout)
        source = self.pages.get(source_page)
        if source is None:
            raise SupplementBrowserError("browser_parent_page_not_available")
        if extension == ".pdf":
            # Reuse the core bounded chunked stream on the authenticated page
            # before falling back to same-origin or native download capture.
            blocked = []
            redirect_rejected = []

            def allowed(value):
                final = self._validate_url(value)
                if not _attachment_url_allowed(source_page, final, attachment):
                    redirect_rejected.append(final)
                    return False
                return True

            def safe_fetch(route):
                request_url = str(route.request.url)
                lowered = request_url.lower()
                if not lowered.startswith(("http://", "https://")):
                    if lowered.startswith(_SAFE_INTERNAL_SCHEMES):
                        route.fallback()
                        return
                    blocked.append(True)
                    route.abort("blockedbyclient")
                    return
                try:
                    target = self._validate_url(request_url)
                except (TypeError, ValueError):
                    blocked.append(True)
                    route.abort("blockedbyclient")
                    return
                if _root_request_url(route.request) == _comparable_url(
                    url
                ) and not _attachment_url_allowed(source_page, target, attachment):
                    blocked.append(True)
                    route.abort("blockedbyclient")
                else:
                    route.fallback()

            source.route("**/*", safe_fetch)
            cors_blocked = False
            resource = None
            try:
                resource = stream_browser_file(
                    source,
                    url,
                    output_dir=output_dir,
                    max_bytes=max_bytes,
                    timeout=timeout,
                    allowed_url=allowed,
                    cancel_check=cancel_check
                    if cancel_check is not None
                    else getattr(self, "cancel_check", None),
                )
            except AcquisitionTooLargeError:
                raise
            except BrowserStreamBlockedError as exc:
                cors_blocked = True
                self.diagnostics.append(
                    {
                        "status": "BROWSER_PDF_STREAM_CORS_BLOCKED",
                        "reason": exc.code,
                        "error_type": type(exc).__name__,
                        "url": redact_url_for_record(url),
                    }
                )
            except Exception as exc:
                from aletheia_nexus.core.task_control import TaskCancelled

                if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                    raise
                self.diagnostics.append(
                    {
                        "status": "BROWSER_PDF_STREAM_UNAVAILABLE",
                        "error_type": type(exc).__name__,
                        "url": redact_url_for_record(url),
                    }
                )
            finally:
                unroute = getattr(source, "unroute", None)
                if callable(unroute):
                    try:
                        unroute("**/*", safe_fetch)
                    except Exception:
                        pass
            if blocked:
                if resource is not None and resource.local_path is not None:
                    resource.local_path.unlink(missing_ok=True)
                raise SupplementBrowserError("unsafe_attachment_redirect")
            if redirect_rejected:
                if resource is not None and resource.local_path is not None:
                    resource.local_path.unlink(missing_ok=True)
                raise SupplementBrowserError("attachment_redirect_host_not_covered")
            if resource is not None:
                self.diagnostics.append(
                    {
                        "status": "BROWSER_PDF_STREAM_COMPLETED",
                        "http_status": 200,
                        "received_bytes": resource.size_bytes,
                        "url": redact_url_for_record(resource.final_url),
                    }
                )
                return resource
            if not cors_blocked:
                resource = self._origin_pdf_fetch(
                    url,
                    source_page=source_page,
                    output_dir=output_dir,
                    max_bytes=max_bytes,
                    timeout=timeout,
                    **(
                        {"cancel_check": cancel_check}
                        if cancel_check is not None
                        else {}
                    ),
                )
                if resource is not None:
                    return resource
        if extension in {".mp4", ".mp3", ".mpg", ".mpeg"}:
            resource = self._origin_media_fetch(
                url,
                source_page=source_page,
                output_dir=output_dir,
                max_bytes=max_bytes,
                timeout=timeout,
                attachment=attachment,
                **({"cancel_check": cancel_check} if cancel_check is not None else {}),
            )
            if resource is not None:
                return resource
        return self._native_file(
            url,
            source_page=source_page,
            output_dir=output_dir,
            max_bytes=max_bytes,
            timeout=timeout,
            attachment=attachment,
            **({"cancel_check": cancel_check} if cancel_check is not None else {}),
        )

    def _origin_media_fetch(
        self,
        url,
        *,
        source_page,
        output_dir,
        max_bytes,
        timeout,
        attachment,
        cancel_check=None,
    ):
        """Read an entitled full media response in an owned background origin."""
        from .supplements import _attachment_url_allowed

        if not callable(getattr(self.session, "new_background_page", None)):
            return None
        target = urlsplit(self._validate_url(url))
        root = f"{target.scheme}://{target.netloc}/"
        page = self._new_page(self.session._context)
        blocked = []

        def allowed(value):
            return _attachment_url_allowed(
                source_page, self._validate_url(value), attachment
            )

        def guard(route):
            value = str(route.request.url)
            lowered = value.lower()
            if not lowered.startswith(("http://", "https://")):
                if lowered.startswith(_SAFE_INTERNAL_SCHEMES):
                    route.fallback()
                    return
                blocked.append(True)
                route.abort("blockedbyclient")
                return
            try:
                self._validate_url(value)
                if value != root and not allowed(value):
                    raise ValueError("attachment_redirect_host_not_covered")
            except (TypeError, ValueError):
                blocked.append(True)
                route.abort("blockedbyclient")
                return
            route.fallback()

        resource = None
        try:
            page.route("**/*", guard)
            page.goto(
                root, wait_until="domcontentloaded", timeout=min(timeout, 15) * 1000
            )
            observed = urlsplit(str(page.url))
            if (observed.scheme, observed.netloc) != (target.scheme, target.netloc):
                return None
            resource = stream_browser_file(
                page,
                url,
                output_dir=output_dir,
                max_bytes=max_bytes,
                timeout=timeout,
                allowed_url=allowed,
                cancel_check=cancel_check
                if cancel_check is not None
                else getattr(self, "cancel_check", None),
            )
            if blocked:
                resource.local_path.unlink(missing_ok=True)
                return None
            self.diagnostics.append(
                {
                    "status": "BROWSER_MEDIA_STREAM_COMPLETED",
                    "received_bytes": resource.size_bytes,
                    "http_status": 200,
                }
            )
            return resource
        except AcquisitionTooLargeError:
            raise
        except BrowserStreamBlockedError as exc:
            self.diagnostics.append(
                {
                    "status": "BROWSER_MEDIA_STREAM_CORS_BLOCKED",
                    "reason": exc.code,
                    "error_type": type(exc).__name__,
                }
            )
            return None
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            self.diagnostics.append(
                {
                    "status": "BROWSER_MEDIA_STREAM_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                }
            )
            return None
        finally:
            unroute = getattr(page, "unroute", None)
            if callable(unroute):
                try:
                    unroute("**/*", guard)
                except Exception:
                    pass
            self._close_owned_page(page)

    def _origin_pdf_fetch(
        self,
        url,
        *,
        source_page,
        output_dir,
        max_bytes,
        timeout,
        cancel_check=None,
    ):
        """Read a CDN PDF in its normal origin via chunked streaming.

        This fallback uses only an owned background tab. Parent association was
        already verified; the origin page is not bibliographic evidence. Browser
        security/cookies remain in place and file validation remains mandatory.
        """
        from .supplements import _official_link

        if not callable(getattr(self.session, "new_background_page", None)):
            return None
        target = urlsplit(self._validate_url(url))
        root = f"{target.scheme}://{target.netloc}/"
        if not _official_link(source_page, url):
            raise SupplementBrowserError("attachment_host_not_covered")
        page = self._new_page(self.session._context)
        blocked = []

        def allowed(value):
            return _official_link(source_page, self._validate_url(value))

        def guard(route):
            value = str(route.request.url)
            lowered = value.lower()
            if not lowered.startswith(("http://", "https://")):
                if lowered.startswith(_SAFE_INTERNAL_SCHEMES):
                    route.fallback()
                    return
                blocked.append(True)
                route.abort("blockedbyclient")
                return
            try:
                checked = self._validate_url(value)
                if checked != root and not _official_link(source_page, checked):
                    raise ValueError("attachment_redirect_host_not_covered")
            except (TypeError, ValueError):
                blocked.append(True)
                route.abort("blockedbyclient")
                return
            route.fallback()

        try:
            page.route("**/*", guard)
            page.goto(
                root, wait_until="domcontentloaded", timeout=min(timeout, 15) * 1000
            )
            observed_origin = urlsplit(str(page.url))
            if (observed_origin.scheme, observed_origin.netloc) != (
                target.scheme,
                target.netloc,
            ):
                return None
            budget = min(120, timeout * 4)
            resource = stream_browser_file(
                page,
                url,
                output_dir=output_dir,
                max_bytes=max_bytes,
                timeout=budget,
                allowed_url=allowed,
                cancel_check=cancel_check
                if cancel_check is not None
                else getattr(self, "cancel_check", None),
            )
            if blocked:
                resource.local_path.unlink(missing_ok=True)
                return None
            self.diagnostics.append(
                {
                    "status": "BROWSER_SAME_ORIGIN_PDF_FETCH",
                    "http_status": 200,
                    "reason": "PDF_BYTES_RECEIVED",
                    "received_bytes": resource.size_bytes,
                    "url": redact_url_for_record(resource.final_url),
                }
            )
            return resource
        except AcquisitionTooLargeError:
            raise
        except BrowserStreamBlockedError as exc:
            self.diagnostics.append(
                {
                    "status": "BROWSER_SAME_ORIGIN_PDF_CORS_BLOCKED",
                    "reason": exc.code,
                    "error_type": type(exc).__name__,
                }
            )
            return None
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            self.diagnostics.append(
                {
                    "status": "BROWSER_SAME_ORIGIN_PDF_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                }
            )
            return None
        finally:
            unroute = getattr(page, "unroute", None)
            if callable(unroute):
                try:
                    unroute("**/*", guard)
                except Exception:
                    pass
            self._close_owned_page(page)

    def _native_file(
        self,
        url,
        *,
        source_page,
        output_dir,
        max_bytes,
        timeout,
        attachment=None,
        allowed_url=None,
        cancel_check=None,
    ):
        from .supplements import _attachment_url_allowed

        effective_cancel = (
            cancel_check
            if cancel_check is not None
            else getattr(self, "cancel_check", None)
        )
        context = self.session._context
        page = self._new_page(context)
        capture = create_download_capture(
            CdpDownloadCapture,
            context,
            output_dir,
            page=page,
            max_bytes=max_bytes,
            timeout=timeout,
        )
        comparable_url = _comparable_url(url)
        owned_urls, owned_guids, too_large, blocked = (
            {url, comparable_url},
            {},
            [],
            [],
        )
        owned_frames: set[str] = set()
        cancelled: set[str] = set()
        completed: set[str] = set()
        pdf_responses: list[Any] = []
        inline_responses: list[Any] = []
        finished_requests: set[int] = set()
        read_responses: set[int] = set()
        captured_inline_pdfs: list[Any] = []
        network_responses: dict[str, dict[str, Any]] = {}
        network_finished: set[str] = set()
        network_read_ids: set[str] = set()
        viewer_attempted = False
        frame_session = None
        inline_fetch_session = None
        inline_fetch_handler = None
        navigated_handler: Any = None
        attached_handler: Any = None
        unclaimed_tab_download_seen = False
        retained = False
        started = time.monotonic()
        progress_bytes: dict[str, int] = {}
        progressed_at = [started]
        navigation_response, navigation_error, navigation_error_code = None, None, None

        def guard(route):
            request_url = str(route.request.url)
            lowered = request_url.lower()
            if not lowered.startswith(("http://", "https://")):
                if lowered.startswith(_SAFE_INTERNAL_SCHEMES):
                    route.fallback()
                    return
                blocked.append(True)
                route.abort("blockedbyclient")
                return
            try:
                target = self._validate_url(request_url)
            except (TypeError, ValueError):
                blocked.append(True)
                route.abort("blockedbyclient")
                return
            if _root_request_url(route.request) == comparable_url:
                if not (
                    allowed_url(target)
                    if allowed_url
                    else _attachment_url_allowed(source_page, target, attachment)
                ):
                    blocked.append(True)
                    route.abort("blockedbyclient")
                    return
                owned_urls.add(target)
                owned_urls.add(_comparable_url(target))
            route.fallback()

        def begun(event):
            nonlocal unclaimed_tab_download_seen
            guid = event.get("guid")
            event_url = event.get("url")
            if (
                (attachment is not None or allowed_url is not None)
                and event.get("frameId") in owned_frames
                and isinstance(event_url, str)
                and (
                    allowed_url(event_url)
                    if allowed_url
                    else _attachment_url_allowed(source_page, event_url, attachment)
                )
            ):
                # Chromium may report only the final CDN URL for a download,
                # without dispatching another Playwright route callback. The
                # exact manifest file id/name/bucket plus owned frame authorizes
                # that URL; checksum/size are still checked before registration.
                owned_urls.add(event_url)
                owned_urls.add(_comparable_url(event_url))
            url_matched = isinstance(event_url, str) and (
                event_url in owned_urls or _comparable_url(event_url) in owned_urls
            )
            event_frame = event.get("frameId")
            if (
                url_matched
                and event_frame in owned_frames
                and isinstance(guid, str)
                and re.fullmatch(r"[A-Za-z0-9-]{1,128}", guid)
            ):
                owned_guids[guid] = event_url
            elif url_matched or event_frame in owned_frames:
                if event_frame not in owned_frames:
                    unclaimed_tab_download_seen = True
                self.diagnostics.append(
                    {
                        "status": "BROWSER_NATIVE_DOWNLOAD_NOT_CORRELATED",
                        "request_url_matched": url_matched,
                        "owned_frame_matched": event_frame in owned_frames,
                    }
                )
            elif event_frame not in owned_frames:
                unclaimed_tab_download_seen = True

        def progress(event):
            guid = event.get("guid")
            if guid not in owned_guids:
                return
            received = event.get("receivedBytes", 0)
            if received > progress_bytes.get(guid, 0):
                progress_bytes[guid] = received
                progressed_at[0] = time.monotonic()
            if event.get("state") in {"completed", "canceled"}:
                completed.add(guid)
            if (
                max(event.get("receivedBytes", 0), event.get("totalBytes", 0))
                > max_bytes
            ):
                too_large.append(True)
                if getattr(capture, "uses_browser_download_behavior", True):
                    try:
                        capture.session.send(
                            "Browser.cancelDownload",
                            {"guid": event["guid"], **capture._context_params},
                        )
                        cancelled.add(guid)
                    except Exception:
                        pass  # The byte-cap failure below still prevents saving it.

        def observed_response(response):
            from .supplement_formats import MIME_SUFFIXES

            try:
                if _root_request_url(response.request) == comparable_url:
                    self.diagnostics.append(
                        {
                            "status": "NATIVE_ATTACHMENT_RESPONSE",
                            "http_status": response.status,
                            "content_type": response.headers.get("content-type"),
                            "content_length": response.headers.get("content-length"),
                            "url": redact_url_for_record(response.url),
                        }
                    )
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if isinstance(location, str) and location.strip():
                            from urllib.parse import urljoin

                            next_url = self._validate_url(
                                urljoin(str(response.url), location.strip())
                            )
                            is_allowed_hop = (
                                allowed_url(next_url)
                                if allowed_url
                                else _attachment_url_allowed(
                                    source_page, next_url, attachment
                                )
                            )
                            if is_allowed_hop:
                                owned_urls.add(next_url)
                                owned_urls.add(_comparable_url(next_url))
                    if (
                        response.status == 200
                        and response.request.frame == page.main_frame
                        and (
                            allowed_url(str(response.url))
                            if allowed_url
                            else _attachment_url_allowed(
                                source_page, str(response.url), attachment
                            )
                        )
                    ):
                        mime = (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                        )
                        if mime == "application/pdf":
                            pdf_responses.append(response)
                        elif mime in MIME_SUFFIXES:
                            # Inline images/text do not start a browser download.
                            # Admit only supported MIME types from this exact
                            # owned main-frame navigation, never page assets.
                            inline_responses.append(response)
            except Exception:
                pass

        def request_finished(request):
            try:
                if (
                    request.frame == page.main_frame
                    and _root_request_url(request) == comparable_url
                ):
                    finished_requests.add(id(request))
            except Exception:
                pass

        def _safe_cdp_send(cdp_session, method, params=None):
            try:
                if params is None:
                    return cdp_session.send(method)
                return cdp_session.send(method, params)
            except Exception:
                return None

        def _on_network_response(event):
            rid = event.get("requestId")
            resp = event.get("response") or {}
            if not isinstance(rid, str) or not rid or not isinstance(resp, dict):
                return
            network_responses[rid] = {
                "url": str(resp.get("url") or ""),
                "status": int(resp.get("status") or 0),
                "mime": str(resp.get("mimeType") or "")
                .split(";", 1)[0]
                .strip()
                .lower(),
                "headers": {
                    str(k).casefold(): str(v)
                    for k, v in (resp.get("headers") or {}).items()
                },
                "frameId": str(event.get("frameId") or ""),
            }

        def _on_network_finished(event):
            rid = event.get("requestId")
            if isinstance(rid, str) and rid:
                encoded = event.get("encodedDataLength")
                if isinstance(encoded, (int, float)) and encoded > 0:
                    info = network_responses.get(rid)
                    if info is not None:
                        info["encoded_length"] = int(encoded)
                network_finished.add(rid)

        def _on_inline_fetch_paused(event):
            session = inline_fetch_session
            if session is None:
                return
            request_id = event.get("requestId")
            if not request_id:
                return
            status = int(event.get("responseStatusCode") or 0)
            headers = _response_header_map(event)
            mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            resource_type = str(event.get("resourceType") or "")
            req_url = str((event.get("request") or {}).get("url") or "")
            event_frame = str(event.get("frameId") or "")
            if (
                captured_inline_pdfs
                or status != 200
                or mime != "application/pdf"
                or resource_type not in ("", "Document", "Other")
                or _is_attachment_download_response(event)
                or (event_frame and owned_frames and event_frame not in owned_frames)
            ):
                _safe_cdp_send(
                    session, "Fetch.continueResponse", {"requestId": request_id}
                )
                return
            try:
                final = self._validate_url(req_url)
            except (TypeError, ValueError):
                blocked.append(True)
                _safe_cdp_send(
                    session,
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                )
                return
            is_allowed = (
                allowed_url(final)
                if allowed_url
                else _attachment_url_allowed(source_page, final, attachment)
            )
            if not is_allowed:
                blocked.append(True)
                _safe_cdp_send(
                    session,
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                )
                return
            try:
                declared_bytes = max(0, int(headers.get("content-length") or 0))
            except ValueError:
                declared_bytes = 0
            if declared_bytes > max_bytes:
                too_large.append(True)
                _safe_cdp_send(
                    session,
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                )
                return

            stream_handle = None
            stream_resp = _safe_cdp_send(
                session, "Fetch.takeResponseBodyAsStream", {"requestId": request_id}
            )
            if isinstance(stream_resp, dict):
                stream_handle = stream_resp.get("stream")
            if stream_handle:
                directory = Path(output_dir)
                directory.mkdir(parents=True, exist_ok=True)
                temp_path = directory / f".an-inline-{uuid4().hex}.part"
                received = 0
                oversized = False
                digest = hashlib.sha256()
                try:
                    with temp_path.open("xb") as handle:
                        while True:
                            read_size = min(262144, max(1, (max_bytes - received) + 1))
                            part = _safe_cdp_send(
                                session,
                                "IO.read",
                                {"handle": stream_handle, "size": read_size},
                            )
                            data = (
                                part.get("data", "") if isinstance(part, dict) else ""
                            )
                            if data:
                                chunk = (
                                    base64.b64decode(data)
                                    if part.get("base64Encoded")
                                    else data.encode("utf-8")
                                )
                                received += len(chunk)
                                if received > max_bytes:
                                    oversized = True
                                    break
                                digest.update(chunk)
                                handle.write(chunk)
                            if not isinstance(part, dict) or part.get("eof"):
                                break
                except Exception:
                    oversized = False
                    received = 0
                finally:
                    _safe_cdp_send(session, "IO.close", {"handle": stream_handle})
                if oversized:
                    temp_path.unlink(missing_ok=True)
                    too_large.append(True)
                    _safe_cdp_send(
                        session,
                        "Fetch.failRequest",
                        {"requestId": request_id, "errorReason": "BlockedByClient"},
                    )
                    return
                if received > 0:
                    try:
                        with temp_path.open("rb") as check_handle:
                            prefix = check_handle.read(1024)
                    except OSError:
                        prefix = b""
                    if not is_native_pdf_placeholder(prefix) and b"%PDF-" in prefix:
                        self.diagnostics.append(
                            {
                                "status": "BROWSER_NATIVE_PDF_RESPONSE",
                                "reason": "PDF_BYTES_RECEIVED",
                                "capture_method": "cdp_fetch_stream",
                                "received_bytes": received,
                                "http_status": status,
                            }
                        )
                        captured_inline_pdfs.append(
                            RetrievedResource(
                                requested_url=url,
                                final_url=final,
                                http_status=status,
                                content_type=headers.get("content-type"),
                                size_bytes=received,
                                sha256=digest.hexdigest(),
                                local_path=temp_path,
                            )
                        )
                        _safe_cdp_send(
                            session,
                            "Fetch.failRequest",
                            {"requestId": request_id, "errorReason": "BlockedByClient"},
                        )
                        return
                    raw_non_pdf = (
                        temp_path.read_bytes() if received <= 2 * 1024 * 1024 else None
                    )
                    temp_path.unlink(missing_ok=True)
                    if raw_non_pdf is not None:
                        _safe_cdp_send(
                            session,
                            "Fetch.fulfillRequest",
                            {
                                "requestId": request_id,
                                "responseCode": status,
                                "responseHeaders": event.get("responseHeaders") or [],
                                "body": base64.b64encode(raw_non_pdf).decode("ascii"),
                            },
                        )
                    else:
                        _safe_cdp_send(
                            session,
                            "Fetch.failRequest",
                            {"requestId": request_id, "errorReason": "BlockedByClient"},
                        )
                    return
                temp_path.unlink(missing_ok=True)

            if 0 < declared_bytes <= min(max_bytes, _MAX_INLINE_BASE64_BYTES):
                body_resp = _safe_cdp_send(
                    session, "Fetch.getResponseBody", {"requestId": request_id}
                )
                if isinstance(body_resp, dict) and isinstance(
                    body_resp.get("body"), str
                ):
                    raw = (
                        base64.b64decode(body_resp["body"])
                        if body_resp.get("base64Encoded")
                        else body_resp["body"].encode("utf-8")
                    )
                    if len(raw) > max_bytes:
                        too_large.append(True)
                        _safe_cdp_send(
                            session,
                            "Fetch.failRequest",
                            {"requestId": request_id, "errorReason": "BlockedByClient"},
                        )
                        return
                    if not is_native_pdf_placeholder(raw) and b"%PDF-" in raw[:1024]:
                        self.diagnostics.append(
                            {
                                "status": "BROWSER_NATIVE_PDF_RESPONSE",
                                "reason": "PDF_BYTES_RECEIVED",
                                "capture_method": "cdp_fetch_body",
                                "received_bytes": len(raw),
                                "http_status": status,
                            }
                        )
                        captured_inline_pdfs.append(
                            _resource_from_bytes(
                                candidate=FullTextCandidate(
                                    doi=self.doi, url=url, provenance=()
                                ),
                                final_url=final,
                                status=status,
                                content_type=headers.get("content-type"),
                                body=raw,
                                output_dir=output_dir,
                            )
                        )
                        _safe_cdp_send(
                            session,
                            "Fetch.failRequest",
                            {"requestId": request_id, "errorReason": "BlockedByClient"},
                        )
                        return
            _safe_cdp_send(session, "Fetch.continueResponse", {"requestId": request_id})

        def _take_captured_inline_pdf(timeout_s: float = 0.0):
            wait_inline = getattr(capture, "wait_inline_pdf", None)
            if not callable(wait_inline):
                return None
            inline = wait_inline(
                page,
                timeout_s,
                expected_frame_ids=owned_frames or None,
            )
            if inline is None:
                return None
            inline_path, inline_final = inline
            try:
                final = self._validate_url(inline_final)
            except (TypeError, ValueError):
                Path(inline_path).unlink(missing_ok=True)
                blocked.append(True)
                raise SupplementBrowserError("unsafe_attachment_redirect")
            is_allowed = (
                allowed_url(final)
                if allowed_url
                else _attachment_url_allowed(source_page, final, attachment)
            )
            if not is_allowed:
                Path(inline_path).unlink(missing_ok=True)
                blocked.append(True)
                raise SupplementBrowserError("unsafe_attachment_redirect")
            try:
                inline_size = Path(inline_path).stat().st_size
            except OSError:
                return None
            if inline_size > max_bytes:
                Path(inline_path).unlink(missing_ok=True)
                too_large.append(True)
                raise AcquisitionTooLargeError(
                    "Browser attachment exceeds the byte limit"
                )
            temporary, size, digest = stage_completed_download(
                inline_path, output_dir, max_bytes=max_bytes
            )
            Path(inline_path).unlink(missing_ok=True)
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_PDF_RESPONSE",
                    "reason": "PDF_BYTES_RECEIVED",
                    "capture_method": "cdp_capture_inline_pdf",
                    "received_bytes": size,
                    "http_status": 200,
                }
            )
            return RetrievedResource(
                requested_url=url,
                final_url=final,
                http_status=200,
                content_type="application/pdf",
                local_path=temporary,
                size_bytes=size,
                sha256=digest,
            )

        try:
            page.route("**/*", guard)
            page.on("response", observed_response)
            page.on("requestfinished", request_finished)
            if capture.active:
                capture.session.on("Browser.downloadWillBegin", begun)
                capture.session.on("Browser.downloadProgress", progress)
            if not capture.active:
                raise SupplementBrowserError("browser_native_capture_unavailable")
            frame_session = context.new_cdp_session(page)
            frame_session.send("Page.enable")
            tree = frame_session.send("Page.getFrameTree")
            frame_id = tree.get("frameTree", {}).get("frame", {}).get("id")
            if not isinstance(frame_id, str) or not frame_id:
                raise SupplementBrowserError("browser_download_owner_not_confirmed")
            owned_frames.add(frame_id)

            def navigated(event):
                frame = event.get("frame", {})
                if (
                    not frame.get("parentId") or frame.get("parentId") in owned_frames
                ) and isinstance(frame.get("id"), str):
                    owned_frames.add(frame["id"])

            navigated_handler = navigated
            frame_session.on("Page.frameNavigated", navigated)

            def attached(event):
                if event.get("parentFrameId") in owned_frames and isinstance(
                    event.get("frameId"), str
                ):
                    owned_frames.add(event["frameId"])

            attached_handler = attached
            frame_session.on("Page.frameAttached", attached)
            try:
                frame_session.on("Network.responseReceived", _on_network_response)
                frame_session.on("Network.loadingFinished", _on_network_finished)
                frame_session.send("Network.enable", {})
            except Exception:
                pass
            if getattr(capture, "uses_browser_download_behavior", True) and callable(
                getattr(context, "new_cdp_session", None)
            ):
                candidate_fetch_session = None
                try:
                    candidate_fetch_session = context.new_cdp_session(page)
                    candidate_fetch_session.on(
                        "Fetch.requestPaused", _on_inline_fetch_paused
                    )
                    candidate_fetch_session.send(
                        "Fetch.enable",
                        {"patterns": [{"urlPattern": "*", "requestStage": "Response"}]},
                    )
                    inline_fetch_session = candidate_fetch_session
                    inline_fetch_handler = _on_inline_fetch_paused
                except Exception:
                    if candidate_fetch_session is not None and not _is_page_closed(
                        page, self.session
                    ):
                        try:
                            candidate_fetch_session.detach()
                        except Exception:
                            pass
            try:
                navigation_response = page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=timeout * 1000,
                    referer=source_page.split("?", 1)[0].split("#", 1)[0],
                )
                self._check_cancelled(effective_cancel)
            except Exception as exc:
                from aletheia_nexus.core.task_control import TaskCancelled

                if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                    raise
                self._check_cancelled(effective_cancel)
                # Native attachment navigation commonly reports download-started.
                # Only a correlated completed transfer below is accepted.
                navigation_error = type(exc).__name__
                match = re.search(r"net::[A-Z_]+", str(exc))
                navigation_error_code = match.group(0) if match else None
            self.diagnostics.append(
                {
                    "status": "NATIVE_ATTACHMENT_NAVIGATION",
                    "http_status": getattr(navigation_response, "status", None),
                    "error_type": navigation_error,
                    "error_code": navigation_error_code,
                }
            )
            deadline = started + timeout
            hard_deadline = started + timeout * 4
            if (
                not owned_guids
                and not captured_inline_pdfs
                and not getattr(capture, "inline_pdf_started", False)
                and not too_large
                and not blocked
            ):
                current_url = str(getattr(page, "url", "") or "")
                # The browser already timed out. Its timer and the host's
                # monotonic clock may disagree by a tick. A blank tab has no
                # challenge to inspect, but keep polling owned downloads below.
                if (
                    navigation_error == "TimeoutError"
                    and self.interaction is None
                    and current_url in {"", "about:blank"}
                ):
                    self.diagnostics.append(
                        {
                            "status": "NATIVE_ATTACHMENT_PAGE",
                            "challenge": ChallengeKind.UNKNOWN.value,
                            "reason": "NAVIGATION_TIMEOUT",
                            "url": redact_url_for_record(current_url),
                            "page_retained": False,
                        }
                    )
                else:
                    wait_started = time.monotonic()
                    report, _, human_wait = _resolve_page_challenge(
                        page,
                        config=self._challenge_config(deadline, "si_attachment_file"),
                        return_host=urlsplit(url).hostname,
                        # Attachment downloads can complete while the tab keeps
                        # its CAPTCHA/blank redirect document. Only a completed,
                        # frame-and-URL-owned transfer may end that human wait;
                        # normal size/format/hash validation still follows below.
                        completion_check=lambda: bool(
                            (callable(effective_cancel) and effective_cancel())
                            or captured_inline_pdfs
                            or getattr(capture, "inline_pdf_started", False)
                            or too_large
                            or blocked
                            or any(
                                capture.wait(
                                    page,
                                    0,
                                    expected_url=observed,
                                    expected_guid=guid,
                                    expected_frame_ids=owned_frames,
                                )
                                is not None
                                for guid, observed in tuple(owned_guids.items())
                            )
                        ),
                    )
                    self._check_cancelled(effective_cancel)
                    if human_wait:
                        waited = time.monotonic() - wait_started
                        deadline += waited
                        hard_deadline += waited
                    content_type, title = None, None
                    if self.interaction is not None or time.monotonic() < hard_deadline:
                        obs_timeout = min(
                            2.0, max(0.05, hard_deadline - time.monotonic())
                        )
                        try:
                            content_type = bounded_read(
                                page,
                                "evaluate",
                                "document.contentType",
                                timeout=obs_timeout,
                            )
                            title = bounded_read(page, "title", timeout=obs_timeout)
                        except Exception:
                            content_type, title = None, None
                    gate = {
                        "status": "NATIVE_ATTACHMENT_PAGE",
                        "challenge": report.kind.value,
                        "content_type": content_type,
                        "title": title[:200] if isinstance(title, str) else None,
                        "url": redact_url_for_record(str(page.url)),
                        "page_retained": False,
                    }
                    self.diagnostics.append(gate)
                    if _BROWSER_ERROR_DOCUMENT in report.evidence:
                        gate.update(
                            reason="BROWSER_NETWORK_ERROR",
                            error_code=report.evidence[-1],
                        )
                    if report.kind in {
                        ChallengeKind.BOT_CHALLENGE,
                        ChallengeKind.CAPTCHA,
                        ChallengeKind.AUTHENTICATION,
                        ChallengeKind.SSO,
                        ChallengeKind.MFA,
                    }:
                        retained = True
                        gate.update(
                            page_retained=True,
                            needs_manual_check=True,
                            message="附件页面已保留，需要人工登录或验证。请在 AN 浏览器完成后继续或仅补取 SI。",
                        )
                        raise SupplementBrowserError("attachment_interaction_required")
                    if report.kind == ChallengeKind.ACCESS_DENIED:
                        raise SupplementBrowserError("attachment_access_denied")
                    if report.kind == ChallengeKind.ENTITLEMENT:
                        raise SupplementBrowserError("attachment_entitlement_required")
            while True:
                self._check_cancelled(effective_cancel)
                loop_end = min(hard_deadline, max(deadline, progressed_at[0] + timeout))
                if time.monotonic() >= loop_end:
                    break
                poll = getattr(capture, "poll", None)
                if callable(poll):
                    poll()
                if blocked:
                    raise SupplementBrowserError("unsafe_attachment_redirect")
                if too_large or getattr(capture, "too_large_detected", False):
                    raise AcquisitionTooLargeError(
                        "Browser attachment exceeds the byte limit"
                    )
                if captured_inline_pdfs:
                    return captured_inline_pdfs.pop(0)
                inline_resource = _take_captured_inline_pdf(0.0)
                if inline_resource is not None:
                    return inline_resource
                for response in [*pdf_responses, *inline_responses]:
                    if id(response) in read_responses:
                        continue
                    request = response.request
                    if (
                        id(request) not in finished_requests
                        and request.timing.get("responseEnd", -1) < 0
                    ):
                        continue
                    read_responses.add(id(response))
                    read_response = (
                        self._inline_pdf_response
                        if response in pdf_responses
                        else self._inline_attachment_response
                    )
                    diag_before = len(self.diagnostics)
                    resource = read_response(
                        response,
                        url=url,
                        source_page=source_page,
                        output_dir=output_dir,
                        max_bytes=max_bytes,
                        deadline=deadline,
                        attachment=attachment,
                    )
                    if resource is not None:
                        return resource
                    if (
                        response not in pdf_responses
                        and not owned_guids
                        and any(
                            item.get("reason") == "DEFERRED_OVER_INLINE_BASE64_LIMIT"
                            for item in self.diagnostics[diag_before:]
                        )
                    ):
                        resource = self._inline_attachment_stream(
                            page,
                            response=response,
                            url=url,
                            source_page=source_page,
                            output_dir=output_dir,
                            max_bytes=max_bytes,
                            deadline=deadline,
                            attachment=attachment,
                            allowed_url=allowed_url,
                            cancel_check=effective_cancel,
                        )
                        if resource is not None:
                            return resource
                if frame_session is not None and network_finished:
                    resource = self._network_pdf_resource(
                        frame_session,
                        network_responses=network_responses,
                        network_finished=network_finished,
                        network_read_ids=network_read_ids,
                        url=url,
                        source_page=source_page,
                        output_dir=output_dir,
                        max_bytes=max_bytes,
                        attachment=attachment,
                        allowed_url=allowed_url,
                        owned_frames=owned_frames,
                        max_base64_bytes=_MAX_INLINE_BASE64_BYTES,
                        defer_unknown_size=bool(pdf_responses),
                    )
                    if resource is not None:
                        return resource
                if pdf_responses and not viewer_attempted and not owned_guids:
                    viewer_attempted = True
                    if not owned_guids:
                        resource = self._save_owned_pdf_viewer(
                            page,
                            url=url,
                            expected_urls={
                                str(response.url) for response in pdf_responses
                            },
                            source_page=source_page,
                            output_dir=output_dir,
                            max_bytes=max_bytes,
                            deadline=deadline,
                            capture=capture,
                            owned_frames=owned_frames,
                            owned_guids=owned_guids,
                            blocked=blocked,
                            too_large=too_large,
                            cancel_check=effective_cancel,
                        )
                        if resource is not None:
                            return resource
                    resource = self._inline_pdf_viewer(
                        page,
                        url=url,
                        expected_urls={str(response.url) for response in pdf_responses},
                        source_page=source_page,
                        output_dir=output_dir,
                        max_bytes=max_bytes,
                        deadline=deadline,
                        cancel_check=effective_cancel,
                    )
                    if resource is not None:
                        return resource
                    if captured_inline_pdfs:
                        return captured_inline_pdfs.pop(0)
                    if frame_session is not None and network_finished:
                        resource = self._network_pdf_resource(
                            frame_session,
                            network_responses=network_responses,
                            network_finished=network_finished,
                            network_read_ids=network_read_ids,
                            url=url,
                            source_page=source_page,
                            output_dir=output_dir,
                            max_bytes=max_bytes,
                            attachment=attachment,
                            allowed_url=allowed_url,
                            owned_frames=owned_frames,
                            max_base64_bytes=_MAX_INLINE_BASE64_BYTES,
                        )
                        if resource is not None:
                            return resource
                    if not owned_guids and _comparable_url(str(page.url)) in {
                        _comparable_url(str(response.url)) for response in pdf_responses
                    }:
                        retained = True
                        self.diagnostics.append(
                            {
                                "status": "BROWSER_PDF_VIEWER_MANUAL_SAVE_REQUIRED",
                                "stage": "si_attachment_file",
                                "page_retained": True,
                                "needs_manual_check": True,
                                "message": "附件已在独立 PDF 阅读页打开，但尚未取得可验证的保存文件。请在保留的附件页人工保存或完成验证后，继续或仅补取 SI。",
                            }
                        )
                        raise SupplementBrowserError("attachment_interaction_required")
                for guid, observed in tuple(owned_guids.items()):
                    delivery = capture.wait(
                        page, 0.05, expected_url=observed, expected_guid=guid
                    )
                    if delivery:
                        path, final = delivery
                        if path.stat().st_size > max_bytes:
                            raise AcquisitionTooLargeError(
                                "Browser attachment exceeds the byte limit"
                            )
                        temporary, size, digest = stage_completed_download(
                            path, output_dir, max_bytes=max_bytes
                        )
                        self.diagnostics.append(
                            {
                                "status": "BROWSER_NATIVE_COMPLETED",
                                "received_bytes": size,
                                "owned_downloads": len(owned_guids),
                            }
                        )
                        return RetrievedResource(
                            requested_url=url,
                            final_url=final,
                            http_status=None,
                            content_type=None,
                            local_path=temporary,
                            size_bytes=size,
                            sha256=digest,
                        )
                if (
                    owned_guids
                    and all(guid in completed for guid in owned_guids)
                    and not pdf_responses
                    and not inline_responses
                ):
                    break
                if not capture.active or page.is_closed():
                    break
                self._check_cancelled(effective_cancel)
                sleep_ms = min(
                    100, max(10, int(max(0.0, loop_end - time.monotonic()) * 1000))
                )
                page.wait_for_timeout(sleep_ms)
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_INCOMPLETE",
                    "owned_downloads": len(owned_guids),
                    "completed_downloads": len(completed),
                    "cancelled_downloads": len(cancelled),
                    "reason": "OWNED_DOWNLOAD_NOT_COMPLETED"
                    if owned_guids
                    else "NO_OWNED_DOWNLOAD_STARTED",
                    "elapsed_seconds": time.monotonic() - started,
                    "received_bytes": sum(progress_bytes.values()),
                    "idle_seconds": time.monotonic() - progressed_at[0],
                }
            )
            if pdf_responses and str(page.url).split("#", 1)[0] in {
                str(response.url).split("#", 1)[0] for response in pdf_responses
            }:
                retained = True
                self.diagnostics.append(
                    {
                        "status": "BROWSER_PDF_VIEWER_MANUAL_SAVE_REQUIRED",
                        "stage": "si_attachment_file",
                        "page_retained": True,
                        "needs_manual_check": True,
                        "message": "附件已打开但未完成保存，需人工操作；请检查保留的附件阅读页和下载状态。",
                    }
                )
                raise SupplementBrowserError("attachment_interaction_required")
            raise SupplementBrowserError("browser_attachment_delivery_not_completed")
        finally:
            # Restore browser defaults, but do not delete unrelated transfers the
            # user may have initiated in another tab of this owned AN context.
            unconfirmed_cancel_guids: set[str] = set()
            if capture.active and getattr(
                capture, "uses_browser_download_behavior", True
            ):
                for guid in owned_guids.keys() - completed - cancelled:
                    try:
                        capture.session.send(
                            "Browser.cancelDownload",
                            {"guid": guid, **capture._context_params},
                        )
                        cancelled.add(guid)
                    except Exception:
                        if guid not in completed:
                            unconfirmed_cancel_guids.add(guid)
                            self.diagnostics.append(
                                {
                                    "status": "BROWSER_DOWNLOAD_CANCEL_UNCONFIRMED",
                                    "message": "浏览器未确认取消该附件传输，请检查独立浏览器中的下载状态。",
                                    "download_id": guid,
                                    "staging_directory": str(capture.staging_dir),
                                    "needs_manual_check": True,
                                }
                            )
            page_closed = _is_page_closed(page, self.session)
            if not retained and frame_session is not None and not page_closed:
                try:
                    frame_session.send("Page.stopLoading")
                except Exception:
                    pass
            if inline_fetch_session is not None:
                if inline_fetch_handler is not None:
                    remove = getattr(inline_fetch_session, "remove_listener", None)
                    if callable(remove):
                        try:
                            remove("Fetch.requestPaused", inline_fetch_handler)
                        except Exception:
                            pass
                if not page_closed and not _is_page_closed(page, self.session):
                    try:
                        inline_fetch_session.send("Fetch.disable")
                    except Exception:
                        pass
                    try:
                        inline_fetch_session.detach()
                    except Exception:
                        pass
            page_unroute = getattr(page, "unroute", None)
            if callable(page_unroute):
                try:
                    page_unroute("**/*", guard)
                except Exception:
                    pass
            page_remove_listener = getattr(page, "remove_listener", None)
            if callable(page_remove_listener):
                for event_name, handler in (
                    ("response", observed_response),
                    ("requestfinished", request_finished),
                ):
                    try:
                        page_remove_listener(event_name, handler)
                    except Exception:
                        pass
            if getattr(capture, "session", None) is not None:
                cap_remove = getattr(capture.session, "remove_listener", None)
                if callable(cap_remove):
                    for event_name, handler in (
                        ("Browser.downloadWillBegin", begun),
                        ("Browser.downloadProgress", progress),
                    ):
                        try:
                            cap_remove(event_name, handler)
                        except Exception:
                            pass
            capture.close(remove_files=False)
            for leftover in captured_inline_pdfs:
                if leftover.local_path is not None:
                    Path(leftover.local_path).unlink(missing_ok=True)
            if frame_session is not None:
                frame_remove = getattr(frame_session, "remove_listener", None)
                if callable(frame_remove):
                    handler_pairs: tuple[tuple[str, Any], ...] = (
                        ("Page.frameNavigated", navigated_handler),
                        ("Page.frameAttached", attached_handler),
                        ("Network.responseReceived", _on_network_response),
                        ("Network.loadingFinished", _on_network_finished),
                    )
                    for event_name, handler in handler_pairs:
                        if handler is not None:
                            try:
                                frame_remove(event_name, handler)
                            except Exception:
                                pass
                if not page_closed and not _is_page_closed(page, self.session):
                    try:
                        frame_session.detach()
                    except Exception:
                        pass
            if capture.staging_dir is not None:
                cleanup_guids: set[str] = set(owned_guids.keys())
                capture_transfers = getattr(capture, "_transfers", None)
                if isinstance(capture_transfers, dict):
                    lock_fn = getattr(capture, "_get_state_lock", None)
                    if callable(lock_fn):
                        with lock_fn():
                            transfer_items = list(capture_transfers.items())
                    else:
                        transfer_items = list(capture_transfers.items())
                    for t_guid, transfer in transfer_items:
                        if getattr(transfer, "frame_id", None) in owned_frames:
                            if isinstance(t_guid, str):
                                cleanup_guids.add(t_guid)
                            t_path = getattr(transfer, "path", None)
                            if t_guid not in unconfirmed_cancel_guids and isinstance(
                                t_path, Path
                            ):
                                try:
                                    if t_path.resolve().is_relative_to(
                                        capture.staging_dir.resolve()
                                    ):
                                        t_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                cleanup_guids -= unconfirmed_cancel_guids
                for guid in cleanup_guids:
                    if isinstance(guid, str) and re.fullmatch(
                        r"[A-Za-z0-9-]{1,128}", guid
                    ):
                        for name in (guid, guid + ".crdownload", guid + ".part"):
                            try:
                                (capture.staging_dir / name).unlink(missing_ok=True)
                            except OSError:
                                pass
                has_unclaimed = unclaimed_tab_download_seen
                has_unclaimed_fn = getattr(capture, "has_unclaimed_downloads", None)
                if callable(has_unclaimed_fn):
                    try:
                        has_unclaimed = has_unclaimed or bool(
                            has_unclaimed_fn(owned_frames)
                        )
                    except Exception:
                        has_unclaimed = True
                if not has_unclaimed and not unconfirmed_cancel_guids:
                    shutil.rmtree(capture.staging_dir, ignore_errors=True)
                    if capture.staging_dir.parent.name == "_browser-downloads":
                        try:
                            capture.staging_dir.parent.rmdir()
                        except OSError:
                            pass
            if not retained:
                self._close_owned_page(page)

    def _network_pdf_resource(
        self,
        frame_session,
        *,
        network_responses: dict[str, dict],
        network_finished: set[str],
        network_read_ids: set[str],
        url: str,
        source_page: str,
        output_dir,
        max_bytes: int,
        attachment=None,
        allowed_url=None,
        owned_frames: set[str] | None = None,
        max_base64_bytes: int | None = None,
        defer_unknown_size: bool = False,
    ):
        from .supplements import _attachment_url_allowed

        for rid in list(network_finished):
            if rid in network_read_ids:
                continue
            info = network_responses.get(rid)
            if (
                not info
                or info.get("status") != 200
                or info.get("mime") != "application/pdf"
            ):
                network_read_ids.add(rid)
                continue
            event_frame = info.get("frameId") or ""
            if event_frame and owned_frames and event_frame not in owned_frames:
                network_read_ids.add(rid)
                continue
            try:
                final = self._validate_url(info["url"])
            except (TypeError, ValueError):
                network_read_ids.add(rid)
                continue
            is_allowed = (
                allowed_url(final)
                if allowed_url
                else _attachment_url_allowed(source_page, final, attachment)
            )
            if not is_allowed:
                network_read_ids.add(rid)
                continue
            headers = info.get("headers") or {}
            try:
                declared = int(headers.get("content-length") or 0)
            except (TypeError, ValueError):
                declared = 0
            try:
                encoded_length = int(info.get("encoded_length") or 0)
            except (TypeError, ValueError):
                encoded_length = 0
            known_size = max(declared, encoded_length)
            if known_size > max_bytes:
                network_read_ids.add(rid)
                raise AcquisitionTooLargeError(
                    "Browser attachment exceeds the byte limit"
                )
            if max_base64_bytes is not None and (
                known_size > max_base64_bytes
                or (defer_unknown_size and known_size <= 0)
            ):
                # Defer >5 MiB (or unknown-length pre-viewer) inline PDFs to
                # native viewer save / chunked streaming rather than pulling
                # whole-file Base64 upfront.
                continue
            network_read_ids.add(rid)
            try:
                resp = frame_session.send("Network.getResponseBody", {"requestId": rid})
            except Exception:
                continue
            if not isinstance(resp, dict) or not isinstance(resp.get("body"), str):
                continue
            raw = (
                base64.b64decode(resp["body"])
                if resp.get("base64Encoded")
                else resp["body"].encode("utf-8")
            )
            if len(raw) > max_bytes:
                raise AcquisitionTooLargeError(
                    "Browser attachment exceeds the byte limit"
                )
            if is_native_pdf_placeholder(raw) or b"%PDF-" not in raw[:1024]:
                continue
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_PDF_RESPONSE",
                    "reason": "PDF_BYTES_RECEIVED",
                    "capture_method": "cdp_network_body",
                    "received_bytes": len(raw),
                    "http_status": 200,
                }
            )
            return _resource_from_bytes(
                candidate=FullTextCandidate(doi=self.doi, url=url, provenance=()),
                final_url=final,
                status=200,
                content_type=headers.get("content-type"),
                body=raw,
                output_dir=output_dir,
            )
        return None

    def _inline_pdf_response(
        self,
        response,
        *,
        url,
        source_page,
        output_dir,
        max_bytes,
        deadline,
        attachment=None,
    ):
        """Read only a completed PDF response already bound to our main frame."""
        return self._inline_response(
            response,
            url=url,
            source_page=source_page,
            output_dir=output_dir,
            max_bytes=max_bytes,
            deadline=deadline,
            pdf=True,
            attachment=attachment,
        )

    def _inline_attachment_response(
        self,
        response,
        *,
        url,
        source_page,
        output_dir,
        max_bytes,
        deadline,
        attachment=None,
    ):
        return self._inline_response(
            response,
            url=url,
            source_page=source_page,
            output_dir=output_dir,
            max_bytes=max_bytes,
            deadline=deadline,
            pdf=False,
            attachment=attachment,
        )

    def _inline_response(
        self,
        response,
        *,
        url,
        source_page,
        output_dir,
        max_bytes,
        deadline,
        pdf,
        attachment=None,
    ):
        from .supplement_formats import MIME_SUFFIXES
        from .supplements import _attachment_url_allowed

        diagnostic_status = (
            "BROWSER_NATIVE_PDF_RESPONSE" if pdf else "BROWSER_NATIVE_FILE_RESPONSE"
        )
        final = self._validate_url(str(response.url))
        if not _attachment_url_allowed(source_page, final, attachment):
            raise SupplementBrowserError("attachment_redirect_host_not_covered")
        if response.status != 200:
            return None
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not pdf and (mime not in MIME_SUFFIXES or mime == "application/pdf"):
            return None
        declared = response.headers.get("content-length", "")
        try:
            declared = int(declared)
        except (TypeError, ValueError):
            declared = 0
        if declared > max_bytes:
            raise AcquisitionTooLargeError("Browser attachment exceeds the byte limit")
        if declared > _MAX_INLINE_BASE64_BYTES:
            # response.body buffers the entire payload in memory over CDP.
            # Defer >5 MiB inline attachments to native viewer save or the
            # bounded 1 MiB chunked browser stream instead.
            self.diagnostics.append(
                {
                    "status": diagnostic_status,
                    "reason": "DEFERRED_OVER_INLINE_BASE64_LIMIT",
                    "declared_bytes": declared,
                }
            )
            return None
        if declared <= 0:
            # response.body is not a streaming size cap. Unknown-length data
            # uses the core abortable JS stream below, never an unbounded read.
            self.diagnostics.append(
                {
                    "status": diagnostic_status,
                    "reason": "CONTENT_LENGTH_UNAVAILABLE",
                }
            )
            return None
        try:
            body = bounded_read(
                response,
                "body",
                timeout=min(3.0, max(0.01, deadline - time.monotonic())),
            )
        except Exception as exc:
            self.diagnostics.append(
                {
                    "status": diagnostic_status,
                    "reason": "BODY_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                }
            )
            return None
        if len(body) > max_bytes:
            raise AcquisitionTooLargeError("Browser attachment exceeds the byte limit")
        if not response.headers.get("content-encoding") and len(body) != declared:
            return None
        if pdf and (is_native_pdf_placeholder(body) or b"%PDF-" not in body[:1024]):
            self.diagnostics.append(
                {
                    "status": diagnostic_status,
                    "reason": "VIEWER_PLACEHOLDER_OR_NON_PDF",
                }
            )
            return None
        self.diagnostics.append(
            {
                "status": diagnostic_status,
                "reason": "PDF_BYTES_RECEIVED" if pdf else "ATTACHMENT_BYTES_RECEIVED",
                "received_bytes": len(body),
                "http_status": response.status,
            }
        )
        return _resource_from_bytes(
            candidate=FullTextCandidate(doi=self.doi, url=url, provenance=()),
            final_url=final,
            status=response.status,
            content_type=response.headers.get("content-type"),
            body=body,
            output_dir=output_dir,
        )

    def _save_owned_pdf_viewer(
        self,
        page,
        *,
        url,
        expected_urls,
        source_page,
        output_dir,
        max_bytes,
        deadline,
        capture,
        owned_frames,
        owned_guids,
        blocked,
        too_large,
        cancel_check=None,
    ):
        from .supplements import _official_link

        effective_cancel = (
            cancel_check
            if cancel_check is not None
            else getattr(self, "cancel_check", None)
        )
        current = self._validate_url(str(page.url))
        if current.split("#", 1)[0] not in {
            value.split("#", 1)[0] for value in expected_urls
        } or not _official_link(source_page, current):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None

        def wait_owned_pdf(owner, seconds):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                self._check_cancelled(effective_cancel)
                poll = getattr(capture, "poll", None)
                if callable(poll):
                    poll()
                if blocked:
                    raise SupplementBrowserError("unsafe_attachment_redirect")
                if too_large or getattr(capture, "too_large_detected", False):
                    raise AcquisitionTooLargeError(
                        "Browser attachment exceeds the byte limit"
                    )
                for guid, observed in tuple(owned_guids.items()):
                    delivery = capture.wait(
                        owner, 0.05, expected_url=observed, expected_guid=guid
                    )
                    if delivery is not None:
                        return delivery
                if owned_guids and all(
                    not capture.pending_for(observed)
                    for observed in owned_guids.values()
                ):
                    # Terminal transfers without a usable file cannot progress
                    # through more polling. Preserve the remaining read budget
                    # for the bounded viewer fallback; active transfers still wait.
                    return None
                if owner.is_closed():
                    break
                owner.wait_for_timeout(100)
            return None

        try:
            saved = trigger_pdf_viewer_save(
                self.session._context,
                page,
                doi=self.doi,
                expected_title=None,
                output_dir=output_dir,
                timeout=remaining,
                max_bytes=max_bytes,
                owned_page_only=True,
                native_capture=capture,
                owned_frame_ids=owned_frames,
                download_wait=wait_owned_pdf,
            )
        except AcquisitionTooLargeError:
            raise
        except NativeViewerDownloadError as exc:
            if str(exc) == "NativeDownloadSizeLimit":
                raise AcquisitionTooLargeError(
                    "Browser attachment exceeds the byte limit"
                ) from exc
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_VIEWER_SAVE",
                    "reason": str(exc),
                    "owned_page_only": True,
                }
            )
            return None
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_VIEWER_SAVE",
                    "reason": "SAVE_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                    "owned_page_only": True,
                }
            )
            return None
        if saved is None:
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_VIEWER_SAVE",
                    "reason": "OWNED_SAVE_CONTROL_NOT_CONFIRMED",
                    "owned_page_only": True,
                }
            )
            return None
        path, _ = saved
        temporary, size, digest = stage_completed_download(
            path, output_dir, max_bytes=max_bytes
        )
        self.diagnostics.append(
            {
                "status": "BROWSER_NATIVE_VIEWER_SAVE",
                "reason": "PDF_BYTES_RECEIVED",
                "received_bytes": size,
                "owned_page_only": True,
            }
        )
        return RetrievedResource(
            requested_url=url,
            final_url=current,
            http_status=None,
            content_type="application/pdf",
            local_path=temporary,
            size_bytes=size,
            sha256=digest,
        )

    def _inline_pdf_viewer(
        self,
        page,
        *,
        url,
        expected_urls,
        source_page,
        output_dir,
        max_bytes,
        deadline,
        cancel_check=None,
    ):
        """Use the core bounded stream only on our exact observed PDF document."""
        from .supplements import _official_link

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        current = self._validate_url(str(page.url))
        if current.split("#", 1)[0] not in {
            target.split("#", 1)[0] for target in expected_urls
        } or not _official_link(source_page, current):
            return None

        def allowed(value):
            return _official_link(source_page, self._validate_url(value))

        resource = None
        try:
            resource = stream_browser_file(
                page,
                url,
                output_dir=output_dir,
                max_bytes=max_bytes,
                timeout=remaining,
                allowed_url=allowed,
                cancel_check=cancel_check
                if cancel_check is not None
                else getattr(self, "cancel_check", None),
            )
        except AcquisitionTooLargeError:
            raise
        except BrowserStreamBlockedError as exc:
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_VIEWER_FETCH",
                    "reason": exc.code,
                    "error_type": type(exc).__name__,
                }
            )
            return None
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_VIEWER_FETCH",
                    "reason": "BODY_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                }
            )
            return None
        if resource.local_path is None:
            return None
        try:
            with Path(resource.local_path).open("rb") as handle:
                prefix = handle.read(1024)
        except OSError:
            Path(resource.local_path).unlink(missing_ok=True)
            return None
        if b"%PDF-" not in prefix:
            Path(resource.local_path).unlink(missing_ok=True)
            return None
        self.diagnostics.append(
            {
                "status": "BROWSER_NATIVE_VIEWER_FETCH",
                "reason": "PDF_BYTES_RECEIVED",
                "http_status": resource.http_status,
                "received_bytes": resource.size_bytes,
            }
        )
        return resource

    def _inline_attachment_stream(
        self,
        page,
        *,
        response,
        url,
        source_page,
        output_dir,
        max_bytes,
        deadline,
        attachment=None,
        allowed_url=None,
        cancel_check=None,
    ):
        """Stream a >5 MiB inline non-PDF attachment in bounded chunks on our tab."""
        from .supplements import _attachment_url_allowed

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            current = self._validate_url(str(page.url))
            response_url = self._validate_url(str(response.url))
        except (TypeError, ValueError):
            return None
        if _comparable_url(current) != _comparable_url(response_url):
            return None

        def allowed(value):
            final = self._validate_url(value)
            return (
                allowed_url(final)
                if allowed_url
                else _attachment_url_allowed(source_page, final, attachment)
            )

        if not allowed(current):
            return None
        try:
            resource = stream_browser_file(
                page,
                response_url,
                output_dir=output_dir,
                max_bytes=max_bytes,
                timeout=remaining,
                allowed_url=allowed,
                cancel_check=cancel_check
                if cancel_check is not None
                else getattr(self, "cancel_check", None),
            )
        except AcquisitionTooLargeError:
            raise
        except BrowserStreamBlockedError as exc:
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_FILE_STREAM",
                    "reason": exc.code,
                    "error_type": type(exc).__name__,
                }
            )
            return None
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            self.diagnostics.append(
                {
                    "status": "BROWSER_NATIVE_FILE_STREAM",
                    "reason": "STREAM_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                }
            )
            return None
        if resource.local_path is None:
            return None
        self.diagnostics.append(
            {
                "status": "BROWSER_NATIVE_FILE_STREAM",
                "reason": "ATTACHMENT_BYTES_RECEIVED",
                "http_status": resource.http_status,
                "received_bytes": resource.size_bytes,
            }
        )
        return resource


__all__ = [
    "SupplementBrowserError",
    "SupplementBrowserTransport",
]
