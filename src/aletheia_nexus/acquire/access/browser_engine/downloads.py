"""Capture native Chromium downloads independently of publisher semantics."""

from __future__ import annotations

import base64
import hashlib
import inspect
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .observation import bounded_read


class EmptyBrowserDownload(ValueError):
    """The transport exposed an empty placeholder, not a downloaded document."""


def stage_completed_download(source, output_dir, *, max_bytes):
    """Copy and hash a completed owned transfer in one bounded-memory pass."""
    from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError

    source, directory = Path(source), Path(output_dir)
    expected = source.stat().st_size
    if expected > max_bytes:
        raise AcquisitionTooLargeError("Browser download exceeds max_bytes")
    if not expected:
        raise EmptyBrowserDownload("Browser download contained zero bytes")
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".an-browser-download-{uuid4().hex}.part"
    size, digest = 0, hashlib.sha256()
    try:
        with source.open("rb") as incoming, temporary.open("xb") as outgoing:
            for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                size += len(chunk)
                if size > max_bytes:
                    raise AcquisitionTooLargeError("Browser download exceeds max_bytes")
                digest.update(chunk)
                outgoing.write(chunk)
        if size != expected:
            raise ValueError("native_download_changed_while_staging")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary, size, digest.hexdigest()


def save_browser_download(download, destination: Path) -> None:
    """Copy a completed transfer; never send a zero-byte placeholder to identity QA."""
    save_as = getattr(download, "save_as", None)
    if callable(save_as):
        save_as(str(destination))
    else:
        shutil.copyfile(Path(download.path()), destination)
    if destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise EmptyBrowserDownload("Browser download contained zero bytes")


@dataclass
class _NativeTransfer:
    url: str
    state: str = "inProgress"
    path: Path | None = None
    frame_id: str | None = None


@dataclass
class _InlinePdfCapture:
    url: str
    path: Path
    size_bytes: int
    sha256: str
    frame_id: str | None = None


class LocalBrowserDownload:
    def __init__(self, path: Path, url: str, suggested_filename: str = "") -> None:
        self._path = path
        self.url = url
        self.suggested_filename = suggested_filename

    def path(self) -> str:
        return str(self._path)

    def save_as(self, path: str | Path) -> None:
        shutil.copyfile(self._path, path)


_INLINE_RENDERABLE_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "text/csv",
        "text/tab-separated-values",
        "text/xml",
        "application/xml",
        "application/json",
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
        "image/svg+xml",
        "image/bmp",
        "image/x-icon",
        "video/mp4",
        "video/webm",
        "video/ogg",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/webm",
        "text/x-python",
    }
)
_BINARY_DOWNLOAD_MIME_PREFIXES = (
    "application/octet-stream",
    "binary/octet-stream",
    "application/force-download",
    "application/x-download",
    "application/download",
    "application/zip",
    "application/x-zip",
    "application/x-rar",
    "application/vnd.rar",
    "application/x-7z",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/msword",
    "application/vnd.ms-",
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.oasis.opendocument.",
    "application/rtf",
    "text/rtf",
    "image/tiff",
    "video/quicktime",
    "video/mpeg",
)
_DISPOSITION_ATTACHMENT_RE = re.compile(r"(?:^|[;\s])attachment(?:\s*;|$)")
_DISPOSITION_FILENAME_RE = re.compile(r"(?:^|[;\s])filename\*?=", re.IGNORECASE)


def _response_header_map(event: dict) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in event.get("responseHeaders") or ():
        name = item.get("name")
        value = item.get("value")
        if isinstance(name, str) and value is not None:
            headers[name.casefold()] = str(value)
    return headers


def _is_attachment_download_response(event: dict) -> bool:
    """Return True only when Chromium would trigger a native file download."""
    status = int(event.get("responseStatusCode") or 0)
    if status < 200 or status >= 300:
        return False
    resource_type = str(event.get("resourceType") or "")
    if resource_type not in ("", "Document", "Other"):
        return False

    headers = _response_header_map(event)
    disposition = headers.get("content-disposition", "").casefold()
    disp_type = disposition.split(";", 1)[0].strip()
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().casefold()

    if disp_type == "attachment" or _DISPOSITION_ATTACHMENT_RE.search(disposition):
        return True
    if disp_type == "inline":
        if content_type in _INLINE_RENDERABLE_MIME_TYPES:
            return False
        if content_type.startswith(_BINARY_DOWNLOAD_MIME_PREFIXES):
            return True
        return False
    if content_type in _INLINE_RENDERABLE_MIME_TYPES:
        return False
    if content_type.startswith(_BINARY_DOWNLOAD_MIME_PREFIXES):
        return True
    if _DISPOSITION_FILENAME_RE.search(disposition) and content_type not in (
        "text/html",
        "application/xhtml+xml",
        "application/pdf",
    ):
        return True
    return False


def _is_inline_pdf_response(event: dict) -> bool:
    """Return True for an inline application/pdf response (not an attachment)."""
    status = int(event.get("responseStatusCode") or 0)
    if status < 200 or status >= 300:
        return False
    resource_type = str(event.get("resourceType") or "")
    if resource_type not in ("", "Document", "Other", "SubFrame"):
        return False
    if _is_attachment_download_response(event):
        return False
    headers = _response_header_map(event)
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().casefold()
    return content_type in {"application/pdf", "application/x-pdf"}


def capture_inline_pdf_from_network(
    cdp_session,
    request_id: str,
    url: str,
    output_dir: str | Path,
    *,
    max_bytes: int,
    declared_bytes: int | None = None,
) -> tuple[Path, Path, str, str] | None:
    """Capture an already-received inline PDF on one owned page via Network.getResponseBody."""
    if not request_id or cdp_session is None:
        return None
    if declared_bytes is not None and declared_bytes > max_bytes:
        raise ValueError("Inline PDF response exceeds max_bytes")
    payload = cdp_session.send("Network.getResponseBody", {"requestId": request_id})
    if not isinstance(payload, dict):
        return None
    data = payload.get("body")
    if not isinstance(data, str) or not data:
        return None
    raw = (
        base64.b64decode(data, validate=True)
        if payload.get("base64Encoded")
        else data.encode("utf-8")
    )
    if not raw or len(raw) > max_bytes:
        if len(raw) > max_bytes:
            raise ValueError("Inline PDF response exceeds max_bytes")
        return None
    if b"%PDF-" not in raw[:1024]:
        return None
    digest = hashlib.sha256(raw).hexdigest()
    staging_dir = Path(output_dir) / "_browser-downloads" / uuid4().hex
    staging_dir.mkdir(parents=True, exist_ok=True)
    dest = staging_dir / f"inline-{uuid4().hex}.pdf"
    try:
        dest.write_bytes(raw)
    except BaseException:
        dest.unlink(missing_ok=True)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return dest, staging_dir, url, digest


class _LocalObserverSession:
    """Minimal listener registry when no browser CDP observer is present."""

    def __init__(self, listeners: dict[str, list]) -> None:
        self._listeners = listeners
        self.detached = False

    def on(self, event: str, callback) -> None:
        self._listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event: str, callback) -> None:
        callbacks = self._listeners.get(event)
        if callbacks and callback in callbacks:
            callbacks.remove(callback)

    def send(self, method: str, params: dict | None = None):
        return {}

    def detach(self) -> None:
        self.detached = True


class _ObserverSessionProxy:
    """Forward Target.* commands to browser CDP while emitting local download events."""

    def __init__(self, raw_session, listeners: dict[str, list]) -> None:
        self._raw = raw_session
        self._listeners = listeners

    def on(self, event: str, callback) -> None:
        if event in {"Browser.downloadWillBegin", "Browser.downloadProgress"}:
            self._listeners.setdefault(event, []).append(callback)
            return
        self._raw.on(event, callback)

    def remove_listener(self, event: str, callback) -> None:
        if event in {"Browser.downloadWillBegin", "Browser.downloadProgress"}:
            callbacks = self._listeners.get(event)
            if callbacks and callback in callbacks:
                callbacks.remove(callback)
            return
        remove = getattr(self._raw, "remove_listener", None)
        if callable(remove):
            remove(event, callback)

    def send(self, method: str, params: dict | None = None):
        return self._raw.send(method, params)

    def detach(self) -> None:
        self._raw.detach()

    def __getattr__(self, name: str):
        return getattr(self._raw, name)


def create_download_capture(
    capture_cls,
    context,
    output_dir: str | Path,
    *,
    page=None,
    max_bytes: int | None = None,
    timeout: float | None = None,
):
    """Instantiate CdpDownloadCapture or a 2-arg test mock/subclass safely."""
    kwargs: dict[str, object] = {}
    try:
        params = inspect.signature(capture_cls).parameters
        has_var_kw = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        if has_var_kw or "page" in params:
            kwargs["page"] = page
        if has_var_kw or "max_bytes" in params:
            kwargs["max_bytes"] = max_bytes
        if has_var_kw or "timeout" in params:
            kwargs["timeout"] = timeout
    except (TypeError, ValueError):
        pass
    return capture_cls(context, output_dir, **kwargs)


def _supports_playwright_page_downloads(context, *, is_incognito: bool = False) -> bool:
    """Return True when Playwright owns this context's download behavior cleanly.

    Isolated contexts (incognito ``browser.new_context(accept_downloads=True)``)
    and Playwright-launched persistent contexts already route native PDF viewer
    saves through ``page.on("download")`` without calling ``Browser.setDownloadBehavior``.
    Preexisting default contexts attached over ``connect_over_cdp`` must NOT be
    treated as native-save-ready because clicking Save cannot be captured without
    mutating the shared browser's download directory.
    """
    impl = getattr(context, "_impl_obj", None)
    if impl is None:
        return False
    opts = getattr(impl, "_options", None)
    if not isinstance(opts, dict):
        return False
    if opts.get("acceptDownloads") == "deny":
        return False
    if is_incognito:
        return True
    browser_impl = getattr(impl, "_browser", None)
    browser_opts = getattr(browser_impl, "_options", None)
    return bool(browser_opts) or "selectorEngines" in opts


class CdpDownloadCapture:
    """Capture native Chromium downloads without corrupting shared context settings.

    On non-Playwright unit-test stubs, retains the ``Browser.setDownloadBehavior``
    flow. On real Playwright contexts (including external CDP shared contexts and
    ``accept_downloads=True`` contexts), never sends ``Browser.setDownloadBehavior``;
    instead, when ``page`` is provided, intercepts attachment downloads on that
    single page via CDP ``Fetch(Response)`` and fails the redundant native write
    so preexisting download directories remain intact.
    """

    def __init__(
        self,
        context,
        output_dir: str | Path,
        *,
        page=None,
        max_bytes: int | None = None,
        timeout: float | None = None,
    ) -> None:
        self._session = None
        self._fetch_session = None
        self._staging_dir: Path | None = None
        self._transfers: dict[str, _NativeTransfer] = {}
        self._context_params: dict[str, str] = {}
        self._uses_browser_download_behavior = False
        self._supports_native_viewer_save = False
        self._page = page
        self._max_bytes = max_bytes
        self._timeout = float(timeout) if timeout is not None and timeout > 0 else None
        self._too_large_guids: set[str] = set()
        self._timed_out_guids: set[str] = set()
        self._stream_unavailable_guids: set[str] = set()
        self._inline_pdf_captures: dict[str, _InlinePdfCapture] = {}
        self._listeners: dict[str, list] = {}
        self._owned_frame_id: str | None = None
        self._pending_page_downloads: list[object] = []
        self._page_download_handler = None
        self._fetch_paused_handler = None

        is_real_playwright = getattr(context, "_impl_obj", None) is not None
        if is_real_playwright:
            if page is None or not hasattr(context, "new_cdp_session"):
                return
            staging_dir = Path(output_dir) / "_browser-downloads" / uuid4().hex
            fetch_session = None
            raw_observer = None
            try:
                staging_dir.mkdir(parents=True, exist_ok=False)
                fetch_session = context.new_cdp_session(page)
                try:
                    tree = fetch_session.send("Page.getFrameTree")
                    frame_id = tree.get("frameTree", {}).get("frame", {}).get("id")
                    if isinstance(frame_id, str) and frame_id:
                        self._owned_frame_id = frame_id
                except Exception:
                    pass
                self._staging_dir = staging_dir
                self._fetch_session = fetch_session
                self._fetch_paused_handler = self._on_fetch_paused
                fetch_session.on("Fetch.requestPaused", self._fetch_paused_handler)
                fetch_session.send(
                    "Fetch.enable",
                    {"patterns": [{"urlPattern": "*", "requestStage": "Response"}]},
                )
            except Exception:
                self._fetch_session = None
                self._staging_dir = None
                if fetch_session is not None:
                    try:
                        fetch_session.detach()
                    except Exception:
                        pass
                shutil.rmtree(staging_dir, ignore_errors=True)
                return

            browser = getattr(context, "browser", None)
            if browser is not None and hasattr(browser, "new_browser_cdp_session"):
                try:
                    raw_observer = browser.new_browser_cdp_session()
                except Exception:
                    raw_observer = None
            is_incognito = False
            if raw_observer is not None:
                try:
                    ctx_ids = raw_observer.send("Target.getBrowserContexts").get(
                        "browserContextIds", ()
                    )
                    if ctx_ids:
                        target_info = fetch_session.send("Target.getTargetInfo").get(
                            "targetInfo", {}
                        )
                        context_id = target_info.get("browserContextId")
                        is_incognito = bool(context_id and context_id in ctx_ids)
                except Exception:
                    is_incognito = False
            self._session = (
                _ObserverSessionProxy(raw_observer, self._listeners)
                if raw_observer is not None
                else _LocalObserverSession(self._listeners)
            )
            if hasattr(page, "on"):
                try:
                    self._page_download_handler = self._on_page_download
                    page.on("download", self._page_download_handler)
                except Exception:
                    self._page_download_handler = None
            self._supports_native_viewer_save = bool(
                self._page_download_handler is not None
                and _supports_playwright_page_downloads(
                    context, is_incognito=is_incognito
                )
            )
            return

        browser = getattr(context, "browser", None)
        if browser is None or not hasattr(browser, "new_browser_cdp_session"):
            return

        staging_dir = Path(output_dir) / "_browser-downloads" / uuid4().hex
        session = None
        try:
            session = browser.new_browser_cdp_session()
            pages = list(getattr(context, "pages", ()))
            if pages and hasattr(context, "new_cdp_session"):
                contexts = session.send("Target.getBrowserContexts")
                # Omitted browserContextId means the *default* context, not
                # whichever incognito context owns this page. Otherwise the
                # completed file can remain in Playwright's separate directory.
                if contexts.get("browserContextIds"):
                    target_session = context.new_cdp_session(pages[0])
                    try:
                        target = target_session.send("Target.getTargetInfo")
                    finally:
                        target_session.detach()
                    context_id = target.get("targetInfo", {}).get("browserContextId")
                    if context_id in contexts["browserContextIds"]:
                        self._context_params["browserContextId"] = context_id
            staging_dir.mkdir(parents=True, exist_ok=False)
            session.on("Browser.downloadWillBegin", self._on_begin)
            session.on("Browser.downloadProgress", self._on_progress)
            session.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allowAndName",
                    "downloadPath": str(staging_dir.resolve()),
                    "eventsEnabled": True,
                    **self._context_params,
                },
            )
        except Exception:
            try:
                session.detach()
            except Exception:
                pass
            shutil.rmtree(staging_dir, ignore_errors=True)
            return

        self._session = session
        self._staging_dir = staging_dir
        self._uses_browser_download_behavior = True
        self._supports_native_viewer_save = True

    @property
    def active(self) -> bool:
        return self._session is not None or self._fetch_session is not None

    @property
    def uses_browser_download_behavior(self) -> bool:
        return bool(getattr(self, "_uses_browser_download_behavior", False))

    @property
    def supports_native_viewer_save(self) -> bool:
        return bool(
            getattr(
                self,
                "_supports_native_viewer_save",
                self.uses_browser_download_behavior,
            )
        )

    def poll(self) -> None:
        """Drain pending Playwright page downloads into transfers/events."""
        self._drain_page_downloads()

    def tracks_url(self, url: str) -> bool:
        """Return True when this capture has observed a transfer for ``url``."""
        self._drain_page_downloads()
        return any(transfer.url == url for transfer in self._transfers.values())

    @property
    def too_large_detected(self) -> bool:
        return bool(getattr(self, "_too_large_guids", set()))

    @property
    def session(self):
        return self._session

    @property
    def staging_dir(self) -> Path | None:
        return self._staging_dir

    @property
    def started(self) -> bool:
        return bool(self._transfers)

    @property
    def cancelled_url(self) -> str | None:
        """Return only an unambiguous URL whose observed transfers all failed."""
        if not self._transfers or any(
            transfer.state != "canceled" for transfer in self._transfers.values()
        ):
            return None
        urls = {transfer.url for transfer in self._transfers.values() if transfer.url}
        return next(iter(urls)) if len(urls) == 1 else None

    def _emit_listener_event(self, event_name: str, payload: dict) -> None:
        for callback in list(self._listeners.get(event_name, ())):
            try:
                callback(payload)
            except Exception:
                pass

    def _on_page_download(self, download) -> None:
        self._pending_page_downloads.append(download)

    @staticmethod
    def _cdp_send(
        session,
        method: str,
        params: dict | None = None,
        *,
        timeout: float | None = None,
    ):
        send = session.send
        is_unpatched_playwright = (
            timeout is not None
            and getattr(session, "_impl_obj", None) is not None
            and getattr(send, "__func__", None) is getattr(type(session), "send", None)
        )
        if is_unpatched_playwright:
            if params is None:
                return bounded_read(
                    session, "send", method, timeout=max(0.001, timeout)
                )
            return bounded_read(
                session, "send", method, params, timeout=max(0.001, timeout)
            )
        if params is None:
            return send(method)
        return send(method, params)

    def _on_fetch_paused(self, event: dict) -> None:
        session = self._fetch_session
        if session is None:
            return
        request_id = event.get("requestId")
        if not request_id:
            return
        if not _is_attachment_download_response(event):
            if not self._supports_native_viewer_save and _is_inline_pdf_response(event):
                self._capture_inline_pdf_response(session, event)
                return
            try:
                session.send("Fetch.continueResponse", {"requestId": request_id})
            except Exception:
                pass
            return

        req = event.get("request") or {}
        req_url = str(req.get("url") or "")
        frame_id = str(event.get("frameId") or "") or self._owned_frame_id
        guid = uuid4().hex
        headers = _response_header_map(event)
        declared_bytes = 0
        try:
            declared_bytes = max(0, int(headers.get("content-length") or 0))
        except ValueError:
            declared_bytes = 0

        transfer = _NativeTransfer(url=req_url, state="inProgress", frame_id=frame_id)
        self._transfers[guid] = transfer
        begin_payload = {"guid": guid, "url": req_url}
        if frame_id:
            begin_payload["frameId"] = frame_id
        self._emit_listener_event("Browser.downloadWillBegin", begin_payload)

        max_bytes = self._max_bytes
        if max_bytes is not None and declared_bytes > max_bytes:
            transfer.state = "canceled"
            self._too_large_guids.add(guid)
            self._emit_listener_event(
                "Browser.downloadProgress",
                {
                    "guid": guid,
                    "state": "canceled",
                    "receivedBytes": 0,
                    "totalBytes": declared_bytes,
                },
            )
            try:
                self._cdp_send(
                    session,
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                    timeout=0.2,
                )
            except Exception:
                pass
            return

        staging_dir = self._staging_dir
        if staging_dir is None:
            transfer.state = "canceled"
            self._emit_listener_event(
                "Browser.downloadProgress",
                {
                    "guid": guid,
                    "state": "canceled",
                    "receivedBytes": 0,
                    "totalBytes": declared_bytes,
                },
            )
            try:
                self._cdp_send(
                    session,
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                    timeout=0.2,
                )
            except Exception:
                pass
            return

        dest = staging_dir / guid
        received = 0
        oversized = False
        timed_out = False
        stream_handle = None
        stream_timeout = getattr(self, "_timeout", None)
        stream_deadline = (
            (time.monotonic() + stream_timeout) if stream_timeout is not None else None
        )
        try:
            try:
                remaining = (
                    (stream_deadline - time.monotonic())
                    if stream_deadline is not None
                    else None
                )
                if remaining is not None and remaining <= 0:
                    timed_out = True
                    raise TimeoutError("Browser download stream exceeded timeout")
                stream_resp = self._cdp_send(
                    session,
                    "Fetch.takeResponseBodyAsStream",
                    {"requestId": request_id},
                    timeout=remaining,
                )
                stream_handle = (
                    stream_resp.get("stream") if isinstance(stream_resp, dict) else None
                )
            except TimeoutError:
                timed_out = True
                raise
            except Exception:
                stream_handle = None

            if stream_handle:
                try:
                    with dest.open("xb") as handle:
                        while True:
                            remaining = (
                                (stream_deadline - time.monotonic())
                                if stream_deadline is not None
                                else None
                            )
                            if remaining is not None and remaining <= 0:
                                timed_out = True
                                raise TimeoutError(
                                    "Browser download read exceeded timeout"
                                )
                            read_size = (
                                min(262144, max(1, (max_bytes - received) + 1))
                                if max_bytes is not None
                                else 262144
                            )
                            try:
                                part = self._cdp_send(
                                    session,
                                    "IO.read",
                                    {"handle": stream_handle, "size": read_size},
                                    timeout=remaining,
                                )
                            except TimeoutError:
                                timed_out = True
                                raise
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
                                if max_bytes is not None and received > max_bytes:
                                    oversized = True
                                    break
                                handle.write(chunk)
                            if not isinstance(part, dict) or part.get("eof"):
                                break
                finally:
                    try:
                        self._cdp_send(
                            session,
                            "IO.close",
                            {"handle": stream_handle},
                            timeout=0.2,
                        )
                    except Exception:
                        pass
            else:
                # Never fall back to Fetch.getResponseBody: it reads and
                # base64-encodes the entire response body before enforcing max_bytes.
                self._stream_unavailable_guids.add(guid)

            if oversized or received <= 0:
                dest.unlink(missing_ok=True)
                transfer.state = "canceled"
                if oversized:
                    self._too_large_guids.add(guid)
                self._emit_listener_event(
                    "Browser.downloadProgress",
                    {
                        "guid": guid,
                        "state": "canceled",
                        "receivedBytes": received,
                        "totalBytes": max(received, declared_bytes),
                    },
                )
            else:
                transfer.path = dest
                transfer.state = "completed"
                self._emit_listener_event(
                    "Browser.downloadProgress",
                    {
                        "guid": guid,
                        "state": "completed",
                        "receivedBytes": received,
                        "totalBytes": max(received, declared_bytes),
                        "filePath": str(dest),
                    },
                )
        except Exception:
            dest.unlink(missing_ok=True)
            transfer.state = "canceled"
            if timed_out:
                self._timed_out_guids.add(guid)
            self._emit_listener_event(
                "Browser.downloadProgress",
                {
                    "guid": guid,
                    "state": "canceled",
                    "receivedBytes": received,
                    "totalBytes": declared_bytes,
                },
            )
        finally:
            try:
                self._cdp_send(
                    session,
                    "Fetch.failRequest",
                    {
                        "requestId": request_id,
                        "errorReason": "TimedOut" if timed_out else "BlockedByClient",
                    },
                    timeout=0.2,
                )
            except Exception:
                pass

    def _capture_inline_pdf_response(self, session, event: dict) -> None:
        """Capture inline application/pdf on an owned page in normal mode via CDP Fetch."""
        request_id = event.get("requestId")
        if not request_id:
            return
        req = event.get("request") or {}
        req_url = str(req.get("url") or "")
        frame_id = str(event.get("frameId") or "") or self._owned_frame_id
        guid = uuid4().hex
        headers = _response_header_map(event)
        declared_bytes = 0
        try:
            declared_bytes = max(0, int(headers.get("content-length") or 0))
        except ValueError:
            declared_bytes = 0

        max_bytes = self._max_bytes
        if max_bytes is not None and declared_bytes > max_bytes:
            self._too_large_guids.add(guid)
            try:
                self._cdp_send(
                    session,
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                    timeout=0.2,
                )
            except Exception:
                pass
            return

        staging_dir = self._staging_dir
        if staging_dir is None:
            try:
                session.send("Fetch.continueResponse", {"requestId": request_id})
            except Exception:
                pass
            return

        dest = staging_dir / f"inline-{guid}.pdf"
        received = 0
        oversized = False
        timed_out = False
        stream_taken = False
        stream_handle = None
        stream_timeout = getattr(self, "_timeout", None)
        stream_deadline = (
            (time.monotonic() + stream_timeout) if stream_timeout is not None else None
        )
        digest = hashlib.sha256()
        try:
            try:
                remaining = (
                    (stream_deadline - time.monotonic())
                    if stream_deadline is not None
                    else None
                )
                if remaining is not None and remaining <= 0:
                    timed_out = True
                    raise TimeoutError("Inline PDF stream exceeded timeout")
                stream_resp = self._cdp_send(
                    session,
                    "Fetch.takeResponseBodyAsStream",
                    {"requestId": request_id},
                    timeout=remaining,
                )
                stream_handle = (
                    stream_resp.get("stream") if isinstance(stream_resp, dict) else None
                )
                stream_taken = bool(stream_handle)
            except TimeoutError:
                timed_out = True
                raise
            except Exception:
                stream_handle = None

            if not stream_handle:
                self._stream_unavailable_guids.add(guid)
                try:
                    session.send("Fetch.continueResponse", {"requestId": request_id})
                except Exception:
                    pass
                return

            try:
                with dest.open("xb") as handle:
                    while True:
                        remaining = (
                            (stream_deadline - time.monotonic())
                            if stream_deadline is not None
                            else None
                        )
                        if remaining is not None and remaining <= 0:
                            timed_out = True
                            raise TimeoutError("Inline PDF read exceeded timeout")
                        read_size = (
                            min(262144, max(1, (max_bytes - received) + 1))
                            if max_bytes is not None
                            else 262144
                        )
                        try:
                            part = self._cdp_send(
                                session,
                                "IO.read",
                                {"handle": stream_handle, "size": read_size},
                                timeout=remaining,
                            )
                        except TimeoutError:
                            timed_out = True
                            raise
                        data = part.get("data", "") if isinstance(part, dict) else ""
                        if data:
                            chunk = (
                                base64.b64decode(data)
                                if part.get("base64Encoded")
                                else data.encode("utf-8")
                            )
                            received += len(chunk)
                            if max_bytes is not None and received > max_bytes:
                                oversized = True
                                break
                            digest.update(chunk)
                            handle.write(chunk)
                        if not isinstance(part, dict) or part.get("eof"):
                            break
            finally:
                try:
                    self._cdp_send(
                        session,
                        "IO.close",
                        {"handle": stream_handle},
                        timeout=0.2,
                    )
                except Exception:
                    pass

            if oversized or received <= 0:
                dest.unlink(missing_ok=True)
                if oversized:
                    self._too_large_guids.add(guid)
                try:
                    self._cdp_send(
                        session,
                        "Fetch.failRequest",
                        {"requestId": request_id, "errorReason": "BlockedByClient"},
                        timeout=0.2,
                    )
                except Exception:
                    pass
                return

            raw_bytes = dest.read_bytes()
            is_pdf = b"%PDF-" in raw_bytes[:1024]
            if is_pdf:
                self._inline_pdf_captures[guid] = _InlinePdfCapture(
                    url=req_url,
                    path=dest,
                    size_bytes=received,
                    sha256=digest.hexdigest(),
                    frame_id=frame_id,
                )
            else:
                dest.unlink(missing_ok=True)

            forward_headers = [
                item
                for item in (event.get("responseHeaders") or ())
                if isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and item.get("value") is not None
                and item.get("name", "").casefold()
                not in {"content-encoding", "content-length"}
            ]
            forward_headers.append(
                {"name": "Content-Length", "value": str(len(raw_bytes))}
            )
            try:
                self._cdp_send(
                    session,
                    "Fetch.fulfillRequest",
                    {
                        "requestId": request_id,
                        "responseCode": int(event.get("responseStatusCode") or 200),
                        "responseHeaders": forward_headers,
                        "body": base64.b64encode(raw_bytes).decode("ascii"),
                    },
                    timeout=2.0,
                )
            except Exception:
                try:
                    self._cdp_send(
                        session,
                        "Fetch.failRequest",
                        {"requestId": request_id, "errorReason": "BlockedByClient"},
                        timeout=0.2,
                    )
                except Exception:
                    pass
        except Exception:
            dest.unlink(missing_ok=True)
            if timed_out:
                self._timed_out_guids.add(guid)
            try:
                method = "Fetch.failRequest" if stream_taken else "Fetch.continueResponse"
                params = (
                    {
                        "requestId": request_id,
                        "errorReason": "TimedOut" if timed_out else "BlockedByClient",
                    }
                    if stream_taken
                    else {"requestId": request_id}
                )
                self._cdp_send(session, method, params, timeout=0.2)
            except Exception:
                pass

    def _drain_page_downloads(self) -> None:
        pending_list = getattr(self, "_pending_page_downloads", None)
        if self._staging_dir is None or not pending_list:
            return
        pending = list(pending_list)
        pending_list.clear()
        for download in pending:
            guid = uuid4().hex
            url = str(getattr(download, "url", "") or "")
            frame_id = self._owned_frame_id
            transfer = _NativeTransfer(url=url, state="inProgress", frame_id=frame_id)
            self._transfers[guid] = transfer
            begin_payload = {"guid": guid, "url": url}
            if frame_id:
                begin_payload["frameId"] = frame_id
            self._emit_listener_event("Browser.downloadWillBegin", begin_payload)
            dest = self._staging_dir / guid
            try:
                failure = (
                    download.failure()
                    if callable(getattr(download, "failure", None))
                    else None
                )
                if failure:
                    raise RuntimeError(str(failure))
                save_browser_download(download, dest)
                size = dest.stat().st_size
                if self._max_bytes is not None and size > self._max_bytes:
                    dest.unlink(missing_ok=True)
                    self._too_large_guids.add(guid)
                    transfer.state = "canceled"
                    self._emit_listener_event(
                        "Browser.downloadProgress",
                        {
                            "guid": guid,
                            "state": "canceled",
                            "receivedBytes": size,
                            "totalBytes": size,
                        },
                    )
                else:
                    transfer.path = dest
                    transfer.state = "completed"
                    self._emit_listener_event(
                        "Browser.downloadProgress",
                        {
                            "guid": guid,
                            "state": "completed",
                            "receivedBytes": size,
                            "totalBytes": size,
                            "filePath": str(dest),
                        },
                    )
            except Exception:
                dest.unlink(missing_ok=True)
                transfer.state = "canceled"
                self._emit_listener_event(
                    "Browser.downloadProgress",
                    {"guid": guid, "state": "canceled"},
                )

    def pending_for(self, url: str) -> bool:
        self._drain_page_downloads()
        transfers = [t for t in self._transfers.values() if t.url == url]
        # No correlated native event yet is uncertain, not evidence of failure.
        return not transfers or any(t.state == "inProgress" for t in transfers)

    def has_unclaimed_downloads(self, frame_ids: set[str]) -> bool:
        """A page-scoped caller must preserve files belonging to other tabs."""
        return any(t.frame_id not in frame_ids for t in self._transfers.values())

    def _on_begin(self, event) -> None:
        guid = str(event.get("guid") or "")
        if guid and guid not in self._transfers:
            self._transfers[guid] = _NativeTransfer(
                str(event.get("url") or ""),
                frame_id=str(event["frameId"]) if event.get("frameId") else None,
            )

    def _on_progress(self, event) -> None:
        guid = str(event.get("guid") or "")
        transfer = self._transfers.get(guid)
        if transfer is None:
            return
        state = event.get("state")
        if state == "completed":
            file_path = event.get("filePath")
            if file_path:
                transfer.path = Path(str(file_path))
            transfer.state = "completed"
        elif state == "canceled":
            transfer.state = "canceled"

    def wait(
        self,
        page,
        timeout: float,
        *,
        expected_url: str | None = None,
        expected_guid: str | None = None,
        expected_frame_ids: set[str] | None = None,
        wait_for_start: bool = False,
    ) -> tuple[Path, str] | None:
        # A viewer click can acknowledge before downloadWillBegin is delivered.
        # Only an explicit save action opts into waiting for that first event;
        # passive delivery checks must still return immediately when idle.
        self._drain_page_downloads()
        if not self.active or (not self.started and not wait_for_start):
            return None
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            self._drain_page_downloads()
            selected = [
                (guid, transfer)
                for guid, transfer in self._transfers.items()
                if (expected_url is None or transfer.url == expected_url)
                and (expected_guid is None or guid == expected_guid)
                and (
                    expected_frame_ids is None
                    or transfer.frame_id in expected_frame_ids
                )
            ]
            for guid, transfer in selected:
                if transfer.state != "completed" or self._staging_dir is None:
                    continue
                path = transfer.path or self._staging_dir / guid
                # A completed event is necessary but not sufficient. Do not
                # guess from an unrelated file or accept partial/outside paths.
                try:
                    if (
                        not path.resolve().is_relative_to(self._staging_dir.resolve())
                        or path.suffix.casefold() in {".crdownload", ".part", ".tmp"}
                        or not path.is_file()
                        or path.stat().st_size == 0
                    ):
                        continue
                except OSError:
                    continue
                return path, transfer.url or str(getattr(page, "url", "") or "")
            if (
                time.monotonic() >= deadline
                or selected
                and all(t.state != "inProgress" for _, t in selected)
            ):
                return None
            page.wait_for_timeout(100)

    @property
    def inline_pdf_started(self) -> bool:
        return bool(getattr(self, "_inline_pdf_captures", None))

    def wait_inline_pdf(
        self,
        page,
        timeout: float = 0.0,
        *,
        expected_url: str | None = None,
        expected_frame_ids: set[str] | None = None,
    ) -> tuple[Path, str] | None:
        """Return a captured inline application/pdf file for this owned page."""
        captures = getattr(self, "_inline_pdf_captures", None)
        if not self.active or captures is None:
            return None
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            for item in captures.values():
                if expected_url is not None and item.url != expected_url:
                    continue
                if (
                    expected_frame_ids is not None
                    and item.frame_id not in expected_frame_ids
                ):
                    continue
                if self._staging_dir is None:
                    continue
                try:
                    if (
                        not item.path.resolve().is_relative_to(
                            self._staging_dir.resolve()
                        )
                        or not item.path.is_file()
                        or item.path.stat().st_size == 0
                    ):
                        continue
                    if (
                        self._max_bytes is not None
                        and item.path.stat().st_size > self._max_bytes
                    ):
                        continue
                    with item.path.open("rb") as handle:
                        if b"%PDF-" not in handle.read(1024):
                            continue
                except OSError:
                    continue
                return item.path, item.url or str(getattr(page, "url", "") or "")
            if time.monotonic() >= deadline:
                return None
            page.wait_for_timeout(100)

    def inline_pdf_sha256(self, path: Path) -> str | None:
        captures = getattr(self, "_inline_pdf_captures", None)
        if not captures:
            return None
        resolved = Path(path).resolve()
        for item in captures.values():
            if item.path.resolve() == resolved:
                return item.sha256
        return None

    @staticmethod
    def _cdp_detach(session, *, timeout: float = 0.2) -> None:
        detach = session.detach
        is_unpatched_playwright = getattr(
            session, "_impl_obj", None
        ) is not None and getattr(detach, "__func__", None) is getattr(
            type(session), "detach", None
        )
        if is_unpatched_playwright:
            bounded_read(session, "detach", timeout=max(0.001, timeout))
        else:
            detach()

    def close(self, *, remove_files: bool = True) -> None:
        fetch_session = getattr(self, "_fetch_session", None)
        self._fetch_session = None
        if fetch_session is not None:
            fetch_handler = getattr(self, "_fetch_paused_handler", None)
            self._fetch_paused_handler = None
            if fetch_handler is not None:
                remove = getattr(fetch_session, "remove_listener", None)
                if callable(remove):
                    try:
                        remove("Fetch.requestPaused", fetch_handler)
                    except Exception:
                        pass
            try:
                self._cdp_send(fetch_session, "Fetch.disable", timeout=0.2)
            except Exception:
                pass
            try:
                self._cdp_detach(fetch_session, timeout=0.2)
            except Exception:
                pass

        page = getattr(self, "_page", None)
        page_handler = getattr(self, "_page_download_handler", None)
        self._page_download_handler = None
        if page is not None and page_handler is not None:
            remove = getattr(page, "remove_listener", None)
            if callable(remove):
                try:
                    remove("download", page_handler)
                except Exception:
                    pass

        session = self._session
        self._session = None
        if session is not None:
            try:
                self._cdp_detach(session, timeout=0.2)
            except Exception:
                pass
        if remove_files and self._staging_dir is not None:
            shutil.rmtree(self._staging_dir, ignore_errors=True)
