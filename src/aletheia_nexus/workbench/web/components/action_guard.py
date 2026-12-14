"""Action error boundary and expert JSON diagnostics."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any


def sanitize_upload_filename(raw_name: str | None, *, default: str) -> str:
    """Return a single safe filename component stripped of any directory traversal."""
    cleaned = str(raw_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = Path(cleaned).name if cleaned else ""
    if not name or name in {".", ".."}:
        return default
    return name


async def read_upload_event(
    event: Any,
    *,
    default_name: str = "upload.bin",
    max_bytes: int | None = None,
) -> tuple[str, bytes]:
    """Read `(safe_filename, raw_bytes)` from NiceGUI 3.x ``UploadEventArguments``.

    Supports NiceGUI 3.x ``event.file`` (``FileUpload.name`` / ``await event.file.read()``)
    as well as legacy 2.x/mock event objects exposing ``event.name`` and ``event.content``.
    """
    file_obj = getattr(event, "file", None)
    if file_obj is not None:
        raw_name = getattr(file_obj, "name", "")
        size_fn = getattr(file_obj, "size", None)
        if max_bytes is not None and callable(size_fn):
            try:
                declared = int(size_fn())
            except (TypeError, ValueError):
                declared = None
            if declared is not None and declared > max_bytes:
                raise ValueError(
                    f"上传文件超出大小限制（最大允许 {max_bytes // (1024 * 1024)} MiB）。"
                )
        raw_data = file_obj.read()
        if inspect.isawaitable(raw_data):
            raw_data = await raw_data
    elif hasattr(event, "content"):
        raw_name = getattr(event, "name", "")
        stream = event.content
        seek_fn = getattr(stream, "seek", None)
        if callable(seek_fn):
            seek_fn(0)
        raw_data = stream.read()
        if inspect.isawaitable(raw_data):
            raw_data = await raw_data
    else:
        raise TypeError(f"Unsupported upload event object: {type(event).__name__}")

    if isinstance(raw_data, str):
        raw_bytes = raw_data.encode("utf-8")
    elif isinstance(raw_data, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(raw_data)
    else:
        raise TypeError(
            f"Upload stream returned unsupported type: {type(raw_data).__name__}"
        )

    if max_bytes is not None and len(raw_bytes) > max_bytes:
        raise ValueError(
            f"上传文件超出大小限制（最大允许 {max_bytes // (1024 * 1024)} MiB）。"
        )
    return sanitize_upload_filename(raw_name, default=default_name), raw_bytes


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


def json_view(value, *, label: str = "详情"):
    from nicegui import ui

    title = label if label.startswith("专家") else "专家 · " + label
    with ui.expansion(title, icon="data_object").classes("w-full"):
        ui.code(json_text(value), language="json").classes(
            "w-full max-h-96 overflow-auto"
        )


def action_guard(callback):
    """Convert errors at a UI action boundary into visible, actionable messages."""
    from nicegui import helpers, ui

    client = ui.context.client
    wants_arg = helpers.expects_arguments(callback)

    async def _invoke(*args):
        try:
            with client.layout:
                result = callback(*args)
                if inspect.isawaitable(result):
                    return await result
                return result
        except Exception as exc:
            from aletheia_nexus.workbench.messages import error_record

            if client.is_deleted:
                raise
            record = error_record(exc)
            with client.layout:
                ui.notify(
                    record["message"],
                    type="negative",
                    timeout=12000,
                    multi_line=True,
                    close_button="关闭",
                )
                if not record["known"]:
                    with (
                        ui.dialog() as diagnostic,
                        ui.card().classes(
                            "an-modal-card w-[760px] max-w-[95vw] p-5 gap-3"
                        ),
                    ):
                        ui.label("操作未完成").classes("text-lg font-bold")
                        ui.label(record["message"]).classes(
                            "whitespace-pre-wrap text-sm"
                        )
                        with ui.expansion(
                            "原始诊断（专家）", icon="data_object"
                        ).classes("an-advanced-panel w-full"):
                            ui.code(
                                json.dumps(
                                    {
                                        "诊断代码": record["code"],
                                        "原始原因": record["raw"],
                                    },
                                    ensure_ascii=False,
                                    indent=2,
                                )
                            ).classes("w-full max-h-96 overflow-auto")
                        with ui.row().classes("w-full justify-end"):
                            ui.button("关闭", on_click=diagnostic.close).props("flat")
                    diagnostic.open()

    if wants_arg:

        async def run_with_event(event):
            return await _invoke(event)

        return run_with_event

    async def run_no_args():
        return await _invoke()

    return run_no_args
