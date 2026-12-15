import hashlib
import socket
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin

import httpx

from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionCancelledError,
    AcquisitionNetworkError,
    AcquisitionRedirectError,
    AcquisitionTooLargeError,
)
from aletheia_nexus.acquire.fulltext.http import (
    REDIRECT_STATUSES,
    build_user_agent,
    raise_for_http_status,
    validate_http_limits,
)
from aletheia_nexus.acquire.fulltext.models import RedirectHop, RetrievedResource
from aletheia_nexus.acquire.fulltext.safety import validate_safe_url
from aletheia_nexus.core.urls import redact_url_for_record

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 8


def _new_temp_path(output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        prefix=".aletheia-",
        suffix=".part",
        dir=output_dir,
        delete=False,
    )
    path = Path(handle.name)
    handle.close()
    return path


def _validate_optional_positive(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{name} must be a positive number")
    return float(value)


def _validate_optional_non_negative(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return float(value)


def retrieve_to_temp(
    url: str,
    *,
    output_dir: str | Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    client: httpx.Client | None = None,
    allow_fake_ip: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    cancel_event: threading.Event | None = None,
    file_timeout: float | None = None,
    stall_timeout: float | None = None,
    min_speed_bytes_per_sec: float | None = None,
    register_cancel_hook: Callable[[Callable[[], object]], Callable[[], None]]
    | None = None,
) -> RetrievedResource:
    """Safely retrieve one external URL into a temporary local file.

    Redirects are handled manually so every target can be safety-checked before
    the next request. The response is streamed and bounded by ``max_bytes``.
    """

    if not isinstance(allow_fake_ip, bool):
        raise TypeError("allow_fake_ip must be a boolean")
    validate_http_limits(
        max_bytes=max_bytes,
        timeout=timeout,
        max_redirects=max_redirects,
    )
    validated_file_timeout = _validate_optional_positive("file_timeout", file_timeout)
    validated_stall_timeout = _validate_optional_positive(
        "stall_timeout", stall_timeout
    )
    validated_min_speed = _validate_optional_non_negative(
        "min_speed_bytes_per_sec", min_speed_bytes_per_sec
    )
    effective_file_timeout = (
        validated_file_timeout
        if validated_file_timeout is not None
        else max(float(timeout) * 4.0, 120.0)
    )
    effective_stall_timeout = (
        validated_stall_timeout
        if validated_stall_timeout is not None
        else float(timeout)
    )
    effective_min_speed = (
        validated_min_speed
        if validated_min_speed is not None
        else (1024.0 if effective_stall_timeout > 2.0 else 0.0)
    )
    started_at = time.perf_counter()
    started_monotonic = time.monotonic()
    file_deadline = started_monotonic + effective_file_timeout

    abort_requested = threading.Event()

    def _is_cancelled() -> bool:
        if abort_requested.is_set():
            return True
        if cancel_event is not None and cancel_event.is_set():
            return True
        if cancel_check is not None:
            try:
                return bool(cancel_check())
            except Exception:
                return False
        return False

    if _is_cancelled():
        raise AcquisitionCancelledError("Transfer cancelled before request")

    requested_url = (
        validate_safe_url(url, allow_fake_ip=True)
        if allow_fake_ip
        else validate_safe_url(url)
    )
    current_url = requested_url
    redirects: list[RedirectHop] = []
    temp_path: Path | None = None
    owns_client = client is None
    active_client = client or httpx.Client(follow_redirects=False)
    abort_lock = threading.Lock()
    active_response: httpx.Response | None = None
    done_event = threading.Event()
    unregister_hook: Callable[[], None] | None = None
    watcher_thread: threading.Thread | None = None

    def _abort_transfer() -> None:
        with abort_lock:
            if done_event.is_set() or abort_requested.is_set():
                return
            abort_requested.set()
            resp = active_response
            cli = active_client if owns_client else None
        if resp is not None:
            # On POSIX another thread closing a socket need not wake a blocked
            # recv. Only interrupt a socket on our private per-transfer client.
            # Caller-owned clients may have other streams on the connection.
            if cli is not None:
                try:
                    stream = resp.extensions.get("network_stream")
                    if stream is not None:
                        sock = stream.get_extra_info("socket")
                        if isinstance(sock, socket.socket):
                            sock.shutdown(socket.SHUT_RDWR)
                except (AttributeError, OSError, ValueError):
                    pass
            try:
                resp.close()
            except Exception:
                pass
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass

    if register_cancel_hook is not None:
        try:
            unregister_hook = register_cancel_hook(_abort_transfer)
        except Exception:
            unregister_hook = None
    if cancel_event is not None or (
        cancel_check is not None and register_cancel_hook is None
    ):

        def _watch_cancel() -> None:
            while not done_event.is_set():
                if _is_cancelled():
                    _abort_transfer()
                    return
                if cancel_event is not None:
                    if cancel_event.wait(timeout=0.05):
                        _abort_transfer()
                        return
                else:
                    done_event.wait(timeout=0.05)

        watcher_thread = threading.Thread(target=_watch_cancel, daemon=True)
        watcher_thread.start()

    try:
        while True:
            if _is_cancelled():
                raise AcquisitionCancelledError(
                    f"Cancelled while requesting {redact_url_for_record(current_url)}"
                )
            remaining_file = file_deadline - time.monotonic()
            if remaining_file <= 0:
                raise AcquisitionNetworkError(
                    f"File download exceeded per-file timeout while requesting {redact_url_for_record(current_url)}"
                )
            read_timeout = min(
                float(timeout), effective_stall_timeout, max(0.05, remaining_file)
            )
            request_timeout = httpx.Timeout(float(timeout), read=read_timeout)
            try:
                with active_client.stream(
                    "GET",
                    current_url,
                    headers={
                        "User-Agent": build_user_agent(),
                        "Accept": "application/pdf,*/*;q=0.8",
                    },
                    timeout=request_timeout,
                    follow_redirects=False,
                ) as response:
                    with abort_lock:
                        active_response = response
                    try:
                        if _is_cancelled():
                            raise AcquisitionCancelledError(
                                f"Cancelled while requesting {redact_url_for_record(current_url)}"
                            )
                        status_code = response.status_code

                        if status_code in REDIRECT_STATUSES:
                            location = response.headers.get("Location")
                            if not location:
                                raise AcquisitionRedirectError(
                                    f"HTTP {status_code} redirect is missing Location"
                                )
                            if len(redirects) >= max_redirects:
                                raise AcquisitionRedirectError(
                                    f"Exceeded maximum redirects ({max_redirects})"
                                )
                            redirect_target = urljoin(current_url, location)
                            next_url = (
                                validate_safe_url(redirect_target, allow_fake_ip=True)
                                if allow_fake_ip
                                else validate_safe_url(redirect_target)
                            )
                            redirects.append(
                                RedirectHop(
                                    from_url=current_url,
                                    status_code=status_code,
                                    location=location,
                                    to_url=next_url,
                                )
                            )
                            current_url = next_url
                            continue

                        if 300 <= status_code < 400:
                            raise AcquisitionRedirectError(
                                f"Unsupported redirect response HTTP {status_code}"
                            )

                        raise_for_http_status(status_code, current_url)

                        content_length = response.headers.get("Content-Length")
                        if content_length:
                            try:
                                declared_size = int(content_length)
                            except ValueError:
                                declared_size = None
                            if declared_size is not None and declared_size > max_bytes:
                                raise AcquisitionTooLargeError(
                                    "Declared response size exceeds configured maximum"
                                )

                        temp_path = _new_temp_path(Path(output_dir))
                        digest = hashlib.sha256()
                        bytes_written = 0
                        transfer_started = time.monotonic()
                        last_progress_at = transfer_started
                        grace_until = transfer_started + min(
                            10.0, effective_stall_timeout * 0.5
                        )
                        samples: deque[tuple[float, int]] = deque()
                        window_bytes = 0
                        speed_below_since: float | None = None

                        try:
                            with temp_path.open("wb") as handle:
                                for chunk in response.iter_bytes():
                                    if _is_cancelled():
                                        raise AcquisitionCancelledError(
                                            f"Cancelled while downloading {redact_url_for_record(current_url)}"
                                        )
                                    now_ts = time.monotonic()
                                    if now_ts > file_deadline:
                                        raise AcquisitionNetworkError(
                                            "File download exceeded per-file timeout"
                                        )
                                    if not chunk:
                                        if (
                                            now_ts >= grace_until
                                            and (now_ts - last_progress_at)
                                            > effective_stall_timeout
                                        ):
                                            raise AcquisitionNetworkError(
                                                "File download stalled or below minimum speed"
                                            )
                                        continue
                                    bytes_written += len(chunk)
                                    if bytes_written > max_bytes:
                                        raise AcquisitionTooLargeError(
                                            "Downloaded response exceeds configured maximum"
                                        )
                                    last_progress_at = now_ts
                                    samples.append((now_ts, len(chunk)))
                                    window_bytes += len(chunk)
                                    cutoff = now_ts - effective_stall_timeout
                                    while samples and samples[0][0] < cutoff:
                                        _, old_bytes = samples.popleft()
                                        window_bytes -= old_bytes
                                    if (
                                        effective_stall_timeout > 2.0
                                        and effective_min_speed > 0
                                        and now_ts >= grace_until
                                    ):
                                        span = max(
                                            0.001,
                                            min(
                                                now_ts - transfer_started,
                                                effective_stall_timeout,
                                            ),
                                        )
                                        if (window_bytes / span) < effective_min_speed:
                                            if speed_below_since is None:
                                                speed_below_since = now_ts
                                            elif (
                                                now_ts - speed_below_since
                                                >= effective_stall_timeout
                                            ):
                                                raise AcquisitionNetworkError(
                                                    "File download stalled or below minimum speed"
                                                )
                                        else:
                                            speed_below_since = None
                                    digest.update(chunk)
                                    handle.write(chunk)
                                # A cancelled connection-delimited stream can
                                # end with plain EOF instead of a read error.
                                if _is_cancelled():
                                    raise AcquisitionCancelledError(
                                        "Transfer cancelled before completion"
                                    )
                        except BaseException:
                            temp_path.unlink(missing_ok=True)
                            temp_path = None
                            raise

                        return RetrievedResource(
                            requested_url=requested_url,
                            final_url=current_url,
                            http_status=status_code,
                            content_type=response.headers.get("Content-Type"),
                            size_bytes=bytes_written,
                            sha256=digest.hexdigest(),
                            local_path=temp_path,
                            redirects=tuple(redirects),
                            elapsed_seconds=time.perf_counter() - started_at,
                        )
                    finally:
                        with abort_lock:
                            active_response = None
            except (
                httpx.TimeoutException,
                httpx.RequestError,
                httpx.StreamError,
                OSError,
            ) as exc:
                if _is_cancelled():
                    raise AcquisitionCancelledError(
                        f"Cancelled while requesting {redact_url_for_record(current_url)}"
                    ) from exc
                if isinstance(exc, httpx.TimeoutException):
                    raise AcquisitionNetworkError(
                        f"Timed out while requesting {redact_url_for_record(current_url)}"
                    ) from exc
                raise AcquisitionNetworkError(
                    f"Network error while requesting {redact_url_for_record(current_url)}"
                ) from exc
    finally:
        done_event.set()
        if callable(unregister_hook):
            try:
                unregister_hook()
            except Exception:
                pass
        if watcher_thread is not None:
            watcher_thread.join(timeout=0.2)
        if owns_client:
            active_client.close()
