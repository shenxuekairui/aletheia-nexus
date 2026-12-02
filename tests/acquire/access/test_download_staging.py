import hashlib
from pathlib import Path

import pytest

from aletheia_nexus.acquire.access.browser_engine.downloads import (
    stage_completed_download,
)
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError


def test_completed_transfer_is_copied_and_hashed_in_bounded_chunks(
    tmp_path, monkeypatch
):
    payload = b"a" * (3 * 1024**2 + 19)
    source = tmp_path / "native.download"
    source.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    original_open = Path.open
    reads = []

    class Incoming:
        def __init__(self):
            self.file = original_open(source, "rb")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.file.close()

        def read(self, size):
            reads.append(size)
            return self.file.read(size)

    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda *_: pytest.fail("must not load a whole transfer into RAM"),
    )
    monkeypatch.setattr(
        Path,
        "open",
        lambda p, *a, **k: (
            Incoming() if p == source and a == ("rb",) else original_open(p, *a, **k)
        ),
    )
    path, size, digest = stage_completed_download(
        source, tmp_path / "staged", max_bytes=len(payload)
    )
    assert size == len(payload) and digest == expected and set(reads) == {1024**2}
    with original_open(path, "rb") as handle:
        assert handle.read() == payload
    assert source.is_file()


def test_size_cap_rejects_before_copy_and_preserves_completed_original(tmp_path):
    source = tmp_path / "native.download"
    source.write_bytes(b"too large")
    with pytest.raises(AcquisitionTooLargeError):
        stage_completed_download(source, tmp_path / "staged", max_bytes=1)
    assert source.read_bytes() == b"too large" and not list(tmp_path.rglob("*.part"))


def test_failed_copy_removes_only_its_partial_staging_file(tmp_path, monkeypatch):
    source = tmp_path / "native.download"
    source.write_bytes(b"original")
    original_open = Path.open

    class Broken:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, *_):
            raise OSError("local disk fixture")

    monkeypatch.setattr(
        Path,
        "open",
        lambda p, *a, **k: (
            Broken() if p == source and a == ("rb",) else original_open(p, *a, **k)
        ),
    )
    with pytest.raises(OSError):
        stage_completed_download(source, tmp_path / "staged", max_bytes=100)
    assert source.is_file() and not list(tmp_path.rglob("*.part"))
