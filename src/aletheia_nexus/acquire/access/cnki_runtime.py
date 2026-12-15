"""Bounded CNKI waits and event capture in a caller-owned browser context."""

import logging
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from aletheia_nexus.acquire.access.browser_engine.downloads import (
    CdpDownloadCapture,
    LocalBrowserDownload,
    create_download_capture,
)
from aletheia_nexus.acquire.access.browser_engine.observation import (
    bounded_read,
    frame_visible,
)
from aletheia_nexus.acquire.access.challenge import classify_access_challenge
from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.acquire.access.security import redact_url_for_record

_LOGGER = logging.getLogger(__name__)
CNKI_RATE_LIMITED = "CNKI_RATE_LIMITED"
_READ_TIMEOUT = 0.5
_CONTROL_SCAN_TIMEOUT = 2.0


def cnki_rate_limit_report(
    text: str, *, status: int | None = None
) -> ChallengeReport | None:
    """Recognize an explicit throttling response without inferring a safe rate."""
    normalized = "".join(text.casefold().split())
    if status == 429 or any(
        marker in normalized
        for marker in (
            "操作太过频繁",
            "操作过于频繁",
            "访问太过频繁",
            "访问过于频繁",
            "下载过于频繁",
            "过于频繁，请休息一会儿",
            "您的ip已被系统禁止",
            "ip已被禁止下载",
            "toomanyrequests",
        )
    ):
        return ChallengeReport(
            kind=ChallengeKind.ACCESS_DENIED, evidence=(CNKI_RATE_LIMITED,)
        )
    return None


class CNKIStageTimeout(TimeoutError):
    """A named automation stage exhausted its bounded wait."""


class CNKITargetClosed(RuntimeError):
    """The active page/context closed before acquisition completed."""


class CNKIFileError(ValueError):
    """A file-policy failure with a provider-authored, credential-free message."""


class CNKIInteractionRequired(RuntimeError):
    def __init__(self, page, report: ChallengeReport):
        self.page = page
        self.report = report
        super().__init__(report.kind.value)


_CAPTCHA_SELECTORS = (
    ".geetest_slider_button",
    ".geetest_panel",
    ".yidun_slider",
    ".verifybox",
    "iframe[src*='geetest']",
    "iframe[src*='captcha']",
    "iframe[title*='验证']",
)


def first_visible(surface, selectors):
    deadline = time.monotonic() + _CONTROL_SCAN_TIMEOUT
    for selector in selectors:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            locator = surface.locator(selector)
            count = bounded_read(
                locator, "count", timeout=min(_READ_TIMEOUT, remaining)
            )
            for index in range(min(count, 30)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                item = locator.nth(index)
                if bounded_read(
                    item, "is_visible", timeout=min(_READ_TIMEOUT, remaining)
                ):
                    return item
        except Exception:
            continue
    return None


def captcha_visible(page) -> bool:
    try:
        current = urlsplit(str(page.url or ""))
        if (
            current.hostname == "kns.cnki.net"
            and current.path.casefold().startswith("/verify/")
        ) or "captchatype=" in current.query.casefold():
            return True
    except (AttributeError, ValueError):
        pass
    if first_visible(page, _CAPTCHA_SELECTORS) is not None:
        return True
    for frame in getattr(page, "frames", ()):
        if frame is getattr(page, "main_frame", None):
            continue
        # Hidden preloaded CAPTCHA frames must not stop a normal article page.
        try:
            if (
                frame_visible(frame, timeout=_READ_TIMEOUT)
                and first_visible(frame, _CAPTCHA_SELECTORS) is not None
            ):
                return True
        except Exception:
            continue
    return False


def challenge_for_page(page) -> ChallengeReport:
    if page.is_closed():
        raise CNKITargetClosed()
    try:
        text = page.locator("body").inner_text(timeout=500)[:100_000]
    except Exception:
        if page.is_closed():
            raise CNKITargetClosed() from None
        text = ""
    try:
        title = bounded_read(page, "title", timeout=_READ_TIMEOUT)
    except Exception:
        title = ""
    rate_limit = cnki_rate_limit_report(f"{title}\n{text}")
    if rate_limit is not None:
        return rate_limit
    if captcha_visible(page):
        return ChallengeReport(
            kind=ChallengeKind.CAPTCHA,
            evidence=("CNKI slider/CAPTCHA control is visible",),
        )
    report = classify_access_challenge(
        title=title, url=str(page.url or ""), visible_text=text
    )
    login_form = first_visible(
        page,
        ("input[type='password']", ".login-box input"),
    )
    if login_form is None:
        for frame in getattr(page, "frames", ()):
            if frame is getattr(page, "main_frame", None):
                continue
            try:
                if frame_visible(frame, timeout=_READ_TIMEOUT):
                    login_form = first_visible(frame, ("input[type='password']",))
                    if login_form is not None:
                        break
            except Exception:
                continue
    if report.kind == ChallengeKind.NONE and login_form is not None:
        return ChallengeReport(
            kind=ChallengeKind.AUTHENTICATION,
            evidence=("CNKI login form is visible",),
        )
    # CNKI's ordinary navigation advertises institutional login. Only treat
    # login as a gate when the actual form/dialog is visible or this IS a login
    # destination, rather than stopping at an article's persistent navbar.
    if report.kind in {ChallengeKind.AUTHENTICATION, ChallengeKind.SSO}:
        if login_form is None and first_visible(page, ("h1:has-text('自动登录')",)):
            # CNKI may be establishing IP authentication without asking for a
            # personal account. Wait for this transition; don't prompt login.
            return ChallengeReport(kind=ChallengeKind.NONE)
        login_form = login_form or first_visible(
            page,
            (
                "input[type='password']",
                "[role='dialog'] input[name*='user' i]",
                ".login-box input",
            ),
        )
        parts = urlsplit(str(page.url or ""))
        login_destination = any(
            term in parts.path.casefold() for term in ("/login", "/signin", "/sso")
        )
        if login_form is None and not login_destination:
            return ChallengeReport(kind=ChallengeKind.NONE)
    return report


def _resume_ready(page) -> bool:
    """Require rendered content after human verification, not just no widget."""
    content_control = first_visible(
        page, ("a#pdfDown", "a:has-text('PDF下载')", "#txt_SearchText", "#txt_search")
    )
    if (
        first_visible(page, ("h1:has-text('自动登录')",)) is not None
        and content_control is None
    ):
        return False
    if content_control is not None:
        return True
    try:
        return bool(
            bounded_read(
                page,
                "evaluate",
                "() => document.readyState !== 'loading' && "
                "Boolean(document.body && document.body.innerText.trim())",
                timeout=_READ_TIMEOUT,
            )
        )
    except Exception:
        return False


class CNKIGate:
    """Observe manual login/CAPTCHA completion; never fill or solve challenges."""

    def __init__(self, config: BrowserAccessConfig):
        self.config = config
        self.history: list[ChallengeReport] = []
        self.interaction_used = False
        # A PDF click is a side effect, even if no usable file is saved yet.
        self.download_started = False
        self.refresh_retry_used = False
        self.retry_evidence: list[str] = []

    def refresh_once(self, page, *, stage: str, can_refresh=None) -> bool:
        if not self.config.cnki_refresh_retry or self.refresh_retry_used:
            return False
        # A challenge is handled in-place, never repeatedly refreshed.
        if self.check(page):
            return False
        page.wait_for_timeout(1000)
        if self.check(page):
            return False
        if can_refresh is not None and not can_refresh():
            return False
        self.refresh_retry_used = True
        self.retry_evidence.append(f"CNKI refreshed once after {stage} failure")
        try:
            page.reload(
                wait_until="domcontentloaded",
                timeout=self.config.navigation_timeout * 1000,
            )
        except Exception as exc:
            if type(exc).__name__ != "TimeoutError":
                raise
        self.check(page)
        return True

    def _notify_interaction(self, event, report, page):
        if self.config.interaction_poll_callback is not None:
            try:
                url = redact_url_for_record(getattr(page, "url", "")) or ""
            except Exception:
                url = ""
            self.config.interaction_poll_callback(event, report, url)

    def check(self, page) -> bool:
        try:
            resumed = self._check(page)
        except CNKIInteractionRequired as exc:
            self._notify_interaction("resolved", exc.report, exc.page)
            raise
        except CNKITargetClosed:
            if self.interaction_used:
                self._notify_interaction(
                    "resolved",
                    ChallengeReport(
                        ChallengeKind.UNKNOWN,
                        ("CNKI target closed during interaction",),
                    ),
                    page,
                )
            raise
        if resumed:
            self._notify_interaction(
                "resolved",
                ChallengeReport(
                    ChallengeKind.NONE,
                    ("CNKI rendered state is ready after human interaction",),
                ),
                page,
            )
        return resumed

    def _check(self, page) -> bool:
        if page.is_closed():
            raise CNKITargetClosed()
        report = challenge_for_page(page)
        if report.kind == ChallengeKind.NONE:
            return False
        if not self.history or self.history[-1] != report:
            self.history.append(report)
        if report.kind in {ChallengeKind.ENTITLEMENT, ChallengeKind.ACCESS_DENIED}:
            raise CNKIInteractionRequired(page, report)
        try:
            resume_page = page.opener()
        except Exception:
            resume_page = None
        if self.config.interaction_callback is not None:
            self.config.interaction_callback(
                report, redact_url_for_record(page.url) or ""
            )
        elif not self.config.interactive:
            _LOGGER.warning(
                "CNKI requires manual %s; skipped in non-interactive mode.",
                report.kind.value,
            )
        else:
            _LOGGER.warning(
                "CNKI requires manual %s. Complete verification in the browser; "
                "acquisition will resume when the challenge clears.",
                report.kind.value,
            )
        if not self.config.interactive:
            raise CNKIInteractionRequired(page, report)
        self.interaction_used = True
        deadline = (
            None
            if self.config.wait_for_interaction
            else time.monotonic() + self.config.interaction_timeout
        )
        clear_polls = 0
        while True:
            self._notify_interaction("poll", report, page)
            target = page
            if page.is_closed():
                # SSO/CAPTCHA popups may close themselves after completion.
                # Only resume on a live, ready opener, never on an empty tab.
                if resume_page is None or resume_page.is_closed():
                    raise CNKIInteractionRequired(page, report)
                target = resume_page
            try:
                current = challenge_for_page(target)
            except CNKITargetClosed:
                # The popup can close during the DOM read, after is_closed()
                # above. Re-enter the same opener-resume path on the next poll.
                if (
                    target is page
                    and page.is_closed()
                    and resume_page is not None
                    and not resume_page.is_closed()
                ):
                    clear_polls = 0
                    continue
                raise CNKIInteractionRequired(target, report) from None
            ready = current.kind == ChallengeKind.NONE and _resume_ready(target)
            clear_polls = clear_polls + 1 if ready else 0
            if clear_polls >= 2:
                return True
            if current.kind != ChallengeKind.NONE and current != report:
                self.history.append(current)
                report = current
            if current.kind in {ChallengeKind.ENTITLEMENT, ChallengeKind.ACCESS_DENIED}:
                raise CNKIInteractionRequired(page, current)
            if deadline is not None and time.monotonic() >= deadline:
                raise CNKIInteractionRequired(page, report)
            try:
                target.wait_for_timeout(self.config.poll_interval * 1000)
            except Exception as exc:
                if target is page and page.is_closed() and resume_page is not None:
                    continue
                raise CNKIInteractionRequired(page, report) from exc

    def wait(
        self,
        page,
        predicate,
        *,
        stage: str,
        timeout: float | None = None,
        on_resume=None,
    ):
        """Poll rendered state, giving a cleared challenge a fresh stage budget."""

        budget = self.config.navigation_timeout if timeout is None else timeout
        deadline = time.monotonic() + budget
        while True:
            if self.check(page):
                if on_resume is not None:
                    on_resume()
                deadline = time.monotonic() + budget
            result = predicate()
            if result:
                return result
            if time.monotonic() >= deadline:
                raise CNKIStageTimeout(stage)
            page.wait_for_timeout(
                min(self.config.poll_interval, max(0.01, deadline - time.monotonic()))
                * 1000
            )

    def wait_ready(self, page, *, stage: str) -> None:
        """Allow IP redirects/form hydration before treating a page as ready."""
        clear_polls = 0

        def rendered_twice():
            nonlocal clear_polls
            clear_polls = clear_polls + 1 if _resume_ready(page) else 0
            return clear_polls >= 2

        self.wait(page, rendered_twice, stage=stage)


@dataclass(frozen=True)
class CapturedPDF:
    url: str
    body: bytes
    status: int
    content_type: str


class CNKIFileCapture:
    """Capture only the detail page and its descendants, including PDF popups."""

    def __init__(self, context, page, max_bytes: int, *, output_dir=None):
        self.context = context
        self.pages = [page]
        self.max_bytes = max_bytes
        self.downloads: list[object] = []
        self.responses: list[object] = []
        self._seen_responses: set[int] = set()
        self._pending_requests: set[int] = set()
        self._finished_requests: set[int] = set()
        self._failed_requests: set[int] = set()
        self.context_closed = False
        self._rate_limited_page = None
        self._seen_native_paths: set[object] = set()
        self._native = (
            create_download_capture(
                CdpDownloadCapture,
                context,
                output_dir,
                page=page,
                max_bytes=max_bytes,
                track_popups=True,
            )
            if output_dir is not None
            else None
        )
        # Attached default profiles can write an unclaimed attachment straight
        # to the user's Downloads. Do not click without pre-navigation capture.
        if getattr(context, "_an_cdp_endpoint", None) and not getattr(
            self._native, "popup_capture_ready", False
        ):
            if self._native is not None:
                self._native.close()
            raise CNKIFileError("CNKI isolated popup capture unavailable")
        self._subscriptions: list[tuple[object, str, object]] = []
        self._listen(page, "download", self._on_download)
        self._listen(context, "page", self._on_page)
        self._listen(context, "response", self._on_response)
        self._listen(context, "request", self._on_request)
        self._listen(context, "requestfinished", self._on_request_finished)
        self._listen(context, "requestfailed", self._on_request_failed)
        self._listen(context, "close", self._on_context_close)

    def _on_context_close(self, *_):
        self.context_closed = True

    def _on_request(self, request):
        try:
            owner = request.frame.page
            if owner not in self.pages:
                self._on_page(owner)
            if owner in self.pages and (
                request.is_navigation_request()
                or urlsplit(request.url).path.casefold().endswith(".pdf")
            ):
                # A transfer may be waiting for headers: do not refresh it just
                # because no response/download event has arrived yet.
                self._pending_requests.add(id(request))
        except Exception:
            pass

    def _on_request_finished(self, request):
        if id(request) in self._pending_requests:
            self._finished_requests.add(id(request))

    def _on_request_failed(self, request):
        if id(request) in self._pending_requests:
            self._failed_requests.add(id(request))

    def _listen(self, emitter, event, handler):
        emitter.on(event, handler)
        self._subscriptions.append((emitter, event, handler))

    def _on_download(self, download):
        self.downloads.append(download)

    def _on_page(self, page):
        try:
            if page not in self.pages and page.opener() in self.pages:
                self.pages.append(page)
                self._listen(page, "download", self._on_download)
        except Exception:
            pass

    def _on_response(self, response):
        try:
            owner = response.frame.page
            if owner not in self.pages:
                self._on_page(owner)
            if owner not in self.pages:
                return
            host = (urlsplit(response.url).hostname or "").casefold()
            if response.status == 429 and (
                host == "cnki.net" or host.endswith(".cnki.net")
            ):
                self._rate_limited_page = owner
                return
            content_type = response.headers.get("content-type", "").casefold()
            disposition = response.headers.get("content-disposition", "").casefold()
            path = urlsplit(response.url).path.casefold()
            if "caj" in disposition or path.endswith(".caj"):
                return
            if (
                "application/pdf" in content_type
                or ".pdf" in disposition
                or path.endswith(".pdf")
            ):
                self.responses.append(response)
                request = getattr(response, "request", None)
                if request is not None:
                    self._pending_requests.add(id(request))
        except Exception:
            pass

    def next_file(self):
        if self._rate_limited_page is not None:
            raise CNKIInteractionRequired(
                self._rate_limited_page,
                ChallengeReport(
                    kind=ChallengeKind.ACCESS_DENIED, evidence=(CNKI_RATE_LIMITED,)
                ),
            )
        if (
            self._native is not None
            and self._native.active
            and not getattr(self._native, "uses_browser_download_behavior", True)
        ):
            page = next((p for p in self.pages if not p.is_closed()), None)
            if page is not None:
                if self._native.started:
                    saved = self._native.wait(page, 0)
                    if saved is not None and saved[0] not in self._seen_native_paths:
                        path, url = saved
                        self._seen_native_paths.add(path)
                        matched_dl = next(
                            (d for d in self.downloads if d.url == url), None
                        )
                        if matched_dl is not None:
                            self.downloads.remove(matched_dl)
                        suggested_fn = (
                            getattr(matched_dl, "suggested_filename", "")
                            if matched_dl is not None
                            else ""
                        )
                        if not suggested_fn and callable(
                            getattr(self._native, "suggested_filename_for", None)
                        ):
                            suggested_fn = self._native.suggested_filename_for(path)
                        return LocalBrowserDownload(path, url, suggested_fn)
                wait_inline = getattr(self._native, "wait_inline_pdf", None)
                if callable(wait_inline):
                    inline_saved = wait_inline(page, 0)
                    if (
                        inline_saved is not None
                        and inline_saved[0] not in self._seen_native_paths
                    ):
                        path, url = inline_saved
                        self._seen_native_paths.add(path)
                        return LocalBrowserDownload(path, url, "")
        if self.downloads:
            uses_behavior = (
                self._native is not None
                and self._native.active
                and getattr(self._native, "uses_browser_download_behavior", True)
            )
            tracks_url = getattr(self._native, "tracks_url", None)
            tracked_downloads = (
                [
                    download
                    for download in self.downloads
                    if callable(tracks_url) and tracks_url(download.url)
                ]
                if (
                    self._native is not None
                    and self._native.active
                    and not uses_behavior
                )
                else []
            )
            if uses_behavior or tracked_downloads:
                # Browser-domain completion is authoritative after a generic
                # route has changed Chromium's download behavior, or when the
                # browser is attached over CDP. save_as can otherwise copy an
                # empty Playwright placeholder without raising an exception.
                page = next((p for p in self.pages if not p.is_closed()), None)
                candidates = self.downloads if uses_behavior else tracked_downloads
                for download in candidates:
                    saved = (
                        self._native.wait(page, 0, expected_url=download.url)
                        if page is not None
                        else None
                    )
                    if saved is not None and saved[1] == download.url:
                        path, url = saved
                        self.downloads.remove(download)
                        return LocalBrowserDownload(
                            path, url, getattr(download, "suggested_filename", "")
                        )
                # Unrelated popup downloads not intercepted by page-scoped Fetch
                # remain directly claimable via Playwright's download handle.
                if not uses_behavior:
                    untracked = next(
                        (d for d in self.downloads if d not in tracked_downloads),
                        None,
                    )
                    if untracked is not None:
                        self.downloads.remove(untracked)
                        return untracked
                # A canceled/incomplete native event must not suppress a complete
                # PDF response already received by the owned detail page.
            else:
                return self.downloads.pop(0)
        for response in self.responses:
            if id(response) in self._seen_responses:
                continue
            request = getattr(response, "request", None)
            if request is not None:
                if id(request) in self._failed_requests:
                    self._seen_responses.add(id(response))
                    continue
                if id(request) not in self._finished_requests:
                    # response fires at headers, not at transfer completion.
                    # Keep pumping the page (and watching manual gates) until
                    # the browser has received the body; body() may otherwise
                    # block the synchronous provider throughout the transfer.
                    continue
            try:
                length = response.headers.get("content-length")
                if length and int(length) > self.max_bytes:
                    raise CNKIFileError("CNKI PDF exceeds max_bytes")
                body = response.body()
                if len(body) > self.max_bytes:
                    raise CNKIFileError("CNKI PDF exceeds max_bytes")
                if response.status == 200 and body.lstrip().startswith(b"%PDF-"):
                    self._seen_responses.add(id(response))
                    return CapturedPDF(
                        url=response.url,
                        body=body,
                        status=response.status,
                        content_type=response.headers.get(
                            "content-type", "application/pdf"
                        ),
                    )
                self._seen_responses.add(id(response))
            except ValueError:
                raise
            except Exception:
                continue
        return None

    @property
    def transfer_pending(self):
        pending_downloads = bool(self.downloads)
        if self._native is not None and self._native.active:
            uses_behavior = getattr(
                self._native, "uses_browser_download_behavior", True
            )
            tracks_url = getattr(self._native, "tracks_url", None)
            if uses_behavior:
                pending_downloads = any(
                    self._native.pending_for(download.url)
                    for download in self.downloads
                )
            elif self._native.started:
                pending_downloads = any(
                    self._native.pending_for(download.url)
                    if (callable(tracks_url) and tracks_url(download.url))
                    else True
                    for download in self.downloads
                )
        return (
            pending_downloads
            or bool(
                self._native is not None
                and self._native.active
                and getattr(self._native, "in_progress", False)
            )
            or bool(
                self._pending_requests - self._finished_requests - self._failed_requests
            )
            or any(
                id(response) not in self._seen_responses
                and id(getattr(response, "request", None)) not in self._failed_requests
                for response in self.responses
            )
        )

    def close(self, *, preserve=None):
        if self._native is not None:
            self._native.close()
        protected = []
        ancestor = preserve
        while ancestor is not None and ancestor not in protected:
            protected.append(ancestor)
            try:
                ancestor = ancestor.opener()
            except Exception:
                break
        for emitter, event, handler in reversed(self._subscriptions):
            try:
                emitter.remove_listener(event, handler)
            except Exception:
                pass
        for popup in self.pages[1:]:
            try:
                if popup not in protected and not popup.is_closed():
                    popup.close()
            except Exception:
                pass
