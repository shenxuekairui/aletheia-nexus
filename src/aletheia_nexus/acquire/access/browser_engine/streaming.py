"""Bounded browser response streams, with file bytes kept out of page-sized IPC."""

import base64
import hashlib
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError
from aletheia_nexus.acquire.fulltext.models import RetrievedResource

from .observation import bounded_read


class BrowserStreamBlockedError(ValueError):
    """Raised when page-context fetch is blocked by cross-origin CORS/redirect policy."""

    code = "CORS_STREAM_BLOCKED"


_START = """async ({key, url, maxBytes, timeoutMs}) => {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const r = await fetch(url, {credentials:'include', signal:controller.signal});
    const size = Number(r.headers.get('content-length') || 0);
    const result = {url:r.url, status:r.status, declaredBytes:size,
      contentType:r.headers.get('content-type'), encoding:r.headers.get('content-encoding')};
    if (r.status !== 200 || !r.body || size > maxBytes) {
      controller.abort(); clearTimeout(timer);
      return {...result, reason:size > maxBytes ? 'SIZE_LIMIT' : 'INCOMPLETE_RESPONSE'};
    }
    const type = (result.contentType || '').split(';')[0].trim().toLowerCase();
    if (type === 'text/html' || type === 'application/xhtml+xml') {
      controller.abort(); clearTimeout(timer); return {...result, reason:'HTML_RESPONSE'};
    }
    globalThis.__anResponseStreams ||= new Map();
    globalThis.__anResponseStreams.set(key, {reader:r.body.getReader(), controller,
      timer, size:0, maxBytes, pending:null, offset:0});
    return result;
  } catch (error) {
    controller.abort();
    clearTimeout(timer);
    if (error && (error.name === 'TypeError' || error instanceof TypeError)) {
      return {
        ok: false,
        reason: 'CORS_STREAM_BLOCKED',
        errorType: error.name || 'TypeError',
        message: String(error.message || error),
      };
    }
    throw error;
  }
}"""

_PULL = """async ({key}) => {
  const s = globalThis.__anResponseStreams?.get(key);
  if (!s) throw new Error('stream_not_found');
  if (!s.pending) {
    const next = await s.reader.read();
    if (next.done) return {done:true};
    s.size += next.value.byteLength;
    if (s.size > s.maxBytes) {s.controller.abort(); return {reason:'SIZE_LIMIT'};}
    s.pending = next.value; s.offset = 0;
  }
  const end = Math.min(s.pending.byteLength, s.offset + 1024 * 1024);
  const bytes = s.pending.subarray(s.offset, end);
  let binary = '';
  for (let i=0; i<bytes.length; i+=0x8000)
    binary += String.fromCharCode(...bytes.subarray(i,i+0x8000));
  s.offset = end;
  if (end === s.pending.byteLength) s.pending = null;
  return {bodyBase64:btoa(binary), done:false};
}"""

_CLOSE = """({key}) => {
  const s = globalThis.__anResponseStreams?.get(key);
  if (s) {s.controller.abort(); clearTimeout(s.timer); s.reader.cancel().catch(()=>{});}
  globalThis.__anResponseStreams?.delete(key);
  if (!globalThis.__anResponseStreams?.size) delete globalThis.__anResponseStreams;
}"""


def stream_browser_file(
    page, url, *, output_dir, max_bytes, timeout, allowed_url, cancel_check=None
):
    """Caller must own the page and enforce normal request/redirect guards.

    A partial 206 response is never a complete file. Do not reconstruct media
    playback ranges: request the full response and require EOF and known length.
    Browser credentials stay inside the browser; never export cookies/headers.
    """

    def _check_cancelled() -> None:
        if callable(cancel_check) and cancel_check():
            from aletheia_nexus.core.task_control import TaskCancelled

            raise TaskCancelled("cancelled_during_browser_stream")

    key = uuid4().hex
    started = time.monotonic()
    deadline = started + timeout
    temporary = None
    try:
        _check_cancelled()
        meta = bounded_read(
            page,
            "evaluate",
            _START,
            {
                "key": key,
                "url": url,
                "maxBytes": max_bytes,
                "timeoutMs": max(1, int(timeout * 1000)),
            },
            timeout=timeout + 1,
        )
        if not isinstance(meta, dict):
            raise ValueError("browser_stream_metadata_missing")
        if meta.get("reason") == "CORS_STREAM_BLOCKED":
            raise BrowserStreamBlockedError("CORS_STREAM_BLOCKED")
        if meta.get("reason") == "SIZE_LIMIT":
            raise AcquisitionTooLargeError("Browser attachment exceeds the byte limit")
        if (
            meta.get("reason")
            or meta.get("status") != 200
            or not allowed_url(meta.get("url", ""))
        ):
            raise ValueError("browser_stream_response_not_complete_or_allowed")
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        with tempfile.NamedTemporaryFile(
            dir=output_dir, prefix=".an-browser-", suffix=".part", delete=False
        ) as handle:
            temporary = Path(handle.name)
            while True:
                _check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("browser_stream_timeout")
                chunk = bounded_read(
                    page, "evaluate", _PULL, {"key": key}, timeout=remaining + 1
                )
                if chunk.get("reason") == "SIZE_LIMIT":
                    raise AcquisitionTooLargeError(
                        "Browser attachment exceeds the byte limit"
                    )
                if chunk.get("done"):
                    break
                body = base64.b64decode(chunk["bodyBase64"], validate=True)
                if not body or len(body) > 1024**2:
                    raise ValueError("browser_stream_invalid_chunk")
                size += len(body)
                if size > max_bytes:
                    raise AcquisitionTooLargeError(
                        "Browser attachment exceeds the byte limit"
                    )
                handle.write(body)
                digest.update(body)
        declared = meta.get("declaredBytes") or 0
        if not size or (not meta.get("encoding") and declared > 0 and size != declared):
            raise ValueError("browser_stream_incomplete_body")
        result = RetrievedResource(
            requested_url=url,
            final_url=meta["url"],
            http_status=200,
            content_type=meta.get("contentType"),
            size_bytes=size,
            sha256=digest.hexdigest(),
            local_path=temporary,
            elapsed_seconds=time.monotonic() - started,
        )
        temporary = None
        return result
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        try:
            bounded_read(page, "evaluate", _CLOSE, {"key": key}, timeout=2)
        except Exception:
            pass
