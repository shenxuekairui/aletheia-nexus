import hashlib
import re
import time
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

from aletheia_nexus.acquire.access.artifact import finalize_browser_resource
from aletheia_nexus.acquire.access.browser_engine.downloads import (
    CdpDownloadCapture as _CdpDownloadCapture,
)
from aletheia_nexus.acquire.access.browser_engine.downloads import (
    LocalBrowserDownload as _LocalBrowserDownload,
)
from aletheia_nexus.acquire.access.browser_engine.downloads import (
    create_download_capture as _create_download_capture,
)
from aletheia_nexus.acquire.access.browser_engine.downloads import (
    save_browser_download,
    stage_completed_download,
)
from aletheia_nexus.acquire.access.browser_engine.observation import (
    bounded_read,
    frame_visible,
    native_pdf_url,
)
from aletheia_nexus.acquire.access.browser_engine.viewer import (
    NativeViewerDownloadError,
    is_native_pdf_placeholder,
    is_pdf_document_url,
    select_pdf_viewer_target,
    trigger_embedded_pdf_frame_fetch,
    trigger_pdf_viewer_same_origin_fetch,
)
from aletheia_nexus.acquire.access.browser_engine.viewer import (
    trigger_pdf_viewer_save as _trigger_pdf_viewer_save,
)
from aletheia_nexus.acquire.access.challenge import classify_access_challenge
from aletheia_nexus.acquire.access.models import (
    BrowserAccessAttempt,
    BrowserAccessConfig,
    BrowserAttemptStatus,
    BrowserFileAttempt,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.acquire.access.publisher_adapters import adapter_for_url
from aletheia_nexus.acquire.access.publisher_routes import canonical_pdf_route
from aletheia_nexus.acquire.access.security import (
    redact_url_for_record,
    validate_browser_network_url,
)
from aletheia_nexus.acquire.discovery.hosts import refine_host_type
from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    FullTextCandidate,
    HostType,
)
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
from aletheia_nexus.acquire.fulltext.models import (
    AcquisitionResult,
    AcquisitionStatus,
    RedirectHop,
    RetrievedResource,
)
from aletheia_nexus.acquire.fulltext.resolution.derivation import derive_pdf_candidates
from aletheia_nexus.acquire.fulltext.resolution.identity import validate_page_identity
from aletheia_nexus.acquire.fulltext.resolution.parser import parse_html
from aletheia_nexus.acquire.fulltext.urls import (
    is_known_non_article_asset,
    normalize_derived_url,
)
from aletheia_nexus.acquire.metadata.titles import page_validation_title
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.task_control import TaskCancelled

_BROWSER_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SAFE_INTERNAL_SCHEMES = (
    "about:",
    "blob:",
    "data:",
    "chrome-extension:",
    "chrome://resources/",
    "chrome://pdf/",
    "chrome://theme/",
)
_SSO_BOUNCE_HOSTS = frozenset({"id.elsevier.com"})
_SSO_BOUNCE_PATH_RE = re.compile(
    r"/(?:as/authorization\.oauth2|shibboleth\.sso|idp/profile|wayf|oauth2/authorize|saml2)(?:/|$)",
    re.IGNORECASE,
)


def _is_secondary_sso_bounce_url(url: str) -> bool:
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


_CURRENT_TARGET_DOI: ContextVar[str | None] = ContextVar(
    "_CURRENT_TARGET_DOI", default=None
)
_DOI_IN_CONTROL_RE = re.compile(r"10\.\d{4,9}/[^\s?#&\"'<>]+", re.IGNORECASE)
_DOI_CONTROL_TRAILING_RE = re.compile(
    r"(?:\.(?:pdf|html?|xml)|/(?:e?pdf|full|abstract))+$",
    re.IGNORECASE,
)
_REFERENCE_LINK_MARKERS = (
    "cited by",
    "citing",
    "reference pdf",
    "cited pdf",
    "bibliography",
)
_SEMANTIC_PDF_CONTROL = re.compile(
    r"(?:download|view|read|open)?\s*(?:full[- ]?text\s*)?(?:article\s*)?pdf",
    re.IGNORECASE,
)
_FULLTEXT_LANDING_CONTROL = re.compile(
    r"(?:^|\b)(?:read\s+online|read\s+full[- ]?text|view\s+full[- ]?text"
    r"|read\s+(?:this\s+)?article|full[- ]?text(?:\s+html|\s+article)?)(?:\b|$)"
    r"|阅读全文|在线阅读|查看全文",
    re.IGNORECASE,
)
_NON_FULLTEXT_LANDING_CONTROL = re.compile(
    r"\b(?:log\s*in|sign\s*in|register|sign\s*up|buy|purchase|checkout|cart|subscribe|rent)\b"
    r"|登录|注册|购买|购物车|付费|结算",
    re.IGNORECASE,
)
_NON_FULLTEXT_LANDING_PATH = re.compile(
    r"/(?:login|signin|sign-in|register|signup|checkout|cart|subscribe|purchase)(?:/|$)",
    re.IGNORECASE,
)
_PURCHASE_CONTROL = re.compile(
    r"\b(?:buy|purchase|checkout|cart|subscribe|rent)\b"
    r"|add[-_ ]?to[-_ ]?cart|购买|购物车|付费|结算",
    re.IGNORECASE,
)
_AUXILIARY_PDF_PATH = re.compile(
    r"(?:^|[/_.-])(?:supp(?:data)?|suppl(?:ement(?:ary|al)?)?|suppl_file|si|sm|esi|esm|mmc\d*)"
    r"(?=[/_.-]|$)",
    re.IGNORECASE,
)
_SEMANTIC_INSTITUTION_CONTROL = re.compile(
    r"(?:access|sign\s*in|log\s*in).{0,50}(?:institution|organization|organisation)"
    r"|access\s+through.{0,50}(?:university|academy|college|library)"
    r"|(?:institutional|organization|organisation).{0,50}(?:access|sign\s*in|login)"
    r"|carsi|shibboleth|openathens|中国科技云通行证|统一身份认证|机构(?:登录|认证|访问)",
    re.IGNORECASE,
)
_INSTITUTION_ADMIN_CONTROL = re.compile(
    r"institutionAccessEntitlements|librarian|library[\s_-]*(?:admin|administrator)"
    r"|(?:manage|administrat\w*).{0,60}(?:institution|subscription)"
    r"|subscription.{0,40}management|request.{0,20}(?:a\s+)?quote",
    re.IGNORECASE,
)
_INTERACTIVE_CONTROL_SELECTOR = "a, button, [role='button'], [role='link']"
_PDF_LINK_CONTROL_SELECTOR = (
    "a[href*='pdf' i], "
    ":is(a, button, [role='button'], [role='link'])[aria-label*='pdf' i], "
    ":is(a, button, [role='button'], [role='link'])[title*='pdf' i]"
)
_INSTITUTION_CONTROL_SELECTOR = ", ".join(
    f":is(a, button, [role='button'], [role='link'])[{attribute}*='{term}' i]"
    for attribute in ("aria-label", "title", "href")
    for term in (
        "institution",
        "organization",
        "organisation",
        "shibboleth",
        "openathens",
        "carsi",
    )
)
_MODAL_SELECTORS = (".js-react-modal", "dialog, [role='dialog']")
_MODAL_DISMISS_LABELS = frozenset(
    {
        "cancel",
        "close",
        "close button",
        "close dialog",
        "close modal",
        "close window",
        "dismiss",
        "maybe later",
        "no thanks",
        "not now",
    }
)
_MODAL_DISMISS_PATTERN = re.compile(
    r"^\s*(?:"
    + "|".join(re.escape(label) for label in sorted(_MODAL_DISMISS_LABELS))
    + r")\s*$",
    re.IGNORECASE,
)
_MODAL_DISMISS_SELECTOR = ", ".join(
    f":is(a, button, [role='button'], [role='link'])[{attribute}='{label}' i]"
    for attribute in ("aria-label", "title")
    for label in sorted(_MODAL_DISMISS_LABELS)
)


_OBSERVATION_TIMEOUT = 2.0
_FRAME_SCAN_TIMEOUT = 3.0
_OBSERVATION_UNAVAILABLE = "Browser access-state observation unavailable"
_BROWSER_ERROR_DOCUMENT = "Browser network error document"
_INTERACTION_TAB_CLOSED = ChallengeReport(
    ChallengeKind.UNKNOWN,
    (_OBSERVATION_UNAVAILABLE, "Browser interaction tab closed before confirmation"),
)
_NATIVE_PDF = "Browser reports a native PDF document"
_HANDOFF_NOT_STARTED = "Institution control did not open an authentication flow"
_PURCHASE_LOGIN_OPTION = "Visible login option at a purchase boundary"
_SOFT_PURCHASE_SIGNALS = frozenset(
    f"Entitlement signal: {term}"
    for term in (
        "purchase this article",
        "rent or buy",
        "buy this article",
        "sign in or purchase",
    )
)
_SNAPSHOT_SCRIPT = """() => {
    const MAX_HTML = 500000;
    const SKIP_TAGS = new Set([
      'SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'LINK', 'META', 'BASE'
    ]);
    const VOID_TAGS = new Set([
      'AREA', 'BASE', 'BR', 'COL', 'EMBED', 'HR', 'IMG', 'INPUT',
      'LINK', 'META', 'PARAM', 'SOURCE', 'TRACK', 'WBR'
    ]);
    const isHiddenAttr = (el) => {
      if (el.hasAttribute('hidden')) {
        const val = (el.getAttribute('hidden') || '').trim().toLowerCase();
        if (val !== 'false') return true;
      }
      return (el.getAttribute('aria-hidden') || '').trim().toLowerCase() === 'true';
    };
    const isHardHidden = (el, style) => {
      if (isHiddenAttr(el)) return true;
      if (style.display === 'none') return true;
      if (parseFloat(style.opacity) === 0) return true;
      return false;
    };
    const escAttr = (v) => String(v)
      .replace(/&/g, '&amp;')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
    const escText = (v) => String(v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');

    const serialize = (el, budget) => {
      if (!el || el.nodeType !== 1 || budget.used >= MAX_HTML) {
        return { html: '', hasVisibleEl: false };
      }
      const tag = (el.tagName || '').toUpperCase();
      if (!tag || SKIP_TAGS.has(tag)) return { html: '', hasVisibleEl: false };
      const style = getComputedStyle(el);
      if (isHardHidden(el, style)) return { html: '', hasVisibleEl: false };

      const visHidden = style.visibility === 'hidden' || style.visibility === 'collapse';
      const lowerTag = tag.toLowerCase();
      const isVoid = VOID_TAGS.has(tag);

      let attrs = '';
      if (!visHidden) {
        for (const attr of el.attributes) {
          attrs += attr.value === ''
            ? ` ${attr.name}`
            : ` ${attr.name}="${escAttr(attr.value)}"`;
        }
      }

      if (isVoid) {
        if (visHidden) return { html: '', hasVisibleEl: false };
        if (el.getClientRects().length === 0 && style.display !== 'contents') {
          return { html: '', hasVisibleEl: false };
        }
        const out = `<${lowerTag}${attrs}/>`;
        budget.used += out.length;
        return { html: out, hasVisibleEl: true };
      }

      const openTag = visHidden ? '' : `<${lowerTag}${attrs}>`;
      const closeTag = visHidden ? '' : `</${lowerTag}>`;
      budget.used += openTag.length + closeTag.length;

      let childrenHtml = '';
      let hasVisibleChildEl = false;
      for (const child of el.childNodes) {
        if (budget.used >= MAX_HTML) break;
        if (child.nodeType === 1) {
          const res = serialize(child, budget);
          if (res.html) {
            childrenHtml += res.html;
            if (res.hasVisibleEl) hasVisibleChildEl = true;
          }
        } else if (child.nodeType === 3 && !visHidden) {
          const text = escText(child.nodeValue || '');
          if (text) {
            childrenHtml += text;
            budget.used += text.length;
          }
        }
      }

      if (visHidden) {
        return { html: childrenHtml, hasVisibleEl: hasVisibleChildEl };
      }

      const boxless = el.getClientRects().length === 0
        && style.display !== 'contents'
        && tag !== 'HTML'
        && tag !== 'BODY';
      if (boxless && !hasVisibleChildEl) {
        return { html: '', hasVisibleEl: false };
      }
      return { html: `${openTag}${childrenHtml}${closeTag}`, hasVisibleEl: true };
    };

    const hasZeroOpacityAncestor = (el) => {
      for (let cur = el; cur; cur = cur.parentElement) {
        if (parseFloat(getComputedStyle(cur).opacity) === 0) return true;
      }
      return false;
    };

    const labels = Array.from(document.querySelectorAll(
      'a, button, [role="button"], [role="link"]'
    )).filter(el => el.getClientRects().length
      && !el.closest('[hidden]:not([hidden="false"]), [aria-hidden="true"]')
      && !['hidden', 'collapse'].includes(getComputedStyle(el).visibility)
      && !hasZeroOpacityAncestor(el)
    ).slice(0, 200).flatMap(el => [
      el.innerText || '', el.getAttribute('title') || '',
      el.getAttribute('aria-label') || ''
    ]).filter(Boolean).join(' ');

    const root = document.documentElement;
    const serialized = root ? serialize(root, { used: 0 }).html : '';
    return [document.title.slice(0, 4096), location.href,
      ((document.body?.innerText || '') + '\\n' + labels).slice(0, 100000),
      serialized.slice(0, MAX_HTML)];
}"""


def _page_snapshot(page, *, timeout=None) -> tuple[str, str, str, str]:
    if getattr(page, "_impl_obj", None) is not None:
        # One atomic read avoids mixing an old title with a new login document.
        # Failure propagates: empty strings must not be mistaken for clearance.
        return tuple(
            bounded_read(
                page,
                "evaluate",
                _SNAPSHOT_SCRIPT,
                None,
                timeout=_OBSERVATION_TIMEOUT if timeout is None else timeout,
            )
        )
    # Compatibility for lightweight test/adaptor pages without Playwright.
    try:
        title = page.title()
    except Exception:
        title = ""
    try:
        url = page.url
    except Exception:
        url = ""
    try:
        visible_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        visible_text = ""

    # Access state is often exposed only through a control's accessible name or
    # title. Include a bounded
    # projection of those labels in challenge classification without recording
    # form values, cookies, page scripts, or credentials.
    try:
        control_labels = page.evaluate(
            """
            () => Array.from(document.querySelectorAll(
              'a, button, [role="button"], [role="link"]'
            )).filter(el => el.getClientRects().length
              && !el.closest('[hidden], [aria-hidden="true"]')
              && !['hidden', 'collapse'].includes(getComputedStyle(el).visibility)
            ).slice(0, 200).flatMap((element) => [
              element.innerText || '',
              element.getAttribute('title') || '',
              element.getAttribute('aria-label') || ''
            ]).filter(Boolean).join(' ')
            """
        )
        if isinstance(control_labels, str) and control_labels:
            visible_text = f"{visible_text}\n{control_labels}"
    except Exception:
        pass

    try:
        html = page.content()
    except Exception:
        html = ""
    return title, url, visible_text, html


def _report_for_page(page) -> ChallengeReport:
    try:
        title, url, visible_text, html = _page_snapshot(page)
    except Exception as exc:
        if native_pdf_url(page, timeout=_OBSERVATION_TIMEOUT):
            return ChallengeReport(ChallengeKind.NONE, (_NATIVE_PDF,))
        return ChallengeReport(
            kind=ChallengeKind.UNKNOWN,
            evidence=(
                _OBSERVATION_UNAVAILABLE,
                f"Main document read failed: {type(exc).__name__}",
            ),
        )
    # The address bar can still show HTTPS, but location.href belongs to
    # Chromium. Its privacy warning mentions passwords and login and must
    # never trigger a credential handoff. Preserve only the network code.
    if url.startswith(("chrome-error://", "edge-error://")):
        match = re.search(r"\bERR_[A-Z0-9_]{1,64}\b", visible_text)
        return ChallengeReport(
            ChallengeKind.UNKNOWN,
            (
                _OBSERVATION_UNAVAILABLE,
                _BROWSER_ERROR_DOCUMENT,
                match.group() if match else "BROWSER_NETWORK_ERROR",
            ),
        )
    report = classify_access_challenge(
        title=title,
        url=url,
        visible_text=visible_text,
        html=html,
        dom_visibility_verified=getattr(page, "_impl_obj", None) is not None,
    )
    report = adapter_for_url(url).refine_page_challenge(page, report)
    if (
        report.kind == ChallengeKind.ENTITLEMENT
        and report.evidence
        and set(report.evidence) <= _SOFT_PURCHASE_SIGNALS
        and _reader_login_control(page) is not None
    ):
        # A purchase offer is not proof that an unauthenticated reader lacks
        # access. Require a visible, safe login control; ordinary article-header
        # login links alone and explicit institution denials are unaffected.
        report = ChallengeReport(
            ChallengeKind.AUTHENTICATION, (_PURCHASE_LOGIN_OPTION,)
        )
    if report.kind != ChallengeKind.NONE:
        return report
    # Only rendered frames are access surfaces. Hidden OpenAthens preference
    # frames and other background widgets must not turn an article into a gate.
    deadline = time.monotonic() + _FRAME_SCAN_TIMEOUT
    incomplete = False
    for frame in list(getattr(page, "frames", ()))[1:9]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            incomplete = True
            break
        try:
            if not frame_visible(frame, timeout=min(_OBSERVATION_TIMEOUT, remaining)):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                incomplete = True
                break
            # A native viewer can stall JS on every poll. The URL only selects
            # a probe: require current browser MIME before skipping the read.
            if is_pdf_document_url(str(getattr(frame, "url", ""))):
                if native_pdf_url(
                    page, frame=frame, timeout=min(_OBSERVATION_TIMEOUT, remaining)
                ):
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    incomplete = True
                    break
            frame_title, frame_url, frame_text, frame_html = _page_snapshot(
                frame, timeout=min(_OBSERVATION_TIMEOUT, remaining)
            )
            embedded = classify_access_challenge(
                title=frame_title,
                url=frame_url,
                visible_text=frame_text,
                html=frame_html,
                dom_visibility_verified=getattr(frame, "_impl_obj", None) is not None,
            )
            if embedded.kind in _AUTH_KINDS:
                return embedded
        except (TaskCancelled, AcquisitionCancelledError):
            raise
        except Exception:
            if native_pdf_url(page, frame=frame, timeout=_OBSERVATION_TIMEOUT):
                # Native embedded viewers may not expose a usable JS context.
                # Their browser-confirmed PDF MIME cannot contain a login form.
                continue
            incomplete = True
            continue
    if incomplete:
        if native_pdf_url(page, timeout=_OBSERVATION_TIMEOUT):
            # A long-lived connection can retain stale child-frame objects
            # after navigating into a native PDF. Use current browser metadata.
            return ChallengeReport(ChallengeKind.NONE, (_NATIVE_PDF,))
        return ChallengeReport(
            kind=ChallengeKind.UNKNOWN,
            evidence=(_OBSERVATION_UNAVAILABLE, "Embedded document scan incomplete"),
        )
    return report


def _wait_for_ieee_article_controls(page) -> None:
    """Compatibility wrapper; article hydration belongs to the adapter."""

    adapter_for_url(str(page.url)).prepare_article_controls(page)


def _append_report(
    history: list[ChallengeReport],
    report: ChallengeReport,
) -> None:
    if not history or history[-1] != report:
        history.append(report)
        # An indefinite human handoff must not accumulate unlimited transitions
        # from a widget alternating between CAPTCHA and a browser check.
        if len(history) > 64:
            del history[1:-63]


def _interaction_kind(kind: ChallengeKind) -> ChallengeKind:
    # These are two stages of the same human verification gate, not new login
    # requests. Preserve precise reports but avoid repeatedly prompting users.
    return ChallengeKind.CAPTCHA if kind == ChallengeKind.BOT_CHALLENGE else kind


_AUTH_KINDS = frozenset(
    {ChallengeKind.SSO, ChallengeKind.AUTHENTICATION, ChallengeKind.MFA}
)
_AUTH_PATH = re.compile(
    r"/(?:login|institutional-login|signin|sign-in|sso(?:start|callback)?|shibboleth|openathens|"
    r"oauth(?:2)?|authorize|authorization(?:\.oauth2)?|saml(?:2)?|cas|account)(?:[;/]|$)",
    re.IGNORECASE,
)


def _authentication_navigation(url: str) -> bool:
    return bool(_AUTH_PATH.search(urlsplit(url).path))


def _auth_wait_report(
    page,
    report: ChallengeReport,
    *,
    return_host: str | None,
    authentication_started: bool,
) -> ChallengeReport:
    """NONE on an IdP is absence of known words, not proof of authentication."""
    if report.kind != ChallengeKind.NONE or not return_host:
        return report
    url = str(getattr(page, "url", "") or "")
    host = (urlsplit(url).hostname or "").lower()
    if _authentication_navigation(url) or (
        authentication_started and host != return_host
    ):
        return ChallengeReport(
            kind=ChallengeKind.SSO,
            evidence=(
                "Institutional authentication has not returned to the publisher",
            ),
        )
    return report


def _closed_tab_result(completion_check) -> ChallengeReport:
    # A different tab can finish delivery in the same event turn that closes
    # this one. Only the caller's existing verification can confirm delivery.
    if completion_check is not None and completion_check():
        return ChallengeReport(
            ChallengeKind.NONE,
            ("Delivery confirmed as the interaction tab closed",),
        )
    return _INTERACTION_TAB_CLOSED


def _wait_until_challenge_changes(
    page,
    *,
    initial: ChallengeReport,
    seconds: float | None,
    poll_interval: float,
    history: list[ChallengeReport],
    completion_check=None,
    interaction_callback=None,
    return_host: str | None = None,
    allow_authentication: bool = True,
    interaction_poll_callback=None,
) -> ChallengeReport:
    """Observe the mature clearance rules with optional cooperative control.

    Emit completion outside the observation exception handlers. A control
    signal must propagate unchanged, not become a page/readiness result.
    """
    report = _observe_challenge_changes(
        page,
        initial=initial,
        seconds=seconds,
        poll_interval=poll_interval,
        history=history,
        completion_check=completion_check,
        interaction_callback=interaction_callback,
        return_host=return_host,
        allow_authentication=allow_authentication,
        interaction_poll_callback=interaction_poll_callback,
    )
    # The raw observer keeps the last gate for diagnostics. Resolve a live
    # handoff against the tab's current state before notifying the caller.
    if (
        (completion_check is not None or interaction_poll_callback is not None)
        and report.kind != ChallengeKind.NONE
        and _is_page_closed(page)
    ):
        report = _closed_tab_result(completion_check)
        _append_report(history, report)
    _notify_interaction_poll(interaction_poll_callback, "resolved", report, page)
    return report


def _notify_interaction_poll(callback, event, report, page):
    if callback is not None:
        try:
            url = redact_url_for_record(getattr(page, "url", "")) or ""
        except Exception:
            url = ""
        callback(event, report, url)


def _observe_challenge_changes(
    page,
    *,
    initial: ChallengeReport,
    seconds: float | None,
    poll_interval: float,
    history: list[ChallengeReport],
    completion_check=None,
    interaction_callback=None,
    return_host: str | None = None,
    allow_authentication: bool = True,
    interaction_poll_callback=None,
) -> ChallengeReport:
    report = initial
    last_challenge = initial
    clear_observations = 0
    clear_url = None
    failed_observations = 0
    notified_kind = _interaction_kind(initial.kind)
    authentication_started = any(
        item.kind in _AUTH_KINDS for item in [initial, *history]
    )
    if seconds is not None and seconds <= 0:
        return report
    deadline = None if seconds is None else time.monotonic() + seconds
    while deadline is None or time.monotonic() < deadline:
        _notify_interaction_poll(interaction_poll_callback, "poll", report, page)
        try:
            if page.is_closed():
                return last_challenge if report.kind == ChallengeKind.NONE else report
            wait_seconds = (
                min(
                    poll_interval * (2 ** min(failed_observations, 3)),
                    max(poll_interval * 4.0, 4.0),
                )
                if failed_observations > 0
                else poll_interval
            )
            if deadline is not None:
                wait_seconds = min(
                    wait_seconds,
                    max(deadline - time.monotonic(), 0.01),
                )
            page.wait_for_timeout(wait_seconds * 1000)
            if completion_check is not None and completion_check():
                report = ChallengeReport(
                    kind=ChallengeKind.NONE,
                    evidence=(
                        "Verified target article delivered during access interaction",
                    ),
                )
                _append_report(history, report)
                return report
            report = _report_for_page(page)
            authentication_started = (
                authentication_started or report.kind in _AUTH_KINDS
            )
            report = _auth_wait_report(
                page,
                report,
                return_host=return_host,
                authentication_started=authentication_started,
            )
        except Exception:
            # A user may close a stuck CAPTCHA/authentication tab or the browser
            # may invalidate the target while Playwright is polling. Preserve the
            # last confirmed challenge instead of replacing useful access state
            # with a generic TargetClosedError at the DOI level.
            return last_challenge if report.kind == ChallengeKind.NONE else report

        if _BROWSER_ERROR_DOCUMENT in report.evidence:
            _append_report(history, report)
            return report
        if (
            report.kind == ChallengeKind.UNKNOWN
            and _OBSERVATION_UNAVAILABLE in report.evidence
        ):
            # Cross-origin SSO redirects and frame transitions can cause repeated
            # transient observation misses. Keep waiting with bounded backoff
            # while the target page remains open and within the active deadline.
            _append_report(history, report)
            failed_observations += 1
            report = last_challenge
            clear_observations = 0
            clear_url = None
            continue

        if report.kind == ChallengeKind.NONE:
            # A challenge page can briefly become blank while its JavaScript
            # redirects or rebuilds the widget. Repeated observations of that
            # same empty document are not evidence of clearance either: fast
            # Windows polls could otherwise count four blanks before timeout.
            try:
                if _NATIVE_PDF in report.evidence:
                    title, url, visible_text = "", page.url, ""
                else:
                    title, url, visible_text, _ = _page_snapshot(page)
            except Exception:
                failed_observations += 1
                _append_report(
                    history,
                    ChallengeReport(ChallengeKind.UNKNOWN, (_OBSERVATION_UNAVAILABLE,)),
                )
                report = last_challenge
                clear_observations = 0
                clear_url = None
                continue
            failed_observations = 0
            # A verification widget may vanish while the same interstitial
            # reloads. Its waiting title alone must not count as a usable page.
            waiting_title = title.strip().casefold().rstrip(".… ").strip() in {
                "请稍候",
                "请稍等",
                "just a moment",
                "please wait",
            }
            has_content = bool(
                visible_text.strip() or (title.strip() and not waiting_title)
            )
            is_pdf_route = _NATIVE_PDF in report.evidence
            if not (has_content or is_pdf_route):
                try:
                    # Native PDF documents can have no DOM text or title and
                    # use extensionless /doi/pdf/... URLs. Their MIME type is
                    # positive delivery evidence; a blank HTML redirect is not.
                    is_pdf_route = (
                        bounded_read(
                            page,
                            "evaluate",
                            "document.contentType",
                            timeout=_OBSERVATION_TIMEOUT,
                        )
                        == "application/pdf"
                    )
                except Exception:
                    is_pdf_route = False
            if not (has_content or is_pdf_route):
                clear_observations = 0
                clear_url = None
                continue
            # Four different redirect/loading documents do not establish that
            # one page is usable. Ignore token query churn in recorded URLs,
            # but require the actual URL to remain stable here.
            if url != clear_url:
                clear_observations = 0
                clear_url = url
            # Do not resume requests on one transient NONE observation.
            clear_observations += 1
            if clear_observations < 4:
                continue
        else:
            failed_observations = 0
            clear_observations = 0
            clear_url = None
            last_challenge = report

        _append_report(history, report)
        if not allow_authentication and report.kind in _AUTH_KINDS:
            return report
        if report.kind in {
            ChallengeKind.NONE,
            ChallengeKind.ENTITLEMENT,
            ChallengeKind.ACCESS_DENIED,
        }:
            return report
        notification_kind = _interaction_kind(report.kind)
        if interaction_callback is not None and notification_kind != notified_kind:
            # Verification can expose a second gate (e.g. CAPTCHA -> SSO).
            # Keep the human-facing prompt in sync while continuing to wait.
            interaction_callback(report, redact_url_for_record(page.url) or "")
            notified_kind = notification_kind
    return last_challenge if report.kind == ChallengeKind.NONE else report


def _resolve_page_challenge(
    page,
    *,
    config: BrowserAccessConfig,
    completion_check=None,
    return_host: str | None = None,
    allow_authentication: bool = True,
) -> tuple[ChallengeReport, tuple[ChallengeReport, ...], bool]:
    """Allow normal browser JS first, then bounded human-in-the-loop recovery."""

    history: list[ChallengeReport] = []
    wait_options = (
        {"completion_check": completion_check} if completion_check is not None else {}
    )
    if return_host:
        wait_options["return_host"] = return_host
    if not allow_authentication:
        wait_options["allow_authentication"] = False
    report = _report_for_page(page)
    report = _auth_wait_report(
        page,
        report,
        return_host=return_host,
        authentication_started=report.kind in _AUTH_KINDS,
    )
    _append_report(history, report)

    if not allow_authentication and report.kind in _AUTH_KINDS:
        return report, tuple(history), False

    if report.kind == ChallengeKind.NONE:
        return report, tuple(history), False

    if report.kind in {ChallengeKind.ENTITLEMENT, ChallengeKind.ACCESS_DENIED}:
        return report, tuple(history), False

    if _BROWSER_ERROR_DOCUMENT in report.evidence:
        return report, tuple(history), False

    # Browser-native challenges frequently disappear after JavaScript/cookies run.
    report = _wait_until_challenge_changes(
        page,
        initial=report,
        seconds=config.auto_challenge_grace,
        poll_interval=config.poll_interval,
        history=history,
        **wait_options,
    )
    if report.kind == ChallengeKind.NONE:
        return report, tuple(history), False

    if not allow_authentication and report.kind in _AUTH_KINDS:
        return report, tuple(history), False

    # A hard entitlement/access-denied page is not a prompt to circumvent controls.
    if report.kind in {ChallengeKind.ENTITLEMENT, ChallengeKind.ACCESS_DENIED}:
        return report, tuple(history), False

    if not config.interactive or (
        not config.wait_for_interaction and config.interaction_timeout <= 0
    ):
        return report, tuple(history), False

    if _OBSERVATION_UNAVAILABLE in report.evidence:
        # A technical read failure is not evidence of a human-facing gate.
        # Automatic grace has already retried it; let acquisition try another
        # route instead of entering an indefinite login/CAPTCHA handoff.
        return report, tuple(history), False

    # The automatic grace period can outlive the tab that showed the gate.
    if _is_page_closed(page):
        _append_report(history, _INTERACTION_TAB_CLOSED)
        return _INTERACTION_TAB_CLOSED, tuple(history), False

    # The visible persistent browser is the handoff surface. The user may complete
    # legitimate SSO, MFA, CAPTCHA or other account verification. AN never records
    # credentials or challenge answers; it only observes when the page becomes usable.
    if config.interaction_callback is not None:
        setter = getattr(page, "_an_set_focus_emulation", None)
        if callable(setter):
            try:
                setter(False)
            except Exception:
                pass
        else:
            page_ctx = getattr(page, "context", None)
            if page_ctx is not None and callable(
                getattr(page_ctx, "new_cdp_session", None)
            ):
                cdp = None
                try:
                    cdp = page_ctx.new_cdp_session(page)
                    cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
                except Exception:
                    pass
                finally:
                    if cdp is not None:
                        try:
                            cdp.detach()
                        except Exception:
                            pass
        try:
            page.bring_to_front()
        except Exception:
            # Focus is best effort; its failure must not end authentication.
            pass
        callback_url = redact_url_for_record(page.url) or ""
        config.interaction_callback(report, callback_url)
        wait_options["interaction_callback"] = config.interaction_callback
    if config.interaction_poll_callback is not None:
        wait_options["interaction_poll_callback"] = config.interaction_poll_callback
    report = _wait_until_challenge_changes(
        page,
        initial=report,
        seconds=None if config.wait_for_interaction else config.interaction_timeout,
        poll_interval=config.poll_interval,
        history=history,
        **wait_options,
    )
    if report.kind != ChallengeKind.NONE and _is_page_closed(page):
        report = _INTERACTION_TAB_CLOSED
        _append_report(history, report)
    return report, tuple(history), True


def _validate_url(url: str, *, allow_fake_ip: bool = False) -> str:
    return (
        validate_browser_network_url(url, allow_fake_ip=True)
        if allow_fake_ip
        else validate_browser_network_url(url)
    )


def _candidate_for_url(
    parent: FullTextCandidate,
    url: str,
    *,
    allow_fake_ip: bool = False,
) -> FullTextCandidate:
    normalized = normalize_derived_url(url, base_url=parent.url)
    if normalized is None:
        raise ValueError(f"Browser exposed an unusable HTTP(S) URL: {url!r}")
    safe_url = _validate_url(normalized, allow_fake_ip=allow_fake_ip)
    return replace(
        parent,
        url=safe_url,
        url_type=CandidateUrlType.PDF,
        host_type=refine_host_type(normalized, parent.host_type),
    )


def _dedupe_candidates(
    candidates: list[FullTextCandidate],
    *,
    limit: int,
) -> tuple[FullTextCandidate, ...]:
    seen: set[str] = set()
    output: list[FullTextCandidate] = []
    for candidate in candidates:
        key = candidate.url.split("#", 1)[0]
        if is_known_non_article_asset(key):
            continue
        if key in seen:
            continue
        seen.add(key)
        output.append(candidate)
        if len(output) >= limit:
            break
    return tuple(output)


def _resource_from_bytes(
    *,
    candidate: FullTextCandidate,
    final_url: str,
    status: int,
    content_type: str | None,
    body: bytes,
    output_dir: str | Path,
    redirects: tuple[RedirectHop, ...] = (),
) -> RetrievedResource:
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".an-browser-{uuid4().hex}.part"
    temporary.write_bytes(body)
    return RetrievedResource(
        requested_url=candidate.url,
        final_url=final_url,
        http_status=status,
        content_type=content_type,
        size_bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        local_path=temporary,
        redirects=redirects,
    )


def _safe_context_get(
    context,
    *,
    url: str,
    request_kwargs: dict[str, object],
    max_redirects: int = 10,
    allow_fake_ip: bool = False,
) -> tuple[Any, tuple[RedirectHop, ...]]:
    """GET through the shared browser cookie jar with safe manual redirects."""

    current = _validate_url(url, allow_fake_ip=allow_fake_ip)
    redirects: list[RedirectHop] = []

    for _ in range(max_redirects + 1):
        response = context.request.get(
            current,
            max_redirects=0,
            **request_kwargs,
        )
        if response.status not in _BROWSER_REDIRECT_STATUSES:
            return response, tuple(redirects)

        location = response.headers.get("location")
        if not location:
            return response, tuple(redirects)

        next_url = normalize_derived_url(location, base_url=current)
        if next_url is None:
            response.dispose()
            raise ValueError(f"Redirect exposed an unusable URL: {location!r}")
        try:
            safe_next = _validate_url(next_url, allow_fake_ip=allow_fake_ip)
        except Exception:
            response.dispose()
            raise
        redirects.append(
            RedirectHop(
                from_url=current,
                status_code=response.status,
                location=location,
                to_url=safe_next,
            )
        )
        response.dispose()
        current = safe_next

    raise RuntimeError(
        f"Browser-authenticated request exceeded {max_redirects} redirects"
    )


def _challenge_from_non_pdf_response(response, body: bytes) -> ChallengeReport:
    status_code = getattr(response, "status", None)
    content_type = (response.headers.get("content-type") or "").lower()
    if "html" not in content_type and b"<html" not in body[:4096].lower():
        if status_code == 403:
            return ChallengeReport(
                kind=ChallengeKind.ACCESS_DENIED,
                evidence=(
                    "ACCESS_RESTRICTED_403",
                    "HTTP 403 non-HTML access restricted",
                ),
            )
        if status_code == 404:
            return ChallengeReport(
                kind=ChallengeKind.NONE,
                evidence=("HTTP_NOT_FOUND_404",),
            )
        return ChallengeReport(kind=ChallengeKind.NONE)
    text = body[:500_000].decode("utf-8", errors="ignore")
    parsed = parse_html(text)
    report = classify_access_challenge(
        title=parsed.title or "",
        url=response.url,
        visible_text=parsed.visible_text,
        html=text,
    )
    report = adapter_for_url(response.url).refine_non_pdf_challenge(
        urlsplit(response.url), parsed.visible_text, report
    )
    if report.kind == ChallengeKind.ACCESS_DENIED and status_code == 403:
        if "ACCESS_RESTRICTED_403" not in report.evidence:
            return ChallengeReport(
                kind=report.kind,
                evidence=(*report.evidence, "ACCESS_RESTRICTED_403"),
            )
        return report
    if report.kind == ChallengeKind.NONE:
        if status_code == 403:
            return ChallengeReport(
                kind=ChallengeKind.ACCESS_DENIED,
                evidence=("ACCESS_RESTRICTED_403", "HTTP 403 access restricted"),
            )
        if status_code == 404:
            return ChallengeReport(
                kind=ChallengeKind.NONE,
                evidence=("HTTP_NOT_FOUND_404",),
            )
    return report


def _safe_referer(
    source_page_url: str,
    target_url: str,
    *,
    allow_fake_ip: bool = False,
) -> str | None:
    """Return a privacy-preserving Referer for an authenticated PDF request.

    Query strings on SSO/article URLs can contain short-lived credentials.
    Preserve the page path only for same-origin requests; cross-origin requests
    receive origin-only referrer information.
    """

    try:
        source = urlsplit(_validate_url(source_page_url, allow_fake_ip=allow_fake_ip))
        target = urlsplit(_validate_url(target_url, allow_fake_ip=allow_fake_ip))
    except (TypeError, ValueError):
        return None

    source_port = source.port or (443 if source.scheme == "https" else 80)
    target_port = target.port or (443 if target.scheme == "https" else 80)
    same_origin = (
        source.scheme == target.scheme
        and source.hostname == target.hostname
        and source_port == target_port
    )

    if same_origin:
        return urlunsplit(
            (
                source.scheme,
                source.netloc,
                source.path or "/",
                "",
                "",
            )
        )
    return urlunsplit((source.scheme, source.netloc, "/", "", ""))


def _request_pdf_candidate(
    context,
    *,
    candidate: FullTextCandidate,
    source_page_url: str | None,
    output_dir: str | Path,
    expected_title: str | None,
    config: BrowserAccessConfig,
) -> tuple[BrowserFileAttempt, ChallengeReport | None]:
    try:
        request_kwargs: dict[str, object] = {
            "timeout": config.request_timeout * 1000,
            "fail_on_status_code": False,
        }
        if source_page_url:
            referer = _safe_referer(
                source_page_url,
                candidate.url,
                allow_fake_ip=config.allow_fake_ip,
            )
            if referer is not None:
                request_kwargs["headers"] = {"Referer": referer}
        response, redirects = _safe_context_get(
            context,
            url=candidate.url,
            request_kwargs=request_kwargs,
            max_redirects=config.max_request_redirects,
            allow_fake_ip=config.allow_fake_ip,
        )
    except Exception as exc:
        return (
            BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                error=type(exc).__name__,
            ),
            None,
        )

    resource: RetrievedResource | None = None
    try:
        content_length = response.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > config.max_bytes:
                    return (
                        BrowserFileAttempt(
                            candidate=candidate,
                            source_page_url=source_page_url,
                            error=(
                                "Browser-authenticated response exceeds max_bytes "
                                f"({content_length} > {config.max_bytes})"
                            ),
                        ),
                        None,
                    )
            except ValueError:
                pass

        body = response.body()
        if len(body) > config.max_bytes:
            return (
                BrowserFileAttempt(
                    candidate=candidate,
                    source_page_url=source_page_url,
                    error=(
                        "Browser-authenticated response exceeded max_bytes after "
                        f"download ({len(body)} > {config.max_bytes})"
                    ),
                ),
                None,
            )

        content_type = response.headers.get("content-type")
        pdf_like = b"%PDF-" in body[:1024] or "pdf" in (content_type or "").lower()
        if not pdf_like:
            challenge = _challenge_from_non_pdf_response(response, body)
            status_code = getattr(response, "status", None)
            error = (
                "HTTP_NOT_FOUND_404"
                if status_code == 404 and challenge.kind == ChallengeKind.NONE
                else "ACCESS_RESTRICTED_403"
                if status_code == 403 and challenge.kind == ChallengeKind.ACCESS_DENIED
                else f"Authenticated route returned non-PDF HTTP {response.status}"
            )
            return (
                BrowserFileAttempt(
                    candidate=candidate,
                    source_page_url=source_page_url,
                    error=error,
                ),
                challenge if challenge.kind != ChallengeKind.NONE else None,
            )

        resource = _resource_from_bytes(
            candidate=candidate,
            final_url=response.url,
            status=response.status,
            content_type=content_type,
            body=body,
            output_dir=output_dir,
            redirects=redirects,
        )
        result = finalize_browser_resource(
            candidate=candidate,
            resource=resource,
            output_dir=output_dir,
            expected_title=expected_title,
            keep_unverified=config.keep_unverified,
            profile_name=config.profile_name,
            source_page_url=source_page_url,
            access_evidence=(
                "Retrieved through Playwright BrowserContext.request",
                "Request shared the persistent browser context cookie jar",
            ),
        )
        return (
            BrowserFileAttempt(
                candidate=candidate,
                result=result,
                source_page_url=source_page_url,
            ),
            None,
        )
    except Exception as exc:
        if resource is not None and resource.local_path is not None:
            resource.local_path.unlink(missing_ok=True)
        return (
            BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                error=type(exc).__name__,
            ),
            None,
        )
    finally:
        try:
            response.dispose()
        except Exception:
            pass


def _browser_response_to_file_attempt(
    response,
    *,
    parent: FullTextCandidate,
    source_page_url: str | None,
    output_dir: str | Path,
    expected_title: str | None,
    config: BrowserAccessConfig,
) -> BrowserFileAttempt:
    """Validate PDF bytes already returned by the real browser request."""

    resource: RetrievedResource | None = None
    try:
        candidate = _candidate_for_url(
            parent, response.url, allow_fake_ip=config.allow_fake_ip
        )
        content_length = response.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > config.max_bytes:
                    return BrowserFileAttempt(
                        candidate=candidate,
                        source_page_url=source_page_url,
                        method="browser_response",
                        error=(
                            "Browser PDF response exceeds max_bytes "
                            f"({content_length} > {config.max_bytes})"
                        ),
                    )
            except ValueError:
                pass

        request = getattr(response, "request", None)
        if request is not None and request.timing.get("responseEnd", -1) < 0:
            return BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                method="browser_response",
                error="PDF response body is still loading; waiting for completion",
            )
        body = response.body()
        if not body:
            return BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                method="browser_response",
                error="EmptyBrowserResponse",
            )
        if len(body) > config.max_bytes:
            return BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                method="browser_response",
                error=(
                    "Browser PDF response exceeded max_bytes "
                    f"({len(body)} > {config.max_bytes})"
                ),
            )

        content_type = response.headers.get("content-type")
        if is_native_pdf_placeholder(body):
            return BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                method="browser_response",
                error="NativePdfViewerPlaceholder: browser returned its HTML viewer shell; native delivery is required",
            )
        if b"%PDF-" not in body[:1024] and "pdf" not in (content_type or "").lower():
            return BrowserFileAttempt(
                candidate=candidate,
                source_page_url=source_page_url,
                method="browser_response",
                error="Browser response was not PDF-like",
            )

        resource = _resource_from_bytes(
            candidate=candidate,
            final_url=response.url,
            status=response.status,
            content_type=content_type,
            body=body,
            output_dir=output_dir,
        )
        result = finalize_browser_resource(
            candidate=candidate,
            resource=resource,
            output_dir=output_dir,
            expected_title=expected_title,
            keep_unverified=config.keep_unverified,
            profile_name=config.profile_name,
            source_page_url=source_page_url,
            access_evidence=(
                "Captured bytes from an authenticated browser network response",
            ),
        )
        return BrowserFileAttempt(
            candidate=candidate,
            result=result,
            source_page_url=source_page_url,
            method="browser_response",
        )
    except Exception as exc:
        if resource is not None and resource.local_path is not None:
            resource.local_path.unlink(missing_ok=True)
        fallback_url = str(getattr(response, "url", "") or "").strip()
        if not fallback_url.lower().startswith(("http://", "https://")):
            fallback_url = parent.url
        try:
            candidate = _candidate_for_url(
                parent, response.url, allow_fake_ip=config.allow_fake_ip
            )
        except Exception:
            candidate = replace(
                parent,
                url=fallback_url,
                url_type=CandidateUrlType.PDF,
            )
        safe_source_page_url = str(source_page_url or "").strip()
        if not safe_source_page_url.lower().startswith(("http://", "https://")):
            safe_source_page_url = (
                candidate.url
                if str(candidate.url or "")
                .strip()
                .lower()
                .startswith(("http://", "https://"))
                else parent.url
            )
        return BrowserFileAttempt(
            candidate=candidate,
            source_page_url=safe_source_page_url,
            method="browser_response",
            error=type(exc).__name__,
        )


def _download_to_file_attempt(
    download,
    *,
    parent: FullTextCandidate,
    source_page_url: str | None,
    output_dir: str | Path,
    expected_title: str | None,
    config: BrowserAccessConfig,
    native_capture=None,
    page=None,
    access_evidence: tuple[str, ...] = (),
) -> BrowserFileAttempt:
    download_url = str(getattr(download, "url", "") or "")
    browser_local_url = False
    try:
        candidate = _candidate_for_url(
            parent, download_url, allow_fake_ip=config.allow_fake_ip
        )
        resource_url = download_url
    except ValueError:
        # Browser-generated downloads frequently use blob: URLs. The downloaded
        # bytes are still valuable; retain the HTTP(S) parent route as provenance
        # and let scientific file validation decide whether the artifact is valid.
        candidate = replace(parent, url=parent.url, url_type=CandidateUrlType.PDF)
        resource_url = source_page_url or parent.url
        browser_local_url = True

    temporary: Path | None = None
    try:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / f".an-browser-download-{uuid4().hex}.part"
        if native_capture is not None and native_capture.active:
            saved = native_capture.wait(
                page, config.request_timeout, expected_url=download_url
            )
            if saved is None or saved[1] != download_url:
                return BrowserFileAttempt(
                    candidate=candidate,
                    source_page_url=source_page_url,
                    method="browser_download",
                    error="NativeDownloadIncomplete",
                )
            temporary, size, digest = stage_completed_download(
                saved[0], directory, max_bytes=config.max_bytes
            )
        else:
            # Unsupported CDP runtimes keep the standard browser transport.
            save_browser_download(download, temporary)
            size = temporary.stat().st_size
            if size > config.max_bytes:
                temporary.unlink(missing_ok=True)
                return BrowserFileAttempt(
                    candidate=candidate,
                    source_page_url=source_page_url,
                    method="browser_download",
                    error=f"Browser download exceeds max_bytes ({size} > {config.max_bytes})",
                )
            body_hash = hashlib.sha256()
            with temporary.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    body_hash.update(chunk)
            digest = body_hash.hexdigest()
        resource = RetrievedResource(
            requested_url=candidate.url,
            final_url=resource_url,
            http_status=200,
            content_type="application/pdf",
            size_bytes=size,
            sha256=digest,
            local_path=temporary,
        )
        evidence = ["Captured a browser download event"]
        evidence.extend(access_evidence)
        if browser_local_url:
            evidence.append(
                "Browser-local download URL was replaced by the parent HTTP(S) route "
                "for provenance"
            )
        result = finalize_browser_resource(
            candidate=candidate,
            resource=resource,
            output_dir=output_dir,
            expected_title=expected_title,
            keep_unverified=config.keep_unverified,
            profile_name=config.profile_name,
            source_page_url=source_page_url,
            access_evidence=tuple(evidence),
        )
        return BrowserFileAttempt(
            candidate=candidate,
            result=result,
            source_page_url=source_page_url,
            method="browser_download",
        )
    except Exception as exc:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        return BrowserFileAttempt(
            candidate=candidate,
            source_page_url=source_page_url,
            method="browser_download",
            error=type(exc).__name__,
        )


def _trigger_pdf_viewer_same_origin_fetch(
    page,
    *,
    max_bytes: int,
    timeout: float = 20.0,
    allow_fake_ip: bool = False,
) -> bool:
    return trigger_pdf_viewer_same_origin_fetch(
        page,
        max_bytes=max_bytes,
        validate_url=(
            (lambda url: validate_browser_network_url(url, allow_fake_ip=True))
            if allow_fake_ip
            else validate_browser_network_url
        ),
        timeout=timeout,
    )


def _trigger_embedded_pdf_frame_fetch(
    page,
    *,
    max_bytes: int,
    timeout: float = 20.0,
    allow_fake_ip: bool = False,
) -> tuple[str, bytes] | None:
    return trigger_embedded_pdf_frame_fetch(
        page,
        max_bytes=max_bytes,
        validate_url=(
            (lambda url: validate_browser_network_url(url, allow_fake_ip=True))
            if allow_fake_ip
            else validate_browser_network_url
        ),
        timeout=timeout,
    )


def _select_pdf_viewer_target(
    targets: list[dict[str, object]],
    *,
    doi: str,
    expected_title: str | None,
    page_title: str | None,
    page_url: str,
) -> dict[str, object] | None:
    """Compatibility wrapper for the browser engine's viewer selector."""

    return select_pdf_viewer_target(
        targets,
        doi=doi,
        expected_title=expected_title,
        page_title=page_title,
        page_url=page_url,
    )


def _runtime_publisher_pdf_candidate(
    parent: FullTextCandidate,
    page_url: str,
    *,
    allow_fake_ip: bool = False,
) -> FullTextCandidate | None:
    """Derive a stable PDF route revealed only after browser navigation."""

    route = canonical_pdf_route(parent.doi, page_url)
    if route is None:
        return None
    url, source_name = route
    return replace(
        _candidate_for_url(parent, url, allow_fake_ip=allow_fake_ip),
        source_name=source_name,
    )


def _control_semantics(item) -> str:
    """Return bounded user-facing semantics for one interactive browser control."""

    values: list[str] = []
    try:
        values.append(item.inner_text(timeout=500))
    except Exception:
        pass

    getter = getattr(item, "get_attribute", None)
    if callable(getter):
        for attribute in ("aria-label", "title", "href"):
            try:
                value = getter(attribute, timeout=500)
            except Exception:
                value = None
            if value:
                values.append(str(value))

    return " ".join(" ".join(value.split()) for value in values if value).strip()[:1000]


def _control_is_inside_modal(item) -> bool:
    try:
        return bool(
            item.evaluate(
                "el => Boolean(el.closest('dialog, [role=\"dialog\"], .js-react-modal'))",
                timeout=500,
            )
        )
    except Exception:
        return False


def _click_semantic_pdf_control_once(page) -> bool:
    # Long article pages can place the main PDF link after hundreds of citation
    # controls. Bound the PDF-link scan independently of the generic UI scan.
    try:
        locator = _semantic_controls(
            page, _SEMANTIC_PDF_CONTROL, _PDF_LINK_CONTROL_SELECTOR
        )
    except Exception:
        # Retain the bounded generic fallback if a browser cannot filter controls.
        locator = None
    if locator is not None and _click_semantic_pdf_control_from_locator(locator):
        return True
    return _click_semantic_pdf_control_from_selector(
        page, _INTERACTIVE_CONTROL_SELECTOR
    )


def _semantic_controls(page, pattern: re.Pattern, attribute_selector: str):
    """Filter the entire DOM before applying the per-control attempt budget."""
    controls = page.locator(_INTERACTIVE_CONTROL_SELECTOR)
    return controls.filter(has_text=pattern).or_(page.locator(attribute_selector))


def _click_semantic_pdf_control_from_selector(page, selector: str) -> bool:
    try:
        locator = page.locator(selector)
    except Exception:
        return False
    return _click_semantic_pdf_control_from_locator(locator)


def _control_is_in_references(item) -> bool:
    try:
        return bool(
            item.evaluate(
                "el => Boolean(el.closest('"
                'section[id*="reference" i], section[class*="reference" i], '
                'div[id*="reference" i], div[class*="reference" i], '
                "ol.references, ul.references, .ref-list, .references-list, "
                ".bibliography, .c-article-references, #bibliography, #references, "
                '[role="doc-bibliography"], [role="doc-endnotes"]'
                "'))",
                timeout=500,
            )
        )
    except Exception:
        return False


def _control_points_to_other_doi(item, target_doi: str | None) -> bool:
    if not target_doi:
        return False
    try:
        normalized_target = normalize_doi(target_doi).casefold()
    except (TypeError, ValueError):
        return False
    getter = getattr(item, "get_attribute", None)
    if not callable(getter):
        return False
    values: list[str] = []
    for attribute in ("href", "data-doi"):
        try:
            raw = getter(attribute, timeout=500)
        except Exception:
            raw = None
        if raw:
            values.append(unquote(str(raw)))
    for value in values:
        for match in _DOI_IN_CONTROL_RE.findall(value):
            cleaned = _DOI_CONTROL_TRAILING_RE.sub("", match).rstrip(".,;:/)")
            try:
                found = normalize_doi(cleaned).casefold()
            except (TypeError, ValueError):
                continue
            if found != normalized_target:
                return True
    return False


def _click_semantic_pdf_control_from_locator(
    locator, *, target_doi: str | None = None
) -> bool:
    effective_target_doi = target_doi or _CURRENT_TARGET_DOI.get()
    try:
        count = min(locator.count(), 120)
    except Exception:
        return False

    deadline = time.monotonic() + 10.0
    choices: list[tuple[int, int, Any]] = []
    for index in range(count):
        if time.monotonic() >= deadline:
            break
        item = locator.nth(index)
        # Responsive menus duplicate hidden controls; dynamic pages can also
        # remove a locator match after count(). Neither warrants an action wait.
        try:
            if not item.is_visible():
                continue
        except Exception:
            continue
        text = _control_semantics(item)
        lowered = text.lower()
        try:
            href_path = unquote(
                urlsplit(item.get_attribute("href", timeout=500) or "").path
            )
        except Exception:
            href_path = ""
        if (
            not text
            or _control_is_inside_modal(item)
            or _control_is_in_references(item)
            or _control_points_to_other_doi(item, effective_target_doi)
            or not _SEMANTIC_PDF_CONTROL.search(text)
            or _PURCHASE_CONTROL.search(text)
            or _AUXILIARY_PDF_PATH.search(href_path)
            or any(
                marker in lowered
                for marker in (
                    "supporting",
                    "supplement",
                    "source data",
                    "peer review",
                    "reporting summary",
                    *_REFERENCE_LINK_MARKERS,
                )
            )
        ):
            continue

        score = 0
        if "download" in lowered:
            score += 100
        if "pdf" in lowered:
            score += 20
        if "view" in lowered or "open" in lowered or "read" in lowered:
            score += 10
        choices.append((score, index, item))

    click_deadline = time.monotonic() + 10.0
    for _, _, item in sorted(choices, key=lambda value: (-value[0], value[1])):
        remaining = click_deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            if not item.is_visible():
                continue
            item.click(timeout=min(5000, max(1, remaining * 1000)))
            return True
        except Exception:
            continue
    return False


def _dismiss_blocking_modal(page) -> bool:
    """Dismiss one visible modal only through an explicit, unambiguous control."""

    deadline = time.monotonic() + 10.0
    for modal_selector in _MODAL_SELECTORS:
        try:
            modals = page.locator(modal_selector)
            modal_count = min(modals.count(), 8)
        except Exception:
            continue

        for modal_index in range(modal_count):
            if time.monotonic() >= deadline:
                return False
            modal = modals.nth(modal_index)
            try:
                # A zero-size portal wrapper can contain a visible fixed
                # dialog. Visibility belongs to the close control below.
                try:
                    controls = _semantic_controls(
                        modal, _MODAL_DISMISS_PATTERN, _MODAL_DISMISS_SELECTOR
                    )
                except Exception:
                    controls = modal.locator(_INTERACTIVE_CONTROL_SELECTOR)
                control_count = min(controls.count(), 40)
            except Exception:
                continue

            for control_index in range(control_count):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                control = controls.nth(control_index)
                try:
                    if not control.is_visible():
                        continue
                except Exception:
                    pass
                labels: list[str] = []
                try:
                    labels.append(control.inner_text(timeout=500))
                except Exception:
                    pass
                getter = getattr(control, "get_attribute", None)
                if callable(getter):
                    for attribute in ("aria-label", "title"):
                        try:
                            value = getter(attribute, timeout=500)
                        except Exception:
                            value = None
                        if value:
                            labels.append(str(value))
                normalized = {
                    " ".join(label.split()).strip().casefold()
                    for label in labels
                    if label and label.strip()
                }
                if not normalized.intersection(_MODAL_DISMISS_LABELS):
                    continue
                try:
                    control.click(timeout=min(5000, max(1, remaining * 1000)))
                    return True
                except Exception:
                    continue
    return False


def _click_semantic_pdf_control(page) -> bool:
    """Click one main-article PDF control, safely clearing an incidental modal."""

    if _click_semantic_pdf_control_once(page):
        return True
    if not _dismiss_blocking_modal(page):
        return False
    try:
        page.wait_for_timeout(350)
    except Exception:
        pass
    return _click_semantic_pdf_control_once(page)


def _is_reader_institution_control(item, text: str) -> bool:
    """Exclude subscription administration from a reader's access handoff."""
    try:
        href = unquote(item.get_attribute("href", timeout=500) or "")
    except Exception:
        href = ""
    return bool(
        text
        and _SEMANTIC_INSTITUTION_CONTROL.search(text)
        and not _INSTITUTION_ADMIN_CONTROL.search(f"{text} {href}")
    )


def _click_semantic_institution_control(page) -> bool:
    """Click one explicit institutional-access control as a late fallback."""

    try:
        if adapter_for_url(str(page.url)).click_institution_control(
            page, _control_semantics
        ):
            return True
    except Exception:
        pass

    try:
        try:
            locator = _semantic_controls(
                page, _SEMANTIC_INSTITUTION_CONTROL, _INSTITUTION_CONTROL_SELECTOR
            )
        except Exception:
            locator = page.locator(_INTERACTIVE_CONTROL_SELECTOR)
        count = min(locator.count(), 120)
    except Exception:
        locator = None
        count = 0

    deadline = time.monotonic() + 10.0
    for index in range(count):
        if time.monotonic() >= deadline:
            break
        item = locator.nth(index)
        try:
            if not item.is_visible():
                continue
        except Exception:
            continue
        text = _control_semantics(item)
        if not _is_reader_institution_control(item, text):
            continue
        try:
            item.click(timeout=5000)
            return True
        except Exception:
            continue

    # Some modern publisher UIs render the visible access label inside a plain
    # span/div while a React/JavaScript ancestor owns the click behavior. In that
    # case there is no semantic a/button/role node for the first pass to match.
    # Playwright's text locator clicks the rendered text element and lets the
    # browser dispatch/bubble the event normally, without publisher-specific DOM
    # selectors or synthetic credential handling.
    try:
        text_locator = page.get_by_text(_SEMANTIC_INSTITUTION_CONTROL)
        text_count = min(text_locator.count(), 40)
    except Exception:
        return False

    for index in range(text_count):
        if time.monotonic() >= deadline:
            break
        item = text_locator.nth(index)
        try:
            if not item.is_visible():
                continue
            text = " ".join(item.inner_text(timeout=500).split())
        except Exception:
            text = ""
        if (
            not text
            or len(text) > 180
            or not _is_reader_institution_control(item, text)
        ):
            continue
        try:
            item.click(timeout=5000)
            return True
        except Exception:
            continue
    return False


def _is_page_closed(page) -> bool:
    checker = getattr(page, "is_closed", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception:
        return True


def _wait_for_institution_control(
    page,
    *,
    timeout: float = 2.0,
    poll_interval: float = 0.25,
) -> bool:
    """Wait briefly for asynchronously rendered institutional login controls."""

    if _click_semantic_institution_control(page):
        return True
    if timeout <= 0 or poll_interval <= 0:
        return False
    wait_fn = getattr(page, "wait_for_timeout", None)
    if not callable(wait_fn):
        return False
    deadline = time.monotonic() + timeout
    max_polls = max(1, int(timeout / poll_interval))
    for _ in range(max_polls):
        if _is_page_closed(page):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        wait_ms = min(poll_interval, remaining) * 1000
        try:
            wait_fn(wait_ms)
        except Exception:
            return False
        if _is_page_closed(page):
            return False
        if _click_semantic_institution_control(page):
            return True
    return False


def _ieee_selected_institution_available(page) -> bool:
    """Compatibility wrapper for the adapter's remembered-institution hook."""

    try:
        return adapter_for_url(str(page.url)).remembered_institution(
            page, _control_semantics
        )
    except Exception:
        pass
    return False


def _has_visible_pdf_control(page) -> bool:
    # A silent remembered session can add citation_pdf_url without changing
    # the article URL. This is evidence to retry delivery, not verification.
    try:
        metadata = page.locator('meta[name="citation_pdf_url"]')
        if metadata.count() and metadata.first.get_attribute("content"):
            return True
    except Exception:
        pass
    try:
        controls = _semantic_controls(
            page, _SEMANTIC_PDF_CONTROL, _PDF_LINK_CONTROL_SELECTOR
        )
        return any(
            controls.nth(i).is_visible()
            and not _PURCHASE_CONTROL.search(_control_semantics(controls.nth(i)))
            for i in range(min(controls.count(), 12))
        )
    except Exception:
        return False


def _reader_login_control(page, *, allow_fake_ip: bool = False):
    """Find a visible login action, including branded labels, without buying."""
    pattern = re.compile(r"\b(?:log\s*in|sign\s*in|login)\b|登录", re.I)
    # Actual links precede header dropdowns when both are available.
    for role in ("link", "button"):
        try:
            controls = page.get_by_role(role, name=pattern)
            for index in range(min(controls.count(), 12)):
                control = controls.nth(index)
                if not control.is_visible() or _PURCHASE_CONTROL.search(
                    _control_semantics(control)
                ):
                    continue
                if role == "link":
                    href = control.get_attribute("href", timeout=500)
                    target = normalize_derived_url(href or "", base_url=page.url)
                    if not target:
                        continue
                    _validate_url(target, allow_fake_ip=allow_fake_ip)
                return control
        except Exception:
            continue
    return None


def _click_reader_login_link(page, *, allow_fake_ip: bool = False) -> bool:
    control = (
        _reader_login_control(page, allow_fake_ip=True)
        if allow_fake_ip
        else _reader_login_control(page)
    )
    if control is None:
        return False
    try:
        control.click(timeout=5000)
        return True
    except Exception:
        return False


def _resolve_external_auth_page(
    page,
    *,
    source_host: str,
    config: BrowserAccessConfig,
    context=None,
    existing_page_ids: set[int] | None = None,
    origin_url: str | None = None,
    origin_pdf_control: bool = False,
    completion_check=None,
    returned_pages: list | None = None,
    manual_takeover_report: ChallengeReport | None = None,
) -> tuple[ChallengeReport, tuple[ChallengeReport, ...], bool]:
    result = _observe_external_auth_page(
        page,
        source_host=source_host,
        config=config,
        context=context,
        existing_page_ids=existing_page_ids,
        origin_url=origin_url,
        origin_pdf_control=origin_pdf_control,
        completion_check=completion_check,
        returned_pages=returned_pages,
        **(
            {"manual_takeover_report": manual_takeover_report}
            if manual_takeover_report is not None
            else {}
        ),
    )
    if result[0] == _INTERACTION_TAB_CLOSED and completion_check is not None:
        final = _closed_tab_result(completion_check)
        if final.kind == ChallengeKind.NONE:
            result = final, (*result[1], final), result[2]
    _notify_interaction_poll(
        config.interaction_poll_callback, "resolved", result[0], page
    )
    return result


def _observe_external_auth_page(
    page,
    *,
    source_host: str,
    config: BrowserAccessConfig,
    context=None,
    existing_page_ids: set[int] | None = None,
    origin_url: str | None = None,
    origin_pdf_control: bool = False,
    completion_check=None,
    returned_pages: list | None = None,
    manual_takeover_report: ChallengeReport | None = None,
) -> tuple[ChallengeReport, tuple[ChallengeReport, ...], bool]:
    """Track an institutional handoff through a stable return to the publisher.

    IdP transitions often show intermediate pages with no recognizable login
    words. Treating that transient NONE as success causes AN to retry the
    article and bounce the user back to organization selection indefinitely.
    """

    history: list[ChallengeReport] = []
    fallback = manual_takeover_report or ChallengeReport(
        kind=ChallengeKind.SSO,
        evidence=("External institutional authentication page remains open",),
    )
    return_target = None
    return_observations = 0
    authentication_observed = origin_url is None

    def confirm_return(candidate, report):
        nonlocal return_target, return_observations, authentication_observed
        report = _auth_wait_report(
            candidate, report, return_host=source_host, authentication_started=True
        )
        if report.kind != ChallengeKind.NONE:
            authentication_observed = (
                authentication_observed or report.kind in _AUTH_KINDS
            )
            return_target = None
            return_observations = 0
            return report, False
        unchanged_article = (
            not authentication_observed
            and str(candidate.url) == origin_url
            and (origin_pdf_control or not _has_visible_pdf_control(candidate))
        )
        if unchanged_article and manual_takeover_report is not None:
            return_target = None
            return_observations = 0
            return fallback, False
        target = (id(candidate), str(candidate.url))
        if target != return_target:
            return_observations = 0
            return_target = target
        return_observations += 1
        if unchanged_article and return_observations >= 4:
            # A no-op institution button is not an authentication gate. End the
            # handoff attempt without asserting successful login or delivery;
            # the caller can resume its bounded file acquisition attempt.
            return ChallengeReport(ChallengeKind.NONE, (_HANDOFF_NOT_STARTED,)), True
        if return_observations >= 4:
            if returned_pages is not None:
                returned_pages.append(candidate)
            return report, True
        return fallback, False

    def observe() -> tuple[ChallengeReport, bool]:
        nonlocal return_target, return_observations, authentication_observed
        if completion_check is not None and completion_check():
            return ChallengeReport(
                kind=ChallengeKind.NONE,
                evidence=(
                    "Verified target PDF delivered during institutional handoff",
                ),
            ), True
        # Some IdPs leave the original redirect tab open after completing SSO
        # in another tab. A newly opened usable publisher tab is sufficient to
        # retry the article; the normal PDF validation still decides success.
        if context is not None and existing_page_ids is not None:
            try:
                for candidate in context.pages:
                    if candidate is page:
                        continue
                    if candidate.is_closed():
                        continue
                    candidate_url = str(candidate.url)
                    candidate_host = (urlsplit(candidate_url).hostname or "").lower()
                    if candidate_host != source_host:
                        continue
                    if id(candidate) in existing_page_ids:
                        # A reader can finish login in an already-open copy of
                        # this article. A clear tab on the same publisher alone
                        # is insufficient: require the same article route and a
                        # visible PDF control before resuming delivery.
                        if not origin_url:
                            continue
                        origin_path = re.sub(
                            r"/(?:e?pdf)/?$", "", urlsplit(origin_url).path
                        ).rstrip("/")
                        candidate_path = re.sub(
                            r"/(?:e?pdf)/?$", "", urlsplit(candidate_url).path
                        ).rstrip("/")
                        if (
                            origin_path != candidate_path
                            or urlsplit(origin_url).query
                            != urlsplit(candidate_url).query
                            or not _has_visible_pdf_control(candidate)
                        ):
                            continue
                    candidate_report = _report_for_page(candidate)
                    if (
                        candidate_report.kind == ChallengeKind.NONE
                        and str(candidate.url) == candidate_url
                    ):
                        return confirm_return(candidate, candidate_report)
            except Exception:
                pass
        try:
            if page.is_closed():
                return _INTERACTION_TAB_CLOSED, True
            current_url = str(page.url)
            current_host = (urlsplit(current_url).hostname or "").lower()
        except Exception:
            return fallback, False
        if not current_host and context is not None:
            # An IdP may finish by leaving its original tab at about:blank and
            # returning the user to a publisher tab that was already open.
            try:
                for candidate in context.pages:
                    if candidate is page or candidate.is_closed():
                        continue
                    candidate_url = str(candidate.url)
                    candidate_host = (urlsplit(candidate_url).hostname or "").lower()
                    if (
                        candidate_host == source_host
                        and _report_for_page(candidate).kind == ChallengeKind.NONE
                        and str(candidate.url) == candidate_url
                    ):
                        return confirm_return(
                            candidate, ChallengeReport(kind=ChallengeKind.NONE)
                        )
            except Exception:
                pass
        report = _report_for_page(page)
        if current_host != source_host or report.kind in _AUTH_KINDS:
            authentication_observed = True
        # DOM reads pump browser events. The IdP redirect can happen between
        # reading the old publisher URL and classifying the new document.
        if str(page.url) != current_url:
            return_target = None
            return_observations = 0
            return fallback, False
        returned = bool(source_host and current_host == source_host)
        if returned:
            return confirm_return(page, report)
        return_target = None
        return_observations = 0
        if report.kind == ChallengeKind.NONE:
            return fallback, False
        return report, False

    report, completed = observe()
    _append_report(history, report)
    # Retry technical observation failures without presenting them as login.
    for _ in range(2):
        if (
            completed
            or _BROWSER_ERROR_DOCUMENT in report.evidence
            or _OBSERVATION_UNAVAILABLE not in report.evidence
        ):
            break
        try:
            page.wait_for_timeout(config.poll_interval * 1000)
        except Exception:
            break
        report, completed = observe()
        _append_report(history, report)
    if _OBSERVATION_UNAVAILABLE in report.evidence:
        # No gate was observed. Do not invent SSO from a failed DOM read.
        return report, tuple(history), False
    # A remembered institution may have activated without any user action.
    # Briefly confirm that already-clear return even in non-interactive mode;
    # this is page stabilization, not permission to wait through a new login.
    for _ in range(3):
        if completed or return_target is None:
            break
        try:
            page.wait_for_timeout(min(config.poll_interval, 0.25) * 1000)
        except Exception:
            if _is_page_closed(page):
                _append_report(history, _INTERACTION_TAB_CLOSED)
                return _INTERACTION_TAB_CLOSED, tuple(history), False
            return fallback, tuple(history), False
        report, completed = observe()
        _append_report(history, report)
    if _OBSERVATION_UNAVAILABLE in report.evidence:
        return report, tuple(history), False
    if completed or report.kind in {
        ChallengeKind.ENTITLEMENT,
        ChallengeKind.ACCESS_DENIED,
    }:
        return report, tuple(history), False
    if not config.interactive or (
        not config.wait_for_interaction and config.interaction_timeout <= 0
    ):
        return report, tuple(history), False

    if config.interaction_callback is not None:
        callback_url = redact_url_for_record(getattr(page, "url", "")) or ""
        config.interaction_callback(report, callback_url)

    last_report = report
    failed_observations = 0
    no_sleep_polls = 0
    deadline = (
        None
        if config.wait_for_interaction
        else time.monotonic() + config.interaction_timeout
    )
    while deadline is None or time.monotonic() < deadline:
        _notify_interaction_poll(
            config.interaction_poll_callback, "poll", last_report, page
        )
        wait_seconds = (
            min(
                config.poll_interval * (2 ** min(failed_observations, 3)),
                max(config.poll_interval * 4.0, 4.0),
            )
            if failed_observations > 0
            else config.poll_interval
        )
        if deadline is not None:
            wait_seconds = min(
                wait_seconds,
                max(deadline - time.monotonic(), 0.01),
            )
        try:
            if page.is_closed():
                _append_report(history, _INTERACTION_TAB_CLOSED)
                return _INTERACTION_TAB_CLOSED, tuple(history), True
            before_wait = time.monotonic()
            page.wait_for_timeout(wait_seconds * 1000)
            if manual_takeover_report is not None and not config.wait_for_interaction:
                if wait_seconds >= 0.2 and (time.monotonic() - before_wait) < 0.005:
                    no_sleep_polls += 1
                    if no_sleep_polls >= 4:
                        return last_report, tuple(history), True
                else:
                    no_sleep_polls = 0
        except Exception:
            if _is_page_closed(page):
                _append_report(history, _INTERACTION_TAB_CLOSED)
                return _INTERACTION_TAB_CLOSED, tuple(history), True
            return last_report, tuple(history), True

        report, completed = observe()
        _append_report(history, report)
        if completed or _BROWSER_ERROR_DOCUMENT in report.evidence:
            return report, tuple(history), True
        if _OBSERVATION_UNAVAILABLE in report.evidence:
            failed_observations += 1
            report = last_report
            continue
        failed_observations = 0
        last_report = report
        if report.kind in {
            ChallengeKind.ENTITLEMENT,
            ChallengeKind.ACCESS_DENIED,
        }:
            return report, tuple(history), True
    return last_report, tuple(history), True


def _run_institution_handoff_core(
    context,
    page,
    *,
    config: BrowserAccessConfig,
    completion_check=None,
    allow_manual_takeover: bool = True,
) -> tuple[bool, tuple[ChallengeReport, ...], bool, ChallengeReport]:
    """Use one explicit institution-access control, then observe legitimate auth."""

    boundary = _report_for_page(page)
    if (
        boundary.kind in {ChallengeKind.ENTITLEMENT, ChallengeKind.ACCESS_DENIED}
        or _BROWSER_ERROR_DOCUMENT in boundary.evidence
    ):
        return False, (boundary,), False, boundary
    if _OBSERVATION_UNAVAILABLE in boundary.evidence:
        return False, (), False, ChallengeReport(kind=ChallengeKind.NONE)

    try:
        source_host = (urlsplit(page.url).hostname or "").lower()
    except Exception:
        source_host = ""
    existing_page_ids = {id(open_page) for open_page in context.pages}
    origin_url = str(page.url)
    origin_pdf_control = _has_visible_pdf_control(page)
    ieee_selected_institution = _ieee_selected_institution_available(page)
    purchase_login = _PURCHASE_LOGIN_OPTION in boundary.evidence
    clicked_institution = _wait_for_institution_control(page)
    clicked_reader_login = (
        not clicked_institution
        and purchase_login
        and (
            _click_reader_login_link(page, allow_fake_ip=True)
            if config.allow_fake_ip
            else _click_reader_login_link(page)
        )
    )
    if not clicked_institution and not clicked_reader_login:
        if (
            allow_manual_takeover
            and not purchase_login
            and config.interactive
            and (config.wait_for_interaction or config.interaction_timeout > 0)
            and not _is_page_closed(page)
            and not origin_pdf_control
            and boundary.kind
            not in {ChallengeKind.ENTITLEMENT, ChallengeKind.ACCESS_DENIED}
        ):
            manual_report = ChallengeReport(
                kind=ChallengeKind.AUTHENTICATION,
                evidence=(
                    "Institutional login entry not rendered; waiting on current page for manual takeover",
                ),
            )
            returned_pages: list[Any] = []
            report, observed, used = _resolve_external_auth_page(
                page,
                source_host=source_host,
                config=config,
                context=context,
                existing_page_ids=existing_page_ids,
                origin_url=origin_url,
                origin_pdf_control=origin_pdf_control,
                returned_pages=returned_pages,
                manual_takeover_report=manual_report,
                **(
                    {"completion_check": completion_check}
                    if completion_check is not None
                    else {}
                ),
            )
            if report.kind == ChallengeKind.NONE and returned_pages:
                returned_page = returned_pages[-1]
                if returned_page is not page:
                    target_url = _validate_url(
                        str(returned_page.url), allow_fake_ip=config.allow_fake_ip
                    )
                    try:
                        page.goto(
                            target_url,
                            wait_until="domcontentloaded",
                            timeout=config.navigation_timeout * 1000,
                        )
                    except Exception:
                        pass
            return True, observed, used, report
        return False, (), False, ChallengeReport(kind=ChallengeKind.NONE)

    try:
        page.wait_for_timeout(5000 if ieee_selected_institution else 1000)
    except Exception:
        pass

    new_pages = [
        popup
        for popup in context.pages
        if id(popup) not in existing_page_ids and popup is not page
    ][:4]
    if (
        clicked_institution
        and not new_pages
        and not origin_pdf_control
        and str(page.url) == origin_url
        and _report_for_page(page).kind == ChallengeKind.NONE
        and (
            _click_reader_login_link(page, allow_fake_ip=True)
            if config.allow_fake_ip
            else _click_reader_login_link(page)
        )
    ):
        # A no-op institution widget must not hide the publisher's explicit
        # visible login link. Never retry an IdP, a rendered auth chooser, or
        # an article whose PDF control is already available.
        try:
            page.wait_for_timeout(1000)
        except Exception:
            pass
        new_pages = [
            popup
            for popup in context.pages
            if id(popup) not in existing_page_ids and popup is not page
        ][:4]
    if ieee_selected_institution and not new_pages:
        try:
            current_host = (urlsplit(page.url).hostname or "").lower()
        except Exception:
            current_host = ""
        if current_host == source_host and _dismiss_blocking_modal(page):
            try:
                page.wait_for_timeout(350)
            except Exception:
                pass
    auth_page = new_pages[-1] if new_pages else page
    preserve_auth_pages = False

    try:
        try:
            auth_page.wait_for_load_state(
                "domcontentloaded",
                timeout=min(config.navigation_timeout, 10.0) * 1000,
            )
        except Exception:
            pass

        # A same-tab WAYF page may stay on the publisher until the user selects
        # an institution minutes later. Classifying the origin just once here
        # misses that subsequent IdP transition and lets a plain login/loading
        # document clear the generic challenge wait. Track return-to-publisher
        # for the entire handoff, including initially same-origin selections.
        returned_pages = []
        report, observed, used = _resolve_external_auth_page(
            auth_page,
            source_host=source_host,
            config=config,
            context=context,
            existing_page_ids=existing_page_ids,
            origin_url=None if ieee_selected_institution else origin_url,
            origin_pdf_control=origin_pdf_control,
            returned_pages=returned_pages,
            **(
                {"completion_check": completion_check}
                if completion_check is not None
                else {}
            ),
        )
        if report.kind == ChallengeKind.NONE and returned_pages:
            returned_page = returned_pages[-1]
            if returned_page is not page:
                # Resume the owned working tab at the observed return URL.
                # Otherwise retrying the stale IdP tab starts another login wait.
                target_url = _validate_url(
                    str(returned_page.url), allow_fake_ip=config.allow_fake_ip
                )
                try:
                    page.goto(
                        target_url,
                        wait_until="domcontentloaded",
                        timeout=config.navigation_timeout * 1000,
                    )
                except Exception:
                    # The subsequent ordinary route still observes the page,
                    # captures any attachment and verifies document identity.
                    pass
        auth_page_closed = False
        if auth_page is not page:
            try:
                auth_page_closed = auth_page.is_closed()
            except Exception:
                pass

        if auth_page_closed and report == _INTERACTION_TAB_CLOSED:
            # A popup can close after legitimate SSO. Resume the live parent
            # to check delivery without claiming the popup confirmed access.
            report = ChallengeReport(ChallengeKind.NONE, report.evidence[-1:])
        elif not auth_page_closed:
            # The resolver already checked the return destination (including a
            # new publisher tab). Do not overwrite successful completion merely
            # because authentication originally opened on an external domain.
            preserve_auth_pages = report.kind in {
                ChallengeKind.BOT_CHALLENGE,
                ChallengeKind.CAPTCHA,
                ChallengeKind.AUTHENTICATION,
                ChallengeKind.SSO,
                ChallengeKind.MFA,
                ChallengeKind.UNKNOWN,
            }
        return True, observed, used, report
    finally:
        if not preserve_auth_pages:
            for popup in new_pages:
                try:
                    if not popup.is_closed():
                        popup.close()
                except Exception:
                    pass


def _run_institution_handoff(
    context,
    page,
    *,
    config: BrowserAccessConfig,
    completion_check=None,
) -> tuple[bool, tuple[ChallengeReport, ...], bool, ChallengeReport]:
    """Use one explicit institution-access control, then observe legitimate auth."""

    return _run_institution_handoff_core(
        context,
        page,
        config=config,
        completion_check=completion_check,
        allow_manual_takeover=True,
    )


_DEFAULT_RUN_INSTITUTION_HANDOFF = _run_institution_handoff


def _status_from_challenge(report: ChallengeReport) -> BrowserAttemptStatus:
    if _OBSERVATION_UNAVAILABLE in report.evidence:
        return BrowserAttemptStatus.RETRIEVAL_FAILED
    if report.kind == ChallengeKind.ENTITLEMENT:
        return BrowserAttemptStatus.ENTITLEMENT_REQUIRED
    if report.kind == ChallengeKind.ACCESS_DENIED:
        return BrowserAttemptStatus.ACCESS_DENIED
    return BrowserAttemptStatus.INTERACTION_REQUIRED


def _install_browser_request_guard(page, *, allow_fake_ip: bool = False) -> list[str]:
    """Block file://, unsafe schemes, and non-public HTTP(S) requests on a page."""

    blocked: list[str] = []
    if not hasattr(page, "route"):
        return blocked

    def guard(route) -> None:
        request_url = str(route.request.url)
        lowered = request_url.lower()
        if not lowered.startswith(("http://", "https://")):
            if lowered.startswith(_SAFE_INTERNAL_SCHEMES):
                route.continue_()
                return
            safe_url = redact_url_for_record(request_url) or ""
            if safe_url not in blocked:
                blocked.append(safe_url)
            route.abort("blockedbyclient")
            return
        try:
            _validate_url(request_url, allow_fake_ip=allow_fake_ip)
        except (TypeError, ValueError):
            safe_url = redact_url_for_record(request_url) or ""
            if safe_url not in blocked:
                blocked.append(safe_url)
            route.abort("blockedbyclient")
            return
        route.continue_()

    page.route("**/*", guard)
    return blocked


def _response_is_pdf_candidate(response) -> bool:
    """Recognize PDF responses even when a publisher uses a generic MIME type."""

    try:
        status = getattr(response, "status", None)
        if status is not None and not (200 <= int(status) < 300):
            return False
        headers = response.headers
        if any(
            str(k).lower() == "cf-mitigated" and bool(v) for k, v in headers.items()
        ):
            return False
        content_type = (headers.get("content-type") or "").lower()
        disposition = (headers.get("content-disposition") or "").lower()
        path = urlsplit(str(response.url)).path.lower()
        return (
            "application/pdf" in content_type
            or ".pdf" in disposition
            or path.endswith(".pdf")
            or "/pdfdirect/" in path
            or "/doi/pdf/" in path
        )
    except Exception:
        return False


def _is_repository_route(source: FullTextCandidate, page) -> bool:
    # Redirect/attached-page candidates can inherit a resolver's or publisher's
    # type. Prefer a known repository URL over that inherited provider metadata.
    return (
        refine_host_type(source.url, source.host_type) == HostType.REPOSITORY
        or refine_host_type(str(getattr(page, "url", "")), HostType.UNKNOWN)
        == HostType.REPOSITORY
    )


def _is_open_index_route(source: FullTextCandidate, page) -> bool:
    # Public OA index aggregators (e.g., DOAJ, PubMed) are never institutional
    # paywalls. Check against HostType.UNKNOWN so CNKI detail metadata (which
    # passes HostType.INDEX for kns.cnki.net) is not misclassified.
    return (
        refine_host_type(source.url, HostType.UNKNOWN) == HostType.INDEX
        or refine_host_type(str(getattr(page, "url", "")), HostType.UNKNOWN)
        == HostType.INDEX
    )


def _is_open_resolver_page(page) -> bool:
    # Only inspect the landed page.url (never source.url): a doi.org source
    # that redirects to a real publisher (e.g. Wiley) must keep institutional
    # handoff enabled, while landing on a static resolver page (chndoi.org)
    # must never manufacture a fake institutional takeover prompt.
    return (
        refine_host_type(str(getattr(page, "url", "")), HostType.UNKNOWN)
        == HostType.RESOLVER
    )


def _control_label_text(item) -> str:
    values: list[str] = []
    for method_name in ("inner_text", "text_content"):
        reader = getattr(item, method_name, None)
        if callable(reader):
            try:
                text = reader(timeout=500)
            except Exception:
                text = None
            if text:
                values.append(str(text))
                break
    getter = getattr(item, "get_attribute", None)
    if callable(getter):
        for attribute in ("aria-label", "title"):
            try:
                value = getter(attribute, timeout=500)
            except Exception:
                value = None
            if value:
                values.append(str(value))
    return " ".join(" ".join(v.split()) for v in values if v).strip()[:500]


def _find_fulltext_landing_candidate(
    page,
    *,
    source: FullTextCandidate,
    allow_fake_ip: bool = False,
) -> FullTextCandidate | None:
    """Locate one safe, visible full-text landing link (e.g. READ ONLINE)."""
    try:
        locator = page.locator("a[href]")
        count = min(locator.count(), 120)
    except Exception:
        return None
    if not count:
        return None

    page_url = str(getattr(page, "url", "") or source.url or "")
    current_base = page_url.split("#", 1)[0]
    deadline = time.monotonic() + 5.0
    for index in range(count):
        if time.monotonic() >= deadline:
            break
        item = locator.nth(index)
        try:
            if not item.is_visible():
                continue
        except Exception:
            continue
        if (
            _control_is_inside_modal(item)
            or _control_is_in_references(item)
            or _control_points_to_other_doi(item, source.doi)
        ):
            continue
        label = _control_label_text(item)
        lowered_label = label.lower()
        if (
            not label
            or len(label) > 120
            or not _FULLTEXT_LANDING_CONTROL.search(label)
            or _NON_FULLTEXT_LANDING_CONTROL.search(label)
            or any(marker in lowered_label for marker in _REFERENCE_LINK_MARKERS)
        ):
            continue
        try:
            raw_href = item.get_attribute("href", timeout=500)
        except Exception:
            raw_href = None
        if not raw_href:
            continue
        stripped_href = str(raw_href).strip()
        if not stripped_href or stripped_href.startswith("#"):
            continue
        normalized = normalize_derived_url(stripped_href, base_url=page_url)
        if not normalized or normalized.split("#", 1)[0] == current_base:
            continue
        if _is_secondary_sso_bounce_url(
            normalized
        ) or _NON_FULLTEXT_LANDING_PATH.search(urlsplit(normalized).path or ""):
            continue
        try:
            safe_url = _validate_url(normalized, allow_fake_ip=allow_fake_ip)
        except Exception:
            continue
        return replace(
            source,
            url=safe_url,
            url_type=CandidateUrlType.LANDING_PAGE,
            host_type=refine_host_type(safe_url, HostType.UNKNOWN),
        )
    return None


def _observe_pdf_popups(
    context,
    *,
    original_page,
    existing_page_ids: set[int],
    source: FullTextCandidate,
    expected_title: str | None,
    config: BrowserAccessConfig,
    return_host: str | None = None,
    completion_check=None,
) -> tuple[list[FullTextCandidate], list[ChallengeReport], bool]:
    """Observe popup access and PDF URLs; the route owns requests and cleanup."""
    candidates: list[FullTextCandidate] = []
    challenges: list[ChallengeReport] = []
    interaction_used = False
    new_pages = [
        popup
        for popup in context.pages
        if id(popup) not in existing_page_ids and popup is not original_page
    ][:4]
    for popup in new_pages:
        try:
            popup.wait_for_load_state(
                "domcontentloaded",
                timeout=min(config.navigation_timeout, 10.0) * 1000,
            )
        except Exception:
            pass
        report, observed, used = _resolve_page_challenge(
            popup,
            config=config,
            return_host=return_host,
            **(
                {"completion_check": completion_check}
                if completion_check is not None
                else {}
            ),
            **(
                {"allow_authentication": False}
                if (
                    _is_repository_route(source, popup)
                    or _is_open_index_route(source, popup)
                    or _is_open_resolver_page(popup)
                )
                else {}
            ),
        )
        for item in observed:
            _append_report(challenges, item)
        interaction_used = interaction_used or used
        if completion_check is not None and completion_check():
            return candidates, challenges, interaction_used
        if report.kind != ChallengeKind.NONE:
            continue

        popup_url = str(getattr(popup, "url", "") or "")
        if _is_secondary_sso_bounce_url(popup_url):
            continue
        try:
            candidates.append(
                _candidate_for_url(
                    source, popup_url, allow_fake_ip=config.allow_fake_ip
                )
            )
        except ValueError:
            pass

        # Keep the target alive for native Save first. A denied JS re-fetch can
        # replace the viewer's cached response and cancel its later local save.
        try:
            parsed = parse_html(
                bounded_read(popup, "content", timeout=_OBSERVATION_TIMEOUT)
            )
            identity = validate_page_identity(
                target_doi=source.doi, parsed=parsed, expected_title=expected_title
            )
            if identity.status.value == "MISMATCH":
                continue
            derived = derive_pdf_candidates(
                parent=source, parsed=parsed, source_page_url=popup_url
            )
            candidates.extend(item.candidate for item in derived)
        except Exception:
            continue
    return candidates, challenges, interaction_used


def attempt_browser_route(
    context,
    page,
    *,
    source: FullTextCandidate,
    output_dir: str | Path,
    expected_title: str | None,
    config: BrowserAccessConfig,
    session_blocked_urls: list[str] | None = None,
    session_pdf_responses: list[Any] | None = None,
    session_downloads: list[object] | None = None,
    _allow_access_handoff: bool = True,
    _allow_runtime_pdf_handoff: bool = True,
    _allow_manual_takeover: bool = True,
    _navigate_source: bool = True,
    _browser_native_only: bool = False,
    _native_download_capture=None,
    _navigation_referrer: str | None = None,
) -> BrowserAccessAttempt:
    # A control-triggered download must stay captured through authentication
    # and finalization, with cleanup on every return and exception path.
    with ExitStack() as capture_scope:
        return _attempt_browser_route(
            context,
            page,
            source=source,
            output_dir=output_dir,
            expected_title=expected_title,
            config=config,
            session_blocked_urls=session_blocked_urls,
            session_pdf_responses=session_pdf_responses,
            session_downloads=session_downloads,
            _allow_access_handoff=_allow_access_handoff,
            _allow_runtime_pdf_handoff=_allow_runtime_pdf_handoff,
            _allow_manual_takeover=_allow_manual_takeover,
            _navigate_source=_navigate_source,
            _browser_native_only=_browser_native_only,
            _native_download_capture=_native_download_capture,
            _navigation_referrer=_navigation_referrer,
            _capture_scope=capture_scope,
        )


def _attempt_browser_route(
    context,
    page,
    *,
    source: FullTextCandidate,
    output_dir: str | Path,
    expected_title: str | None,
    config: BrowserAccessConfig,
    session_blocked_urls: list[str] | None = None,
    session_pdf_responses: list[Any] | None = None,
    session_downloads: list[object] | None = None,
    _allow_access_handoff: bool = True,
    _allow_runtime_pdf_handoff: bool = True,
    _allow_manual_takeover: bool = True,
    _navigate_source: bool = True,
    _browser_native_only: bool = False,
    _native_download_capture=None,
    _navigation_referrer: str | None = None,
    _capture_scope,
) -> BrowserAccessAttempt:
    started_at = time.perf_counter()
    file_attempts: list[BrowserFileAttempt] = []
    challenge_history: list[ChallengeReport] = []
    network_pdf_urls: list[str] = []
    network_pdf_responses: list[Any] = []
    network_pdf_response_ids: set[int] = set()
    seen_browser_response_ids: set[int] = set()
    verified_during_wait: BrowserFileAttempt | None = None
    downloads: list[object] = []
    processed_downloads: set[int] = set()
    processed_native_downloads: set[tuple[str, str]] = set()
    browser_response_attempt_count = 0
    interaction_used = False
    requested_http_urls: set[str] = set()
    control_capture = None
    nav_capture = None
    failed_native_candidate: FullTextCandidate | None = None

    def _safe_http_page_url(*candidates: str | None) -> str:
        for candidate_url in candidates:
            text = str(candidate_url or "").strip()
            if text.lower().startswith(("http://", "https://")):
                return text
        return source.url

    def _verified_wait_final_url() -> str:
        attempt = verified_during_wait
        retrieved = (
            attempt.result.retrieved
            if attempt is not None and attempt.result is not None
            else None
        )
        return _safe_http_page_url(
            getattr(page, "url", None),
            retrieved.final_url if retrieved is not None else None,
            attempt.candidate.url if attempt is not None else None,
            attempt.source_page_url if attempt is not None else None,
            source.url,
        )

    def save_current_pdf_viewer(target_page=None) -> BrowserFileAttempt | None:
        """Validate delivery from the existing native viewer, without navigation."""
        nonlocal failed_native_candidate
        viewer_page = page if target_page is None else target_page
        viewer_diagnostics: list[str] = []

        def failure_text(reason):
            if "NativePdfViewerOwnedPageActivated" in viewer_diagnostics:
                return reason + ": caller-owned Edge PDF page was activated"
            return reason

        active_inline_capture = next(
            (
                cap
                for cap in (control_capture, nav_capture, _native_download_capture)
                if cap is not None
                and not getattr(cap, "supports_native_viewer_save", True)
                and (
                    getattr(cap, "inline_pdf_started", False)
                    or getattr(cap, "too_large_detected", False)
                )
            ),
            None,
        )
        viewer_kwargs: dict[str, Any] = {"diagnostics": viewer_diagnostics}
        if active_inline_capture is not None:
            viewer_kwargs["native_capture"] = active_inline_capture

        try:
            viewer_save = _trigger_pdf_viewer_save(
                context,
                viewer_page,
                doi=source.doi,
                output_dir=output_dir,
                expected_title=expected_title,
                timeout=config.request_timeout,
                max_bytes=config.max_bytes,
                **viewer_kwargs,
            )
        except NativeViewerDownloadError as exc:
            candidate = source
            if exc.url and is_pdf_document_url(exc.url):
                try:
                    candidate = _candidate_for_url(
                        source, exc.url, allow_fake_ip=config.allow_fake_ip
                    )
                    failed_native_candidate = candidate
                except ValueError:
                    pass
            file_attempts.append(
                BrowserFileAttempt(
                    candidate=candidate,
                    source_page_url=_safe_http_page_url(
                        getattr(viewer_page, "url", None),
                        _navigation_referrer,
                        source.url,
                    ),
                    method="browser_viewer_save",
                    error=failure_text(str(exc)),
                )
            )
            return None
        if viewer_save is None:
            # A known PDF shell must not end without an observable explanation
            # merely because the local viewer had no supported save control.
            if viewer_diagnostics and (
                is_pdf_document_url(str(viewer_page.url or ""))
                or "NativePdfViewerUnsupportedInHeadlessShell" in viewer_diagnostics
                or any(
                    "NativePdfViewerPlaceholder" in (attempt.error or "")
                    for attempt in file_attempts
                )
            ):
                file_attempts.append(
                    BrowserFileAttempt(
                        candidate=source,
                        source_page_url=_safe_http_page_url(
                            getattr(viewer_page, "url", None),
                            _navigation_referrer,
                            source.url,
                        ),
                        method="browser_viewer_save",
                        error=failure_text(
                            next(
                                (
                                    code
                                    for code in reversed(viewer_diagnostics)
                                    if code
                                    not in {
                                        "NativePdfViewerOwnedPageActivated",
                                        "NativePdfViewerEdgeHiddenToolbarSave",
                                    }
                                ),
                                "NativePdfViewerLocalSaveControlUnavailable",
                            )
                        ),
                    )
                )
            return None
        saved_path, staging_dir = viewer_save
        safe_viewer_page_url = _safe_http_page_url(
            getattr(viewer_page, "url", None),
            _navigation_referrer,
            source.url,
        )
        try:
            attempt = _download_to_file_attempt(
                _LocalBrowserDownload(saved_path, safe_viewer_page_url),
                parent=source,
                source_page_url=safe_viewer_page_url,
                output_dir=output_dir,
                expected_title=expected_title,
                config=config,
                access_evidence=(
                    (
                        "Activated the caller-owned built-in Edge PDF viewer after its background save control was unavailable",
                    )
                    if "NativePdfViewerOwnedPageActivated" in viewer_diagnostics
                    else ()
                ),
            )
            attempt = replace(attempt, method="browser_viewer_save")
            file_attempts.append(attempt)
            if (
                attempt.result is not None
                and attempt.result.status == AcquisitionStatus.VERIFIED
            ):
                return attempt
            return None
        finally:
            saved_path.unlink(missing_ok=True)
            try:
                staging_dir.rmdir()
            except OSError:
                pass

    def finish_route(
        status: BrowserAttemptStatus,
        *,
        final_url: str | None,
        evidence: tuple[str, ...] = (),
        error: str | None = None,
        download_started: bool = False,
    ) -> BrowserAccessAttempt:
        """One result boundary preserves every delivery and access observation."""
        if (
            status == BrowserAttemptStatus.RETRIEVAL_FAILED
            and _OBSERVATION_UNAVAILABLE in evidence
        ):
            # An unreadable embedded document is neither a confirmed login nor
            # proof that delivery failed. A matching, already loaded native PDF
            # may still be saved. Keep the UNKNOWN observation in history and
            # require the ordinary PDF/identity/role gate before success.
            if save_current_pdf_viewer() is not None:
                status = BrowserAttemptStatus.VERIFIED
                evidence = (
                    *evidence,
                    "Verified native PDF despite unavailable DOM observation",
                )
            elif failed_native_candidate is not None and not _browser_native_only:
                return recover_pdf_endpoint(failed_native_candidate)
        if (
            (
                _is_repository_route(source, page)
                or _is_open_index_route(source, page)
                or _is_open_resolver_page(page)
            )
            and status == BrowserAttemptStatus.INTERACTION_REQUIRED
            and challenge_history
            and challenge_history[-1].kind in _AUTH_KINDS
        ):
            status = BrowserAttemptStatus.AUTH_REQUIRED
            evidence = (
                (
                    "Repository account authentication required; not publisher institutional access. "
                    "Automatic acquisition continues with other sources without requesting repository credentials."
                    if _is_repository_route(source, page)
                    else "Public index or resolver page authentication skipped; not publisher institutional access. "
                    "Automatic acquisition continues with other sources without requesting credentials."
                ),
                *evidence,
            )
        if final_url is not None:
            normalized_final = str(final_url).strip().lower()
            if (
                status == BrowserAttemptStatus.UNSAFE_URL
                and normalized_final.startswith("chrome-error://")
            ) or (
                status != BrowserAttemptStatus.UNSAFE_URL
                and not normalized_final.startswith(("http://", "https://"))
            ):
                final_url = _safe_http_page_url(
                    failed_native_candidate.url
                    if failed_native_candidate is not None
                    else None,
                    _navigation_referrer,
                    source.url,
                )
        return BrowserAccessAttempt(
            source_candidate=source,
            final_url=final_url,
            status=status,
            challenge_history=tuple(challenge_history),
            file_attempts=tuple(file_attempts),
            candidates_considered=len(file_attempts),
            download_started=download_started,
            interaction_used=interaction_used,
            evidence=evidence,
            error=error,
            elapsed_seconds=time.perf_counter() - started_at,
        )

    blocked_unsafe_urls = (
        session_blocked_urls
        if session_blocked_urls is not None
        else (
            _install_browser_request_guard(page, allow_fake_ip=True)
            if config.allow_fake_ip
            else _install_browser_request_guard(page)
        )
    )
    blocked_start = len(blocked_unsafe_urls)
    pdf_cursor = len(session_pdf_responses) if session_pdf_responses is not None else 0
    download_cursor = len(session_downloads) if session_downloads is not None else 0

    def sync_session_events() -> None:
        nonlocal pdf_cursor, download_cursor

        if session_pdf_responses is not None:
            for response in session_pdf_responses[pdf_cursor:]:
                try:
                    url = str(response.url)
                except Exception:
                    continue
                if url not in network_pdf_urls:
                    network_pdf_urls.append(url)
                marker = id(response)
                if marker not in network_pdf_response_ids:
                    network_pdf_response_ids.add(marker)
                    network_pdf_responses.append(response)
            pdf_cursor = len(session_pdf_responses)

        if session_downloads is not None:
            downloads.extend(session_downloads[download_cursor:])
            download_cursor = len(session_downloads)

    def new_blocked_urls() -> tuple[str, ...]:
        return tuple(blocked_unsafe_urls[blocked_start:])

    def request_pdf_candidates(
        candidates,
        *,
        evidence: tuple[str, ...],
    ) -> BrowserAccessAttempt | None:
        """Share one HTTP budget and one visible endpoint recovery path."""
        if _browser_native_only:
            return None
        for candidate in _dedupe_candidates(
            candidates, limit=config.max_pdf_candidates
        ):
            key = candidate.url.split("#", 1)[0]
            if key in requested_http_urls:
                continue
            if len(requested_http_urls) >= config.max_pdf_candidates:
                break
            requested_http_urls.add(key)
            attempt, challenge = _request_pdf_candidate(
                context,
                candidate=candidate,
                source_page_url=_safe_http_page_url(
                    getattr(page, "url", None),
                    getattr(candidate, "url", None),
                    _navigation_referrer,
                    source.url,
                ),
                output_dir=output_dir,
                expected_title=expected_title,
                config=config,
            )
            file_attempts.append(attempt)
            if challenge is not None:
                _append_report(challenge_history, challenge)
            if (
                attempt.result is not None
                and attempt.result.status == AcquisitionStatus.VERIFIED
            ):
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=page.url,
                    evidence=evidence,
                )
            if challenge is not None and challenge.kind in {
                ChallengeKind.BOT_CHALLENGE,
                ChallengeKind.CAPTCHA,
                ChallengeKind.AUTHENTICATION,
                ChallengeKind.SSO,
                ChallengeKind.MFA,
            }:
                return recover_pdf_endpoint(candidate)
        return None

    def close_route_captures() -> None:
        nonlocal control_capture, nav_capture
        closed_ids: set[int] = set()
        for active_capture in (control_capture, nav_capture):
            if active_capture is not None and id(active_capture) not in closed_ids:
                closed_ids.add(id(active_capture))
                try:
                    active_capture.close()
                except Exception:
                    pass
        control_capture = None
        nav_capture = None

    def recover_pdf_endpoint(candidate: FullTextCandidate) -> BrowserAccessAttempt:
        # HTTP clients can be challenged while the browser is already entitled.
        # Navigate the observed endpoint once and use the normal visible
        # challenge wait and native delivery, without another HTTP replay.
        borrowed_capture = control_capture is not None and getattr(
            control_capture, "active", False
        )
        capture = (
            control_capture
            if borrowed_capture
            else _create_download_capture(
                _CdpDownloadCapture,
                context,
                output_dir,
                page=page,
                max_bytes=config.max_bytes,
            )
        )
        try:
            recovered = attempt_browser_route(
                context,
                page,
                source=candidate,
                output_dir=output_dir,
                expected_title=expected_title,
                config=config,
                session_blocked_urls=session_blocked_urls,
                session_pdf_responses=session_pdf_responses,
                session_downloads=session_downloads,
                _navigate_source=True,
                _browser_native_only=True,
                _allow_runtime_pdf_handoff=False,
                _native_download_capture=capture,
                _navigation_referrer=_safe_http_page_url(
                    getattr(page, "url", None),
                    _navigation_referrer,
                    source.url,
                ),
            )
        finally:
            if not borrowed_capture and capture is not None:
                capture.close()
        merged = list(challenge_history)
        for report in recovered.challenge_history:
            _append_report(merged, report)
        combined = [*file_attempts, *recovered.file_attempts]
        return replace(
            recovered,
            source_candidate=source,
            challenge_history=tuple(merged),
            file_attempts=tuple(combined),
            candidates_considered=len(combined),
            interaction_used=interaction_used or recovered.interaction_used,
            evidence=(
                "Observed PDF endpoint resumed through the visible browser",
                *recovered.evidence,
            ),
            elapsed_seconds=time.perf_counter() - started_at,
        )

    def process_pending_downloads() -> BrowserFileAttempt | None:
        sync_session_events()
        # Response-stage capture can finish an owned attachment without emitting
        # Playwright's page download event. Consume that file through the same
        # PDF/identity gates before considering the event queue empty.
        if control_capture is not None and getattr(control_capture, "started", False):
            saved = control_capture.wait(page, config.request_timeout)
            if saved is not None:
                path, url = saved
                marker = (str(path), url)
                if marker not in processed_native_downloads:
                    processed_native_downloads.add(marker)
                    current_url = str(getattr(page, "url", "") or "")
                    attempt = _download_to_file_attempt(
                        _LocalBrowserDownload(path, url or source.url),
                        parent=source,
                        source_page_url=_safe_http_page_url(
                            current_url, url, _navigation_referrer, source.url
                        ),
                        output_dir=output_dir,
                        expected_title=expected_title,
                        config=config,
                    )
                    file_attempts.append(attempt)
                    if (
                        attempt.result is not None
                        and attempt.result.status == AcquisitionStatus.VERIFIED
                    ):
                        return attempt
        for download in downloads:
            marker = id(download)
            if marker in processed_downloads:
                continue
            processed_downloads.add(marker)
            attempt = _download_to_file_attempt(
                download,
                parent=source,
                source_page_url=_safe_http_page_url(
                    getattr(page, "url", None), _navigation_referrer, source.url
                ),
                output_dir=output_dir,
                expected_title=expected_title,
                config=config,
                native_capture=control_capture,
                page=page,
            )
            file_attempts.append(attempt)
            if (
                attempt.result is not None
                and attempt.result.status == AcquisitionStatus.VERIFIED
            ):
                return attempt
        return None

    def pending_browser_responses():
        """Yield each live PDF-like response once within the route budget."""

        nonlocal browser_response_attempt_count
        for response in list(network_pdf_responses):
            response_url = getattr(response, "url", "")
            if is_known_non_article_asset(response_url):
                continue
            response_id = id(response)
            if not response_url or response_id in seen_browser_response_ids:
                continue
            seen_browser_response_ids.add(response_id)
            if browser_response_attempt_count >= config.max_pdf_candidates:
                continue
            browser_response_attempt_count += 1
            yield response

    def check_verified_delivery() -> bool:
        nonlocal verified_during_wait
        if verified_during_wait is not None:
            return True
        sync_session_events()
        delivered = None
        if _native_download_capture is not None and _native_download_capture.started:
            saved = _native_download_capture.wait(page, config.request_timeout)
            if saved is not None:
                path, url = saved
                captured = _download_to_file_attempt(
                    _LocalBrowserDownload(path, url or source.url),
                    parent=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        url,
                        _navigation_referrer,
                        source.url,
                    ),
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=config,
                )
                captured = replace(captured, method="cdp_browser_download")
                file_attempts.append(captured)
                if (
                    captured.result is not None
                    and captured.result.status == AcquisitionStatus.VERIFIED
                ):
                    delivered = captured
        if delivered is None:
            for cap in (control_capture, nav_capture, _native_download_capture):
                if (
                    cap is not None
                    and not getattr(cap, "supports_native_viewer_save", True)
                    and (
                        getattr(cap, "inline_pdf_started", False)
                        or getattr(cap, "inline_pdf_in_progress", False)
                    )
                ):
                    inline_wait = (
                        min(max(float(config.request_timeout) * 4.0, 60.0), 180.0)
                        if getattr(cap, "inline_pdf_in_progress", False)
                        else 0.0
                    )
                    inline_saved = cap.wait_inline_pdf(page, inline_wait)
                    if inline_saved is not None:
                        path, inline_url = inline_saved
                        captured = _download_to_file_attempt(
                            _LocalBrowserDownload(path, inline_url or source.url),
                            parent=source,
                            source_page_url=_safe_http_page_url(
                                getattr(page, "url", None),
                                inline_url,
                                _navigation_referrer,
                                source.url,
                            ),
                            output_dir=output_dir,
                            expected_title=expected_title,
                            config=config,
                        )
                        captured = replace(captured, method="cdp_inline_pdf")
                        file_attempts.append(captured)
                        if (
                            captured.result is not None
                            and captured.result.status == AcquisitionStatus.VERIFIED
                        ):
                            delivered = captured
                            break
        if delivered is None:
            delivered = process_pending_downloads()
        if delivered is None:
            for response in pending_browser_responses():
                captured = _browser_response_to_file_attempt(
                    response,
                    parent=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        getattr(response, "url", None),
                        _navigation_referrer,
                        source.url,
                    ),
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=config,
                )
                file_attempts.append(captured)
                if (
                    captured.result is not None
                    and captured.result.status == AcquisitionStatus.VERIFIED
                ):
                    delivered = captured
                    break
        verified_during_wait = delivered
        return delivered is not None

    def run_institution_handoff_and_retry(
        *, allow_manual_takeover: bool = True
    ) -> BrowserAccessAttempt | None:
        nonlocal interaction_used

        if (
            not _allow_access_handoff
            or _is_repository_route(source, page)
            or _is_open_index_route(source, page)
            or _is_open_resolver_page(page)
        ):
            return None

        if (
            not allow_manual_takeover
            and _run_institution_handoff is _DEFAULT_RUN_INSTITUTION_HANDOFF
        ):
            (
                access_clicked,
                access_reports,
                access_interaction_used,
                access_final,
            ) = _run_institution_handoff_core(
                context,
                page,
                config=config,
                completion_check=check_verified_delivery,
                allow_manual_takeover=False,
            )
        else:
            (
                access_clicked,
                access_reports,
                access_interaction_used,
                access_final,
            ) = _run_institution_handoff(
                context,
                page,
                config=config,
                completion_check=check_verified_delivery,
            )
        if not access_clicked:
            return None

        for report in access_reports:
            _append_report(challenge_history, report)
        interaction_used = interaction_used or access_interaction_used
        if verified_during_wait is not None:
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=_verified_wait_final_url(),
                evidence=(
                    "Verified target PDF delivered during institutional handoff",
                ),
            )

        if access_final.kind != ChallengeKind.NONE:
            access_error = (
                "ACCESS_RESTRICTED_403"
                if access_final.kind == ChallengeKind.ACCESS_DENIED
                and (
                    getattr(navigation_response, "status", None) == 403
                    or "ACCESS_RESTRICTED_403" in access_final.evidence
                )
                else None
            )
            return finish_route(
                _status_from_challenge(access_final),
                final_url=getattr(page, "url", None) or source.url,
                evidence=access_final.evidence,
                error=access_error,
            )

        # Activation may have delivered the PDF while this route was observing
        # SSO. Consume those bytes before starting a recursive recovery pass,
        # whose local response cursor would otherwise miss the completed event.
        delivered = process_pending_downloads()
        if delivered is None:
            sync_session_events()
            for response in pending_browser_responses():
                captured = _browser_response_to_file_attempt(
                    response,
                    parent=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        getattr(response, "url", None),
                        _navigation_referrer,
                        source.url,
                    ),
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=config,
                )
                file_attempts.append(captured)
                if (
                    captured.result is not None
                    and captured.result.status == AcquisitionStatus.VERIFIED
                ):
                    delivered = captured
                    break
        if delivered is not None:
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=page.url,
                evidence=(
                    "Institutional activation delivered verified browser PDF bytes",
                ),
            )

        retry = attempt_browser_route(
            context,
            page,
            source=source,
            output_dir=output_dir,
            expected_title=expected_title,
            config=config,
            session_blocked_urls=session_blocked_urls,
            session_pdf_responses=session_pdf_responses,
            session_downloads=session_downloads,
            _allow_access_handoff=False,
            _navigate_source=False,
            _browser_native_only=_browser_native_only,
            _native_download_capture=_native_download_capture,
        )

        merged_history = list(challenge_history)
        for report in retry.challenge_history:
            _append_report(merged_history, report)
        merged_file_attempts = [*file_attempts, *retry.file_attempts]
        retry_status = retry.status
        retry_error = retry.error
        if retry_status in {
            BrowserAttemptStatus.NO_FILE_CANDIDATES,
            BrowserAttemptStatus.RETRIEVAL_FAILED,
        } and (
            getattr(navigation_response, "status", None) == 403
            or any(a.error == "ACCESS_RESTRICTED_403" for a in merged_file_attempts)
            or any(
                c.kind == ChallengeKind.ACCESS_DENIED
                and "ACCESS_RESTRICTED_403" in c.evidence
                for c in merged_history
            )
        ):
            retry_status = BrowserAttemptStatus.ACCESS_DENIED
            retry_error = "ACCESS_RESTRICTED_403"
        return BrowserAccessAttempt(
            source_candidate=source,
            final_url=retry.final_url,
            status=retry_status,
            challenge_history=tuple(merged_history),
            file_attempts=tuple(merged_file_attempts),
            candidates_considered=len(merged_file_attempts),
            interaction_used=interaction_used or retry.interaction_used,
            evidence=(
                (
                    "Institution control opened no authentication flow; file acquisition retried"
                    if _HANDOFF_NOT_STARTED in access_final.evidence
                    else "Institution tab closed; resumed the original page to check delivery"
                    if _INTERACTION_TAB_CLOSED.evidence[-1] in access_final.evidence
                    else "Institutional access handoff completed; current browser page resumed"
                ),
                *retry.evidence,
            ),
            error=retry_error,
            elapsed_seconds=time.perf_counter() - started_at,
        )

    def on_response(response) -> None:
        try:
            if _response_is_pdf_candidate(response):
                if response.url not in network_pdf_urls:
                    network_pdf_urls.append(response.url)
                marker = id(response)
                if marker in network_pdf_response_ids:
                    return
                network_pdf_response_ids.add(marker)
                network_pdf_responses.append(response)
        except Exception:
            return

    def on_download(download) -> None:
        downloads.append(download)

    if not _browser_native_only:
        page.on("response", on_response)
        page.on("download", on_download)

    # If a persistent session is already authenticated, a direct PDF request can
    # succeed without opening a page at all. External browser handoff deliberately
    # avoids BrowserContext.request because strict WAFs may reject it even when the
    # real tab is already authorized.
    if (
        source.url_type == CandidateUrlType.PDF
        and not _browser_native_only
        and not adapter_for_url(source.url).prefer_browser_pdf_navigation()
    ):
        requested_http_urls.add(source.url.split("#", 1)[0])
        direct, direct_challenge = _request_pdf_candidate(
            context,
            candidate=source,
            source_page_url=None,
            output_dir=output_dir,
            expected_title=expected_title,
            config=config,
        )
        file_attempts.append(direct)
        if (
            direct.result is not None
            and direct.result.status == AcquisitionStatus.VERIFIED
        ):
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=direct.result.retrieved.final_url
                if direct.result.retrieved
                else source.url,
                evidence=("Persistent session satisfied direct PDF route",),
            )
        if direct_challenge is not None:
            _append_report(challenge_history, direct_challenge)

    try:
        safe_source_url = _validate_url(source.url, allow_fake_ip=config.allow_fake_ip)
    except Exception as exc:
        return finish_route(
            BrowserAttemptStatus.UNSAFE_URL,
            final_url=None,
            error=type(exc).__name__,
        )

    # After a successful institutional/human handoff, continue from the page
    # the browser has already reached. Re-navigating the original publisher
    # URL here can discard useful transient state and re-trigger WAF/CAPTCHA.
    navigation_response = None
    if _navigate_source:
        navigation_error: Exception | None = None
        native_download = _native_download_capture or _create_download_capture(
            _CdpDownloadCapture,
            context,
            output_dir,
            page=page,
            max_bytes=config.max_bytes,
        )
        nav_capture = native_download
        control_capture = native_download
        try:
            navigation_response = page.goto(
                safe_source_url,
                wait_until="domcontentloaded",
                timeout=config.navigation_timeout * 1000,
                **(
                    {
                        "referer": _validate_url(
                            _navigation_referrer,
                            allow_fake_ip=config.allow_fake_ip,
                        )
                    }
                    if _navigation_referrer
                    else {}
                ),
            )
        except Exception as exc:
            navigation_error = exc

        # Attachment responses can be fully saved by an externally attached
        # Edge instance even when Playwright reports navigation failure or an
        # unusable temporary Download object. Prefer the Browser-domain file,
        # whose completion event is authoritative.
        captured_download = None
        try:
            if native_download.started:
                captured_download = native_download.wait(
                    page,
                    config.request_timeout,
                )
            if captured_download is not None:
                saved_path, download_url = captured_download
                native_attempt = _download_to_file_attempt(
                    _LocalBrowserDownload(saved_path, download_url or safe_source_url),
                    parent=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        download_url,
                        _navigation_referrer,
                        source.url,
                    ),
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=config,
                )
                native_attempt = replace(
                    native_attempt,
                    method="cdp_browser_download",
                )
                file_attempts.append(native_attempt)
                if (
                    native_attempt.result is not None
                    and native_attempt.result.status == AcquisitionStatus.VERIFIED
                ):
                    return finish_route(
                        BrowserAttemptStatus.VERIFIED,
                        final_url=download_url or safe_source_url,
                        evidence=("Captured a completed native Chromium download",),
                    )
            if not getattr(native_download, "supports_native_viewer_save", True) and (
                getattr(native_download, "inline_pdf_started", False)
                or getattr(native_download, "inline_pdf_in_progress", False)
            ):
                inline_wait = (
                    min(max(float(config.request_timeout) * 4.0, 60.0), 180.0)
                    if getattr(native_download, "inline_pdf_in_progress", False)
                    else 0.0
                )
                inline_saved = native_download.wait_inline_pdf(page, inline_wait)
                if inline_saved is not None:
                    saved_path, inline_url = inline_saved
                    inline_attempt = _download_to_file_attempt(
                        _LocalBrowserDownload(
                            saved_path, inline_url or safe_source_url
                        ),
                        parent=source,
                        source_page_url=_safe_http_page_url(
                            getattr(page, "url", None),
                            inline_url,
                            _navigation_referrer,
                            source.url,
                        ),
                        output_dir=output_dir,
                        expected_title=expected_title,
                        config=config,
                    )
                    inline_attempt = replace(inline_attempt, method="cdp_inline_pdf")
                    file_attempts.append(inline_attempt)
                    if (
                        inline_attempt.result is not None
                        and inline_attempt.result.status == AcquisitionStatus.VERIFIED
                    ):
                        return finish_route(
                            BrowserAttemptStatus.VERIFIED,
                            final_url=inline_url or safe_source_url,
                            evidence=("Captured inline PDF via per-page CDP Fetch",),
                        )
        finally:
            if _native_download_capture is None:
                # Keep native completion and staging valid through controls,
                # authentication and all download-event processing in this route.
                _capture_scope.callback(native_download.close)

        if navigation_error is not None:
            blocked_now = new_blocked_urls()
            if blocked_now:
                return finish_route(
                    BrowserAttemptStatus.UNSAFE_URL,
                    final_url=getattr(page, "url", None),
                    evidence=tuple(
                        (
                            f"Blocked unsafe browser request: {url}"
                            for url in blocked_now
                        )
                    ),
                    error="Browser navigation attempted an unsafe local-network URL",
                )

            # A direct PDF navigation can become a browser download; allow a short
            # event flush before deciding the route truly failed. Context-level
            # capture also sees downloads created by a popup/new tab.
            page.wait_for_timeout(500)
            verified_download = process_pending_downloads()
            if verified_download is not None:
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=source.url,
                    evidence=("Direct browser navigation produced a download",),
                )
            if (
                not getattr(native_download, "uses_browser_download_behavior", True)
                and native_download.started
                and "ERR_BLOCKED_BY_CLIENT" in str(navigation_error)
            ):
                if getattr(native_download, "too_large_detected", False):
                    file_attempts.append(
                        BrowserFileAttempt(
                            candidate=source,
                            source_page_url=_safe_http_page_url(
                                getattr(page, "url", None),
                                _navigation_referrer,
                                source.url,
                            ),
                            method="cdp_browser_download",
                            error="AcquisitionTooLargeError",
                        )
                    )
                    return finish_route(
                        BrowserAttemptStatus.RETRIEVAL_FAILED,
                        final_url=getattr(page, "url", None),
                        error="AcquisitionTooLargeError",
                    )
                if captured_download is not None:
                    return finish_route(
                        BrowserAttemptStatus.RETRIEVAL_FAILED,
                        final_url=getattr(page, "url", None),
                    )
            return finish_route(
                BrowserAttemptStatus.NAVIGATION_ERROR,
                final_url=getattr(page, "url", None),
                error=type(navigation_error).__name__,
            )

    try:
        _validate_url(page.url, allow_fake_ip=config.allow_fake_ip)
        article_route = adapter_for_url(page.url).article_route(urlsplit(page.url))
        if article_route is not None:
            navigation_response = page.goto(
                _validate_url(article_route, allow_fake_ip=config.allow_fake_ip),
                wait_until="domcontentloaded",
                timeout=config.navigation_timeout * 1000,
            )
    except (TypeError, ValueError) as exc:
        safe_final = redact_url_for_record(getattr(page, "url", None))
        return finish_route(
            BrowserAttemptStatus.UNSAFE_URL,
            final_url=safe_final,
            evidence=("Browser navigation ended at an unsafe network target",),
            error=type(exc).__name__,
        )

    # Capture the publisher before the user follows a PDF/SSO control. If the
    # initial navigation already reached an IdP, retain the supplied source.
    return_url = str(getattr(page, "url", "") or source.url)
    if _authentication_navigation(return_url):
        return_url = source.url
    challenge_return_host: str | None = (urlsplit(return_url).hostname or "").lower()
    if challenge_return_host in {"doi.org", "dx.doi.org"}:
        challenge_return_host = None
    initial_report = _report_for_page(page)
    if initial_report.kind == ChallengeKind.NONE:
        _wait_for_ieee_article_controls(page)
        initial_report = _report_for_page(page)
    _append_report(challenge_history, initial_report)
    if (
        initial_report.kind == ChallengeKind.SSO
        or _PURCHASE_LOGIN_OPTION in initial_report.evidence
    ):
        handoff_result = run_institution_handoff_and_retry(allow_manual_takeover=False)
        if handoff_result is not None:
            return handoff_result

    if _native_download_capture is None:
        final_report, observed, used = _resolve_page_challenge(
            page,
            config=config,
            completion_check=check_verified_delivery,
            return_host=challenge_return_host,
            **(
                {"allow_authentication": False}
                if (
                    _is_repository_route(source, page)
                    or _is_open_index_route(source, page)
                    or _is_open_resolver_page(page)
                )
                else {}
            ),
        )
    else:
        final_report, observed, used = _resolve_page_challenge(
            page,
            config=config,
            completion_check=check_verified_delivery,
            return_host=challenge_return_host,
            **(
                {"allow_authentication": False}
                if (
                    _is_repository_route(source, page)
                    or _is_open_index_route(source, page)
                    or _is_open_resolver_page(page)
                )
                else {}
            ),
        )
    for report in observed:
        _append_report(challenge_history, report)
    interaction_used = interaction_used or used

    if verified_during_wait is not None:
        return finish_route(
            BrowserAttemptStatus.VERIFIED,
            final_url=_verified_wait_final_url(),
            evidence=(
                "Verified target article delivered during visible endpoint handoff",
            ),
        )

    if final_report.kind != ChallengeKind.NONE:
        nav_status = getattr(navigation_response, "status", None)
        final_error = (
            "ACCESS_RESTRICTED_403"
            if final_report.kind == ChallengeKind.ACCESS_DENIED
            and (nav_status == 403 or "ACCESS_RESTRICTED_403" in final_report.evidence)
            else None
        )
        if _BROWSER_ERROR_DOCUMENT in final_report.evidence:
            final_error = final_report.evidence[-1]
        return finish_route(
            _status_from_challenge(final_report),
            final_url=page.url,
            evidence=final_report.evidence,
            error=final_error,
        )

    sync_session_events()

    # A native PDF has already reached the browser. Save those bytes before any
    # JS cache re-fetch: request interception disables HTTP cache, so a denied
    # re-fetch can replace the entitled response and cancel the later Save.
    # HTML viewers keep the established embedded-frame acquisition path below.
    native_document = _NATIVE_PDF in final_report.evidence or bool(
        native_pdf_url(page, timeout=_OBSERVATION_TIMEOUT)
    )
    if native_document:
        if save_current_pdf_viewer() is not None:
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=page.url,
                evidence=("Saved the confirmed native PDF before JavaScript re-fetch",),
            )
        if failed_native_candidate is not None and not _browser_native_only:
            return recover_pdf_endpoint(failed_native_candidate)

    nav_status = getattr(navigation_response, "status", None)
    if nav_status == 404:
        return finish_route(
            BrowserAttemptStatus.NOT_FOUND,
            final_url=page.url,
            evidence=("HTTP 404 not found",),
            error="HTTP_NOT_FOUND_404",
        )

    try:
        html = bounded_read(page, "content", timeout=_OBSERVATION_TIMEOUT)
        parsed = parse_html(html)
        identity = validate_page_identity(
            target_doi=source.doi,
            parsed=parsed,
            expected_title=expected_title,
        )
    except Exception as exc:
        if isinstance(exc, TimeoutError):
            return finish_route(
                BrowserAttemptStatus.RETRIEVAL_FAILED,
                final_url=page.url,
                evidence=(_OBSERVATION_UNAVAILABLE,),
                error=type(exc).__name__,
            )
        if nav_status == 403:
            return finish_route(
                BrowserAttemptStatus.ACCESS_DENIED,
                final_url=page.url,
                evidence=("HTTP 403 access restricted",),
                error="ACCESS_RESTRICTED_403",
            )
        return finish_route(
            BrowserAttemptStatus.ERROR,
            final_url=page.url,
            error=type(exc).__name__,
        )

    if identity.status.value == "MISMATCH":
        return finish_route(
            BrowserAttemptStatus.PAGE_MISMATCH,
            final_url=page.url,
            evidence=identity.evidence,
        )

    expected_title = page_validation_title(source.doi, expected_title, identity)

    # Some publisher viewers (notably Wiley) embed an entitled PDF in a nested
    # same-origin frame while rejecting BrowserContext.request with HTTP 403.
    # Trigger one bounded same-origin cache fetch so the browser-session bytes
    # can be validated without replaying credentials outside the page.
    embedded_pdf = _trigger_embedded_pdf_frame_fetch(
        page,
        max_bytes=config.max_bytes,
        timeout=config.request_timeout,
        allow_fake_ip=config.allow_fake_ip,
    )
    if embedded_pdf is None and (
        source.url_type == CandidateUrlType.PDF
        or "/pdf" in urlsplit(str(page.url or "")).path.casefold()
    ):
        # JavaScript viewers commonly attach their real PDF iframe shortly
        # after DOMContentLoaded. Retry once within a small fixed budget instead
        # of misclassifying an entitled, still-hydrating viewer as exhausted.
        try:
            page.wait_for_timeout(5000)
        except Exception:
            pass
        embedded_pdf = _trigger_embedded_pdf_frame_fetch(
            page,
            max_bytes=config.max_bytes,
            timeout=config.request_timeout,
            allow_fake_ip=config.allow_fake_ip,
        )
    if embedded_pdf is not None:
        embedded_resource: RetrievedResource | None = None
        try:
            embedded_url, embedded_body = embedded_pdf
            embedded_candidate = _candidate_for_url(
                source, embedded_url, allow_fake_ip=config.allow_fake_ip
            )
            embedded_resource = _resource_from_bytes(
                candidate=embedded_candidate,
                final_url=embedded_url,
                status=200,
                content_type="application/pdf",
                body=embedded_body,
                output_dir=output_dir,
            )
            embedded_result = finalize_browser_resource(
                candidate=embedded_candidate,
                resource=embedded_resource,
                output_dir=output_dir,
                expected_title=expected_title,
                keep_unverified=config.keep_unverified,
                profile_name=config.profile_name,
                source_page_url=_safe_http_page_url(
                    getattr(page, "url", None),
                    embedded_url,
                    _navigation_referrer,
                    source.url,
                ),
                access_evidence=(
                    "Read entitled PDF bytes from the publisher viewer cache",
                    "Request used the authenticated top-level browser page",
                ),
            )
            file_attempts.append(
                BrowserFileAttempt(
                    candidate=embedded_candidate,
                    result=embedded_result,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        embedded_url,
                        _navigation_referrer,
                        source.url,
                    ),
                    method="embedded_browser_fetch",
                )
            )
            if embedded_result.status == AcquisitionStatus.VERIFIED:
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=page.url,
                    evidence=("Verified from the authenticated publisher viewer",),
                )
        except Exception as exc:
            if (
                embedded_resource is not None
                and embedded_resource.local_path is not None
            ):
                embedded_resource.local_path.unlink(missing_ok=True)
            file_attempts.append(
                BrowserFileAttempt(
                    candidate=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        _navigation_referrer,
                        source.url,
                    ),
                    method="embedded_browser_fetch",
                    error=type(exc).__name__,
                )
            )
        try:
            page.wait_for_timeout(250)
        except Exception:
            pass
        sync_session_events()

    # Chromium's built-in PDF webview keeps its Save control outside the normal
    # page/frame DOM. In an attached real browser, invoke that native control
    # through its isolated DevTools target and validate the resulting file.
    if not native_document and save_current_pdf_viewer() is not None:
        return finish_route(
            BrowserAttemptStatus.VERIFIED,
            final_url=page.url,
            evidence=("Verified after automatic save from Chromium PDF viewer",),
        )
    if failed_native_candidate is not None and not _browser_native_only:
        # Save can re-request a PDF URL that has its own authentication gate.
        # Visit that observed endpoint once through the usual visible-browser
        # handoff. The native-only child route cannot recurse or replay HTTP.
        return recover_pdf_endpoint(failed_native_candidate)

    if embedded_pdf is None:
        _trigger_pdf_viewer_same_origin_fetch(
            page,
            max_bytes=config.max_bytes,
            timeout=config.request_timeout,
            allow_fake_ip=config.allow_fake_ip,
        )
        sync_session_events()

    for response in pending_browser_responses():
        attempt = _browser_response_to_file_attempt(
            response,
            parent=source,
            source_page_url=_safe_http_page_url(
                getattr(page, "url", None),
                getattr(response, "url", None),
                _navigation_referrer,
                source.url,
            ),
            output_dir=output_dir,
            expected_title=expected_title,
            config=config,
        )
        file_attempts.append(attempt)
        if (
            attempt.result is not None
            and attempt.result.status == AcquisitionStatus.VERIFIED
        ):
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=page.url,
                evidence=(
                    "Verified directly from authenticated browser response bytes",
                ),
            )

    # DOI/resolver links can land on the same CNKI record. A generic click
    # misses attachment-only popups and may place an order more than once.
    landing_host = urlsplit(str(page.url)).hostname or ""
    if landing_host == "cnki.net" or landing_host.endswith(".cnki.net"):
        from aletheia_nexus.acquire.access.cnki_provider import (
            _status_for_result,
            capture_cnki_landing,
        )
        from aletheia_nexus.acquire.access.cnki_runtime import (
            CNKI_RATE_LIMITED,
            CNKIFileError,
            CNKIGate,
            CNKIInteractionRequired,
        )

        close_route_captures()
        gate = CNKIGate(config)
        status = BrowserAttemptStatus.NO_FILE_CANDIDATES
        detail_url = redact_url_for_record(page.url)
        error = None
        try:
            if config.cnki_enabled:
                captured = capture_cnki_landing(
                    context,
                    page,
                    doi=source.doi,
                    title=expected_title,
                    output_dir=output_dir,
                    config=config,
                    gate=gate,
                    started_at=started_at,
                )
                if captured is not None:
                    file_attempts.append(captured)
                    status = (
                        _status_for_result(captured.result)
                        if captured.result
                        else BrowserAttemptStatus.RETRIEVAL_FAILED
                    )
        except CNKIInteractionRequired as exc:
            _append_report(gate.history, exc.report)
            status = _status_from_challenge(exc.report)
            detail_url = redact_url_for_record(exc.page.url)
            if CNKI_RATE_LIMITED in exc.report.evidence:
                error = CNKI_RATE_LIMITED
        except Exception as exc:
            status = BrowserAttemptStatus.RETRIEVAL_FAILED
            error = str(exc) if isinstance(exc, CNKIFileError) else type(exc).__name__
        for report in gate.history:
            _append_report(challenge_history, report)
        interaction_used = interaction_used or gate.interaction_used
        return finish_route(
            status,
            final_url=detail_url,
            download_started=gate.download_started,
            evidence=(*identity.evidence, "CNKI resolved detail route"),
            error=error,
        )

    candidates: list[FullTextCandidate] = []
    if source.url_type == CandidateUrlType.PDF:
        candidates.append(source)

    try:
        derived = derive_pdf_candidates(
            parent=source,
            parsed=parsed,
            source_page_url=page.url,
        )
        candidates.extend(item.candidate for item in derived)
    except Exception:
        pass

    if navigation_response is not None:
        try:
            content_type = (
                navigation_response.headers.get("content-type") or ""
            ).lower()
            if "application/pdf" in content_type:
                candidates.insert(
                    0,
                    _candidate_for_url(
                        source,
                        navigation_response.url,
                        allow_fake_ip=config.allow_fake_ip,
                    ),
                )
        except Exception:
            pass

    for url in network_pdf_urls:
        try:
            candidates.append(
                _candidate_for_url(source, url, allow_fake_ip=config.allow_fake_ip)
            )
        except ValueError:
            continue

    # A documented canonical route is a fallback to observed page/network
    # URLs. Its challenge must not mask a concrete citation_pdf_url.
    # DOI navigation can also expose the publisher identifier for the first time.
    try:
        runtime_candidate = _runtime_publisher_pdf_candidate(
            source, page.url, allow_fake_ip=config.allow_fake_ip
        )
        if runtime_candidate is not None:
            candidates.append(runtime_candidate)
    except (TypeError, ValueError):
        pass

    candidates = list(_dedupe_candidates(candidates, limit=config.max_pdf_candidates))

    prefer_controls = adapter_for_url(str(page.url)).prefer_visible_pdf_controls()
    if not prefer_controls:
        requested = request_pdf_candidates(candidates, evidence=identity.evidence)
        if requested is not None:
            return requested

    # Last bounded generic fallback: explicit visible article-PDF control whose
    # JavaScript action was not represented by an href in the rendered HTML.
    existing_page_ids = {id(open_page) for open_page in context.pages}
    # Keep one response-stage capture per owned page: a second Fetch session
    # would race the first for the same response. Re-arm only a closed capture.
    if control_capture is None or not getattr(control_capture, "active", False):
        control_capture = _create_download_capture(
            _CdpDownloadCapture,
            context,
            output_dir,
            page=page,
            max_bytes=config.max_bytes,
        )
        _capture_scope.callback(control_capture.close)
    doi_token = _CURRENT_TARGET_DOI.set(source.doi)
    try:
        clicked = _click_semantic_pdf_control(page)
    finally:
        _CURRENT_TARGET_DOI.reset(doi_token)
    if clicked:
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass

        # A native download can finish before the tab settles. In Chromium
        # the response capture can leave a network-error document behind.
        # Only count an actual file that passes the normal identity gates.
        if getattr(control_capture, "started", False) and not new_blocked_urls():
            if process_pending_downloads() is not None:
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=page.url,
                    evidence=("Explicit article-PDF browser control produced a file",),
                )

        # A PDF control may replace the current article page with an HTML
        # viewer whose same-origin iframe owns the real PDF. Popup processing
        # cannot see that navigation, so
        # re-run embedded-frame capture on the current page after the click.
        clicked_embedded_pdf = _trigger_embedded_pdf_frame_fetch(
            page,
            max_bytes=config.max_bytes,
            timeout=config.request_timeout,
            allow_fake_ip=config.allow_fake_ip,
        )
        if clicked_embedded_pdf is None:
            try:
                page.wait_for_timeout(5000)
            except Exception:
                pass
            clicked_embedded_pdf = _trigger_embedded_pdf_frame_fetch(
                page,
                max_bytes=config.max_bytes,
                timeout=config.request_timeout,
                allow_fake_ip=config.allow_fake_ip,
            )
        if clicked_embedded_pdf is not None:
            clicked_resource: RetrievedResource | None = None
            try:
                clicked_url, clicked_body = clicked_embedded_pdf
                clicked_candidate = _candidate_for_url(
                    source, clicked_url, allow_fake_ip=config.allow_fake_ip
                )
                clicked_resource = _resource_from_bytes(
                    candidate=clicked_candidate,
                    final_url=clicked_url,
                    status=200,
                    content_type="application/pdf",
                    body=clicked_body,
                    output_dir=output_dir,
                )
                clicked_result = finalize_browser_resource(
                    candidate=clicked_candidate,
                    resource=clicked_resource,
                    output_dir=output_dir,
                    expected_title=expected_title,
                    keep_unverified=config.keep_unverified,
                    profile_name=config.profile_name,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        clicked_url,
                        _navigation_referrer,
                        source.url,
                    ),
                    access_evidence=(
                        "Read entitled PDF bytes from the post-click publisher viewer",
                        "Request used the authenticated top-level browser page",
                    ),
                )
                clicked_attempt = BrowserFileAttempt(
                    candidate=clicked_candidate,
                    result=clicked_result,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        clicked_url,
                        _navigation_referrer,
                        source.url,
                    ),
                    method="embedded_browser_fetch",
                )
                file_attempts.append(clicked_attempt)
                if clicked_result.status == AcquisitionStatus.VERIFIED:
                    return finish_route(
                        BrowserAttemptStatus.VERIFIED,
                        final_url=page.url,
                        evidence=("Verified from the post-click publisher PDF viewer",),
                    )
            except Exception as exc:
                if clicked_resource is not None and clicked_resource.local_path:
                    clicked_resource.local_path.unlink(missing_ok=True)
                file_attempts.append(
                    BrowserFileAttempt(
                        candidate=source,
                        source_page_url=_safe_http_page_url(
                            getattr(page, "url", None),
                            _navigation_referrer,
                            source.url,
                        ),
                        method="embedded_browser_fetch",
                        error=type(exc).__name__,
                    )
                )

        # Read context-captured PDF bytes before popup processing closes any
        # newly opened page. Real Chromium may invalidate Response.body() after
        # the owning popup is closed even though the response event was observed.
        sync_session_events()
        for response in pending_browser_responses():
            attempt = _browser_response_to_file_attempt(
                response,
                parent=source,
                source_page_url=_safe_http_page_url(
                    getattr(page, "url", None),
                    getattr(response, "url", None),
                    _navigation_referrer,
                    source.url,
                ),
                output_dir=output_dir,
                expected_title=expected_title,
                config=config,
            )
            file_attempts.append(attempt)
            if (
                attempt.result is not None
                and attempt.result.status == AcquisitionStatus.VERIFIED
            ):
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=page.url,
                    evidence=("PDF control yielded live browser response bytes",),
                )

        (
            popup_candidates,
            popup_challenges,
            popup_interaction_used,
        ) = _observe_pdf_popups(
            context,
            original_page=page,
            existing_page_ids=existing_page_ids,
            source=source,
            expected_title=expected_title,
            config=config,
            return_host=challenge_return_host,
            completion_check=check_verified_delivery,
        )
        for report in popup_challenges:
            _append_report(challenge_history, report)
        interaction_used = interaction_used or popup_interaction_used
        if verified_during_wait is not None:
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=_verified_wait_final_url(),
                evidence=("Verified target PDF delivered during popup interaction",),
            )
        sync_session_events()
        popup_pages = [
            popup
            for popup in context.pages
            if id(popup) not in existing_page_ids and popup is not page
        ][:4]
        response_verified: AcquisitionResult | None = None
        try:
            # Challenge-cleared PDF responses may arrive while popup processing
            # is in progress. Consume their bodies while the owning target is
            # still alive; closing first makes Playwright raise TargetClosedError.
            for response in pending_browser_responses():
                attempt = _browser_response_to_file_attempt(
                    response,
                    parent=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        getattr(response, "url", None),
                        _navigation_referrer,
                        source.url,
                    ),
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=config,
                )
                file_attempts.append(attempt)
                if (
                    attempt.result is not None
                    and attempt.result.status == AcquisitionStatus.VERIFIED
                ):
                    response_verified = attempt.result
                    break
            if response_verified is None:
                for popup in popup_pages:
                    if popup.is_closed():
                        continue
                    popup_report = _auth_wait_report(
                        popup,
                        _report_for_page(popup),
                        return_host=challenge_return_host,
                        authentication_started=any(
                            item.kind in _AUTH_KINDS for item in popup_challenges
                        ),
                    )
                    if popup_report.kind != ChallengeKind.NONE:
                        continue
                    saved = save_current_pdf_viewer(popup)
                    if saved is not None:
                        response_verified = saved.result
                        break
                    _trigger_pdf_viewer_same_origin_fetch(
                        popup,
                        max_bytes=config.max_bytes,
                        timeout=config.request_timeout,
                        allow_fake_ip=config.allow_fake_ip,
                    )
                if response_verified is None:
                    sync_session_events()
                    for response in pending_browser_responses():
                        attempt = _browser_response_to_file_attempt(
                            response,
                            parent=source,
                            source_page_url=_safe_http_page_url(
                                getattr(page, "url", None),
                                getattr(response, "url", None),
                                _navigation_referrer,
                                source.url,
                            ),
                            output_dir=output_dir,
                            expected_title=expected_title,
                            config=config,
                        )
                        file_attempts.append(attempt)
                        if (
                            attempt.result is not None
                            and attempt.result.status == AcquisitionStatus.VERIFIED
                        ):
                            response_verified = attempt.result
                            break
        finally:
            for popup in popup_pages:
                try:
                    if (
                        not popup.is_closed()
                        and _auth_wait_report(
                            popup,
                            _report_for_page(popup),
                            return_host=challenge_return_host,
                            authentication_started=any(
                                item.kind in _AUTH_KINDS for item in popup_challenges
                            ),
                        ).kind
                        == ChallengeKind.NONE
                    ):
                        popup.close()
                except Exception:
                    pass

        if response_verified is not None:
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=page.url,
                evidence=("PDF popup delivered a verified file before closing",),
            )

        for popup in popup_pages:
            if popup.is_closed():
                continue
            popup_report = _auth_wait_report(
                popup,
                _report_for_page(popup),
                return_host=challenge_return_host,
                authentication_started=any(
                    item.kind in _AUTH_KINDS for item in popup_challenges
                ),
            )
            if popup_report.kind != ChallengeKind.NONE:
                _append_report(challenge_history, popup_report)
                return finish_route(
                    _status_from_challenge(popup_report),
                    final_url=popup.url,
                    evidence=popup_report.evidence,
                )

        final, observed, used = _resolve_page_challenge(
            page,
            config=config,
            completion_check=check_verified_delivery,
            return_host=challenge_return_host,
            **(
                {"allow_authentication": False}
                if (
                    _is_repository_route(source, page)
                    or _is_open_index_route(source, page)
                    or _is_open_resolver_page(page)
                )
                else {}
            ),
        )
        for report in observed:
            _append_report(challenge_history, report)
        interaction_used = interaction_used or used
        if verified_during_wait is not None:
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=_verified_wait_final_url(),
                evidence=(
                    "Verified target PDF delivered during PDF-control interaction",
                ),
            )
        if (
            _BROWSER_ERROR_DOCUMENT in final.evidence
            and not new_blocked_urls()
            and process_pending_downloads() is not None
        ):
            return finish_route(
                BrowserAttemptStatus.VERIFIED,
                final_url=page.url,
                evidence=(
                    *final.evidence,
                    "Verified file delivered by the PDF control",
                ),
            )
        if final.kind == ChallengeKind.NONE:
            saved = save_current_pdf_viewer()
            if saved is not None:
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=page.url,
                    evidence=(
                        "Saved the native PDF viewer opened by the article control",
                    ),
                )
            if failed_native_candidate is not None and not _browser_native_only:
                return recover_pdf_endpoint(failed_native_candidate)
            for response in pending_browser_responses():
                attempt = _browser_response_to_file_attempt(
                    response,
                    parent=source,
                    source_page_url=_safe_http_page_url(
                        getattr(page, "url", None),
                        getattr(response, "url", None),
                        _navigation_referrer,
                        source.url,
                    ),
                    output_dir=output_dir,
                    expected_title=expected_title,
                    config=config,
                )
                file_attempts.append(attempt)
                if (
                    attempt.result is not None
                    and attempt.result.status == AcquisitionStatus.VERIFIED
                ):
                    return finish_route(
                        BrowserAttemptStatus.VERIFIED,
                        final_url=page.url,
                        evidence=("PDF control produced a verified browser response",),
                    )

            verified_download = process_pending_downloads()
            if verified_download is not None:
                return finish_route(
                    BrowserAttemptStatus.VERIFIED,
                    final_url=page.url,
                    evidence=("Explicit article-PDF browser control produced a file",),
                )

            post_click: list[FullTextCandidate] = list(popup_candidates)
            for url in network_pdf_urls:
                try:
                    post_click.append(
                        _candidate_for_url(
                            source, url, allow_fake_ip=config.allow_fake_ip
                        )
                    )
                except ValueError:
                    continue
            # Preserve the controls-first order without discarding an observed
            # PDF candidate if the visible UI failed to deliver it.
            fallback = [*post_click, *candidates] if prefer_controls else post_click
            requested = request_pdf_candidates(
                fallback,
                evidence=("PDF control fallback yielded a verified file",),
            )
            if requested is not None:
                return requested
        else:
            return finish_route(
                _status_from_challenge(final),
                final_url=page.url,
                evidence=final.evidence,
            )

    if prefer_controls:
        requested = request_pdf_candidates(
            candidates, evidence=("Observed PDF candidate followed visible controls",)
        )
        if requested is not None:
            return requested

    # Activate a remembered entry on a post-click viewer before leaving it.
    if _ieee_selected_institution_available(page):
        handoff_result = run_institution_handoff_and_retry(allow_manual_takeover=False)
        if handoff_result is not None:
            return handoff_result

    # A DOI resolver can be blocked before v0.5 records its final publisher
    # URL. Once the real browser reaches that page, promote the documented
    # publisher PDF route and navigate it in the same authenticated context.
    runtime_pdf = (
        _runtime_publisher_pdf_candidate(source, page.url, allow_fake_ip=True)
        if config.allow_fake_ip
        else _runtime_publisher_pdf_candidate(source, page.url)
    )
    if (
        _allow_runtime_pdf_handoff
        and runtime_pdf is not None
        and runtime_pdf.url.split("#", 1)[0] != source.url.split("#", 1)[0]
    ):
        runtime_attempt = attempt_browser_route(
            context,
            page,
            source=runtime_pdf,
            output_dir=output_dir,
            expected_title=expected_title,
            config=config,
            session_blocked_urls=session_blocked_urls,
            session_pdf_responses=session_pdf_responses,
            session_downloads=session_downloads,
            _allow_access_handoff=_allow_access_handoff,
            _allow_runtime_pdf_handoff=False,
            _navigate_source=True,
            _browser_native_only=_browser_native_only,
            _navigation_referrer=_safe_http_page_url(
                getattr(page, "url", None),
                _navigation_referrer,
                source.url,
            ),
        )
        merged_history = list(challenge_history)
        for report in runtime_attempt.challenge_history:
            _append_report(merged_history, report)
        merged_file_attempts = [*file_attempts, *runtime_attempt.file_attempts]
        return replace(
            runtime_attempt,
            source_candidate=source,
            challenge_history=tuple(merged_history),
            file_attempts=tuple(merged_file_attempts),
            candidates_considered=len(merged_file_attempts),
            interaction_used=interaction_used or runtime_attempt.interaction_used,
            evidence=(
                "Promoted publisher PDF route after live DOI resolution",
                *runtime_attempt.evidence,
            ),
            elapsed_seconds=time.perf_counter() - started_at,
        )

    if (
        _allow_runtime_pdf_handoff
        and final_report.kind == ChallengeKind.NONE
        and not candidates
        and not clicked
        and not network_pdf_urls
    ):
        landing_candidate = _find_fulltext_landing_candidate(
            page,
            source=source,
            allow_fake_ip=config.allow_fake_ip,
        )
        if landing_candidate is not None:
            is_origin_index = _is_open_index_route(source, page)
            landing_attempt = attempt_browser_route(
                context,
                page,
                source=landing_candidate,
                output_dir=output_dir,
                expected_title=expected_title,
                config=config,
                session_blocked_urls=session_blocked_urls,
                session_pdf_responses=session_pdf_responses,
                session_downloads=session_downloads,
                _allow_access_handoff=_allow_access_handoff and not is_origin_index,
                _allow_runtime_pdf_handoff=False,
                _allow_manual_takeover=_allow_manual_takeover and not is_origin_index,
                _navigate_source=True,
                _browser_native_only=_browser_native_only,
                _navigation_referrer=_safe_http_page_url(
                    getattr(page, "url", None),
                    _navigation_referrer,
                    source.url,
                ),
            )
            merged_history = list(challenge_history)
            for report in landing_attempt.challenge_history:
                _append_report(merged_history, report)
            merged_file_attempts = [*file_attempts, *landing_attempt.file_attempts]
            return replace(
                landing_attempt,
                source_candidate=source,
                challenge_history=tuple(merged_history),
                file_attempts=tuple(merged_file_attempts),
                candidates_considered=len(merged_file_attempts),
                interaction_used=interaction_used or landing_attempt.interaction_used,
                evidence=(
                    "Followed visible full-text landing link",
                    *landing_attempt.evidence,
                ),
                elapsed_seconds=time.perf_counter() - started_at,
            )

    unique_doi_confirmed = bool(
        getattr(identity, "doi_match", False)
        and len(getattr(identity, "metadata_dois", ())) == 1
    )
    has_direct_routes = bool(candidates or network_pdf_urls)
    delivery_auth_blocked = bool(
        nav_status in {401, 403}
        or any(attempt.error == "ACCESS_RESTRICTED_403" for attempt in file_attempts)
        or any(c.kind in _AUTH_KINDS for c in challenge_history)
    )
    if not (
        unique_doi_confirmed
        and has_direct_routes
        and final_report.kind == ChallengeKind.NONE
        and not delivery_auth_blocked
    ):
        handoff_result = run_institution_handoff_and_retry(
            allow_manual_takeover=_allow_manual_takeover
        )
        if handoff_result is not None:
            return handoff_result

    any_retrieved = any(
        attempt.result is not None
        and attempt.result.status != AcquisitionStatus.INVALID_PDF
        for attempt in file_attempts
    )
    if not any_retrieved:
        if (
            nav_status == 403
            or any(
                attempt.error == "ACCESS_RESTRICTED_403" for attempt in file_attempts
            )
            or any(
                c.kind == ChallengeKind.ACCESS_DENIED
                and "ACCESS_RESTRICTED_403" in c.evidence
                for c in challenge_history
            )
        ):
            return finish_route(
                BrowserAttemptStatus.ACCESS_DENIED,
                final_url=page.url,
                evidence=(*identity.evidence, "HTTP 403 access restricted"),
                error="ACCESS_RESTRICTED_403",
            )
        if file_attempts and all(
            attempt.error == "HTTP_NOT_FOUND_404" for attempt in file_attempts
        ):
            return finish_route(
                BrowserAttemptStatus.NOT_FOUND,
                final_url=page.url,
                evidence=(*identity.evidence, "HTTP 404 not found"),
                error="HTTP_NOT_FOUND_404",
            )
    any_file_work = bool(file_attempts)
    status = (
        BrowserAttemptStatus.RETRIEVED_UNVERIFIED
        if any_retrieved
        else BrowserAttemptStatus.RETRIEVAL_FAILED
        if any_file_work
        else BrowserAttemptStatus.NO_FILE_CANDIDATES
    )
    final_evidence = (
        (*identity.evidence, "UNIQUE_DOI_CONFIRMED")
        if (unique_doi_confirmed and has_direct_routes)
        else identity.evidence
    )
    return finish_route(
        status,
        final_url=page.url,
        evidence=final_evidence,
    )
