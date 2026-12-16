"""Action error boundary and expert JSON diagnostics."""

from __future__ import annotations

import inspect
import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from aletheia_nexus.workbench.file_delivery import is_reparse_point

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }
)
_ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_MAX_UPLOAD_FILENAME_LEN = 180


def _format_byte_limit(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"{max_bytes // (1024 * 1024)} MiB"
    if max_bytes >= 1024 * 1024:
        return f"{max_bytes / (1024 * 1024):.1f} MiB"
    if max_bytes >= 1024 and max_bytes % 1024 == 0:
        return f"{max_bytes // 1024} KiB"
    if max_bytes >= 1024:
        return f"{max_bytes / 1024:.1f} KiB"
    return f"{max_bytes} B"


def sanitize_upload_filename(raw_name: str | None, *, default: str) -> str:
    """Return a single NTFS/POSIX-safe filename stripped of traversal, ADS, and reserved device names."""
    text = str(raw_name or "").replace("\x00", "")
    segment = text.replace("\\", "/").rsplit("/", 1)[-1]
    if ":" in segment:
        segment = segment.split(":", 1)[0]
    cleaned = _ILLEGAL_FILENAME_CHARS_RE.sub("_", segment).strip().rstrip(" .")
    if not cleaned or cleaned in {".", ".."} or all(ch == "." for ch in cleaned):
        return default
    stem_head = cleaned.split(".", 1)[0].rstrip(" ").upper()
    if stem_head in _WINDOWS_RESERVED_DEVICE_NAMES:
        if "." in cleaned:
            cleaned = f"upload_{cleaned}"
        else:
            return default
    if len(cleaned) > _MAX_UPLOAD_FILENAME_LEN:
        suffix = Path(cleaned).suffix
        if 0 < len(suffix) <= 16:
            keep = max(1, _MAX_UPLOAD_FILENAME_LEN - len(suffix))
            cleaned = cleaned[:keep].rstrip(" .") + suffix
        else:
            cleaned = cleaned[:_MAX_UPLOAD_FILENAME_LEN].rstrip(" .")
        if not cleaned or cleaned in {".", ".."}:
            return default
    return cleaned


def _coerce_upload_bytes(raw_data: Any) -> bytes:
    if isinstance(raw_data, str):
        return raw_data.encode("utf-8")
    if isinstance(raw_data, (bytes, bytearray, memoryview)):
        return bytes(raw_data)
    raise TypeError(
        f"Upload stream returned unsupported type: {type(raw_data).__name__}"
    )


async def read_upload_event(
    event: Any,
    *,
    default_name: str = "upload.bin",
    max_bytes: int | None = None,
    allow_empty: bool = False,
) -> tuple[str, bytes]:
    """Read `(safe_filename, raw_bytes)` from NiceGUI 3.x ``UploadEventArguments``.

    Supports NiceGUI 3.x ``event.file`` (bounded streaming ``iterate()`` / ``read()``)
    as well as legacy 2.x/mock event objects exposing ``event.name`` and ``event.content``.
    """
    if max_bytes is not None and max_bytes <= 0:
        raise ValueError("上传大小上限配置无效。")
    limit_text = _format_byte_limit(max_bytes) if max_bytes is not None else ""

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
                raise ValueError(f"上传文件超出大小限制（最大允许 {limit_text}）。")
        iterate_fn = getattr(file_obj, "iterate", None)
        if callable(iterate_fn):
            buf = bytearray()
            async for chunk in iterate_fn():
                chunk_bytes = _coerce_upload_bytes(chunk)
                if max_bytes is not None and len(buf) + len(chunk_bytes) > max_bytes:
                    raise ValueError(f"上传文件超出大小限制（最大允许 {limit_text}）。")
                buf.extend(chunk_bytes)
            raw_bytes = bytes(buf)
        else:
            raw_data = file_obj.read()
            if inspect.isawaitable(raw_data):
                raw_data = await raw_data
            raw_bytes = _coerce_upload_bytes(raw_data)
    elif hasattr(event, "content"):
        raw_name = getattr(event, "name", "")
        stream = event.content
        seek_fn = getattr(stream, "seek", None)
        if callable(seek_fn):
            seek_fn(0)
        if max_bytes is not None:
            try:
                raw_data = stream.read(max_bytes + 1)
            except TypeError:
                raw_data = stream.read()
        else:
            raw_data = stream.read()
        if inspect.isawaitable(raw_data):
            raw_data = await raw_data
        raw_bytes = _coerce_upload_bytes(raw_data)
    else:
        raise TypeError(f"Unsupported upload event object: {type(event).__name__}")

    if max_bytes is not None and len(raw_bytes) > max_bytes:
        raise ValueError(f"上传文件超出大小限制（最大允许 {limit_text}）。")
    if not allow_empty and len(raw_bytes) == 0:
        raise ValueError("上传文件为空，请选择包含有效内容的文件后重试。")
    return sanitize_upload_filename(raw_name, default=default_name), raw_bytes


def remove_staged_dir_safely(workspace: Path | str, staging_dir: Path) -> None:
    """Safely remove a per-upload staging dir only if it stays inside ``<workspace>/uploads`` without reparse traversal."""
    try:
        ws_root = Path(workspace).resolve()
        uploads_root = ws_root / "uploads"
        if is_reparse_point(uploads_root):
            return
        uploads_resolved = uploads_root.resolve()
        if not uploads_resolved.is_relative_to(ws_root):
            return
        if (
            staging_dir.exists()
            and not is_reparse_point(staging_dir)
            and staging_dir.resolve().is_relative_to(uploads_resolved)
            and staging_dir.resolve() != uploads_resolved
        ):
            shutil.rmtree(staging_dir, ignore_errors=True)
    except OSError:
        pass


def stage_upload_bytes(
    workspace: Path | str,
    safe_name: str,
    raw_bytes: bytes,
) -> tuple[Path, Path]:
    """Write validated upload bytes into a verified non-reparse ``<workspace>/uploads/<uuid>/`` dir."""
    ws_root = Path(workspace).resolve()
    uploads_root = ws_root / "uploads"
    if uploads_root.exists() or uploads_root.is_symlink():
        if is_reparse_point(uploads_root) or not uploads_root.resolve().is_relative_to(
            ws_root
        ):
            raise ValueError(
                "上传暂存目录检测到符号链接或越界路径，已拒绝写入；请检查工作区目录安全性。"
            )
    uploads_root.mkdir(parents=True, exist_ok=True)
    if is_reparse_point(uploads_root) or not uploads_root.resolve().is_relative_to(
        ws_root
    ):
        raise ValueError(
            "上传暂存目录检测到符号链接或越界路径，已拒绝写入；请检查工作区目录安全性。"
        )
    uploads_resolved = uploads_root.resolve()
    staging = uploads_resolved / uuid.uuid4().hex
    staging.mkdir(parents=False, exist_ok=False)
    try:
        if is_reparse_point(staging) or not staging.resolve().is_relative_to(
            uploads_resolved
        ):
            raise ValueError(
                "上传暂存目录检测到符号链接或越界路径，已拒绝写入；请检查工作区目录安全性。"
            )
        dest = staging / safe_name
        if dest.parent.resolve() != staging.resolve():
            raise ValueError("上传文件名路径异常，已拒绝写入。")
        dest.write_bytes(raw_bytes)
    except Exception:
        remove_staged_dir_safely(ws_root, staging)
        raise
    return staging, dest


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
