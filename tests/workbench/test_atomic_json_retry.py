import errno
import json
import os
from pathlib import Path

import pytest

from aletheia_nexus.services import settings as settings_mod


def _win_error(exc_type, winerror: int, err: int, msg: str) -> OSError:
    exc = exc_type(err, msg)
    exc.winerror = winerror
    return exc


@pytest.mark.parametrize("winerror", [5, 32])
def test_atomic_json_retries_transient_windows_sharing_errors(
    tmp_path, monkeypatch, winerror
):
    target = tmp_path / "receipt.json"
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            if winerror == 5:
                raise _win_error(PermissionError, 5, errno.EACCES, "拒绝访问")
            raise _win_error(OSError, 32, 0, "sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(settings_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(settings_mod.time, "sleep", sleeps.append)

    settings_mod.atomic_json(target, {"status": "CANCELLED", "ok": True})

    assert attempts == 4
    assert len(sleeps) == 3
    assert all(0 < s <= 0.05 for s in sleeps)
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "status": "CANCELLED",
        "ok": True,
    }
    assert list(tmp_path.glob("*.part")) == []


def test_atomic_json_reraises_persistent_permission_error_and_cleans_part(
    tmp_path, monkeypatch
):
    target = tmp_path / "receipt.json"
    target.write_text('{"status": "PAUSED"}\n', encoding="utf-8")
    attempts = 0
    sleeps: list[float] = []

    def always_denied(src, dst):
        nonlocal attempts
        attempts += 1
        raise _win_error(PermissionError, 5, errno.EACCES, "拒绝访问")

    monkeypatch.setattr(settings_mod.os, "replace", always_denied)
    monkeypatch.setattr(settings_mod.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        settings_mod.atomic_json(target, {"status": "CANCELLED"})

    assert attempts == settings_mod._MAX_REPLACE_ATTEMPTS
    assert len(sleeps) == settings_mod._MAX_REPLACE_ATTEMPTS - 1
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "PAUSED"}
    assert list(tmp_path.glob("*.part")) == []


def test_atomic_json_does_not_retry_non_transient_oserror_or_symlink(
    tmp_path, monkeypatch
):
    target = tmp_path / "receipt.json"
    attempts = 0
    sleeps: list[float] = []

    def non_transient(src, dst):
        nonlocal attempts
        attempts += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(settings_mod.os, "replace", non_transient)
    monkeypatch.setattr(settings_mod.time, "sleep", sleeps.append)

    with pytest.raises(OSError) as exc_info:
        settings_mod.atomic_json(target, {"status": "RUNNING"})

    assert exc_info.value.errno == errno.ENOSPC
    assert attempts == 1
    assert sleeps == []
    assert list(tmp_path.glob("*.part")) == []

    # Symlink / junction guard still rejects immediately before writing .part
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == target)
    with pytest.raises(ValueError, match="symbolic links"):
        settings_mod.atomic_json(target, {"status": "RUNNING"})
    assert list(tmp_path.glob("*.part")) == []
