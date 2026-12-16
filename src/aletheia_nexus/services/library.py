"""Mutable local library metadata and journalled, identity-preserving file changes.

Acquisition records and parsed artifacts remain immutable.  The registry is a
locator, never an assertion that an unverified file is a verified paper.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from string import Formatter
from threading import RLock
from typing import Any
from uuid import uuid4

from aletheia_nexus.acquire.fulltext.storage import is_verified_record
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import (
    acquisition_sidecar_path,
    find_json_path,
    json_output_path,
)
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.organization import destination, filename_stem
from aletheia_nexus.library import _labels, scan_library, update_tags
from aletheia_nexus.services.title_rules import needs_chinese_title

from .scientific_text import scientific_filename_text
from .settings import atomic_replace

SCHEMA = "aletheia-nexus/workbench-library/v1"
TEMPLATES = {
    "原始标题": "{title_original}",
    "中文译名": "{title_zh}",
    "年份-中文译名": "{year}-{title_zh}",
    "年份-期刊-中文译名": "{year}-{journal}-{title_zh}",
    "第一作者-年份-中文译名": "{first_author}-{year}-{title_zh}",
}
FIELDS = frozenset(
    {"year", "journal", "first_author", "title_original", "title_zh", "custom_name"}
)
DEFAULT_VIEWS = {
    "标准文献视图": {
        "columns": [
            "title",
            "title_zh",
            "first_author",
            "year",
            "journal",
            "tags",
            "si_count",
            "parse_status",
        ]
    },
    "文件整理视图": {
        "columns": [
            "title",
            "custom_name",
            "filename",
            "folder",
            "path",
            "size",
            "si_count",
        ]
    },
    "获取管理视图": {
        "columns": [
            "title",
            "doi",
            "integrity",
            "download_source",
            "download_time",
            "si_count",
        ]
    },
    "科研处理视图": {
        "columns": [
            "title",
            "tags",
            "collections",
            "parse_status",
            "reading_status",
            "research_tasks",
        ]
    },
}


def _now():
    return datetime.now(timezone.utc).isoformat()


_LINK_FALLBACK_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EPERM", None),
        getattr(errno, "EXDEV", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EACCES", None),
    )
    if code is not None
)
_LINK_FALLBACK_WINERRORS = frozenset({1, 17, 50})


def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return True
    return bool(
        getattr(path.lstat(), "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _link_or_verified_copy(
    src: str | Path,
    dst: str | Path,
    *,
    expected_sha256: str | None = None,
) -> str:
    """Create a hard link when supported, or fall back to an fsynced verified copy."""
    src_path = Path(src)
    dst_path = Path(dst)
    if src_path.is_symlink() or (
        hasattr(src_path, "is_junction") and src_path.is_junction()
    ):
        raise ValueError("symbolic links are not permitted for library files")
    if dst_path.is_symlink() or (
        hasattr(dst_path, "is_junction") and dst_path.is_junction()
    ):
        raise ValueError("symbolic links are not permitted for library files")
    try:
        if _is_reparse_point(src_path):
            raise ValueError("symbolic links are not permitted for library files")
    except FileNotFoundError:
        raise
    try:
        if _is_reparse_point(dst_path):
            raise ValueError("symbolic links are not permitted for library files")
    except FileNotFoundError:
        pass
    try:
        if _is_reparse_point(dst_path.parent):
            raise ValueError("symbolic links are not permitted for library files")
    except FileNotFoundError:
        pass

    expected = expected_sha256 or sha256_file(src_path)
    try:
        os.link(src_path, dst_path)
        if sha256_file(dst_path) != expected:
            dst_path.unlink(missing_ok=True)
            raise ValueError("linked file hash verification failed")
        return expected
    except OSError as exc:
        if (
            exc.errno not in _LINK_FALLBACK_ERRNOS
            and getattr(exc, "winerror", None) not in _LINK_FALLBACK_WINERRORS
        ):
            raise

    created = False
    try:
        src_hasher = hashlib.sha256()
        dst_hasher = hashlib.sha256()
        with src_path.open("rb") as incoming, dst_path.open("xb") as outgoing:
            created = True
            while True:
                chunk = incoming.read(1024 * 1024)
                if not chunk:
                    break
                src_hasher.update(chunk)
                outgoing.write(chunk)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        if src_hasher.hexdigest() != expected:
            raise ValueError("source file changed during copy")
        with dst_path.open("rb") as verify_handle:
            while True:
                chunk = verify_handle.read(1024 * 1024)
                if not chunk:
                    break
                dst_hasher.update(chunk)
        if dst_hasher.hexdigest() != expected:
            raise ValueError("copied file hash verification failed")
        return expected
    except Exception:
        if created:
            dst_path.unlink(missing_ok=True)
        raise


def _write(path: Path, value):
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise ValueError("library files cannot be symbolic links")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".part")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_bytes(path, content):
    path = Path(path)
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise ValueError("library files cannot be symbolic links")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".part")
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _key(path: Path) -> str:
    # Explicitly case-fold on Linux as well; plans must remain portable to Windows.
    return str(path.absolute()).replace("\\", "/").casefold()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def collect_import_paths(value, recursive=False):
    """Collect explicitly supplied local PDFs without treating blank input as cwd."""
    text = str(value or "").strip()
    if not text:
        raise ValueError(
            "请先填写本地 PDF 或文件夹的完整路径；也可在上方选择或拖入 PDF。"
        )
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    if not text:
        raise ValueError("请先填写本地 PDF 或文件夹的完整路径。")
    incoming = Path(text).expanduser()
    if not incoming.is_absolute():
        raise ValueError("请填写绝对路径，例如 D:\\文献\\论文.pdf 或 D:\\文献。")
    try:
        if any(
            p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
            for p in (incoming, *incoming.parents)
        ):
            raise ValueError(
                "请选择实际文件或文件夹路径，不能通过符号链接或目录联接导入。"
            )
        incoming = incoming.resolve(strict=True)
        if incoming.is_file():
            if incoming.suffix.lower() != ".pdf":
                raise ValueError(
                    "所选文件不是 PDF，请选择 .pdf 文件或包含 PDF 的文件夹。"
                )
            return [incoming]
        if not incoming.is_dir():
            raise ValueError("该路径不是可导入的 PDF 文件或文件夹。")
        entries = incoming.rglob("*") if recursive else incoming.glob("*")
        paths = sorted(p for p in entries if p.is_file() and p.suffix.lower() == ".pdf")
    except FileNotFoundError as exc:
        raise ValueError(
            "路径不存在，请检查或重新复制本地 PDF/文件夹的完整路径。"
        ) from exc
    except OSError as exc:
        raise ValueError(
            "无法读取该路径，请检查访问权限以及文件夹是否仍然可用。"
        ) from exc
    if not paths:
        if recursive:
            raise ValueError("该文件夹及其子目录中没有 PDF 文件，请检查选择的文件夹。")
        raise ValueError(
            "该文件夹顶层没有 PDF；如果文件在子目录中，请勾选“包含子目录中的 PDF”后重试。"
        )
    return paths


class LibraryService:
    """One explicitly selected library root; persistent state is local JSON.

    ``reference_roots`` are additional task/checkpoint directories to audit before
    physical moves. Unknown references outside these roots cannot be audited.
    """

    def __init__(self, root, state_dir=None, *, reference_roots=(), relocations=None):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_dir = Path(state_dir or self.root / ".an-workbench").resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / "library.json"
        self.relocations = dict(relocations or {})
        self.reference_roots = tuple(Path(p).resolve() for p in reference_roots)
        self._lock = RLock()
        self._catalog = None
        self._catalog_fingerprint = None
        self._source_payloads = {}
        self._file_stats = {}
        self._last_rows = {}
        self._last_row_stats = {}
        self._last_attachments = {}
        if self.state_path.is_symlink() or self.state_dir.is_symlink():
            raise ValueError("library state must not be a symbolic link")

    def path(self, value, *, existing=False):
        candidate = Path(value)
        candidate = candidate if candidate.is_absolute() else self.root / candidate
        # Reject links, including links that resolve back into the permitted root.
        for part in (candidate, *candidate.parents):
            if part.is_symlink() or (
                hasattr(part, "is_junction") and part.is_junction()
            ):
                raise ValueError("symbolic links are not permitted for library files")
            if part == self.root:
                break
        target = candidate.resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("path is outside the selected library")
        if existing and not target.is_file():
            raise FileNotFoundError(target)
        return target

    def _relative(self, value):
        return self.path(value).relative_to(self.root).as_posix()

    def _invalidate_cache(self):
        self._catalog = None
        self._catalog_fingerprint = None
        self._source_payloads.clear()
        self._file_stats.clear()
        self._last_rows.clear()
        self._last_row_stats.clear()
        self._last_attachments.clear()

    def _same_root(self, other_root) -> bool:
        if not isinstance(other_root, str) or not other_root.strip():
            return False
        try:
            resolved = Path(other_root).resolve()
        except OSError:
            return False
        if os.name == "nt":
            return _key(resolved) == _key(self.root)
        return resolved == self.root

    def _paths_equal(self, a, b) -> bool:
        if a is None and b is None:
            return True
        if a is None or b is None:
            return False
        try:
            pa = self.path(a)
            pb = self.path(b)
        except (ValueError, OSError):
            return str(a) == str(b)
        if os.name == "nt":
            return _key(pa) == _key(pb)
        return pa == pb

    def _load(self):
        if not self.state_path.exists():
            return {
                "schema": SCHEMA,
                "papers": {},
                "attachments": {},
                "selection": [],
                "collections": {},
                "filters": {},
                "views": deepcopy(DEFAULT_VIEWS),
                "tag_groups": {},
                "templates": deepcopy(TEMPLATES),
                "reference_adapters": [],
            }
        state = _read(self.state_path)
        if not isinstance(state, dict) or state.get("schema") != SCHEMA:
            raise ValueError("unsupported library registry schema")
        return state

    def _populate_row_attachments(
        self,
        row: dict[str, Any],
        state: dict[str, Any],
        legacy_supplements: list[dict[str, Any]],
        warnings_out: list[dict[str, Any]],
    ) -> list[str]:
        from aletheia_nexus.services.supplement_evidence import (
            validate_inventory_payload,
            verify_attachment_receipt_file,
        )

        extra_stat_paths: list[str] = []
        main_sidecar_sha: str | None = None
        try:
            _, main_sidecar_sha = self._source_payload(row["sidecar_path"])
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            main_sidecar_sha = None

        pdf_path_obj = Path(str(row["pdf_path"]))
        inv_path = (
            pdf_path_obj.parent
            / "SI"
            / "json"
            / f"{pdf_path_obj.stem}.si-inventory.json"
        )
        extra_stat_paths.append(str(inv_path))
        inv_entries_by_sr: dict[str, dict[str, Any]] = {}
        inv_entries_by_path: dict[str, dict[str, Any]] = {}
        inv_corrupt = False
        if (
            inv_path.exists()
            or inv_path.is_symlink()
            or (hasattr(inv_path, "is_junction") and inv_path.is_junction())
        ):
            try:
                safe_inv = self.path(inv_path, existing=True)
                raw_inv_text = safe_inv.read_text(encoding="utf-8")
                parsed_inv = json.loads(raw_inv_text)
                validated_inv, _ = validate_inventory_payload(
                    parsed_inv, expected_doi=row.get("doi")
                )
                if validated_inv is None:
                    inv_corrupt = True
                    row["si_inventory_status"] = "INVALID_INVENTORY"
                    warnings_out.append(
                        {
                            "sidecar": str(inv_path),
                            "paper_id": row["id"],
                            "error": "SI 批次清单（.si-inventory.json）格式或校验无效，请人工核对。",
                        }
                    )
                else:
                    row["si_inventory_status"] = "VALID"
                    for entry in validated_inv.get("entries") or ():
                        if not isinstance(entry, dict):
                            continue
                        deliv = entry.get("delivery")
                        if not isinstance(deliv, dict):
                            continue
                        if deliv.get("status") not in {"SAVED", "REUSED"}:
                            continue
                        sr_val = deliv.get("source_record")
                        if isinstance(sr_val, str) and sr_val:
                            inv_entries_by_sr[_key(Path(sr_val))] = entry
                        dp_val = deliv.get("path")
                        if isinstance(dp_val, str) and dp_val:
                            inv_entries_by_path[_key(Path(dp_val))] = entry
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                inv_corrupt = True
                row["si_inventory_status"] = "INVALID_INVENTORY"
                warnings_out.append(
                    {
                        "sidecar": str(inv_path),
                        "paper_id": row["id"],
                        "error": "SI 批次清单（.si-inventory.json）无法读取或路径不安全，请人工核对。",
                    }
                )

        attached: dict[str, dict[str, Any]] = {}
        raw_attachments = state.get("attachments") or {}
        for attachment_id, info in raw_attachments.items():
            if not isinstance(info, dict) or info.get("parent_id") != row["id"]:
                continue
            item: dict[str, Any] = deepcopy(info)
            item["id"] = attachment_id
            file_issue: str | None = None
            receipt_issue: str | None = None
            att_path: Path | None = None
            try:
                att_path = self.path(info["path"])
                item["path"] = str(att_path)
                extra_stat_paths.append(item["path"])
                item["pdf_path"] = (
                    item["path"] if att_path.suffix.lower() == ".pdf" else None
                )
                item["exists"] = att_path.is_file()
            except ValueError:
                item["path"] = str(info.get("path") or "")
                item["pdf_path"] = None
                item["exists"] = False
                file_issue = "UNSAFE_PATH"
                warnings_out.append(
                    {
                        "paper_id": row["id"],
                        "attachment_path": item["path"],
                        "error": "附件路径包含符号链接或超出文库根目录，请人工核对。",
                    }
                )
            if item.get("sidecar"):
                try:
                    item["sidecar_path"] = str(self.path(item["sidecar"]))
                except ValueError:
                    file_issue = file_issue or "UNSAFE_PATH"
            if att_path is not None:
                if not item["exists"]:
                    file_issue = "MISSING_FILE"
                    warnings_out.append(
                        {
                            "paper_id": row["id"],
                            "attachment_path": item["path"],
                            "error": "已登记的 SI 附件文件缺失，请通过恢复入口核对或补齐。",
                        }
                    )
                else:
                    try:
                        if sha256_file(att_path) != info.get("sha256"):
                            file_issue = "CORRUPT_FILE"
                            warnings_out.append(
                                {
                                    "paper_id": row["id"],
                                    "attachment_path": item["path"],
                                    "error": "附件文件哈希与文库记录不一致，可能已被修改或损坏，请人工核对。",
                                }
                            )
                    except OSError:
                        file_issue = "CORRUPT_FILE"

            source_receipt: Path | None = None
            raw_source = info.get("source")
            if isinstance(raw_source, str):
                try:
                    source_receipt = self.path(raw_source)
                    item["source"] = str(source_receipt)
                    extra_stat_paths.append(item["source"])
                    item["source_status"] = (
                        "PRESENT" if source_receipt.is_file() else "MISSING"
                    )
                except ValueError:
                    item["source_status"] = "UNSAFE"
                    receipt_issue = "UNSAFE_PATH"
                if item["source_status"] != "PRESENT":
                    if receipt_issue is None:
                        receipt_issue = "MISSING_RECEIPT"
                    warnings_out.append(
                        {
                            "sidecar": item["source"],
                            "paper_id": row["id"],
                            "attachment_path": item["path"],
                            "error": "附件的独立来源记录缺失或路径不安全。请恢复原始来源记录；正文状态保持独立，不会因此降级或伪造附件来源。",
                        }
                    )
                else:
                    assert source_receipt is not None
                    from aletheia_nexus.content.gate import ParserInput

                    expected_parent_obj: ParserInput | None = None
                    if (
                        isinstance(row.get("pdf_sha256"), str)
                        and isinstance(row.get("article_id"), str)
                        and main_sidecar_sha is not None
                        and isinstance(row.get("pdf_path"), str)
                        and isinstance(row.get("sidecar_path"), str)
                    ):
                        expected_parent_obj = ParserInput(
                            pdf_path=Path(str(row["pdf_path"])),
                            sidecar_path=Path(str(row["sidecar_path"])),
                            doi=row.get("doi")
                            if isinstance(row.get("doi"), str)
                            else None,
                            pdf_sha256=str(row["pdf_sha256"]),
                            sidecar_sha256=main_sidecar_sha,
                            page_count=1,
                            acquisition_schema=str(row.get("acquisition_schema") or ""),
                            article_id=str(row["article_id"]),
                        )
                    rc_check = verify_attachment_receipt_file(
                        source_receipt,
                        expected_parent=expected_parent_obj,
                        expected_doi=row.get("doi")
                        if isinstance(row.get("doi"), str)
                        else None,
                        expected_role=info.get("role"),
                        expected_sha256=info.get("sha256"),
                        roots=(self.root,),
                        standalone=False,
                    )
                    if not rc_check["valid"]:
                        receipt_issue = str(rc_check.get("issue") or "INVALID_RECEIPT")
                        warnings_out.append(
                            {
                                "sidecar": item["source"],
                                "paper_id": row["id"],
                                "attachment_path": item["path"],
                                "error": str(
                                    rc_check.get("reason")
                                    or "附件来源回执校验失败，请人工核对。"
                                ),
                            }
                        )
                    else:
                        rc_data = rc_check.get("data")
                        rc_parent = (
                            rc_data.get("parent") if isinstance(rc_data, dict) else None
                        )
                        if isinstance(rc_parent, dict):
                            parent_doi_ok = True
                            rc_doi = rc_parent.get("doi")
                            if (
                                isinstance(rc_doi, str)
                                and rc_doi.strip()
                                and isinstance(row.get("doi"), str)
                                and row["doi"].strip()
                            ):
                                try:
                                    parent_doi_ok = normalize_doi(
                                        rc_doi
                                    ) == normalize_doi(row["doi"])
                                except (TypeError, ValueError):
                                    parent_doi_ok = False
                            if (
                                rc_parent.get("pdf_sha256") != row["pdf_sha256"]
                                or rc_parent.get("article_id") != row["article_id"]
                                or (
                                    main_sidecar_sha is not None
                                    and rc_parent.get("sidecar_sha256")
                                    != main_sidecar_sha
                                )
                                or not parent_doi_ok
                            ):
                                receipt_issue = "PARENT_MISMATCH"
                                warnings_out.append(
                                    {
                                        "sidecar": item["source"],
                                        "paper_id": row["id"],
                                        "attachment_path": item["path"],
                                        "error": "附件来源回执中的父论文身份与当前正文不一致，请人工核对。",
                                    }
                                )

            if receipt_issue is None and not inv_corrupt:
                inv_entry = (
                    inv_entries_by_sr.get(_key(source_receipt))
                    if source_receipt is not None
                    else None
                )
                if inv_entry is None and att_path is not None:
                    inv_entry = inv_entries_by_path.get(_key(att_path))
                if inv_entry is not None:
                    inv_deliv = inv_entry["delivery"]
                    if (
                        isinstance(inv_deliv.get("sha256"), str)
                        and inv_deliv["sha256"] != info.get("sha256")
                    ) or (
                        isinstance(inv_entry.get("role"), str)
                        and inv_entry["role"] != info.get("role")
                    ):
                        receipt_issue = "INVENTORY_MISMATCH"
                        warnings_out.append(
                            {
                                "sidecar": str(inv_path),
                                "paper_id": row["id"],
                                "attachment_path": item["path"],
                                "error": "附件与 SI 批次清单（.si-inventory.json）中的哈希或角色不一致，请人工核对。",
                            }
                        )

            integrity_status = file_issue or receipt_issue or "VERIFIED"
            item["integrity_status"] = integrity_status
            item["valid"] = integrity_status == "VERIFIED"
            attached[str(info["sha256"]) + ":" + str(info["role"])] = item

        for supplement in legacy_supplements:
            path = Path(str(supplement["pdf_path"]))
            extra_stat_paths.append(str(path))
            supplement_source, _ = self._source_payload(supplement["sidecar_path"])
            digest = str(supplement_source["retrieval"]["sha256"])
            exists = path.is_file()
            leg_issue: str | None = None
            if not exists:
                leg_issue = "MISSING_FILE"
            else:
                try:
                    if sha256_file(path) != digest:
                        leg_issue = "CORRUPT_FILE"
                        warnings_out.append(
                            {
                                "paper_id": row["id"],
                                "attachment_path": str(path),
                                "error": "旧 SI 附件文件哈希与来源记录不一致，可能已被修改或损坏，请人工核对。",
                            }
                        )
                except OSError:
                    leg_issue = "CORRUPT_FILE"
            leg_status = leg_issue or "VERIFIED"
            attached.setdefault(
                digest + ":SUPPLEMENT",
                {
                    "id": "attachment_" + digest[:24],
                    "path": str(path),
                    "pdf_path": str(path),
                    "sidecar_path": supplement["sidecar_path"],
                    "role": "SUPPLEMENT",
                    "sha256": digest,
                    "exists": exists,
                    "identity_basis": "local_declared",
                    "integrity_status": leg_status,
                    "valid": leg_status == "VERIFIED",
                },
            )
        row["attachments"] = list(attached.values())
        row["si_count"] = sum(a["role"] == "SUPPLEMENT" for a in attached.values())
        return extra_stat_paths

    def attachment_bindings_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a locked, read-only deep copy of raw attachment bindings."""
        with self._locked():
            state = self._load()
            attachments = state.get("attachments")
            if not isinstance(attachments, dict):
                raise ValueError("corrupt library attachments registry")
            return deepcopy(attachments)

    @contextmanager
    def _locked(self):
        with self._lock:
            lock_path = self.state_dir / "library.lock"
            if lock_path.is_symlink():
                raise ValueError("library lock must not be a symbolic link")
            handle = lock_path.open("a+b")
            try:
                if handle.seek(0, 2) == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
            finally:
                handle.close()

    def _source_payload(self, path, *, trust_cached_stat: bool = False):
        path = Path(path)
        stat = self._file_stats.get(str(path)) if trust_cached_stat else None
        if stat is None:
            current = path.stat()
            stat = (current.st_mtime_ns, current.st_size, current.st_ino)
            self._file_stats[str(path)] = stat
        cached = self._source_payloads.get(str(path))
        if cached is None or cached[0] != stat:
            cached = (stat, _read(path), sha256_file(path))
            self._source_payloads[str(path)] = cached
        return cached[1], cached[2]

    def _id(self, row):
        payload, source_hash = self._source_payload(row["sidecar_path"])
        material = payload["retrieval"]["sha256"] + ":" + source_hash
        return "paper_" + hashlib.sha256(material.encode()).hexdigest()[:24]

    def _source_fingerprint(self):
        """Stat source files; reuse checked rows until file identity/stat changes.

        Mutations and parsing always recheck hashes independently. The cache keeps
        changing metadata or a table selection from rereading hundreds of PDFs.
        """
        entries = []
        for sidecar in sorted(self.root.rglob("*.acquisition.json")):
            if sidecar.is_relative_to(self.state_dir):
                continue
            pdf = sidecar.with_name(
                sidecar.name.removesuffix(".acquisition.json") + ".pdf"
            )
            if sidecar.parent.name == "json" and not pdf.exists():
                pdf = sidecar.parent.parent / pdf.name
            labels = find_json_path(pdf.with_suffix(".library.json"))
            for path in (sidecar, pdf, labels):
                try:
                    stat = path.stat()
                    self._file_stats[str(path)] = (
                        stat.st_mtime_ns,
                        stat.st_size,
                        stat.st_ino,
                    )
                    entries.append(
                        (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
                    )
                except OSError:
                    self._file_stats[str(path)] = None
                    entries.append((str(path), None))
        return tuple(entries)

    def scan(
        self,
        *,
        query=None,
        folder=None,
        tags=(),
        tag_mode="AND",
        ids=None,
        parsed=None,
        untranslated=False,
        collection=None,
        refresh=False,
        **_,
    ):
        """Return paper rows; supplements are nested and never counted as papers.

        Existing sidecar scanning is reused and does not load parsed PDF contents.
        Content hashes are checked by the existing scanner; no filename identity.
        """
        with self._locked():
            state = self._load()
            fingerprint = self._source_fingerprint()
            catalog_changed = (
                refresh
                or self._catalog is None
                or fingerprint != self._catalog_fingerprint
            )
            if refresh:
                self._source_payloads.clear()
            if catalog_changed:
                self._catalog = scan_library(self.root)
                self._catalog_fingerprint = fingerprint
            result = deepcopy(self._catalog)
            rows, supplements = [], []
            changed = False
            preferred_locations = {
                paper_id: info.get("pdf") for paper_id, info in state["papers"].items()
            }
            for row in result["items"]:
                try:
                    if catalog_changed:
                        self.path(row["pdf_path"])
                        self.path(row["sidecar_path"], existing=True)
                    if Path(row["pdf_path"]).is_relative_to(self.state_dir):
                        continue
                    if row["document_role"] != "ARTICLE":
                        supplements.append(row)
                        continue
                    paper_id = self._id(row)
                    state["papers"].setdefault(
                        paper_id, {"metadata": {}, "aliases": []}
                    )
                    source, _ = self._source_payload(row["sidecar_path"])
                    rows.append(self._build_paper_row(state, paper_id, row, source))
                except (OSError, ValueError, KeyError) as exc:
                    result["warnings"].append(
                        {"sidecar": row["sidecar_path"], "error": str(exc)}
                    )
            # Byte-identical, identically declared copies have one stable paper
            # identity. Keep a deterministic locator and expose every extra copy
            # instead of giving AG Grid repeated row IDs or double-counting papers.
            grouped = {}
            for row in rows:
                grouped.setdefault(row["id"], []).append(row)
            rows = []
            for paper_id, copies in grouped.items():
                preferred = preferred_locations.get(paper_id)
                chosen = next(
                    (
                        row
                        for row in copies
                        if Path(row["pdf_path"]).relative_to(self.root).as_posix()
                        == preferred
                    ),
                    copies[0],
                )
                chosen["duplicate_paths"] = [
                    row["pdf_path"] for row in copies if row is not chosen
                ]
                if chosen["duplicate_paths"]:
                    result["warnings"].append(
                        {
                            "paper_id": paper_id,
                            "error": "identical source copies share one paper identity",
                            "paths": chosen["duplicate_paths"],
                        }
                    )
                if (
                    state["papers"][paper_id].get("pdf")
                    != Path(chosen["pdf_path"]).relative_to(self.root).as_posix()
                ):
                    changed = True
                state["papers"][paper_id].update(
                    pdf=Path(chosen["pdf_path"]).relative_to(self.root).as_posix(),
                    sidecar=Path(chosen["sidecar_path"])
                    .relative_to(self.root)
                    .as_posix(),
                )
                rows.append(chosen)
            # A DOI can have distinct PDFs or source declarations. Report the
            # relationship without merging their IDs, evidence or selection.
            doi_groups = {}
            for row in rows:
                if not row.get("doi"):
                    continue
                try:
                    doi = normalize_doi(row["doi"])
                except (TypeError, ValueError):
                    continue
                doi_groups.setdefault(doi, []).append(row["id"])
            for doi, paper_ids in doi_groups.items():
                if len(paper_ids) > 1:
                    result["warnings"].append(
                        {
                            "error": "相同 DOI 存在多个来源或版本，请核对。",
                            "doi": doi,
                            "paper_ids": paper_ids,
                            "count": len(paper_ids),
                        }
                    )
            # Explicit registry ownership has priority across the entire library,
            # not merely within the row being rendered. A legacy parent record
            # lacks the main sidecar hash and cannot distinguish two declarations
            # of identical PDF bytes. Never infer which declaration owns its SI.
            explicit_paths = {
                # Reserve the registered name without following the file. Each
                # row validates its own paths and reports unsafe SI separately.
                _key(self.root / os.path.normpath(info["path"]))
                for info in state["attachments"].values()
            }
            legacy_by_parent = {row["id"]: [] for row in rows}
            for supplement in supplements:
                if _key(Path(supplement["pdf_path"])) in explicit_paths:
                    continue
                parent = supplement.get("parent") or {}
                matches = [
                    row["id"]
                    for row in rows
                    if parent.get("pdf_sha256") == row["pdf_sha256"]
                    and parent.get("article_id") == row["article_id"]
                ]
                if len(matches) == 1:
                    legacy_by_parent[matches[0]].append(supplement)
                else:
                    result["warnings"].append(
                        {
                            "sidecar": supplement["sidecar_path"],
                            "attachment_path": supplement["pdf_path"],
                            "candidate_ids": matches,
                            "error": "旧 SI 父文身份存在歧义，未自动关联；请从正确正文详情明确登记此附件。"
                            if matches
                            else "旧 SI 在当前文库中找不到对应父文，未自动关联；请恢复正文或明确检查父文身份。",
                        }
                    )
            assert isinstance(result, dict)
            scan_warnings: list[dict[str, Any]] = result["warnings"]
            attachment_stat_paths: dict[str, list[str]] = {}
            for row in rows:
                attachment_stat_paths[row["id"]] = self._populate_row_attachments(
                    row, state, legacy_by_parent[row["id"]], scan_warnings
                )
            if changed:
                _write(self.state_path, state)
            self._last_rows = {row["id"]: deepcopy(row) for row in rows}

            def _stat_tuple(p_str: str) -> tuple[int, int, int] | None:
                if p_str in self._file_stats:
                    return self._file_stats[p_str]
                try:
                    st = Path(p_str).stat()
                    return (st.st_mtime_ns, st.st_size, st.st_ino)
                except OSError:
                    return None

            self._last_row_stats = {
                row["id"]: {
                    path: _stat_tuple(path)
                    for path in (
                        row["pdf_path"],
                        row["sidecar_path"],
                        str(
                            find_json_path(
                                Path(row["pdf_path"]).with_suffix(".library.json")
                            )
                        ),
                        *attachment_stat_paths.get(row["id"], ()),
                    )
                }
                for row in rows
            }
            self._last_attachments = deepcopy(state["attachments"])
            filtered = []
            selected_ids = set(ids) if ids is not None else None
            if collection:
                members = set(state["collections"].get(collection, []))
                selected_ids = (
                    members if selected_ids is None else selected_ids & members
                )
            for row in rows:
                if selected_ids is not None and row["id"] not in selected_ids:
                    continue
                if folder and not (
                    row["folder"] == folder or row["folder"].startswith(folder + "/")
                ):
                    continue
                if tags:
                    checks = [tag in row["tags"] for tag in tags]
                    if not (all(checks) if tag_mode.upper() == "AND" else any(checks)):
                        continue
                if parsed is not None:
                    if type(parsed) is bool:
                        if (row["parse_status"] in {"PARSED", "PARTIAL"}) != parsed:
                            continue
                    elif parsed in {"PARSED", "PARTIAL", "FAILED", "UNPARSED"}:
                        if row["parse_status"] != parsed:
                            continue
                    else:
                        raise ValueError(
                            "解析状态筛选无效，请选择完成、部分、失败或尚未解析"
                        )
                if untranslated and not needs_chinese_title(row):
                    continue
                if (
                    query
                    and query.casefold()
                    not in " ".join(
                        str(row.get(k) or "")
                        for k in (
                            "title",
                            "title_zh",
                            "custom_name",
                            "doi",
                            "filename",
                            "tags",
                        )
                    ).casefold()
                ):
                    continue
                filtered.append(row)
            return {
                "root": str(self.root),
                "items": filtered,
                "warnings": result["warnings"],
                "total": len(rows),
                "filtered": len(filtered),
            }

    def _get_cached_unlocked(self, state: dict, paper_id: str) -> dict | None:
        cached = self._last_rows.get(paper_id)
        stored = state["papers"].get(paper_id)
        valid = bool(cached and stored)
        if valid:
            valid = (
                str(self.root / stored["pdf"]) == cached["pdf_path"]
                and state["attachments"] == self._last_attachments
            )
        if valid:
            for path, expected in self._last_row_stats.get(paper_id, {}).items():
                try:
                    st = Path(path).stat()
                    actual = (st.st_mtime_ns, st.st_size, st.st_ino)
                except OSError:
                    actual = None
                if actual != expected:
                    valid = False
                    break
        if not valid:
            return None
        row = deepcopy(cached)
        meta = deepcopy(stored.get("metadata", {}))
        source, _ = self._source_payload(row["sidecar_path"])
        target, org = source.get("target", {}), source.get("organization", {})
        authors = (
            meta.get("authors") or target.get("authors") or org.get("authors") or []
        )
        if isinstance(authors, str):
            authors = [authors]
        first = authors[0] if authors else ""
        if isinstance(first, dict):
            first = (
                first.get("name")
                or " ".join(
                    str(first.get(k) or "") for k in ("given", "family")
                ).strip()
            )
        row.update(
            metadata=meta,
            title_zh=meta.get("title_zh", ""),
            translation=deepcopy(meta.get("translation", {})),
            custom_name=meta.get("custom_name", ""),
            authors=authors,
            first_author=first,
            year=meta.get("year") or target.get("year") or org.get("year") or "",
            journal=meta.get("journal")
            or target.get("journal")
            or org.get("journal")
            or "",
            parse_status=meta.get("parse_status", "UNPARSED"),
            parse_manual_review_required=bool(
                meta.get("parse_manual_review_required", False)
            ),
            ocr_status=meta.get("ocr_status", "UNKNOWN"),
            reading_status=meta.get("reading_status", "未读"),
            research_tasks=deepcopy(meta.get("research_tasks", [])),
            collections=[
                name
                for name, members in state["collections"].items()
                if paper_id in members
            ],
        )
        for attachment in row["attachments"]:
            attachment["exists"] = Path(attachment["path"]).is_file()
        return row

    def _cache_single_row_unlocked(
        self, state: dict, row: dict, attachment_paths: list[str]
    ) -> None:
        if state["attachments"] != self._last_attachments:
            self._last_rows.clear()
            self._last_row_stats.clear()
            self._last_attachments = deepcopy(state["attachments"])
        pid = row["id"]
        self._last_rows[pid] = deepcopy(row)
        paths = (
            row["pdf_path"],
            row["sidecar_path"],
            str(find_json_path(Path(row["pdf_path"]).with_suffix(".library.json"))),
            *attachment_paths,
        )
        stats: dict[str, tuple[int, int, int] | None] = {}
        for p in paths:
            try:
                st = Path(p).stat()
                stats[p] = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                stats[p] = None
        self._last_row_stats[pid] = stats

    def has_relocated_main_files(self, paper_id: str, old_pdf: Path) -> bool:
        """Check recorded paths for diagnostics only, even if a scan rejected them."""
        with self._locked():
            stored = self._load()["papers"].get(paper_id)
            if not stored or self._relative(old_pdf) not in stored.get("aliases", ()):
                return False
            return all(
                isinstance(stored.get(key), str) and self.path(stored[key]).is_file()
                for key in ("pdf", "sidecar")
            )

    def get(self, paper_id):
        # Per-title translation and selection actions must not rescan every PDF.
        # A row cache only serves metadata; file mutations and research material
        # loading always perform their own full source/hash validation.
        with self._locked():
            state = self._load()
            cached = self._get_cached_unlocked(state, paper_id)
            if cached is not None:
                return cached
            stored = state["papers"].get(paper_id)
            rel_pdf = stored.get("pdf") if isinstance(stored, dict) else None
            if isinstance(rel_pdf, str) and rel_pdf:
                try:
                    row = self._find_by_pdf_path_unlocked(state, self.root / rel_pdf)
                except (OSError, ValueError):
                    row = None
                if row is not None and row.get("id") == paper_id:
                    return row
        return next((r for r in self.scan()["items"] if r["id"] == paper_id), None)

    def get_many(self, paper_ids) -> list[dict]:
        """Look up multiple paper rows by ID without scanning unrelated library papers."""
        ordered_ids = list(dict.fromkeys(str(pid) for pid in paper_ids if pid))
        if not ordered_ids:
            return []
        found: dict[str, dict] = {}
        missing: list[str] = []
        with self._locked():
            state = self._load()
            for pid in ordered_ids:
                cached = self._get_cached_unlocked(state, pid)
                if cached is not None:
                    found[pid] = cached
                    continue
                stored = state["papers"].get(pid)
                rel_pdf = stored.get("pdf") if isinstance(stored, dict) else None
                if isinstance(rel_pdf, str) and rel_pdf:
                    try:
                        row = self._find_by_pdf_path_unlocked(
                            state, self.root / rel_pdf
                        )
                    except (OSError, ValueError):
                        row = None
                    if row is not None and row.get("id") == pid:
                        found[pid] = row
                        continue
                missing.append(pid)
        if missing:
            by_id = {r["id"]: r for r in self.scan()["items"]}
            for pid in missing:
                if pid in by_id:
                    found[pid] = by_id[pid]
        return [found[pid] for pid in ordered_ids if pid in found]

    def _build_paper_row(
        self, state: dict, paper_id: str, row: dict, source: dict
    ) -> dict:
        stored = state["papers"].setdefault(paper_id, {"metadata": {}, "aliases": []})
        meta = stored.get("metadata", {})
        target = source.get("target", {})
        org = source.get("organization", {})
        authors = (
            meta.get("authors") or target.get("authors") or org.get("authors") or []
        )
        if isinstance(authors, str):
            authors = [authors]
        first = authors[0] if authors else ""
        if isinstance(first, dict):
            first = (
                first.get("name")
                or " ".join(
                    str(first.get(k) or "") for k in ("given", "family")
                ).strip()
            )
        path = Path(row["pdf_path"])
        return {
            **row,
            "id": paper_id,
            "title_original": row["title"],
            "title_zh": meta.get("title_zh", ""),
            "translation": deepcopy(meta.get("translation", {})),
            "custom_name": meta.get("custom_name", ""),
            "metadata": deepcopy(meta),
            "authors": authors,
            "first_author": first,
            "year": meta.get("year") or target.get("year") or org.get("year") or "",
            "journal": meta.get("journal")
            or target.get("journal")
            or org.get("journal")
            or "",
            "filename": path.name,
            "path": str(path),
            "size": path.stat().st_size if path.is_file() else None,
            "pdf_sha256": source["retrieval"]["sha256"],
            "article_id": target.get("article_id")
            or (
                "doi:" + row["doi"]
                if row["doi"]
                else "an:source:sha256:" + source["retrieval"]["sha256"]
            ),
            "download_source": source.get("retrieval", {}).get("final_url")
            or source.get("retrieval", {}).get("url")
            or source.get("retrieval", {}).get("transport", ""),
            "download_time": source.get("retrieval", {}).get("retrieved_at")
            or source.get("retrieved_at")
            or source.get("created_at")
            or "",
            "parse_status": meta.get("parse_status", "UNPARSED"),
            "parse_manual_review_required": bool(
                meta.get("parse_manual_review_required", False)
            ),
            "ocr_status": meta.get("ocr_status", "UNKNOWN"),
            "reading_status": meta.get("reading_status", "未读"),
            "research_tasks": meta.get("research_tasks", []),
            "collections": [
                name
                for name, members in state["collections"].items()
                if paper_id in members
            ],
            "attachments": [],
        }

    def find_by_pdf_path(self, pdf_path: str | Path) -> dict | None:
        """Look up a single verified/registered article row without scanning the whole library."""
        with self._locked():
            state = self._load()
            return self._find_by_pdf_path_unlocked(state, pdf_path)

    def _find_by_pdf_path_unlocked(
        self, state: dict, pdf_path: str | Path
    ) -> dict | None:
        try:
            pdf = self.path(pdf_path)
        except (OSError, ValueError):
            return None
        if not pdf.is_file() or pdf.is_relative_to(self.state_dir):
            return None
        sidecar = acquisition_sidecar_path(pdf)
        try:
            sidecar = self.path(sidecar, existing=True)
        except (OSError, ValueError):
            return None
        try:
            payload, source_hash = self._source_payload(sidecar)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        local = payload.get("schema") == "aletheia-nexus/local-document/v1"
        if payload.get("status") != ("REGISTERED" if local else "VERIFIED"):
            return None
        if not local and not is_verified_record(payload):
            return None
        try:
            if local:
                validate_parser_input(pdf, sidecar_path=sidecar)
            role = payload.get("identity_validation", {}).get(
                "document_role", "ARTICLE"
            )
            if role != "ARTICLE":
                return None
            expected_sha256 = payload["retrieval"]["sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        paper_id = (
            "paper_"
            + hashlib.sha256(
                (expected_sha256 + ":" + source_hash).encode()
            ).hexdigest()[:24]
        )
        stored_entry = state["papers"].get(paper_id)
        rel_pdf = self._relative(pdf)
        if (
            stored_entry is not None
            and stored_entry.get("pdf") == rel_pdf
            and paper_id in self._last_rows
        ):
            fast = self._get_cached_unlocked(state, paper_id)
            if fast is not None and Path(fast["pdf_path"]) == pdf:
                return fast
        organization = payload.get("organization") or {}
        title = (
            organization.get("title")
            or payload.get("target", {}).get("expected_title")
            or payload.get("target", {}).get("title")
            or ""
        )
        doi = payload.get("target", {}).get("doi")
        tags = organization.get("tags", [])
        if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
            return None
        try:
            tags = _labels(pdf, expected_sha256, tags)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        relative_folder = pdf.parent.relative_to(self.root).as_posix()
        relative_folder = "" if relative_folder == "." else relative_folder
        digest = sha256_file(pdf)
        integrity = "verified" if digest == expected_sha256 else "hash_mismatch"
        base_row = {
            "doi": doi,
            "title": title,
            "folder": relative_folder,
            "tags": tags,
            "pdf_path": str(pdf),
            "sidecar_path": str(sidecar),
            "integrity": integrity,
            "document_role": role,
            "identity_basis": "local_declared" if local else "acquisition_verified",
            "parent": payload.get("parent"),
        }
        stored = state["papers"].setdefault(paper_id, {"metadata": {}, "aliases": []})
        if stored.get("pdf") != rel_pdf or stored.get("sidecar") != self._relative(
            sidecar
        ):
            stored.update(pdf=rel_pdf, sidecar=self._relative(sidecar))
            _write(self.state_path, state)
            self._catalog_fingerprint = None
        row = self._build_paper_row(state, paper_id, base_row, payload)
        # Use the same receipt, inventory and hash checks as a full scan.
        attachment_paths = self._populate_row_attachments(row, state, [], [])
        self._cache_single_row_unlocked(state, row, attachment_paths)
        return row

    def update_metadata(
        self, paper_id, *, allow_manual_replacement: bool = False, **fields
    ):
        if type(allow_manual_replacement) is not bool:
            raise ValueError("allow_manual_replacement must be a boolean")
        if any(
            k in fields
            for k in ("title", "title_original", "doi", "pdf_sha256", "article_id")
        ):
            raise ValueError("original bibliographic identity is immutable")
        json.dumps(fields, allow_nan=False)
        with self._locked():
            state = self._load()
            if paper_id not in state["papers"]:
                raise KeyError(paper_id)
            meta = state["papers"][paper_id]["metadata"]
            old_translation = meta.get("translation") or {}
            new_translation = fields.get("translation") or {}
            if (
                not allow_manual_replacement
                and (
                    old_translation.get("confirmed")
                    or old_translation.get("source") == "manual"
                )
                and "title_zh" in fields
                and fields["title_zh"] != meta.get("title_zh")
            ):
                if (
                    not new_translation.get("confirmed")
                    and new_translation.get("source") != "manual"
                ):
                    raise ValueError(
                        "a confirmed/manual translation requires explicit manual replacement"
                    )
            meta.update(deepcopy(fields))
            meta["updated_at"] = _now()
            _write(self.state_path, state)
            return deepcopy(meta)

    def replace_translation(
        self,
        paper_id: str,
        *,
        title_zh: str,
        translation: dict,
        expected_title_zh: str | None,
        expected_translation_updated_at: str | None,
        allow_override_manual: bool = False,
    ) -> dict:
        """Atomically replace a paper's Chinese title with CAS concurrency protection.

        If the stored ``(title_zh, translation.updated_at)`` changed since the
        caller's frozen snapshot, no write occurs and the concurrent edit wins.
        Replacing a manual/confirmed translation additionally requires explicit
        ``allow_override_manual=True``.
        """
        if type(allow_override_manual) is not bool:
            raise ValueError("allow_override_manual must be a boolean")
        if (
            not isinstance(title_zh, str)
            or not title_zh.strip()
            or len(title_zh.strip()) > 5000
        ):
            raise ValueError("translation must contain 1–5000 characters")
        if not isinstance(translation, dict):
            raise ValueError("translation metadata must be an object")
        json.dumps({"title_zh": title_zh, "translation": translation}, allow_nan=False)
        with self._locked():
            state = self._load()
            if paper_id not in state["papers"]:
                raise KeyError(paper_id)
            meta = state["papers"][paper_id]["metadata"]
            current_title_zh = str(meta.get("title_zh") or "")
            current_trans = (
                meta.get("translation")
                if isinstance(meta.get("translation"), dict)
                else {}
            )
            current_updated_at = current_trans.get("updated_at")
            current_is_manual = bool(
                current_title_zh
                and (
                    current_trans.get("confirmed")
                    or current_trans.get("source") == "manual"
                )
            )
            exp_title = "" if expected_title_zh is None else str(expected_title_zh)
            if (
                current_title_zh != exp_title
                or current_updated_at != expected_translation_updated_at
            ):
                return {
                    "status": (
                        "CONCURRENT_MANUAL_EDIT"
                        if current_is_manual
                        else "CONCURRENT_EDIT"
                    ),
                    "written": False,
                    "current_title_zh": current_title_zh,
                    "current_translation": deepcopy(current_trans),
                }
            if current_is_manual and not allow_override_manual:
                raise ValueError(
                    "a confirmed/manual translation requires explicit manual replacement"
                )
            meta["title_zh"] = title_zh.strip()
            meta["translation"] = deepcopy(translation)
            meta["updated_at"] = _now()
            _write(self.state_path, state)
            return {
                "status": "WRITTEN",
                "written": True,
                "metadata": deepcopy(meta),
            }

    def update_tags(self, ids, *, add=(), remove=()):
        result = {}
        by_id = {r["id"]: r for r in self.scan()["items"]}
        for paper_id in dict.fromkeys(ids):
            row = by_id.get(paper_id)
            if row is None:
                raise KeyError(paper_id)
            result[paper_id] = update_tags(
                self.path(row["pdf_path"], existing=True), add=add, remove=remove
            )
        return result

    @staticmethod
    def _tag(value):
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.strip()) > 80
            or any(ord(c) < 32 for c in value)
        ):
            raise ValueError("tags must be non-empty labels of at most 80 characters")
        return value.strip()

    def rename_tag(self, old, new):
        """Rename a free tag everywhere in mutable library organization only."""
        return self._change_tag(self._tag(old), self._tag(new))

    def delete_tag(self, tag):
        """Remove a tag from papers, optional groups and saved tag filters."""
        return self._change_tag(self._tag(tag), None)

    def _change_tag(self, old, new):
        rows = [row for row in self.scan()["items"] if old in row["tags"]]
        with self._locked():
            state = self._load()
            replacements = []
            groups, filters = [], []
            for row in rows:
                pdf = self.path(row["pdf_path"], existing=True)
                validate_parser_input(pdf, sidecar_path=row["sidecar_path"])
                label = self.path(json_output_path(pdf.with_suffix(".library.json")))
                replacements.append(
                    (pdf, label, label.read_bytes() if label.exists() else None)
                )
            updated = deepcopy(state)
            for name, tags in updated["tag_groups"].items():
                if old in tags:
                    updated["tag_groups"][name] = list(
                        dict.fromkeys(
                            (new if t == old else t)
                            for t in tags
                            if t != old or new is not None
                        )
                    )
                    groups.append(name)
            for name, rules in updated["filters"].items():
                if old in rules.get("tags", []):
                    rules["tags"] = list(
                        dict.fromkeys(
                            (new if t == old else t)
                            for t in rules["tags"]
                            if t != old or new is not None
                        )
                    )
                    filters.append(name)
            try:
                for pdf, _, _ in replacements:
                    update_tags(
                        pdf,
                        add=[new] if new and new != old else [],
                        remove=[old] if new != old else [],
                    )
                _write(self.state_path, updated)
            except Exception:
                for _, label, content in replacements:
                    if content is None:
                        label.unlink(missing_ok=True)
                    else:
                        _write_bytes(label, content)
                raise
        return {
            "status": "COMPLETED",
            "operation": "rename_tag" if new else "delete_tag",
            "old": old,
            "new": new,
            "papers": [row["id"] for row in rows],
            "paper_count": len(rows),
            "groups_changed": groups,
            "filters_changed": filters,
            "warning": "Deleting a tag condition may broaden a saved filter; historical research tasks retain their original snapshots."
            if new is None and filters
            else None,
        }

    def import_pdf(self, path, *, title=None, folder="", doi=None, tags=()):
        supplied = Path(path).expanduser()
        if any(
            p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
            for p in (supplied, *supplied.parents)
        ):
            raise ValueError("source PDF must not be a symbolic link")
        source = supplied.resolve(strict=True)
        from aletheia_nexus.content.local import reject_standalone_as_article

        reject_standalone_as_article(source)
        if source.suffix.lower() != ".pdf":
            raise ValueError("select a PDF")
        tags = [self._tag(tag) for tag in tags]
        source_sidecar = acquisition_sidecar_path(source)
        gated = None
        import_warnings = []
        if source_sidecar.exists() or source_sidecar.is_symlink():
            if source_sidecar.is_symlink():
                raise ValueError("source records must not be symbolic links")
            gated = validate_parser_input(
                source, requested_doi=doi, sidecar_path=source_sidecar
            )
            if (
                gated.identity_basis == "acquisition_verified"
                and not is_verified_record(_read(source_sidecar))
            ):
                raise ValueError(
                    "existing acquisition evidence is incomplete; import cannot promote or replace it"
                )
            if gated.document_role != "ARTICLE":
                raise ValueError(
                    "known SUPPLEMENT cannot be imported as an ARTICLE; use import_attachment(parent_id, path) to associate it explicitly"
                )
            if title and title.strip() != gated.title:
                import_warnings.append(
                    "Existing source title retained; the supplied title was not used to overwrite bibliographic evidence. Edit the custom display name after import."
                )
        target_dir = destination(self.root, folder or None)
        self.path(target_dir)
        digest = sha256_file(source)
        for row in self.scan()["items"]:
            same_identity = (
                gated
                and row["id"]
                == "paper_"
                + hashlib.sha256(
                    (digest + ":" + gated.sidecar_sha256).encode()
                ).hexdigest()[:24]
            ) or (
                not gated
                and row["pdf_sha256"] == digest
                and row["title_original"] == (title or source.stem)
            )
            if same_identity:
                if tags:
                    self.update_tags([row["id"]], add=tags)
                return {
                    **self.get(row["id"]),
                    "import_status": "ALREADY_PRESENT",
                    "import_warnings": import_warnings,
                }
        target_dir.mkdir(parents=True, exist_ok=True)
        stem = filename_stem(source.stem)
        target = target_dir / (stem + ".pdf")
        # Same bytes with a new declaration must not overwrite a prior identity.
        if target.exists() and (
            sha256_file(target) != digest or acquisition_sidecar_path(target).exists()
        ):
            identity_suffix = (
                gated.sidecar_sha256
                if gated
                else hashlib.sha256((title or source.stem).encode()).hexdigest()
            )[:8]
            target = target_dir / (stem + "--" + digest[:10] + identity_suffix + ".pdf")
        if target.exists() or acquisition_sidecar_path(target).exists():
            for row in self.scan()["items"]:
                if row["pdf_sha256"] == digest and row["pdf_path"] == str(target):
                    return row
            raise FileExistsError(target)
        # register_local_pdf preserves the input name, so prepare a bounded staging name.
        staging = self.state_dir / "imports" / uuid4().hex
        staging.mkdir(parents=True)
        prepared = staging / target.name
        try:
            shutil.copyfile(source, prepared)
            if sha256_file(prepared) != digest:
                raise ValueError("PDF changed while copying")
            if gated:
                staged_record = json_output_path(
                    prepared.with_suffix(".acquisition.json")
                )
                staged_record.parent.mkdir(parents=True)
                shutil.copyfile(source_sidecar, staged_record)
                if sha256_file(staged_record) != gated.sidecar_sha256:
                    raise ValueError("source record changed while copying")
                pairs = [
                    (prepared, target),
                    (
                        staged_record,
                        json_output_path(target.with_suffix(".acquisition.json")),
                    ),
                ]
                old_labels = find_json_path(source.with_suffix(".library.json"))
                if old_labels.exists():
                    if old_labels.is_symlink():
                        raise ValueError("source labels must not be symbolic links")
                    staged_labels = staging / "labels.json"
                    shutil.copyfile(old_labels, staged_labels)
                    pairs.append(
                        (
                            staged_labels,
                            json_output_path(target.with_suffix(".library.json")),
                        )
                    )
                with self._locked():
                    self._publish_import(pairs)
                registered = target
            else:
                register_local_pdf(
                    prepared, output_dir=staging, title=title or source.stem, doi=doi
                )
                with self._locked():
                    self._publish_import(
                        [
                            (prepared, target),
                            (
                                acquisition_sidecar_path(prepared),
                                json_output_path(
                                    target.with_suffix(".acquisition.json")
                                ),
                            ),
                        ]
                    )
                registered = target
            if tags:
                update_tags(registered, add=tags)
        finally:
            for child in sorted(
                staging.rglob("*"), key=lambda p: len(p.parts), reverse=True
            ):
                if child.is_dir():
                    child.rmdir()
                else:
                    child.unlink(missing_ok=True)
            staging.rmdir()
        result = next(
            row for row in self.scan()["items"] if row["pdf_path"] == str(registered)
        )
        return {**result, "import_warnings": import_warnings}

    def _publish_import(self, pairs):
        """Publish complete staging files exclusively, removing only owned copies on failure."""
        created = []
        try:
            for source, target in pairs:
                source, target = Path(source), self.path(target)
                digest = sha256_file(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or any(
                    _key(p) == _key(target) for p in target.parent.iterdir()
                ):
                    raise FileExistsError(target)
                _link_or_verified_copy(source, target, expected_sha256=digest)
                created.append((target, digest))
                if sha256_file(target) != digest:
                    raise ValueError("import changed during publication")
            return created
        except Exception:
            for path, digest in reversed(created):
                if path.is_file() and sha256_file(path) == digest:
                    path.unlink()
            raise

    def import_attachment(
        self, parent_id, path, *, role="SUPPLEMENT", title=None, standalone_id=None
    ):
        """Explicitly associate a user-selected local file; never infer a parent.

        PDF SI is locally DECLARED, never acquisition VERIFIED. Other attachment
        types are validated and stored without opening, extraction or parsing.
        """
        from .supplements import _SUFFIXES, _validate_attachment

        if role not in {
            "SUPPLEMENT",
            "SOURCE_DATA",
            "REPORTING_SUMMARY",
            "PEER_REVIEW",
            "OTHER",
        }:
            raise ValueError("unsupported attachment role")
        supplied = Path(path).expanduser()
        if any(
            p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
            for p in (supplied, *supplied.parents)
        ):
            raise ValueError("attachment source must not be a symbolic link")
        source = supplied.resolve(strict=True)
        suffix = source.suffix.lower()
        if suffix not in _SUFFIXES:
            raise ValueError(
                "unsupported local attachment extension; executable and active HTML files are not accepted"
            )
        standalone = None
        if standalone_id is not None:
            from .standalone_supplements import StandaloneSupplementService

            standalone = StandaloneSupplementService(self).get(standalone_id)
            if Path(standalone["path"]) != source or standalone["role"] != role:
                raise ValueError("standalone file or role does not match its receipt")
        if standalone is None and source.stat().st_size > 200 * 1024 * 1024:
            raise ValueError("local attachment exceeds the 200 MiB limit")
        parent = self.get(parent_id)
        if not parent:
            raise ValueError("select an existing parent paper")
        main = validate_parser_input(
            parent["pdf_path"], sidecar_path=parent["sidecar_path"]
        )
        if standalone is not None:
            StandaloneSupplementService.validate_parent(standalone, main)
        validation = _validate_attachment(source, suffix)
        digest = sha256_file(source)
        if digest == main.pdf_sha256:
            raise ValueError(
                "the main article cannot be imported as its own attachment"
            )
        existing_record = acquisition_sidecar_path(source) if suffix == ".pdf" else None
        declared = None
        if existing_record and (
            existing_record.exists() or existing_record.is_symlink()
        ):
            if existing_record.is_symlink():
                raise ValueError("source record must not be a symbolic link")
            declared = validate_parser_input(source, sidecar_path=existing_record)
            if (
                declared.document_role != "SUPPLEMENT"
                or not declared.parent
                or declared.parent.get("pdf_sha256") != main.pdf_sha256
                or declared.parent.get("article_id") != main.article_id
            ):
                raise ValueError(
                    "existing source evidence declares another parent or an ARTICLE; it cannot be relabelled"
                )
        for attachment in parent["attachments"]:
            if attachment["sha256"] == digest and attachment["role"] == role:
                target = self.path(attachment["path"], existing=True)
                if sha256_file(target) != digest:
                    raise ValueError(
                        "existing attachment changed; restore it before reimport"
                    )
                if standalone is not None:
                    registered = self.register_attachment(
                        main.pdf_path,
                        target,
                        role=role,
                        source_record=attachment.get("source"),
                    )
                    with self._locked():
                        state = self._load()
                        info = state["attachments"][registered["id"]]
                        info["standalone_ids"] = list(
                            dict.fromkeys(
                                [
                                    *info.get("standalone_ids", []),
                                    standalone_id,
                                ]
                            )
                        )
                        _write(self.state_path, state)
                return {**attachment, "import_status": "ALREADY_PRESENT"}
        staging = self.state_dir / "imports" / uuid4().hex
        staging.mkdir(parents=True)
        prepared = staging / ("attachment" + suffix)
        created = []
        try:
            shutil.copyfile(source, prepared)
            if sha256_file(prepared) != digest:
                raise ValueError("attachment source changed while copying")
            if suffix == ".pdf" and (
                (role == "SUPPLEMENT" and validation.get("parseable", True)) or declared
            ):
                if declared:
                    sidecar = json_output_path(
                        prepared.with_suffix(".acquisition.json")
                    )
                    sidecar.parent.mkdir()
                    shutil.copyfile(existing_record, sidecar)
                    if sha256_file(sidecar) != declared.sidecar_sha256:
                        raise ValueError(
                            "attachment source evidence changed while copying"
                        )
                else:
                    register_local_pdf(
                        prepared,
                        output_dir=staging,
                        title=title
                        or f"{main.title or main.article_id} — Supplementary Information",
                        role="SUPPLEMENT",
                        parent_pdf=main.pdf_path,
                        parent_sidecar=main.sidecar_path,
                    )
            receipt = {
                "schema": "aletheia-nexus/local-attachment/v1",
                "status": "REGISTERED",
                "created_at": _now(),
                "role": role,
                "sha256": digest,
                "association_basis": "explicit_user_selected_parent",
                "identity_status": "DECLARED",
                "original_filename": source.name,
                "title": title or source.stem,
                "parent": {
                    "paper_id": parent_id,
                    "article_id": main.article_id,
                    "pdf_sha256": main.pdf_sha256,
                    "sidecar_sha256": main.sidecar_sha256,
                },
                "validation": {
                    **validation,
                    "parseable": bool(validation.get("parseable"))
                    and suffix == ".pdf"
                    and role == "SUPPLEMENT",
                },
                "network_access": False,
            }
            if standalone is not None:
                receipt = {
                    **{
                        k: v
                        for k, v in standalone["record"].items()
                        if k
                        not in {
                            "schema",
                            "id",
                            "file_name",
                            "main_pdf",
                            "association_status",
                        }
                    },
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "status": "SAVED",
                    "association_status": "MAIN_LINKED",
                    "identity_status": "DECLARED",
                    "bound_at": _now(),
                    "parent": {
                        "paper_id": parent_id,
                        "article_id": main.article_id,
                        "pdf_sha256": main.pdf_sha256,
                        "sidecar_sha256": main.sidecar_sha256,
                        "doi": main.doi,
                    },
                    "standalone_origin": {
                        "id": standalone_id,
                        "source_record": self._relative(standalone["source_record"]),
                        "sha256": standalone["source_record_sha256"],
                    },
                    "binding_basis": "same_DOI_and_title_to_selected_main",
                    "validation": {
                        **validation,
                        "parseable": bool(validation.get("parseable"))
                        and suffix == ".pdf"
                        and role == "SUPPLEMENT",
                    },
                }
            staged_receipt = staging / "receipt.json"
            _write(staged_receipt, receipt)
            with self._locked():
                state = self._load()
                if state["papers"].get(parent_id, {}).get("pdf") != self._relative(
                    main.pdf_path
                ):
                    raise ValueError(
                        "parent moved during attachment preparation; retry with its new location"
                    )
                validate_parser_input(main.pdf_path, sidecar_path=main.sidecar_path)
                directory = self.path(main.pdf_path.parent / "SI")
                directory.mkdir(exist_ok=True)
                label = "SI" if role == "SUPPLEMENT" else role
                number = 1
                while True:
                    prefix = f"{main.pdf_path.stem}__{label}-{number:02d}"
                    target = (
                        directory
                        / f"{main.pdf_path.stem}__{label}-{number:02d}{suffix}"
                    )
                    record = directory / "json" / (target.name + ".attachment.json")
                    sidecar = json_output_path(target.with_suffix(".acquisition.json"))
                    if (
                        not target.exists()
                        and not record.exists()
                        and not sidecar.exists()
                        and not any(
                            p.name.casefold().startswith((prefix + ".").casefold())
                            for p in directory.iterdir()
                        )
                    ):
                        break
                    number += 1
                if len(str(target)) > 240:
                    raise ValueError(
                        "attachment target exceeds the portable 240-character path limit"
                    )
                pairs = [(prepared, target), (staged_receipt, record)]
                staged_sidecar = acquisition_sidecar_path(prepared)
                if staged_sidecar.exists():
                    pairs.append((staged_sidecar, sidecar))
                created = self._publish_import(pairs)
                attachment_id = (
                    "attachment_"
                    + hashlib.sha256(
                        (parent_id + ":" + digest + ":" + role).encode()
                    ).hexdigest()[:24]
                )
                info = {
                    "parent_id": parent_id,
                    "parent_sha256": main.pdf_sha256,
                    "path": self._relative(target),
                    "sha256": digest,
                    "role": role,
                    "sidecar": self._relative(sidecar)
                    if staged_sidecar.exists()
                    else None,
                    "source": self._relative(record),
                    "registered_at": _now(),
                }
                if standalone is not None:
                    info["standalone_ids"] = [standalone_id]
                state["attachments"][attachment_id] = info
                _write(self.state_path, state)
            return next(
                a
                for a in self.get(parent_id)["attachments"]
                if a["id"] == attachment_id
            )
        except Exception:
            for owned, expected in reversed(created):
                if owned.is_file() and sha256_file(owned) == expected:
                    owned.unlink()
            raise
        finally:
            for child in sorted(
                staging.rglob("*"), key=lambda p: len(p.parts), reverse=True
            ):
                if child.is_dir():
                    child.rmdir()
                else:
                    child.unlink(missing_ok=True)
            staging.rmdir()

    def register_attachment(
        self, main_pdf, path, *, role="SUPPLEMENT", source_record=None
    ):
        if role not in {
            "SUPPLEMENT",
            "SOURCE_DATA",
            "REPORTING_SUMMARY",
            "PEER_REVIEW",
            "OTHER",
        }:
            raise ValueError("unsupported attachment role")
        main_pdf, path = (
            self.path(main_pdf, existing=True),
            self.path(path, existing=True),
        )
        main = next(
            (
                r
                for r in self.scan()["items"]
                if _key(Path(r["pdf_path"])) == _key(main_pdf)
            ),
            None,
        )
        if main is None:
            raise ValueError("attachment parent must be a registered main article")
        if path.parent != main_pdf.parent / "SI":
            raise ValueError(
                "attachments must be in the parent category's shared SI directory"
            )
        if path == main_pdf:
            raise ValueError("an article cannot be its own attachment")
        digest = sha256_file(path)
        sidecar = (
            acquisition_sidecar_path(path) if path.suffix.lower() == ".pdf" else None
        )
        if sidecar and sidecar.exists():
            gated = validate_parser_input(path, sidecar_path=sidecar)
            if (
                gated.document_role != "SUPPLEMENT"
                or not gated.parent
                or gated.parent.get("pdf_sha256") != main["pdf_sha256"]
                or gated.parent.get("article_id") != main["article_id"]
            ):
                raise ValueError(
                    "attachment source record has a different parent or role"
                )
        resolved_source_record = None
        if isinstance(source_record, (str, Path)):
            resolved_source_record = self.path(source_record, existing=True)
            if resolved_source_record.suffix.lower() == ".json":
                try:
                    raw_src = resolved_source_record.read_text(encoding="utf-8")
                    parsed_src = json.loads(
                        raw_src,
                        parse_constant=lambda c: (_ for _ in ()).throw(
                            ValueError(f"invalid json constant {c}")
                        ),
                    )
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                    raise ValueError(
                        "attachment source record must be valid non-empty JSON"
                    ) from exc
                if not isinstance(parsed_src, dict) or not parsed_src:
                    raise ValueError(
                        "attachment source record must be a non-empty JSON object"
                    )
            source_record = self._relative(resolved_source_record)
        identity = main["id"] + ":" + digest + ":" + role
        attachment_id = (
            "attachment_" + hashlib.sha256(identity.encode()).hexdigest()[:24]
        )
        with self._locked():
            state = self._load()
            if any(
                _key(self.path(existing["path"])) == _key(path)
                and existing.get("parent_id") != main["id"]
                for existing in state["attachments"].values()
            ):
                raise ValueError(
                    "该附件路径已明确归属另一篇论文，不能重复登记到不同父文；请保留原关联并选择正确附件。"
                )
            info = {
                "parent_id": main["id"],
                "parent_sha256": main["pdf_sha256"],
                "path": self._relative(path),
                "sha256": digest,
                "role": role,
                "sidecar": self._relative(sidecar)
                if sidecar and sidecar.exists()
                else None,
                "source": deepcopy(source_record),
                "registered_at": _now(),
            }
            previous = state["attachments"].get(attachment_id, {})
            if previous.get("standalone_ids"):
                info["standalone_ids"] = previous["standalone_ids"]
            state["attachments"][attachment_id] = info
            _write(self.state_path, state)
            returned = deepcopy(info)
            if resolved_source_record is not None:
                returned["source"] = str(resolved_source_record)
            return {"id": attachment_id, **returned}

    def _section(self, name):
        with self._locked():
            return deepcopy(self._load()[name])

    def selection(self):
        return self._section("selection")

    def set_selection(self, ids, *, mode="replace"):
        ids = list(dict.fromkeys(ids))
        if ids:
            found_ids = {r["id"] for r in self.get_many(ids)}
            if not set(ids) <= found_ids:
                raise ValueError("selection contains unknown paper identities")
        with self._locked():
            state = self._load()
            if mode == "replace":
                state["selection"] = ids
            elif mode == "add":
                state["selection"] = list(dict.fromkeys([*state["selection"], *ids]))
            elif mode == "remove":
                state["selection"] = [i for i in state["selection"] if i not in ids]
            else:
                raise ValueError("invalid selection mode")
            _write(self.state_path, state)
            return deepcopy(state["selection"])

    def _save_named(self, section, name, value):
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError("provide a name of at most 100 characters")
        json.dumps(value, allow_nan=False)
        with self._locked():
            state = self._load()
            state[section][name.strip()] = deepcopy(value)
            _write(self.state_path, state)
        return deepcopy(value)

    def delete_named(self, section, name):
        if section not in {
            "collections",
            "filters",
            "views",
            "tag_groups",
            "templates",
        }:
            raise ValueError("invalid named library section")
        with self._locked():
            state = self._load()
            if section == "collections":
                references = [
                    filter_name
                    for filter_name, rules in state["filters"].items()
                    if isinstance(rules, dict) and rules.get("collection") == name
                ]
                if references:
                    raise ValueError(
                        "该研究集合仍被保存筛选引用："
                        + "、".join(references)
                        + "。请先修改或删除这些筛选，再删除集合；本次未改动文库。"
                    )
            state[section].pop(name, None)
            _write(self.state_path, state)

    def rename_named(self, section, old, new):
        """Rename mutable organization in one registry replacement.

        A saved filter's collection reference follows the collection atomically.
        View names can also be active in settings, so they are deliberately not
        included in this registry-only operation.
        """
        if not isinstance(section, str) or section not in {
            "collections",
            "filters",
            "tag_groups",
        }:
            raise ValueError("只能改名研究集合、保存筛选或标签分组。")
        if not isinstance(old, str) or not old.strip():
            raise ValueError("请先选择要改名的研究集合、保存筛选或标签分组。")
        if (
            not isinstance(new, str)
            or not new.strip()
            or len(new.strip()) > 100
            or any(ord(char) < 32 or ord(char) == 127 for char in new)
        ):
            raise ValueError("新名称须为 1 至 100 个字符，且不能包含换行或控制字符。")
        old, new = old.strip(), new.strip()
        with self._locked():
            state = self._load()
            entries = state[section]
            if old not in entries:
                raise ValueError("所选项目已不存在，请刷新列表后再试。")
            if new != old and new in entries:
                raise ValueError("新名称已存在，请使用其他名称；本次不会覆盖已有项目。")
            references = []
            value = entries[old]
            if new != old:
                state[section] = {
                    new if key == old else key: item for key, item in entries.items()
                }
                if section == "collections":
                    for filter_name, rules in state["filters"].items():
                        if isinstance(rules, dict) and rules.get("collection") == old:
                            rules["collection"] = new
                            references.append(filter_name)
                _write(self.state_path, state)
            return {
                "section": section,
                "old_name": old,
                "name": new,
                "value": deepcopy(value),
                "updated_filters": references,
            }

    def collections(self):
        return self._section("collections")

    def save_collection(self, name, ids):
        unique_ids = list(dict.fromkeys(ids))
        if unique_ids:
            found_ids = {r["id"] for r in self.get_many(unique_ids)}
            if not set(unique_ids) <= found_ids:
                raise ValueError("collection contains unknown papers")
        return self._save_named("collections", name, unique_ids)

    def filters(self):
        return self._section("filters")

    def save_filter(self, name, rules):
        allowed = {
            "query",
            "folder",
            "tags",
            "tag_mode",
            "ids",
            "parsed",
            "untranslated",
            "collection",
        }
        if not isinstance(rules, dict) or set(rules) - allowed:
            raise ValueError("unsupported filter rules")
        return self._save_named("filters", name, rules)

    def views(self):
        return self._section("views")

    def save_view(self, name, config):
        if not isinstance(config, dict) or not isinstance(config.get("columns"), list):
            raise ValueError("view requires a column list")
        return self._save_named("views", name, config)

    def tag_groups(self):
        return self._section("tag_groups")

    def save_tag_group(self, name, tags):
        if any(not isinstance(t, str) or not t.strip() or len(t) > 80 for t in tags):
            raise ValueError("invalid tag group")
        return self._save_named("tag_groups", name, list(dict.fromkeys(tags)))

    def templates(self):
        return self._section("templates")

    @staticmethod
    def _check_template(template):
        if not isinstance(template, str) or len(template) > 500:
            raise ValueError("invalid filename template")
        used = []
        for _, field, spec, conversion in Formatter().parse(template):
            if field is not None:
                if field not in FIELDS or spec or conversion:
                    raise ValueError("filename template contains an unsupported field")
                used.append(field)
        return used

    def save_template(self, name, template):
        self._check_template(template)
        return self._save_named("templates", name, template)

    def register_reference_adapter(self, directory, schema):
        """Declare a service that revalidates old locators by immutable hashes.

        This is used by the UI acquisition adapter, not a blanket exemption for
        arbitrary CLI task/checkpoint files. Old evidence is never rewritten.
        """
        if schema not in {
            "aletheia-nexus/access-batch-checkpoint/v1",
            "aletheia-nexus/acquisition-relocation/v1",
        }:
            raise ValueError("unsupported reference adapter")
        directory = Path(directory).resolve()
        if not any(
            directory.is_relative_to(root)
            for root in (self.root, self.state_dir, *self.reference_roots)
        ):
            raise ValueError("reference adapter directory is outside authorized roots")
        adapter = {"directory": str(directory), "schema": schema}
        with self._locked():
            state = self._load()
            adapters = state.setdefault("reference_adapters", [])
            if adapter not in adapters:
                adapters.append(adapter)
                _write(self.state_path, state)
        return adapter

    def _reference_risks(self, paths):
        """Existing parsed artifacts relocate by hash; explicit task paths may not.

        This deliberately rejects unsafe legacy references instead of rewriting
        contracts, checkpoints or immutable scientific provenance.
        """
        keys = {_key(Path(p)) for p in paths}
        risks = []
        seen = set()
        resolved_keys = {}

        def references(candidate):
            # Research packages repeat the same block and provenance strings in
            # results, caches and exports. Resolve every distinct full candidate
            # exactly as before, including symlinks and relative parents, while
            # avoiding repeated filesystem lookups within this one audit. Do not
            # keep this cache across previews or the final execution recheck.
            raw = str(candidate)
            if raw not in resolved_keys:
                resolved_keys[raw] = _key(candidate.resolve())
            return resolved_keys[raw] in keys

        adapters = self._load().get("reference_adapters", [])
        for root in (self.root, *self.reference_roots):
            if not root.is_dir():
                continue
            for path in root.rglob("*.json"):
                if (
                    path in seen
                    or path.is_symlink()
                    or path == self.state_path
                    or path.is_relative_to(self.state_dir / "operations")
                ):
                    continue
                seen.add(path)
                if path.name.endswith(
                    (".parsed.json", ".acquisition.json", ".library.json")
                ):
                    continue
                try:
                    if path.stat().st_size > 20 * 1024 * 1024:
                        risks.append(str(path) + ": too large to audit")
                        continue
                    value = _read(path)
                    if (
                        isinstance(value, dict)
                        and value.get("schema") == "aletheia-nexus/workbench-task/v1"
                    ):
                        # UI history paths are diagnostic. Resumable inputs are
                        # stable library IDs or separately audited native tasks;
                        # scientific materials live in immutable workspace copies.
                        continue
                    if (
                        path.name.endswith(".si-inventory.json")
                        and isinstance(value, dict)
                        and value.get("schema")
                        == "aletheia-nexus/supplement-inventory/v1"
                    ):
                        # Immutable SI discovery/delivery inventory receipts.
                        continue
                    if (
                        path.name.endswith(".attachment.json")
                        and isinstance(value, dict)
                        and value.get("schema")
                        in {
                            "aletheia-nexus/local-attachment/v1",
                            "aletheia-nexus/attachment-source/v1",
                        }
                    ):
                        # Immutable attachment source records move alongside attachments.
                        continue
                    if isinstance(value, dict) and any(
                        value.get("schema") == adapter["schema"]
                        and path.is_relative_to(Path(adapter["directory"]))
                        for adapter in adapters
                    ):
                        continue
                    for item in _strings(value):
                        if len(item) > 2000 or "\n" in item:
                            continue
                        possible = Path(item)
                        candidates = (
                            [possible]
                            if possible.is_absolute()
                            else [path.parent / possible, root / possible]
                        )
                        if any(references(p) for p in candidates):
                            risks.append(str(path))
                            break
                except (OSError, ValueError):
                    # Unreadable task/checkpoint files may contain needed references.
                    if any(
                        s in path.name.casefold()
                        for s in ("task", "manifest", "checkpoint")
                    ):
                        risks.append(str(path) + ": unreadable reference record")
        return sorted(set(risks))

    def preview_rename(
        self,
        ids,
        template,
        *,
        folder=None,
        overrides=None,
        missing_translation="fallback",
        move_to_root=False,
    ):
        used = self._check_template(template)
        if type(move_to_root) is not bool or (move_to_root and folder):
            raise ValueError(
                "移动目标冲突：请选择文库根目录，或指定一个分类，不要同时设置"
            )
        if missing_translation not in {"fallback", "skip"}:
            raise ValueError("missing translation policy must be fallback or skip")
        overrides = overrides or {}
        by_id = {r["id"]: r for r in self.scan()["items"]}
        rows = []
        for paper_id in dict.fromkeys(ids):
            row = by_id.get(paper_id)
            if row is None:
                rows.append(
                    {
                        "id": paper_id,
                        "status": "SKIP",
                        "errors": ["unknown paper identity"],
                        "moves": [],
                    }
                )
                continue
            target_dir = (
                self.root
                if move_to_root
                else destination(
                    self.root, folder if folder else (row["folder"] or None)
                )
            )
            self.path(target_dir)
            values = {
                key: scientific_filename_text(str(row.get(key) or "")) for key in FIELDS
            }
            missing = [key for key in used if not values[key]]
            errors, warnings = [], []
            if "title_zh" in missing:
                if missing_translation == "skip" and not overrides.get(paper_id):
                    errors.append(
                        "missing Chinese translation; translate here or choose original-title fallback"
                    )
                else:
                    values["title_zh"] = values["title_original"]
            raw_stem = (
                scientific_filename_text(overrides[paper_id])
                if overrides.get(paper_id)
                else template.format_map(values)
            )
            stem = filename_stem(raw_stem)
            if stem != raw_stem.strip(" ."):
                warnings.append(
                    "illegal characters, whitespace or long name normalized"
                )
            if not raw_stem.strip(" -_."):
                errors.append("filename has no available metadata")
            translation = row["metadata"].get("translation") or {}
            rows.append(
                {
                    "id": paper_id,
                    "title": row["title"],
                    "old_path": row["pdf_path"],
                    "new_name": stem + ".pdf",
                    "base_name": stem,
                    "target_folder": target_dir.relative_to(self.root).as_posix(),
                    "si_directory": str(target_dir / "SI"),
                    "missing_metadata": missing,
                    "translation_source": "confirmed"
                    if translation.get("confirmed")
                    else translation.get(
                        "source",
                        "cached" if row["title_zh"] else "original_title_fallback",
                    ),
                    "warnings": warnings,
                    "errors": errors,
                    "moves": [],
                    "attachments": deepcopy(row["attachments"]),
                    "status": "READY",
                    "_row": row,
                    "_target": str(target_dir),
                }
            )
        groups = Counter(
            (_key(Path(r["_target"])), r["base_name"].casefold())
            for r in rows
            if "_target" in r
        )
        source_keys = {_key(Path(r["old_path"])) for r in rows if "old_path" in r}
        for item in rows:
            if "_row" not in item:
                continue
            row = item.pop("_row")
            target_dir = Path(item.pop("_target"))
            stem = item["base_name"]
            target = target_dir / (stem + ".pdf")
            existing_names = (
                {_key(p): p for p in target_dir.iterdir()}
                if target_dir.exists()
                else {}
            )
            if groups[(_key(target_dir), stem.casefold())] > 1 or (
                _key(target) in existing_names and _key(target) not in source_keys
            ):
                stem = (
                    filename_stem(stem) + "--" + item["id"].removeprefix("paper_")[:8]
                )
                target = target_dir / (stem + ".pdf")
                item["warnings"].append(
                    "stable identity suffix added to disambiguate filename"
                )
            item.update(base_name=stem, new_name=target.name, new_path=str(target))
            pairs = [(Path(row["pdf_path"]), target, "ARTICLE")]
            for index, attachment in enumerate(row["attachments"], 1):
                original = Path(attachment["path"])
                # Preserve actual suffixes, including .tar.gz, without a fabricated extension.
                suffix = (
                    "".join(original.suffixes[-2:])
                    if original.name.lower().endswith(
                        (".tar.gz", ".tar.bz2", ".tar.xz")
                    )
                    else original.suffix
                )
                role = (
                    "SI" if attachment["role"] == "SUPPLEMENT" else attachment["role"]
                )
                pairs.append(
                    (
                        original,
                        target_dir / "SI" / f"{stem}__{role}-{index:02d}{suffix}",
                        attachment["role"],
                    )
                )
            for original, final, role in pairs:
                if original == final:
                    continue
                try:
                    self.path(original, existing=True)
                    self.path(final)
                    file_hash = sha256_file(original)
                    if role == "ARTICLE" and file_hash != row["pdf_sha256"]:
                        raise ValueError("main PDF hash does not match source evidence")
                    if role != "ARTICLE":
                        matched_att = next(
                            a for a in row["attachments"] if Path(a["path"]) == original
                        )
                        expected = matched_att["sha256"]
                        if file_hash != expected:
                            raise ValueError(
                                "attachment hash does not match its registry"
                            )
                        raw_att_src = matched_att.get("source")
                        if isinstance(raw_att_src, str) and raw_att_src:
                            att_rec = self.path(raw_att_src)
                        else:
                            att_rec = find_json_path(
                                original.with_name(original.name + ".attachment.json")
                            )
                        if att_rec.name.endswith(".attachment.json") and (
                            att_rec.exists() or att_rec.is_symlink()
                        ):
                            self.path(att_rec, existing=True)
                            new_att_rec = (
                                final.parent / "json" / f"{final.name}.attachment.json"
                            )
                            self.path(new_att_rec)
                            if _key(att_rec) != _key(new_att_rec):
                                item["moves"].append(
                                    {
                                        "source": str(att_rec),
                                        "target": str(new_att_rec),
                                        "sha256": sha256_file(att_rec),
                                        "role": "ATTACHMENT_RECORD",
                                        "preserve_source": True,
                                    }
                                )
                    item["moves"].append(
                        {
                            "source": str(original),
                            "target": str(final),
                            "sha256": file_hash,
                            "role": role,
                        }
                    )
                    if original.suffix.lower() == ".pdf":
                        sidecar = acquisition_sidecar_path(original)
                        if sidecar.exists():
                            validate_parser_input(original, sidecar_path=sidecar)
                            new_sidecar = json_output_path(
                                final.with_suffix(".acquisition.json")
                            )
                            item["moves"].append(
                                {
                                    "source": str(sidecar),
                                    "target": str(new_sidecar),
                                    "sha256": sha256_file(sidecar),
                                    "role": "SOURCE_RECORD",
                                }
                            )
                        labels = find_json_path(original.with_suffix(".library.json"))
                        if labels.exists():
                            item["moves"].append(
                                {
                                    "source": str(labels),
                                    "target": str(
                                        json_output_path(
                                            final.with_suffix(".library.json")
                                        )
                                    ),
                                    "sha256": sha256_file(labels),
                                    "role": "LABELS",
                                }
                            )
                        if role == "ARTICLE":
                            si_inventory = (
                                original.parent
                                / "SI"
                                / "json"
                                / f"{original.stem}.si-inventory.json"
                            )
                            if si_inventory.exists() or si_inventory.is_symlink():
                                self.path(si_inventory, existing=True)
                                new_si_inventory = (
                                    final.parent
                                    / "SI"
                                    / "json"
                                    / f"{final.stem}.si-inventory.json"
                                )
                                self.path(new_si_inventory)
                                item["moves"].append(
                                    {
                                        "source": str(si_inventory),
                                        "target": str(new_si_inventory),
                                        "sha256": sha256_file(si_inventory),
                                        "role": "SI_INVENTORY",
                                    }
                                )
                    if len(str(final)) > 240:
                        item["errors"].append(
                            "target path exceeds the portable 240-character limit"
                        )
                except (OSError, ValueError) as exc:
                    item["errors"].append(str(exc))
            if item["moves"]:
                risks = self._reference_risks(
                    [
                        move["source"]
                        for move in item["moves"]
                        if not move.get("preserve_source")
                    ]
                )
                if risks:
                    item["errors"].append(
                        "legacy explicit references require review: "
                        + ", ".join(risks[:8])
                    )
                    item["reference_risks"] = risks
            if item["errors"]:
                item["status"] = "SKIP"
        # Do not allow a plan to overwrite a different paper, even if it too moves.
        targets = Counter(
            _key(Path(m["target"]))
            for r in rows
            if r["status"] == "READY"
            for m in r["moves"]
        )
        for item in rows:
            for move in item["moves"]:
                final = Path(move["target"])
                conflict = targets[_key(final)] > 1
                if final.parent.exists():
                    collision = next(
                        (p for p in final.parent.iterdir() if _key(p) == _key(final)),
                        None,
                    )
                    if collision and _key(collision) != _key(Path(move["source"])):
                        conflict = conflict or not (
                            move.get("preserve_source")
                            and collision == final
                            and not collision.is_symlink()
                            and collision.is_file()
                            and sha256_file(collision) == move["sha256"]
                        )
                if conflict:
                    item["errors"].append(
                        "target already exists or is duplicated: " + str(final)
                    )
                    item["status"] = "SKIP"
        preview = {
            "schema": "aletheia-nexus/rename-preview/v1",
            "created_at": _now(),
            "root": str(self.root),
            "template": template,
            "move_to_root": move_to_root,
            "items": rows,
            "executable": sum(r["status"] == "READY" for r in rows),
            "skipped": sum(r["status"] != "READY" for r in rows),
            "reference_roots": [str(p) for p in self.reference_roots],
        }
        preview["fingerprint"] = hashlib.sha256(
            json.dumps(preview, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        return preview

    def _journal_path(self, operation_id):
        if (
            not isinstance(operation_id, str)
            or not operation_id.startswith("rename_")
            or not operation_id[7:].isalnum()
        ):
            raise ValueError("invalid operation ID")
        return self.state_dir / "operations" / (operation_id + ".json")

    def operations(self):
        directory = self.state_dir / "operations"
        if not directory.exists():
            return []
        with self._locked():
            results = []
            for path in sorted(directory.glob("rename_*.json"), reverse=True):
                journal = _read(path)
                # Acquiring the same OS lock proves no file operation owns it.
                # A durable RUNNING journal therefore came from an interrupted
                # process, and must never keep claiming an active operation.
                if journal.get("status") == "RUNNING":
                    journal["status"] = "ROLLBACK_REQUIRED"
                    journal.setdefault("errors", []).append(
                        "file operation owner exited before completion"
                    )
                    _write(path, journal)
                results.append(journal)
            return sorted(
                results, key=lambda item: item.get("created_at") or "", reverse=True
            )

    def execute_rename(self, preview):
        """Execute an unchanged preflight; stage files and roll back on any failure.

        A journal is fsynced before each move. A killed process leaves a recoverable
        journal; ``rollback`` validates the bytes before restoring every old path.
        """
        if not self._same_root(preview.get("root")):
            raise ValueError("rename preview belongs to a different library")
        expected = deepcopy(preview)
        fingerprint = expected.pop("fingerprint", None)
        if (
            hashlib.sha256(
                json.dumps(expected, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            != fingerprint
        ):
            raise ValueError("rename preview changed; generate a new preview")
        selected = [r for r in preview["items"] if r["status"] == "READY"]
        selected_ids = {row["id"] for row in selected}
        moves = [deepcopy(m) for row in selected for m in row["moves"]]
        operation_id = "rename_" + uuid4().hex
        journal_path = self._journal_path(operation_id)
        with self._locked():
            state = self._load()
            for move in moves:
                source = self.path(move["source"], existing=True)
                target = self.path(move["target"])
                if sha256_file(source) != move["sha256"]:
                    raise ValueError("source changed after preview: " + str(source))
                if target.exists() and _key(source) != _key(target):
                    if (
                        move.get("preserve_source")
                        and target.is_file()
                        and not target.is_symlink()
                        and sha256_file(target) == move["sha256"]
                    ):
                        move["reuse_existing"] = True
                    else:
                        raise FileExistsError(target)
                if (
                    not move.get("reuse_existing")
                    and target.parent.exists()
                    and any(
                        _key(p) == _key(target) and _key(p) != _key(source)
                        for p in target.parent.iterdir()
                    )
                ):
                    raise FileExistsError("case-insensitive target collision")
                move["stage"] = str(
                    source.parent / (".an-move-" + operation_id + "-" + uuid4().hex)
                )
                move["state"] = "ORIGINAL"
            risks = self._reference_risks(
                [m["source"] for m in moves if not m.get("preserve_source")]
            )
            if risks:
                raise ValueError(
                    "references changed after preview: " + ", ".join(risks[:8])
                )
            move_dst_by_src_key = {}
            for move in moves:
                src_key = _key(self.path(move["source"]))
                rel_dst = self._relative(move["target"])
                if (
                    src_key in move_dst_by_src_key
                    and move_dst_by_src_key[src_key] != rel_dst
                ):
                    raise ValueError(
                        "ambiguous duplicate move source: " + str(move["source"])
                    )
                move_dst_by_src_key[src_key] = rel_dst
            paper_moves = {}
            for item in selected:
                paper_id = item["id"]
                stored = state["papers"].get(paper_id)
                if stored is None:
                    continue
                before_aliases = deepcopy(stored.get("aliases"))
                after_aliases = list(stored.get("aliases") or [])
                if item["old_path"] != item["new_path"]:
                    after_aliases.append(self._relative(item["old_path"]))
                after_pdf = self._relative(item["new_path"])
                after_sidecar = self._relative(
                    json_output_path(
                        Path(item["new_path"]).with_suffix(".acquisition.json")
                    )
                )
                paper_moves[paper_id] = {
                    "before": {
                        "pdf": stored.get("pdf"),
                        "sidecar": stored.get("sidecar"),
                        "aliases": before_aliases,
                    },
                    "after": {
                        "pdf": after_pdf,
                        "sidecar": after_sidecar,
                        "aliases": after_aliases,
                    },
                }
            attachment_moves = {}
            for att_id, attachment in state["attachments"].items():
                before_att = {
                    "path": deepcopy(attachment.get("path")),
                    "sidecar": deepcopy(attachment.get("sidecar")),
                    "source": deepcopy(attachment.get("source")),
                }
                after_att = deepcopy(before_att)
                changed_att = False
                for field in ("path", "sidecar", "source"):
                    val = before_att.get(field)
                    if isinstance(val, str) and val.strip():
                        try:
                            src_key = _key(self.path(val))
                        except (ValueError, OSError):
                            continue
                        if src_key in move_dst_by_src_key:
                            if attachment.get("parent_id") not in selected_ids:
                                raise ValueError(
                                    f"attachment {att_id} belongs to unselected paper"
                                )
                            after_att[field] = move_dst_by_src_key[src_key]
                            changed_att = True
                if changed_att:
                    attachment_moves[att_id] = {
                        "before": before_att,
                        "after": after_att,
                    }
            journal = {
                "schema": "aletheia-nexus/file-operation/v1",
                "id": operation_id,
                "status": "RUNNING",
                "created_at": _now(),
                "root": str(self.root),
                "preview": deepcopy(preview),
                "moves": moves,
                "paper_moves": paper_moves,
                "attachment_moves": attachment_moves,
                "metadata_before": deepcopy(state),
                "errors": [],
            }
            _write(journal_path, journal)
            try:
                for move in moves:
                    if move.get("reuse_existing"):
                        move["state"] = "MOVED"
                        _write(journal_path, journal)
                        continue
                    # "STAGING" permits recovery if termination occurs after os.rename.
                    move["state"] = "STAGING"
                    _write(journal_path, journal)
                    if move.get("preserve_source"):
                        shutil.copyfile(move["source"], move["stage"])
                        if sha256_file(Path(move["stage"])) != move["sha256"]:
                            raise ValueError("file changed during copy staging")
                    else:
                        os.rename(move["source"], move["stage"])
                    move["state"] = "STAGED"
                    _write(journal_path, journal)
                for move in moves:
                    if move.get("reuse_existing"):
                        continue
                    target = Path(move["target"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    self.path(target)
                    if target.exists():
                        raise FileExistsError(target)
                    move["state"] = "PROMOTING"
                    _write(journal_path, journal)
                    # Hard-link promotion (with verified fsynced copy fallback on
                    # exFAT/cross-device filesystems) fails closed on collisions.
                    _link_or_verified_copy(
                        move["stage"], target, expected_sha256=move["sha256"]
                    )
                    Path(move["stage"]).unlink()
                    if sha256_file(target) != move["sha256"]:
                        raise ValueError("file changed during move")
                    move["state"] = "MOVED"
                    _write(journal_path, journal)
                for paper_id, rec in paper_moves.items():
                    stored = state["papers"].get(paper_id)
                    if stored is not None:
                        stored["aliases"] = deepcopy(rec["after"]["aliases"])
                        stored["pdf"] = rec["after"]["pdf"]
                        stored["sidecar"] = rec["after"]["sidecar"]
                for att_id, rec in attachment_moves.items():
                    stored_att = state["attachments"].get(att_id)
                    if stored_att is not None:
                        for field in ("path", "sidecar", "source"):
                            stored_att[field] = deepcopy(rec["after"][field])
                _write(self.state_path, state)
                self._invalidate_cache()
                journal.update(status="COMPLETED", completed_at=_now())
                _write(journal_path, journal)
            except Exception as exc:
                journal["errors"].append(str(exc))
                journal["status"] = "ROLLBACK_REQUIRED"
                _write(journal_path, journal)
                self._rollback(journal, journal_path)
            return deepcopy(journal)

    def _resolve_rollback_scope(self, journal):
        before = journal.get("metadata_before") or {}
        preview_items = (journal.get("preview") or {}).get("items") or []
        selected_items = [
            item for item in preview_items if item.get("status") == "READY"
        ]
        selected_ids = {item["id"] for item in selected_items if "id" in item}

        if "paper_moves" in journal:
            if not isinstance(journal["paper_moves"], dict):
                raise ValueError("invalid paper_moves in journal")
            paper_moves = journal["paper_moves"]
        else:
            paper_moves = {}
            before_papers = before.get("papers") or {}
            for item in selected_items:
                paper_id = item.get("id")
                if not paper_id:
                    continue
                old_paper = before_papers.get(paper_id)
                if old_paper is None:
                    continue
                before_pdf = old_paper.get("pdf")
                before_sidecar = old_paper.get("sidecar")
                before_aliases = deepcopy(old_paper.get("aliases"))
                if item.get("new_path"):
                    after_pdf = self._relative(item["new_path"])
                    after_sidecar = self._relative(
                        json_output_path(
                            self.path(item["new_path"]).with_suffix(".acquisition.json")
                        )
                    )
                else:
                    after_pdf = before_pdf
                    after_sidecar = before_sidecar
                paper_moves[paper_id] = {
                    "before": {
                        "pdf": before_pdf,
                        "sidecar": before_sidecar,
                        "aliases": before_aliases,
                    },
                    "after": {
                        "pdf": after_pdf,
                        "sidecar": after_sidecar,
                    },
                }

        if "attachment_moves" in journal:
            if not isinstance(journal["attachment_moves"], dict):
                raise ValueError("invalid attachment_moves in journal")
            attachment_moves = journal["attachment_moves"]
        else:
            # Legacy journal without attachment_moves: infer strictly from
            # journal["moves"] + selected paper IDs, normalizing both relative and
            # legacy absolute paths under self.root, failing closed on ambiguity.
            move_by_src_key = {}
            for move in journal.get("moves") or []:
                src_key = _key(self.path(move["source"]))
                dst_rel = self._relative(move["target"])
                if src_key in move_by_src_key and move_by_src_key[src_key] != dst_rel:
                    raise ValueError(
                        "rollback ambiguous legacy move: " + str(move["source"])
                    )
                move_by_src_key[src_key] = dst_rel
            claimed_primary_keys = {}
            attachment_moves = {}
            before_attachments = before.get("attachments") or {}
            for att_id, old_att in before_attachments.items():
                if not isinstance(old_att, dict):
                    continue
                parent_id = old_att.get("parent_id")
                before_rec = {
                    "path": deepcopy(old_att.get("path")),
                    "sidecar": deepcopy(old_att.get("sidecar")),
                    "source": deepcopy(old_att.get("source")),
                }
                after_rec = deepcopy(before_rec)
                matched_any = False
                for field in ("path", "sidecar", "source"):
                    val = before_rec.get(field)
                    if isinstance(val, str) and val.strip():
                        try:
                            src_key = _key(self.path(val))
                        except (ValueError, OSError) as exc:
                            if parent_id in selected_ids:
                                raise ValueError(
                                    "rollback unsafe legacy attachment path: " + val
                                ) from exc
                            continue
                        if src_key in move_by_src_key:
                            if parent_id not in selected_ids:
                                raise ValueError(
                                    "rollback ambiguous legacy attachment ownership: "
                                    + str(att_id)
                                )
                            if field == "path":
                                if (
                                    src_key in claimed_primary_keys
                                    and claimed_primary_keys[src_key] != att_id
                                ):
                                    raise ValueError(
                                        "rollback ambiguous legacy attachment path: "
                                        + val
                                    )
                                claimed_primary_keys[src_key] = att_id
                            after_rec[field] = move_by_src_key[src_key]
                            matched_any = True
                if matched_any:
                    attachment_moves[att_id] = {
                        "before": before_rec,
                        "after": after_rec,
                    }

        return paper_moves, attachment_moves

    def _preflight_registry_conflicts(
        self, journal, state, paper_moves, attachment_moves
    ):
        committed = bool(
            journal.get("completed_at") or journal.get("status") == "COMPLETED"
        )
        for paper_id, rec in paper_moves.items():
            if paper_id not in state["papers"]:
                raise ValueError(
                    f"rollback conflict: paper {paper_id} is missing from registry"
                )
            cur_paper = state["papers"][paper_id]
            before_p = rec["before"]
            after_p = rec["after"]
            for field in ("pdf", "sidecar"):
                exp_before = before_p.get(field)
                exp_after = after_p.get(field)
                cur_val = cur_paper.get(field)
                if self._paths_equal(exp_after, exp_before):
                    if not self._paths_equal(cur_val, exp_after):
                        raise ValueError(
                            f"rollback conflict: paper {paper_id} {field} was subsequently modified"
                        )
                elif committed:
                    if not self._paths_equal(cur_val, exp_after):
                        raise ValueError(
                            f"rollback conflict: paper {paper_id} {field} was subsequently moved or modified"
                        )
                else:
                    if not (
                        self._paths_equal(cur_val, exp_before)
                        or self._paths_equal(cur_val, exp_after)
                    ):
                        raise ValueError(
                            f"rollback conflict: paper {paper_id} {field} was modified after interrupted operation"
                        )
        for att_id, rec in attachment_moves.items():
            if att_id not in state["attachments"]:
                raise ValueError(
                    f"rollback conflict: attachment {att_id} is missing from registry"
                )
            cur_att = state["attachments"][att_id]
            before_a = rec["before"]
            after_a = rec["after"]
            for field in ("path", "sidecar", "source"):
                exp_before = before_a.get(field)
                exp_after = after_a.get(field)
                if self._paths_equal(exp_after, exp_before):
                    continue
                cur_val = cur_att.get(field)
                if committed:
                    if not self._paths_equal(cur_val, exp_after):
                        raise ValueError(
                            f"rollback conflict: attachment {att_id} {field} was subsequently moved or modified"
                        )
                else:
                    if not (
                        self._paths_equal(cur_val, exp_before)
                        or self._paths_equal(cur_val, exp_after)
                    ):
                        raise ValueError(
                            f"rollback conflict: attachment {att_id} {field} was modified after interrupted operation"
                        )

    def _rollback(self, journal, journal_path):
        try:
            # Preflight both registry scope/conflicts and every file hash/collision
            # before changing any bytes on disk or mutating library.json.
            state = self._load()
            paper_moves, attachment_moves = self._resolve_rollback_scope(journal)
            self._preflight_registry_conflicts(
                journal, state, paper_moves, attachment_moves
            )
            recovery: list[tuple[dict[str, Any], Path | None, list[Path]]] = []
            for move in reversed(journal["moves"]):
                if move.get("reuse_existing"):
                    recovery.append((move, None, []))
                    continue
                original = self.path(move["source"])
                stage = self.path(move["stage"]) if move.get("stage") else None
                target = self.path(move["target"])
                present = [
                    p
                    for p in (stage, target)
                    if p is not None and p.exists() and _key(p) != _key(original)
                ]
                if original.exists():
                    if sha256_file(original) != move["sha256"]:
                        raise ValueError(
                            "rollback would overwrite changed source: " + str(original)
                        )
                    for p in present:
                        if sha256_file(p) != move["sha256"]:
                            raise ValueError("rollback target changed: " + str(p))
                    recovery.append((move, None, present))
                else:
                    if original.parent.exists() and any(
                        _key(p) == _key(original) for p in original.parent.iterdir()
                    ):
                        raise ValueError(
                            "rollback would overwrite changed source: " + str(original)
                        )
                    if not present or any(
                        sha256_file(p) != move["sha256"] for p in present
                    ):
                        raise ValueError(
                            "rollback file missing or changed: " + str(original)
                        )
                    recovery.append((move, present[0], present[1:]))
            for move, source, redundant in recovery:
                original = self.path(move["source"])
                if source:
                    original.parent.mkdir(parents=True, exist_ok=True)
                    _link_or_verified_copy(
                        source, original, expected_sha256=move["sha256"]
                    )
                    source.unlink()
                for p in redundant:
                    p.unlink()
                move["state"] = "RESTORED"
                _write(journal_path, journal)
            # Restore only path-related registry state for items touched by this
            # operation. Preserve unrelated papers, later attachments, and later
            # edits to metadata, tags, selections, views, filters, and collections.
            state = self._load()
            for paper_id, rec in paper_moves.items():
                if paper_id in state["papers"]:
                    old = rec["before"]
                    for key in ("pdf", "sidecar", "aliases"):
                        state["papers"][paper_id][key] = deepcopy(old.get(key))
            for attachment_id, rec in attachment_moves.items():
                if attachment_id in state["attachments"]:
                    old_att = rec["before"]
                    for key in ("path", "sidecar", "source"):
                        state["attachments"][attachment_id][key] = deepcopy(
                            old_att.get(key)
                        )
            _write(self.state_path, state)
            self._invalidate_cache()
            journal.update(status="ROLLED_BACK", rolled_back_at=_now())
        except Exception as exc:
            journal["status"] = "ROLLBACK_REQUIRED"
            journal.setdefault("errors", []).append(str(exc))
        _write(journal_path, journal)
        return deepcopy(journal)

    def rollback(self, operation_id):
        path = self._journal_path(operation_id)
        with self._locked():
            journal = _read(path)
            if not self._same_root(journal.get("root")):
                raise ValueError("operation belongs to a different library")
            if journal.get("status") == "ROLLED_BACK":
                return journal
            return self._rollback(journal, path)

    def resolve_document(self, paper_id):
        row = self.get(paper_id)
        if not row:
            raise KeyError(paper_id)
        validate_parser_input(row["pdf_path"], sidecar_path=row["sidecar_path"])
        config = {
            "id": paper_id,
            "pdf": row["pdf_path"],
            "sidecar": row["sidecar_path"],
        }
        if row["metadata"].get("artifact"):
            config["artifact"] = row["metadata"]["artifact"]
        return config


__all__ = [
    "SCHEMA",
    "TEMPLATES",
    "FIELDS",
    "DEFAULT_VIEWS",
    "collect_import_paths",
    "LibraryService",
]
