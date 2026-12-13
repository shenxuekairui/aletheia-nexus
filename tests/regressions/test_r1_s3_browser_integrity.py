"""Stage-0 / S3 behavioral regression tests for Issue 08 (browser runtime verification)."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from aletheia_nexus.acquire.access.browser_engine import installer


class _FakeUrlResponse:
    def __init__(self, url: str, body: bytes, status: int = 200) -> None:
        self._url = url
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers: dict[str, str] = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _official_manifest(*, platform: str, url: str, sha256: str | None) -> bytes:
    row: dict[str, str] = {"platform": platform, "url": url}
    if sha256 is not None:
        row["sha256"] = sha256
    payload = {
        "channels": {
            "Stable": {
                "version": "155.0.0.0",
                "downloads": {"chrome": [row]},
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def test_r1_08_official_download_without_sha_and_unsigned_windows_exe_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 08 (P1): Official download with resolved_sha=None and unsigned Windows binary must fail closed."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    archive_url = "https://storage.googleapis.com/chrome-for-testing-public/155.0.0.0/win64/chrome-win64.zip"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": b"unsigned-dummy-binary"})
    manifest_bytes = _official_manifest(platform="win64", url=archive_url, sha256=None)

    def fake_urlopen(url: str, timeout: int = 30):
        if "last-known-good-versions-with-downloads.json" in url:
            return _FakeUrlResponse(url, manifest_bytes)
        if url == archive_url:
            return _FakeUrlResponse(url, archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(installer, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "_runtime_major", lambda exe, plat: 155)
    monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda exe: None)

    with pytest.raises((ValueError, RuntimeError)):
        installer.main()

    dest = fake_home / ".aletheia-nexus" / "browser-runtimes" / "chrome-155.0.0.0"
    assert not dest.exists(), (
        "Unverified/unsigned browser binary must not be committed to runtime directory"
    )


def test_r1_08_existing_runtime_without_provenance_or_tampered_binary_not_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 08 (P1): Tampered or provenance-less cached runtime must not be accepted on major version alone."""
    fake_home = tmp_path / "home"
    dest = fake_home / ".aletheia-nexus" / "browser-runtimes" / "chrome-155.0.0.0"
    exe = dest / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"tampered-cached-binary-without-provenance")

    archive_url = "https://storage.googleapis.com/chrome-for-testing-public/155.0.0.0/win64/chrome-win64.zip"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": b"trusted-official-binary"})
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest_bytes = _official_manifest(
        platform="win64", url=archive_url, sha256=archive_sha
    )

    def fake_urlopen(url: str, timeout: int = 30):
        if "last-known-good-versions-with-downloads.json" in url:
            return _FakeUrlResponse(url, manifest_bytes)
        if url == archive_url:
            return _FakeUrlResponse(url, archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(installer, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "_runtime_major", lambda p, plat: 155)
    monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda p: True)

    with pytest.raises((ValueError, RuntimeError)):
        installer.main()


def test_r1_08_linux_official_without_digest_fails_closed_before_executing_unverified_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 08 (P1): Linux provisioning without trusted SHA-256 must fail closed without executing _runtime_major."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    archive_url = "https://storage.googleapis.com/chrome-for-testing-public/155.0.0.0/linux64/chrome-linux64.zip"
    archive_bytes = _zip_bytes(
        {"chrome-linux64/chrome": b"#!/bin/sh\necho 155.0.0.0\n"}
    )
    manifest_bytes = _official_manifest(
        platform="linux64", url=archive_url, sha256=None
    )

    def fake_urlopen(url: str, timeout: int = 30):
        if "last-known-good-versions-with-downloads.json" in url:
            return _FakeUrlResponse(url, manifest_bytes)
        if url == archive_url:
            return _FakeUrlResponse(url, archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    major_calls: list[Path] = []

    def spy_runtime_major(exe: Path, plat: str) -> int:
        major_calls.append(exe)
        return 155

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(installer, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("linux64", "chrome-linux64/chrome")
    )
    monkeypatch.setattr(installer, "_runtime_major", spy_runtime_major)

    with pytest.raises((ValueError, RuntimeError)):
        installer.main()

    assert major_calls == [], (
        f"Executed _runtime_major on unverified Linux binary without SHA-256: {major_calls}"
    )
