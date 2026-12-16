"""Capture native Chromium downloads independently of publisher semantics."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import queue
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote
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
    suggested_filename: str = ""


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
_DISPOSITION_FILENAME_STAR_RE = re.compile(
    r"filename\*\s*=\s*(?:[^']*)'[^']*'\s*\"?([^;\"]+)\"?",
    re.IGNORECASE,
)
_DISPOSITION_FILENAME_PLAIN_RE = re.compile(
    r"filename\s*=\s*\"([^\"]+)\"|filename\s*=\s*([^;\s]+)",
    re.IGNORECASE,
)


def _extract_disposition_filename(headers: dict[str, str]) -> str:
    disposition = headers.get("content-disposition", "")
    if not disposition:
        return ""
    star_match = _DISPOSITION_FILENAME_STAR_RE.search(disposition)
    if star_match:
        return Path(unquote(star_match.group(1).strip())).name
    plain_match = _DISPOSITION_FILENAME_PLAIN_RE.search(disposition)
    if plain_match:
        raw = plain_match.group(1) or plain_match.group(2) or ""
        return Path(unquote(raw.strip().strip('"'))).name
    return ""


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


class _WsCdpSession:
    """Thread-safe per-target CDP session over a multiplexed browser WebSocket."""

    def __init__(self, session_id: str, rpc_fn) -> None:
        self.session_id = session_id
        self._rpc = rpc_fn

    def send(
        self,
        method: str,
        params: dict | None = None,
        *,
        timeout: float | None = None,
    ):
        return self._rpc(method, params, session_id=self.session_id, timeout=timeout)


def create_download_capture(
    capture_cls,
    context,
    output_dir: str | Path,
    *,
    page=None,
    max_bytes: int | None = None,
    timeout: float | None = None,
    track_popups: bool = False,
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
        if has_var_kw or "track_popups" in params:
            kwargs["track_popups"] = track_popups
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
    # CDP default contexts also receive selectorEngines in current Playwright.
    # Require actual launch parameters rather than incidental client defaults.
    return isinstance(browser_opts, dict) and any(
        name in browser_opts
        for name in (
            "headless",
            "executable_path",
            "executablePath",
            "channel",
            "args",
            "user_data_dir",
            "userDataDir",
        )
    )


_DOWNLOAD_FETCH_PATTERNS = [
    {"urlPattern": "*", "resourceType": "Document", "requestStage": "Response"},
    {"urlPattern": "*", "resourceType": "Other", "requestStage": "Response"},
]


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
        track_popups: bool = False,
    ) -> None:
        self._state_lock = threading.RLock()
        self._session = None
        self._fetch_session = None
        self._context = context
        self._staging_dir: Path | None = None
        self._transfers: dict[str, _NativeTransfer] = {}
        self._context_params: dict[str, str] = {}
        self._uses_browser_download_behavior = False
        self._supports_native_viewer_save = False
        self._page = page
        self._max_bytes = max_bytes
        self._timeout = float(timeout) if timeout is not None and timeout > 0 else None
        self._track_popups = bool(track_popups)
        self._too_large_guids: set[str] = set()
        self._timed_out_guids: set[str] = set()
        self._stream_unavailable_guids: set[str] = set()
        self._inline_pdf_captures: dict[str, _InlinePdfCapture] = {}
        self._inline_pdf_in_progress: int = 0
        self._listeners: dict[str, list] = {}
        self._owned_frame_id: str | None = None
        self._owned_frame_ids: set[str] = set()
        self._owned_target_ids: set[str] = set()
        self._ws_popup_target_ids: set[str] = set()
        self._tracked_pages: list[object] = [page] if page is not None else []
        self._popup_page_sessions: dict[int, tuple[object, object, object]] = {}
        self._popup_download_listeners: list[object] = []
        self._context_page_handler: Any = None
        self._popup_watcher_close: Callable[[], None] | None = None
        self._popup_watcher_ready: Callable[[], bool] | None = None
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
            target_info: dict = {}
            detail_target_id: str | None = None
            try:
                staging_dir.mkdir(parents=True, exist_ok=False)
                fetch_session = context.new_cdp_session(page)
                try:
                    tree = fetch_session.send("Page.getFrameTree")
                    self._record_frame_tree(tree.get("frameTree"))
                except Exception:
                    pass
                try:
                    info_resp = fetch_session.send("Target.getTargetInfo")
                    if isinstance(info_resp, dict):
                        target_info = info_resp.get("targetInfo") or {}
                except Exception:
                    target_info = {}
                raw_tid = target_info.get("targetId")
                if isinstance(raw_tid, str) and raw_tid:
                    detail_target_id = raw_tid
                    self._owned_target_ids.add(raw_tid)
                self._staging_dir = staging_dir
            except Exception:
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

            ws_armed = False
            if detail_target_id is not None:
                ws_armed = self._start_ws_fetch_worker(
                    context, main_target_id=detail_target_id
                )
            if ws_armed:
                if fetch_session is not None:
                    try:
                        self._cdp_detach(fetch_session, timeout=0.2)
                    except Exception:
                        pass
                    fetch_session = None
            else:
                try:
                    self._fetch_session = fetch_session
                    self._fetch_paused_handler = self._on_fetch_paused
                    fetch_session.on("Fetch.requestPaused", self._fetch_paused_handler)
                    fetch_session.send(
                        "Fetch.enable",
                        {"patterns": _DOWNLOAD_FETCH_PATTERNS},
                    )
                except Exception:
                    self._fetch_session = None
                    self._fetch_paused_handler = None
                    self._staging_dir = None
                    if fetch_session is not None:
                        try:
                            self._cdp_detach(fetch_session, timeout=0.2)
                        except Exception:
                            pass
                    if self._session is not None and raw_observer is not None:
                        try:
                            self._cdp_detach(raw_observer, timeout=0.2)
                        except Exception:
                            pass
                    self._session = None
                    if self._page_download_handler is not None:
                        remove = getattr(page, "remove_listener", None)
                        if callable(remove):
                            try:
                                remove("download", self._page_download_handler)
                            except Exception:
                                pass
                        self._page_download_handler = None
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    return
                if self._track_popups:
                    self._start_ws_fetch_worker(context)

            if self._track_popups and callable(getattr(context, "on", None)):
                try:
                    self._context_page_handler = self._on_context_page
                    context.on("page", self._context_page_handler)
                except Exception:
                    self._context_page_handler = None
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
            if session is not None:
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

    def _record_frame_tree(self, tree_node) -> None:
        if not isinstance(tree_node, dict):
            return
        frame = tree_node.get("frame") or {}
        fid = frame.get("id")
        if isinstance(fid, str) and fid:
            if self._owned_frame_id is None:
                self._owned_frame_id = fid
            self._owned_frame_ids.add(fid)
        for child in tree_node.get("childFrames") or ():
            self._record_frame_tree(child)

    def _start_ws_fetch_worker(
        self, context, *, main_target_id: str | None = None
    ) -> bool:
        endpoint = getattr(context, "_an_cdp_endpoint", None)
        if not isinstance(endpoint, str) or not endpoint.strip():
            return False
        from .cdp_relay import _browser_websocket

        raw_endpoint = endpoint.strip()
        try:
            ws_url = (
                raw_endpoint
                if raw_endpoint.startswith(("ws://", "wss://"))
                else _browser_websocket(raw_endpoint)
            )
        except Exception:
            return False
        if not ws_url:
            return False
        try:
            from websockets.sync.client import connect
        except Exception:
            return False

        ready = threading.Event()
        stop = threading.Event()
        send_lock = threading.Lock()
        seq = 0
        pending_cmds: dict[int, tuple[threading.Event, dict[str, object]]] = {}
        tracked_sessions: dict[str, str] = {}
        work_queue: queue.Queue[tuple[str, dict] | None] = queue.Queue()
        ws_holder: list[Any] = []
        main_armed = main_target_id is None
        popup_armed = threading.Event()

        def send_fire_and_forget(payload: dict) -> None:
            with send_lock:
                if stop.is_set() or not ws_holder:
                    return
                nonlocal seq
                seq += 1
                msg = {"id": seq, **payload}
                ws_holder[0].send(json.dumps(msg))

        def rpc_send(
            method: str,
            params: dict | None = None,
            *,
            session_id: str | None = None,
            timeout: float | None = None,
        ):
            ev = threading.Event()
            holder: dict[str, object] = {}
            with send_lock:
                if stop.is_set() or not ws_holder:
                    raise RuntimeError("CDP WS fetch worker closed")
                nonlocal seq
                seq += 1
                req_id = seq
                msg: dict[str, object] = {"id": req_id, "method": method}
                if params is not None:
                    msg["params"] = params
                if session_id is not None:
                    msg["sessionId"] = session_id
                pending_cmds[req_id] = (ev, holder)
                try:
                    ws_holder[0].send(json.dumps(msg))
                except Exception:
                    pending_cmds.pop(req_id, None)
                    raise
            wait_budget = 5.0 if timeout is None else max(0.01, float(timeout))
            if not ev.wait(timeout=wait_budget):
                with send_lock:
                    pending_cmds.pop(req_id, None)
                raise TimeoutError(f"CDP WS command timed out: {method}")
            if holder.get("closed"):
                raise RuntimeError("CDP WS fetch worker closed")
            reply = holder.get("msg")
            if not isinstance(reply, dict):
                return {}
            if "error" in reply:
                raise RuntimeError(str(reply["error"]))
            return reply.get("result") or {}

        def worker_run() -> None:
            while True:
                item = work_queue.get()
                if item is None:
                    return
                sid, params = item
                if stop.is_set():
                    return
                session = _WsCdpSession(sid, rpc_send)
                try:
                    self._on_fetch_paused_for_session(session, params)
                except Exception:
                    pass

        def reader_run() -> None:
            nonlocal main_armed, seq
            attach_main_id: int | None = None
            enable_main_id: int | None = None
            auto_attach_id: int | None = None
            main_sid: str | None = None
            main_fetch_sent = False
            main_ready_flag = main_target_id is None
            auto_attach_ready = not self._track_popups
            try:
                with connect(
                    ws_url,
                    proxy=None,
                    open_timeout=2,
                    close_timeout=0.2,
                    max_size=None,
                    ping_interval=None,
                ) as ws:
                    with send_lock:
                        ws_holder.append(ws)
                        if main_target_id is not None:
                            seq += 1
                            attach_main_id = seq
                            ws.send(
                                json.dumps(
                                    {
                                        "id": attach_main_id,
                                        "method": "Target.attachToTarget",
                                        "params": {
                                            "targetId": main_target_id,
                                            "flatten": True,
                                        },
                                    }
                                )
                            )
                        if self._track_popups:
                            seq += 1
                            auto_attach_id = seq
                            ws.send(
                                json.dumps(
                                    {
                                        "id": auto_attach_id,
                                        "method": "Target.setAutoAttach",
                                        "params": {
                                            "autoAttach": True,
                                            "waitForDebuggerOnStart": True,
                                            "flatten": True,
                                            "filter": [
                                                {"type": "page", "exclude": False}
                                            ],
                                        },
                                    }
                                )
                            )
                        if main_ready_flag and auto_attach_ready:
                            ready.set()
                    while not stop.is_set():
                        raw = ws.recv()
                        if not raw:
                            continue
                        msg = json.loads(raw)
                        msg_id = msg.get("id")
                        if msg_id is not None:
                            if msg_id == attach_main_id:
                                attached_sid = (msg.get("result") or {}).get(
                                    "sessionId"
                                )
                                if (
                                    isinstance(attached_sid, str)
                                    and attached_sid
                                    and "error" not in msg
                                ):
                                    if main_sid is None:
                                        main_sid = attached_sid
                                        with self._get_state_lock():
                                            tracked_sessions[attached_sid] = (
                                                main_target_id or ""
                                            )
                                    if not main_fetch_sent:
                                        main_fetch_sent = True
                                        with send_lock:
                                            if not stop.is_set() and ws_holder:
                                                seq += 1
                                                enable_main_id = seq
                                                ws_holder[0].send(
                                                    json.dumps(
                                                        {
                                                            "id": enable_main_id,
                                                            "sessionId": main_sid,
                                                            "method": "Fetch.enable",
                                                            "params": {
                                                                "patterns": _DOWNLOAD_FETCH_PATTERNS
                                                            },
                                                        }
                                                    )
                                                )
                                            else:
                                                main_ready_flag = True
                                elif main_sid is None:
                                    main_ready_flag = True
                                if main_ready_flag and auto_attach_ready:
                                    ready.set()
                                continue
                            if msg_id == enable_main_id:
                                main_armed = "error" not in msg
                                main_ready_flag = True
                                if main_ready_flag and auto_attach_ready:
                                    ready.set()
                                continue
                            if msg_id == auto_attach_id:
                                if "error" not in msg:
                                    popup_armed.set()
                                auto_attach_ready = True
                                if main_ready_flag and auto_attach_ready:
                                    ready.set()
                                continue
                            with send_lock:
                                pending = pending_cmds.pop(msg_id, None)
                            if pending is not None:
                                ev, holder = pending
                                holder["msg"] = msg
                                ev.set()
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
                            if not isinstance(sid, str) or not sid:
                                continue
                            if main_target_id is not None and tid == main_target_id:
                                if waiting:
                                    send_fire_and_forget(
                                        {
                                            "sessionId": sid,
                                            "method": "Runtime.runIfWaitingForDebugger",
                                        }
                                    )
                                if main_sid is None:
                                    main_sid = sid
                                    with self._get_state_lock():
                                        tracked_sessions[sid] = tid
                                    if not main_fetch_sent:
                                        main_fetch_sent = True
                                        with send_lock:
                                            if not stop.is_set() and ws_holder:
                                                seq += 1
                                                enable_main_id = seq
                                                ws_holder[0].send(
                                                    json.dumps(
                                                        {
                                                            "id": enable_main_id,
                                                            "sessionId": sid,
                                                            "method": "Fetch.enable",
                                                            "params": {
                                                                "patterns": _DOWNLOAD_FETCH_PATTERNS
                                                            },
                                                        }
                                                    )
                                                )
                                            else:
                                                main_ready_flag = True
                                        if main_ready_flag and auto_attach_ready:
                                            ready.set()
                                elif sid != main_sid:
                                    send_fire_and_forget(
                                        {
                                            "method": "Target.detachFromTarget",
                                            "params": {"sessionId": sid},
                                        }
                                    )
                                continue
                            with self._get_state_lock():
                                already_tracked = bool(
                                    isinstance(tid, str)
                                    and tid in tracked_sessions.values()
                                )
                                is_owned_popup = (
                                    self._track_popups
                                    and not already_tracked
                                    and isinstance(tid, str)
                                    and bool(tid)
                                    and (
                                        opener_id in self._owned_target_ids
                                        or opener_frame in self._owned_target_ids
                                        or opener_frame in self._owned_frame_ids
                                    )
                                )
                                if is_owned_popup and isinstance(tid, str):
                                    self._owned_target_ids.add(tid)
                                    self._ws_popup_target_ids.add(tid)
                                    tracked_sessions[sid] = tid
                            if is_owned_popup:
                                send_fire_and_forget(
                                    {
                                        "sessionId": sid,
                                        "method": "Fetch.enable",
                                        "params": {
                                            "patterns": _DOWNLOAD_FETCH_PATTERNS
                                        },
                                    }
                                )
                                if waiting:
                                    send_fire_and_forget(
                                        {
                                            "sessionId": sid,
                                            "method": "Runtime.runIfWaitingForDebugger",
                                        }
                                    )
                            else:
                                if waiting:
                                    send_fire_and_forget(
                                        {
                                            "sessionId": sid,
                                            "method": "Runtime.runIfWaitingForDebugger",
                                        }
                                    )
                                send_fire_and_forget(
                                    {
                                        "method": "Target.detachFromTarget",
                                        "params": {"sessionId": sid},
                                    }
                                )
                        elif method == "Target.detachedFromTarget":
                            sid = params.get("sessionId")
                            if isinstance(sid, str):
                                with self._get_state_lock():
                                    tracked_sessions.pop(sid, None)
                        elif method == "Fetch.requestPaused":
                            sid = msg.get("sessionId")
                            with self._get_state_lock():
                                is_tracked = bool(sid and sid in tracked_sessions)
                            if not is_tracked:
                                continue
                            request_id = params.get("requestId")
                            if not request_id:
                                continue
                            if _is_attachment_download_response(params) or (
                                not self._supports_native_viewer_save
                                and _is_inline_pdf_response(params)
                            ):
                                work_queue.put((sid, params))
                            else:
                                send_fire_and_forget(
                                    {
                                        "sessionId": sid,
                                        "method": "Fetch.continueResponse",
                                        "params": {"requestId": request_id},
                                    }
                                )
            except Exception:
                pass
            finally:
                ready.set()
                with send_lock:
                    for ev, holder in list(pending_cmds.values()):
                        holder["closed"] = True
                        ev.set()
                    pending_cmds.clear()

        worker_thread = threading.Thread(target=worker_run, daemon=True)
        reader_thread = threading.Thread(target=reader_run, daemon=True)
        worker_thread.start()
        reader_thread.start()
        ready.wait(timeout=2.0)

        def close_watcher() -> None:
            work_queue.put(None)
            worker_thread.join(timeout=0.5)
            stop.set()
            with send_lock:
                for ev, holder in list(pending_cmds.values()):
                    holder["closed"] = True
                    ev.set()
                pending_cmds.clear()
                ws_list = list(ws_holder)
                ws_holder.clear()
            for ws in ws_list:
                try:
                    with self._get_state_lock():
                        tracked_sids = list(tracked_sessions)
                    for sid in tracked_sids:
                        try:
                            ws.send(
                                json.dumps(
                                    {
                                        "id": 999999,
                                        "sessionId": sid,
                                        "method": "Fetch.disable",
                                    }
                                )
                            )
                        except Exception:
                            pass
                finally:
                    try:
                        ws.close()
                    except Exception:
                        pass
            reader_thread.join(timeout=1.0)
            worker_thread.join(timeout=1.0)

        if main_target_id is not None and not main_armed:
            close_watcher()
            return False
        self._popup_watcher_close = close_watcher
        self._popup_watcher_ready = lambda: (
            popup_armed.is_set() and reader_thread.is_alive() and not stop.is_set()
        )
        return True

    @property
    def popup_capture_ready(self) -> bool:
        """A page listener alone is too late for an attachment-only popup."""
        ready = getattr(self, "_popup_watcher_ready", None)
        return bool(self.active and ready is not None and ready())

    def _start_popup_watcher(self, context) -> None:
        self._start_ws_fetch_worker(context)

    def _on_context_page(self, popup_page) -> None:
        if popup_page is None or popup_page is self._page:
            return
        try:
            opener = (
                popup_page.opener()
                if callable(getattr(popup_page, "opener", None))
                else None
            )
        except Exception:
            opener = None
        if opener is None or opener not in self._tracked_pages:
            return
        if popup_page not in self._tracked_pages:
            self._tracked_pages.append(popup_page)
        if hasattr(popup_page, "on") and self._page_download_handler is not None:
            try:
                popup_page.on("download", self._page_download_handler)
                self._popup_download_listeners.append(popup_page)
            except Exception:
                pass
        if not hasattr(self._context, "new_cdp_session"):
            return
        try:
            popup_cdp = self._context.new_cdp_session(popup_page)
        except Exception:
            return
        try:
            try:
                tree = popup_cdp.send("Page.getFrameTree")
                self._record_frame_tree(tree.get("frameTree"))
            except Exception:
                pass
            try:
                info = popup_cdp.send("Target.getTargetInfo").get("targetInfo", {})
            except Exception:
                info = {}
            tid = info.get("targetId")
            if isinstance(tid, str) and tid:
                with self._get_state_lock():
                    if tid in self._ws_popup_target_ids:
                        try:
                            self._cdp_detach(popup_cdp, timeout=0.2)
                        except Exception:
                            pass
                        return
                    self._owned_target_ids.add(tid)

            def on_paused(event, session=popup_cdp) -> None:
                self._on_fetch_paused_for_session(session, event)

            popup_cdp.on("Fetch.requestPaused", on_paused)
            popup_cdp.send(
                "Fetch.enable",
                {"patterns": _DOWNLOAD_FETCH_PATTERNS},
            )
            self._popup_page_sessions[id(popup_page)] = (
                popup_page,
                popup_cdp,
                on_paused,
            )
        except Exception:
            try:
                self._cdp_detach(popup_cdp, timeout=0.2)
            except Exception:
                pass

    def _get_state_lock(self) -> threading.RLock:
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._state_lock = lock
        return lock

    @property
    def active(self) -> bool:
        return (
            getattr(self, "_session", None) is not None
            or getattr(self, "_fetch_session", None) is not None
            or getattr(self, "_popup_watcher_close", None) is not None
        )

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
        with self._get_state_lock():
            return any(transfer.url == url for transfer in self._transfers.values())

    @property
    def too_large_detected(self) -> bool:
        with self._get_state_lock():
            return bool(getattr(self, "_too_large_guids", set()))

    @property
    def session(self):
        return self._session

    @property
    def staging_dir(self) -> Path | None:
        return self._staging_dir

    @property
    def started(self) -> bool:
        self._drain_page_downloads()
        with self._get_state_lock():
            return bool(self._transfers)

    @property
    def in_progress(self) -> bool:
        with self._get_state_lock():
            return any(t.state == "inProgress" for t in self._transfers.values())

    def suggested_filename_for(self, path: Path) -> str:
        resolved = Path(path).resolve()
        with self._get_state_lock():
            for transfer in self._transfers.values():
                if transfer.path is not None and transfer.path.resolve() == resolved:
                    return transfer.suggested_filename
        return ""

    @property
    def cancelled_url(self) -> str | None:
        """Return only an unambiguous URL whose observed transfers all failed."""
        with self._get_state_lock():
            if not self._transfers or any(
                transfer.state != "canceled" for transfer in self._transfers.values()
            ):
                return None
            urls = {
                transfer.url for transfer in self._transfers.values() if transfer.url
            }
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
        if isinstance(session, _WsCdpSession):
            return session.send(method, params, timeout=timeout)
        send = session.send
        is_unpatched_playwright = (
            timeout is not None
            and getattr(session, "_impl_obj", None) is not None
            and getattr(send, "__func__", None) is getattr(type(session), "send", None)
        )
        if is_unpatched_playwright and timeout is not None:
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
        self._on_fetch_paused_for_session(self._fetch_session, event)

    def _on_fetch_paused_for_session(self, session, event: dict) -> None:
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
                self._cdp_send(
                    session,
                    "Fetch.continueResponse",
                    {"requestId": request_id},
                    timeout=0.5,
                )
            except Exception:
                pass
            return

        req = event.get("request") or {}
        req_url = str(req.get("url") or "")
        frame_id = str(event.get("frameId") or "") or self._owned_frame_id
        guid = uuid4().hex
        headers = _response_header_map(event)
        suggested_filename = _extract_disposition_filename(headers)
        declared_bytes = 0
        try:
            declared_bytes = max(0, int(headers.get("content-length") or 0))
        except ValueError:
            declared_bytes = 0

        transfer = _NativeTransfer(
            url=req_url,
            state="inProgress",
            frame_id=frame_id,
            suggested_filename=suggested_filename,
        )
        with self._get_state_lock():
            self._transfers[guid] = transfer
        begin_payload = {"guid": guid, "url": req_url}
        if frame_id:
            begin_payload["frameId"] = frame_id
        self._emit_listener_event("Browser.downloadWillBegin", begin_payload)

        max_bytes = self._max_bytes
        if max_bytes is not None and declared_bytes > max_bytes:
            with self._get_state_lock():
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
            with self._get_state_lock():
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
                with self._get_state_lock():
                    self._stream_unavailable_guids.add(guid)

            if oversized or received <= 0:
                dest.unlink(missing_ok=True)
                with self._get_state_lock():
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
                with self._get_state_lock():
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
            with self._get_state_lock():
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
            with self._get_state_lock():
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
        with self._get_state_lock():
            self._inline_pdf_in_progress = (
                getattr(self, "_inline_pdf_in_progress", 0) + 1
            )
        in_progress_active = True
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
                with self._get_state_lock():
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
                    with self._get_state_lock():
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
            with self._get_state_lock():
                if is_pdf:
                    self._inline_pdf_captures[guid] = _InlinePdfCapture(
                        url=req_url,
                        path=dest,
                        size_bytes=received,
                        sha256=digest.hexdigest(),
                        frame_id=frame_id,
                    )
                if in_progress_active:
                    self._inline_pdf_in_progress = max(
                        0, getattr(self, "_inline_pdf_in_progress", 1) - 1
                    )
                    in_progress_active = False
            if not is_pdf:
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
                with self._get_state_lock():
                    self._timed_out_guids.add(guid)
            try:
                method = (
                    "Fetch.failRequest" if stream_taken else "Fetch.continueResponse"
                )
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
        finally:
            if in_progress_active:
                with self._get_state_lock():
                    self._inline_pdf_in_progress = max(
                        0, getattr(self, "_inline_pdf_in_progress", 1) - 1
                    )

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
            transfer = _NativeTransfer(
                url=url,
                state="inProgress",
                frame_id=frame_id,
                suggested_filename=str(
                    getattr(download, "suggested_filename", "") or ""
                ),
            )
            with self._get_state_lock():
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
                    with self._get_state_lock():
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
                    with self._get_state_lock():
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
                with self._get_state_lock():
                    transfer.state = "canceled"
                self._emit_listener_event(
                    "Browser.downloadProgress",
                    {"guid": guid, "state": "canceled"},
                )

    def pending_for(self, url: str) -> bool:
        self._drain_page_downloads()
        with self._get_state_lock():
            transfers = [t for t in self._transfers.values() if t.url == url]
            # No correlated native event yet is uncertain, not evidence of failure.
            return not transfers or any(t.state == "inProgress" for t in transfers)

    def has_unclaimed_downloads(self, frame_ids: set[str]) -> bool:
        """A page-scoped caller must preserve files belonging to other tabs."""
        with self._get_state_lock():
            return any(t.frame_id not in frame_ids for t in self._transfers.values())

    def _on_begin(self, event) -> None:
        guid = str(event.get("guid") or "")
        if not guid:
            return
        with self._get_state_lock():
            if guid not in self._transfers:
                self._transfers[guid] = _NativeTransfer(
                    str(event.get("url") or ""),
                    frame_id=str(event["frameId"]) if event.get("frameId") else None,
                )

    def _on_progress(self, event) -> None:
        guid = str(event.get("guid") or "")
        with self._get_state_lock():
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
        cancel_check=None,
    ) -> tuple[Path, str] | None:
        # A viewer click can acknowledge before downloadWillBegin is delivered.
        # Only an explicit save action opts into waiting for that first event;
        # passive delivery checks must still return immediately when idle.
        if callable(cancel_check) and cancel_check():
            from aletheia_nexus.core.task_control import TaskCancelled

            raise TaskCancelled("cancelled_during_browser_download")
        self._drain_page_downloads()
        if not self.active or (not self.started and not wait_for_start):
            return None
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if callable(cancel_check) and cancel_check():
                from aletheia_nexus.core.task_control import TaskCancelled

                raise TaskCancelled("cancelled_during_browser_download")
            self._drain_page_downloads()
            with self._get_state_lock():
                selected = [
                    (guid, transfer.state, transfer.path, transfer.url)
                    for guid, transfer in self._transfers.items()
                    if (expected_url is None or transfer.url == expected_url)
                    and (expected_guid is None or guid == expected_guid)
                    and (
                        expected_frame_ids is None
                        or transfer.frame_id in expected_frame_ids
                    )
                ]
            for guid, state, t_path, t_url in selected:
                if state != "completed" or self._staging_dir is None:
                    continue
                path = t_path or self._staging_dir / guid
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
                return path, t_url or str(getattr(page, "url", "") or "")
            if (
                time.monotonic() >= deadline
                or selected
                and all(state != "inProgress" for _, state, _, _ in selected)
            ):
                return None
            page.wait_for_timeout(100)

    @property
    def inline_pdf_started(self) -> bool:
        with self._get_state_lock():
            return bool(getattr(self, "_inline_pdf_captures", None))

    @property
    def inline_pdf_in_progress(self) -> bool:
        with self._get_state_lock():
            return bool(getattr(self, "_inline_pdf_in_progress", 0))

    def wait_inline_pdf(
        self,
        page,
        timeout: float = 0.0,
        *,
        expected_url: str | None = None,
        expected_frame_ids: set[str] | None = None,
        cancel_check=None,
    ) -> tuple[Path, str] | None:
        """Return a captured inline application/pdf file for this owned page."""
        if callable(cancel_check) and cancel_check():
            from aletheia_nexus.core.task_control import TaskCancelled

            raise TaskCancelled("cancelled_during_browser_download")
        captures = getattr(self, "_inline_pdf_captures", None)
        if not self.active or captures is None:
            return None
        saw_in_progress = self.inline_pdf_in_progress
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if callable(cancel_check) and cancel_check():
                from aletheia_nexus.core.task_control import TaskCancelled

                raise TaskCancelled("cancelled_during_browser_download")
            with self._get_state_lock():
                snapshot = list(captures.values())
            for item in snapshot:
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
            in_progress_now = self.inline_pdf_in_progress
            if in_progress_now:
                saw_in_progress = True
            if time.monotonic() >= deadline:
                return None
            if saw_in_progress and not in_progress_now:
                with self._get_state_lock():
                    has_match = any(
                        (expected_url is None or item.url == expected_url)
                        and (
                            expected_frame_ids is None
                            or item.frame_id in expected_frame_ids
                        )
                        for item in captures.values()
                    )
                if not has_match:
                    return None
            page.wait_for_timeout(100)

    def inline_pdf_sha256(self, path: Path) -> str | None:
        captures = getattr(self, "_inline_pdf_captures", None)
        if not captures:
            return None
        resolved = Path(path).resolve()
        with self._get_state_lock():
            snapshot = list(captures.values())
        for item in snapshot:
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
        watcher_close = getattr(self, "_popup_watcher_close", None)
        self._popup_watcher_close = None
        if callable(watcher_close):
            try:
                watcher_close()
            except Exception:
                pass

        context = getattr(self, "_context", None)
        ctx_handler = getattr(self, "_context_page_handler", None)
        self._context_page_handler = None
        if context is not None and ctx_handler is not None:
            remove = getattr(context, "remove_listener", None)
            if callable(remove):
                try:
                    remove("page", ctx_handler)
                except Exception:
                    pass

        for pid in list(getattr(self, "_popup_page_sessions", {})):
            entry = self._popup_page_sessions.pop(pid, None)
            if entry is not None:
                _popup_page, popup_cdp, on_paused = entry
                remove = getattr(popup_cdp, "remove_listener", None)
                if callable(remove):
                    try:
                        remove("Fetch.requestPaused", on_paused)
                    except Exception:
                        pass
                try:
                    self._cdp_send(popup_cdp, "Fetch.disable", timeout=0.2)
                except Exception:
                    pass
                try:
                    self._cdp_detach(popup_cdp, timeout=0.2)
                except Exception:
                    pass

        page_handler = getattr(self, "_page_download_handler", None)
        self._page_download_handler = None
        for popup_page in list(getattr(self, "_popup_download_listeners", ())):
            if page_handler is not None:
                remove = getattr(popup_page, "remove_listener", None)
                if callable(remove):
                    try:
                        remove("download", page_handler)
                    except Exception:
                        pass
        self._popup_download_listeners.clear()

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
