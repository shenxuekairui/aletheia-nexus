"""Regression tests for Issue 09: Centralized atomic writes and bounded Windows lock retries."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from an_testkit.r1_fixtures import build_r1_paper_pair

from aletheia_nexus.content.export import write_ai_export
from aletheia_nexus.core import atomic as core_atomic
from aletheia_nexus.core.atomic import (
    _MAX_REPLACE_ATTEMPTS,
    atomic_replace,
    atomic_write_bytes,
    atomic_write_text,
)
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.provider import CallBudget
from aletheia_nexus.services import settings as svc_settings
from aletheia_nexus.workbench import settings as wb_settings
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.research import WorkbenchResearch


def _make_win_error(winerror: int, *, as_permission: bool | None = None) -> OSError:
    if as_permission is None:
        as_permission = winerror == 5
    if as_permission:
        exc: OSError = PermissionError(
            errno.EACCES, f"Transient lock WinError={winerror}"
        )
    else:
        exc = OSError(
            errno.EACCES if winerror == 5 else 0, f"Transient lock WinError={winerror}"
        )
    exc.winerror = winerror
    return exc


def test_09_atomic_replace_reexported_and_headless_without_nicegui() -> None:
    """core.atomic is the single source of truth for atomic_replace re-exports."""
    assert svc_settings.atomic_replace is atomic_replace
    assert wb_settings.atomic_replace is atomic_replace
    assert svc_settings._MAX_REPLACE_ATTEMPTS == _MAX_REPLACE_ATTEMPTS == 12


@pytest.mark.parametrize(
    ("writer", "fail_attempts", "winerror"),
    [
        # The public writers below already exercise first-retry success for
        # both lock codes and the last permitted attempt for access denied.
        ("atomic_replace", _MAX_REPLACE_ATTEMPTS - 1, 32),
        ("atomic_write_text", 1, 32),
        ("atomic_write_bytes", _MAX_REPLACE_ATTEMPTS - 1, 5),
        ("write_ai_export", 1, 5),
        ("write_json", 1, 32),
    ],
)
def test_09_transient_windows_locks_retry_and_succeed_within_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    winerror: int,
    fail_attempts: int,
    writer: str,
) -> None:
    """1x and multi-attempt (up to 11x) WinError 5/32 failures recover within 12 attempts."""
    target = tmp_path / f"{writer}_{winerror}_{fail_attempts}.dat"
    target.write_bytes(b'{"prior": true}\n')
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts <= fail_attempts:
            raise _make_win_error(winerror)
        return real_replace(src, dst)

    monkeypatch.setattr(core_atomic.os, "replace", flaky_replace)
    monkeypatch.setattr(core_atomic.time, "sleep", sleeps.append)

    if writer == "atomic_replace":
        src = tmp_path / "staging.part"
        src.write_text('{"updated": 1}\n', encoding="utf-8")
        atomic_replace(src, target)
        assert not src.exists()
        assert json.loads(target.read_text(encoding="utf-8")) == {"updated": 1}
    elif writer == "atomic_write_text":
        atomic_write_text(target, "row1\r\nrow2\r\n", overwrite=True)
        assert target.read_bytes() == b"row1\r\nrow2\r\n"
    elif writer == "atomic_write_bytes":
        atomic_write_bytes(target, b"\x89PNG\r\n\x1a\npayload", overwrite=True)
        assert target.read_bytes() == b"\x89PNG\r\n\x1a\npayload"
    elif writer == "write_ai_export":
        write_ai_export(target, '{"exported": "ok"}\n', overwrite=True)
        assert json.loads(target.read_text(encoding="utf-8")) == {"exported": "ok"}
    else:
        write_json(target, {"engine": "ok", "winerror": winerror}, overwrite=True)
        assert json.loads(target.read_text(encoding="utf-8")) == {
            "engine": "ok",
            "winerror": winerror,
        }

    assert attempts == fail_attempts + 1
    expected_sleeps = [min(0.05, 0.005 * (i + 1)) for i in range(fail_attempts)]
    assert sleeps == pytest.approx(expected_sleeps)
    assert sum(sleeps) <= 0.39
    assert list(tmp_path.glob("*.part")) == []


@pytest.mark.parametrize("errno_code", [errno.EACCES, errno.EBUSY])
def test_09_posix_transient_errno_retries_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    errno_code: int,
) -> None:
    """errno.EACCES / errno.EBUSY without winerror also trigger bounded retry."""
    target = tmp_path / f"errno_{errno_code}.json"
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise OSError(errno_code, "Resource busy or access denied")
        return real_replace(src, dst)

    monkeypatch.setattr(core_atomic.os, "replace", flaky_replace)
    monkeypatch.setattr(core_atomic.time, "sleep", sleeps.append)

    write_json(target, {"errno": errno_code})
    assert attempts == 3
    assert sleeps == pytest.approx([0.005, 0.010])
    assert json.loads(target.read_text(encoding="utf-8")) == {"errno": errno_code}
    assert list(tmp_path.glob("*.part")) == []


@pytest.mark.parametrize(
    ("writer", "winerror"),
    [
        ("atomic_replace", 32),
        ("write_ai_export", 5),
        ("write_json", 32),
    ],
)
def test_09_persistent_windows_lock_exceeding_12_attempts_preserves_target_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    winerror: int,
    writer: str,
) -> None:
    """Persistent WinError 5/32 stops after 12 attempts, preserves target bytes, and removes .part."""
    target = tmp_path / f"persistent_{writer}_{winerror}.json"
    original_bytes = b'{"immutable": "original"}\n'
    target.write_bytes(original_bytes)
    attempts = 0
    sleeps: list[float] = []

    def always_locked(src, dst):
        nonlocal attempts
        attempts += 1
        raise _make_win_error(winerror)

    monkeypatch.setattr(core_atomic.os, "replace", always_locked)
    monkeypatch.setattr(core_atomic.time, "sleep", sleeps.append)

    expected_exc = PermissionError if winerror == 5 else OSError
    with pytest.raises(expected_exc) as exc_info:
        if writer == "atomic_replace":
            src = tmp_path / "manual.part"
            src.write_bytes(b'{"new": true}\n')
            atomic_replace(src, target)
        elif writer == "write_ai_export":
            write_ai_export(target, '{"new": true}\n', overwrite=True)
        else:
            write_json(target, {"new": True}, overwrite=True)

    assert getattr(exc_info.value, "winerror", None) == winerror
    assert attempts == _MAX_REPLACE_ATTEMPTS == 12
    assert len(sleeps) == 11
    assert sum(sleeps) == pytest.approx(0.325)
    assert target.read_bytes() == original_bytes
    if writer == "atomic_replace":
        assert src.read_bytes() == b'{"new": true}\n'
    else:
        assert list(tmp_path.glob("*.part")) == []


@pytest.mark.parametrize(
    ("writer", "exc_factory"),
    [
        pytest.param(
            "atomic_replace",
            lambda: FileNotFoundError(errno.ENOENT, "Missing parent or source"),
            id="atomic_replace-ENOENT",
        ),
        pytest.param(
            "atomic_replace",
            lambda: IsADirectoryError(errno.EISDIR, "Target is a directory"),
            id="atomic_replace-EISDIR",
        ),
        pytest.param(
            "atomic_replace",
            lambda: OSError(errno.ENOSPC, "No space left on device"),
            id="atomic_replace-ENOSPC",
        ),
        pytest.param(
            "write_ai_export",
            lambda: OSError(errno.ENOSPC, "No space left on device"),
            id="write_ai_export-ENOSPC",
        ),
        pytest.param(
            "write_json",
            lambda: FileNotFoundError(errno.ENOENT, "Missing parent or source"),
            id="write_json-ENOENT",
        ),
    ],
)
def test_09_non_transient_errors_fail_immediately_without_sleeping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory,
    writer: str,
) -> None:
    """Permanent errors must fail on attempt 1 with 0 sleeps and leave target/dir clean."""
    target = tmp_path / "target.json"
    original_bytes = b'{"keep": "intact"}\n'
    target.write_bytes(original_bytes)
    attempts = 0
    sleeps: list[float] = []

    def permanent_failure(src, dst):
        nonlocal attempts
        attempts += 1
        raise exc_factory()

    monkeypatch.setattr(core_atomic.os, "replace", permanent_failure)
    monkeypatch.setattr(core_atomic.time, "sleep", sleeps.append)

    expected_type = type(exc_factory())
    with pytest.raises(expected_type):
        if writer == "atomic_replace":
            src = tmp_path / "src.part"
            src.write_bytes(b'{"new": 1}\n')
            atomic_replace(src, target)
        elif writer == "write_ai_export":
            write_ai_export(target, '{"new": 1}\n', overwrite=True)
        else:
            write_json(target, {"new": 1}, overwrite=True)

    assert attempts == 1
    assert sleeps == []
    assert target.read_bytes() == original_bytes
    if writer != "atomic_replace":
        assert list(tmp_path.glob("*.part")) == []


def test_09_write_ai_export_preserves_canonical_source_of_truth_guard(
    tmp_path: Path,
) -> None:
    """Canonical artifacts and overwrite=False still refuse before creating temp files."""
    canonical = tmp_path / "paper.parsed.json"
    canonical_bytes = (
        json.dumps({"schema": "aletheia-nexus/parsed-document/v2", "ok": True}) + "\n"
    ).encode("utf-8")
    canonical.write_bytes(canonical_bytes)

    with pytest.raises(FileExistsError):
        write_ai_export(canonical, '{"override": false}\n', overwrite=False)
    assert canonical.read_bytes() == canonical_bytes
    assert list(tmp_path.glob("*.part")) == []

    with pytest.raises(ValueError, match="must not overwrite"):
        write_ai_export(canonical, '{"override": true}\n', overwrite=True)
    assert canonical.read_bytes() == canonical_bytes
    assert list(tmp_path.glob("*.part")) == []


@pytest.mark.parametrize("winerror", [5])
def test_09_full_research_execute_retries_disk_locks_without_repeating_model_or_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    winerror: int,
) -> None:
    """Transient WinError 5/32 after provider.generate() returns retries only at disk replace."""
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        task = ws.local_plan(
            "Extract Paper A alpha measurement",
            [paper_a["id"]],
            include_si=False,
            mode="parsed",
        )

        generate_calls = 0
        reserve_calls = 0
        orig_reserve = CallBudget.reserve

        def tracked_reserve(self, estimated_max):
            nonlocal reserve_calls
            reserve_calls += 1
            return orig_reserve(self, estimated_max)

        class SingleShotMockProvider:
            identity = {"provider": f"offline-09-{winerror}"}

            def generate(self, request, schema, images, budget, max_output_tokens):
                nonlocal generate_calls
                generate_calls += 1
                budget.reserve(0.01).update(status="completed", estimated_cost=0.01)
                doc = request["material"]["documents"][0]
                block = doc["blocks"][0]
                return {
                    "records": [
                        {
                            "id": "rec_alpha",
                            "subject": "Alpha_Core",
                            "stage": "measurement",
                            "fields": {
                                "finding": {
                                    "value": block["text"],
                                    "raw_value": block["text"],
                                    "unit": None,
                                    "status": "reported",
                                    "nature": "reported",
                                    "context": "Main PDF block 1",
                                    "step_ids": [],
                                    "citations": [
                                        {
                                            "source_id": doc["id"],
                                            "page": block["page"],
                                            "block_id": block["id"],
                                            "quote": block["text"],
                                        }
                                    ],
                                }
                            },
                            "steps": [],
                        }
                    ],
                    "claims": [],
                    "issues": [],
                    "requests": [],
                }

        real_replace = os.replace
        injected_targets: dict[str, int] = {}
        sleeps: list[float] = []

        def fault_after_generate(src, dst):
            dst_name = Path(dst).name
            if generate_calls >= 1 and (
                dst_name.endswith(".candidate.json")
                or dst_name.endswith(".result.json")
                or dst_name
                in {
                    "records.jsonl",
                    "table.csv",
                    "report.md",
                    "manifest.json",
                }
            ):
                count = injected_targets.get(dst_name, 0) + 1
                injected_targets[dst_name] = count
                if count <= 2:
                    raise _make_win_error(winerror)
            return real_replace(src, dst)

        monkeypatch.setattr(core_atomic.os, "replace", fault_after_generate)
        monkeypatch.setattr(core_atomic.time, "sleep", sleeps.append)

        with patch.object(CallBudget, "reserve", tracked_reserve):
            receipt = ws.execute(task, consent=True, provider=SingleShotMockProvider())

        assert receipt["status"] == "COMPLETED", f"Execute failed: {receipt}"
        assert generate_calls == 1, (
            f"Model re-invoked on disk lock retry: {generate_calls}"
        )
        assert reserve_calls == 1, (
            f"Budget re-reserved on disk lock retry: {reserve_calls}"
        )
        assert any(dst.endswith(".result.json") for dst in injected_targets)
        assert "records.jsonl" in injected_targets
        assert "table.csv" in injected_targets
        assert "report.md" in injected_targets
        assert len(sleeps) >= 6

        runs_root = ws.workspace / "research" / "runs"
        manifest_paths = list(runs_root.glob("*/manifest.json"))
        assert len(manifest_paths) == 1
        manifest = json.loads(manifest_paths[0].read_text(encoding="utf-8"))
        assert manifest["status"] == "COMPLETED"
        assert manifest["usage"]["http_attempts"] == 1
        assert list(runs_root.rglob("*.part")) == []
    finally:
        ws.close()
