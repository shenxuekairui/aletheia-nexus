"""Unit tests for extracted FileRegistry, split_tags, and folder safety scanners."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aletheia_nexus.workbench.file_delivery import (
    FileRegistry,
    create_library_subfolder,
    import_folder_locations,
    initial_import_folder,
    list_import_folders,
    resolve_import_folder,
    resolve_library_folder,
    scan_library_folders,
    split_tags,
)
from aletheia_nexus.workbench.library import LibraryService


def test_file_registry_capabilities_and_guards(tmp_path):
    lib_root = tmp_path / "library"
    ws_root = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    lib_root.mkdir()
    ws_root.mkdir()
    secret = ws_root / ".env"
    secret.write_text("KEY=123", encoding="utf-8")
    auth = ws_root / ".authorizations" / "grant.json"
    auth.parent.mkdir()
    auth.write_text("{}", encoding="utf-8")
    valid = lib_root / "paper.pdf"
    valid.write_bytes(b"%PDF-1.4\n")

    reg = FileRegistry([lib_root, ws_root])
    with pytest.raises(ValueError, match="outside"):
        reg.register(outside)
    with pytest.raises(ValueError, match="Private credentials"):
        reg.register(secret)
    with pytest.raises(ValueError, match="Private credentials"):
        reg.register(auth)

    url = reg.register(valid)
    token = url.rsplit("/", 1)[-1]
    assert reg.resolve(token) == valid.resolve()

    valid.write_bytes(b"%PDF-1.4\nchanged")
    with pytest.raises(ValueError, match="bytes changed"):
        reg.resolve(token)


def test_split_tags_deduplicates_and_rejects_bad_types():
    assert split_tags(None) == []
    assert split_tags("催化, 光催化，催化") == ["催化", "光催化"]
    assert split_tags(["a", "b, a"]) == ["a", "b"]
    with pytest.raises(ValueError, match="标签"):
        split_tags(123)


def test_library_folder_safety_and_creation(tmp_path):
    library = LibraryService(tmp_path / "library")
    for reserved in ("SI", "json", ".hidden", "cat/SI"):
        with pytest.raises(ValueError):
            resolve_library_folder(library, reserved, must_exist=False)

    created = create_library_subfolder(library, "", "光催化")
    assert created["created"] is True
    assert (library.root / "光催化").is_dir()

    scanned = scan_library_folders(library)
    assert any(item["relative"] == "光催化" for item in scanned["items"])


def test_import_folder_listing_and_validation(tmp_path):
    (tmp_path / "sub_a").mkdir()
    (tmp_path / "sub_b").mkdir()
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError):
        resolve_import_folder("")
    with pytest.raises(ValueError):
        resolve_import_folder('""')
    with pytest.raises(ValueError):
        resolve_import_folder("relative/path")

    resolved = resolve_import_folder(tmp_path)
    assert resolved == tmp_path.resolve()
    listed = list_import_folders(tmp_path)
    assert [i["name"] for i in listed["items"]] == ["sub_a", "sub_b"]

    locations = import_folder_locations()
    assert any(loc["path"] == str(Path.home()) for loc in locations)
    init = initial_import_folder(str(tmp_path / "nonexistent"))
    assert init["warning"]
    if os.name == "nt":
        assert len(locations) >= 4


def test_file_registry_lru_eviction_and_stat_cached_meta(tmp_path, monkeypatch):
    from collections import OrderedDict

    import pypdf
    from pypdf import PdfWriter

    from aletheia_nexus.content import gate

    ws = tmp_path / "ws"
    ws.mkdir()
    default_reg = FileRegistry([ws])
    assert default_reg.max_tokens == 512
    assert isinstance(default_reg.tokens, OrderedDict)

    files = []
    for idx in range(4):
        p = ws / f"doc_{idx}.pdf"
        w = PdfWriter()
        for _ in range(idx + 1):
            w.add_blank_page(width=120, height=160)
        with p.open("wb") as handle:
            w.write(handle)
        files.append(p)

    reg = FileRegistry([ws], max_tokens=3)
    tokens = [reg.register(p).rsplit("/", 1)[-1] for p in files[:3]]
    # Touch token 0 so token 1 becomes LRU
    assert reg.resolve(tokens[0]) == files[0].resolve()
    tok3 = reg.register(files[3]).rsplit("/", 1)[-1]
    assert len(reg.tokens) == 3
    with pytest.raises(KeyError):
        reg.resolve(tokens[1])
    assert reg.resolve(tokens[0]) == files[0].resolve()
    assert reg.resolve(tokens[2]) == files[2].resolve()
    assert reg.resolve(tok3) == files[3].resolve()

    # Stat-validated cache: zero extra sha256_file / PdfReader calls on cache hit
    sha_calls = 0
    orig_sha = gate.sha256_file

    def spy_sha(path):
        nonlocal sha_calls
        sha_calls += 1
        return orig_sha(path)

    reader_calls = 0
    orig_reader = pypdf.PdfReader

    def spy_reader(*args, **kwargs):
        nonlocal reader_calls
        reader_calls += 1
        return orig_reader(*args, **kwargs)

    monkeypatch.setattr(gate, "sha256_file", spy_sha)
    monkeypatch.setattr(pypdf, "PdfReader", spy_reader)

    assert reg.pdf_page_count(tok3) == 4
    assert reader_calls == 1
    assert sha_calls == 0

    for _ in range(5):
        meta = reg.resolve_with_meta(tok3)
        assert meta["page_count"] == 4
        assert reg.pdf_page_count(tok3) == 4
        assert reg.resolve(tok3) == files[3].resolve()
    assert reader_calls == 1
    assert sha_calls == 0

    # Mutating file bytes invalidates stat cache and triggers sha256 check
    files[3].write_bytes(b"%PDF-1.4\nmutated")
    with pytest.raises(ValueError, match="bytes changed"):
        reg.pdf_page_count(tok3)
    assert sha_calls == 1

    # Symlink check still runs even when stat matches
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == files[0].resolve())
    with pytest.raises(ValueError, match="symbolic link"):
        reg.resolve(tokens[0])
