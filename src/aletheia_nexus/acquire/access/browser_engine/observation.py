"""Deadline-bound, read-only observations on Playwright's existing event loop.

title(), content(), evaluate() and frame_element() do not accept a timeout.
Keep the private sync/async bridge here, rather than using a worker thread
(Playwright sync objects are thread-affine) or changing browser-wide defaults.
"""

import asyncio
import inspect

_PLAYWRIGHT_SYNC_METHODS = frozenset(
    {"evaluate", "evaluate_handle", "content", "is_visible", "inner_text"}
)


def _playwright_runtime():
    try:
        from playwright._impl._helper import to_milliseconds
        from playwright._impl._sync_base import SyncBase, mapping
    except ImportError:
        return None, None, None
    return SyncBase, mapping, to_milliseconds


def _adapt_impl_call(target, method, args, kwargs):
    SyncBase, mapping, to_milliseconds = _playwright_runtime()
    is_sync_base = SyncBase is not None and isinstance(target, SyncBase)
    public = getattr(target, method, None)
    if callable(public) and (is_sync_base or method in _PLAYWRIGHT_SYNC_METHODS):
        try:
            sig = inspect.signature(public)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and not any(
            p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            for p in sig.parameters.values()
        ):
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            if "arg" in bound.arguments and mapping is not None:
                bound.arguments["arg"] = mapping.to_impl(bound.arguments["arg"])
            if "timeout" in bound.arguments:
                raw_timeout = bound.arguments["timeout"]
                if raw_timeout is None:
                    bound.arguments["timeout"] = None
                elif to_milliseconds is not None:
                    bound.arguments["timeout"] = to_milliseconds(raw_timeout)
            return bound.args, bound.kwargs, mapping
    return args, kwargs, mapping if is_sync_base else None


def _consume_result(task) -> None:
    if not task.done() or task.cancelled():
        return
    try:
        task.exception()
    except (asyncio.CancelledError, asyncio.InvalidStateError):
        pass


async def _with_deadline(operation, seconds):
    task = asyncio.create_task(operation)
    callback_attached = False
    completed_normally = False
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.001, seconds))
        if task in done:
            result = task.result()
            completed_normally = True
            return result
        # Do not await cancellation here: even transport cleanup must not hold
        # the caller past its read budget. Playwright aborts the protocol call.
        task.cancel()
        task.add_done_callback(_consume_result)
        callback_attached = True
        await asyncio.sleep(0)
        if task.done():
            _consume_result(task)
        raise TimeoutError("Browser observation exceeded its read deadline")
    finally:
        if not completed_normally:
            if task.done():
                _consume_result(task)
            else:
                if not task.cancelling():
                    task.cancel()
                if not callback_attached:
                    task.add_done_callback(_consume_result)


def bounded_read(target, method, *args, timeout=2.0, **kwargs):
    """Run a read with a wall-clock deadline, without touching the page state."""
    impl = getattr(target, "_impl_obj", None)
    sync = getattr(target, "_sync", None)
    if impl is None or not callable(sync):
        # Lightweight non-Playwright adapters used by the unit tests.
        return getattr(target, method)(*args, **kwargs)
    call_args, call_kwargs, result_mapping = _adapt_impl_call(
        target, method, args, kwargs
    )
    result = sync(
        _with_deadline(getattr(impl, method)(*call_args, **call_kwargs), timeout)
    )
    if result_mapping is not None:
        return result_mapping.from_maybe_impl(result)
    return result


def frame_visible(frame, *, timeout=2.0):
    impl = getattr(frame, "_impl_obj", None)
    sync = getattr(frame, "_sync", None)
    if impl is None or not callable(sync):
        return frame.frame_element().is_visible()

    async def observe():
        element = await impl.frame_element()
        try:
            if not await element.is_visible():
                return False
            evaluate = getattr(element, "evaluate", None)
            if callable(evaluate):
                script = """el => {
                    for (
                        let cur = el;
                        cur;
                        cur = cur.parentElement || (cur.parentNode && cur.parentNode.host) || null
                    ) {
                        if (cur.hasAttribute('hidden')) {
                            const hiddenVal = (cur.getAttribute('hidden') || '').trim().toLowerCase();
                            if (hiddenVal !== 'false') return false;
                        }
                        if ((cur.getAttribute('aria-hidden') || '').trim().toLowerCase() === 'true') {
                            return false;
                        }
                        if (parseFloat(getComputedStyle(cur).opacity) === 0) {
                            return false;
                        }
                    }
                    return true;
                }"""
                try:
                    sig = inspect.signature(evaluate)
                    takes_arg = len(sig.parameters) >= 2
                except (TypeError, ValueError):
                    takes_arg = True
                return bool(
                    await (evaluate(script, None) if takes_arg else evaluate(script))
                )
            return True
        finally:
            await element.dispose()

    return sync(_with_deadline(observe(), timeout))


def native_pdf_url(page, *, frame=None, timeout=2.0):
    """Read the browser's document MIME without using the page JS context.

    This only identifies a viewer; the acquisition pipeline still validates the
    downloaded bytes and article identity before declaring delivery successful.
    """
    impl = getattr(page, "_impl_obj", None)
    sync = getattr(page, "_sync", None)
    if impl is None or not callable(sync):
        return ""

    async def observe():
        from playwright.sync_api import CDPSession

        session = await impl.context.new_cdp_session(impl)
        try:
            # The generated CDP wrapper also supplies optional params/timeout
            # defaults required by newer private transports.
            call = inspect.signature(CDPSession.send).bind(None, "Page.getFrameTree")
            call.apply_defaults()
            call.arguments.pop("self")
            tree = await session.send(**call.arguments)
            target = (
                getattr(frame, "_impl_obj", None)
                if frame is not None
                else impl.main_frame
            )
            if target is None:
                return ""
            pending = [tree.get("frameTree", {})]
            documents = []
            while pending:
                node = pending.pop()
                candidate = node.get("frame", {})
                if frame is None:
                    documents.append(candidate)
                    break
                if (
                    candidate.get("url", "").split("#", 1)[0]
                    == target.url.split("#", 1)[0]
                ):
                    documents.append(candidate)
                pending.extend(node.get("childFrames", []))
            if not documents or any(
                d.get("mimeType", "").lower() != "application/pdf" for d in documents
            ):
                return ""
            document = documents[0]
            url = document.get("url", "")
            if (
                document.get("mimeType", "").lower() == "application/pdf"
                and url.split("#", 1)[0] == target.url.split("#", 1)[0]
            ):
                return url
            return ""
        finally:
            await session.detach()

    try:
        return sync(_with_deadline(observe(), timeout))
    except Exception as exc:
        if any(
            cls.__name__ in {"TaskCancelled", "AcquisitionCancelledError"}
            for cls in type(exc).__mro__
        ):
            raise
        # Non-Chromium contexts or a target in transition use the ordinary
        # bounded DOM observation. Failure is not evidence of a PDF or login.
        return ""
