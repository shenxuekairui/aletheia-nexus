"""Centralized atomic file write and replacement helpers."""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path
from uuid import uuid4

# Bounded retry for transient Windows AV/indexer file locks:
# 12 attempts total => up to 11 sleeps of min(0.05, 0.005 * (attempt + 1))s
# (0.325s total max across 11 sleeps, ~0.39s ceiling).
_MAX_REPLACE_ATTEMPTS = 12


def _is_transient_replace_error(exc: OSError) -> bool:
    return (
        isinstance(exc, PermissionError)
        or getattr(exc, "winerror", None) in {5, 32}
        or exc.errno in {errno.EACCES, errno.EBUSY}
    )


def atomic_replace(source: str | Path, target: str | Path) -> None:
    """Replace ``target`` with ``source``, retrying transient Windows file locks.

    Retries up to ``_MAX_REPLACE_ATTEMPTS`` (12) times with linear backoff
    capped at 50 ms (``min(0.05, 0.005 * (attempt + 1))``) for transient
    access/sharing errors (``PermissionError``, ``WinError 5``, ``WinError 32``,
    ``errno.EACCES``, ``errno.EBUSY``). Permanent errors (e.g.,
    ``FileNotFoundError``, ``IsADirectoryError``, or non-transient ``OSError``)
    fail immediately without sleeping.
    """
    src_path = Path(source)
    dst_path = Path(target)
    for attempt in range(_MAX_REPLACE_ATTEMPTS):
        try:
            os.replace(src_path, dst_path)
            return
        except OSError as exc:
            if (
                attempt + 1 >= _MAX_REPLACE_ATTEMPTS
                or not _is_transient_replace_error(exc)
                or not src_path.exists()
            ):
                raise
            time.sleep(min(0.05, 0.005 * (attempt + 1)))


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = "",
    overwrite: bool = True,
    fsync: bool = False,
) -> Path:
    """Atomically write ``content`` to ``path`` via a same-directory ``.part`` file."""
    target = Path(path)
    if target.exists() and not overwrite:
        raise FileExistsError(f"Target already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Repeating a long destination name can exceed Windows MAX_PATH even when
    # the final path is valid. A same-directory UUID still permits atomic replace.
    temporary = target.with_name(f".{uuid4().hex}.part")
    try:
        with temporary.open("x", encoding=encoding, newline=newline) as handle:
            handle.write(content)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        atomic_replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def atomic_write_bytes(
    path: str | Path,
    content: bytes,
    *,
    overwrite: bool = True,
    fsync: bool = False,
) -> Path:
    """Atomically write ``content`` bytes to ``path`` via a same-directory ``.part`` file."""
    target = Path(path)
    if target.exists() and not overwrite:
        raise FileExistsError(f"Target already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{uuid4().hex}.part")
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        atomic_replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


__all__ = [
    "atomic_replace",
    "atomic_write_text",
    "atomic_write_bytes",
]
