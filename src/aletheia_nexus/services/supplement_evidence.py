"""Shared 4-layer SI delivery evidence verification (R2 / R5 / R6)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aletheia_nexus.content.gate import ParserInput, sha256_file, validate_parser_input
from aletheia_nexus.core.identifiers.doi import normalize_doi

_ATTACHMENT_SCHEMA = "aletheia-nexus/attachment-source/v1"
_LOCAL_ATTACHMENT_SCHEMA = "aletheia-nexus/local-attachment/v1"
_STANDALONE_SCHEMA = "aletheia-nexus/standalone-attachment-source/v1"
_INVENTORY_SCHEMA = "aletheia-nexus/supplement-inventory/v1"
_COMMIT_SCHEMA = "aletheia-nexus/attachment-commit/v1"

_BOUND_ROLES = frozenset(
    {"SUPPLEMENT", "SOURCE_DATA", "REPORTING_SUMMARY", "PEER_REVIEW", "OTHER"}
)
_STANDALONE_ROLES = frozenset(
    {"SUPPLEMENT", "SOURCE_DATA", "REPORTING_SUMMARY", "PEER_REVIEW"}
)
_ROLE_RECEIPT_SUFFIX_RE = re.compile(
    r"^(?:SI|SourceData|PeerReview|ReportingSummary|Other)-\d+(?:\.[A-Za-z0-9]+)+\.attachment\.json$"
)
_ROLE_FILE_SUFFIX_RE = re.compile(
    r"^(?:SI|SourceData|PeerReview|ReportingSummary|Other)-\d+(?:\.[A-Za-z0-9]+)+$"
)
_DELIVERED_STATUSES = frozenset({"SAVED", "REUSED"})
_NON_MATERIAL_STATUSES = frozenset({"REFERENCE_ONLY", "EXCLUDED"})


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non_finite_json_constant:{token}")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _normalize_resolved(path: Path) -> Path:
    raw = str(path)
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + raw[8:])
        if raw.startswith("\\\\?\\"):
            return Path(raw[4:])
    return path


def _doi_key(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return normalize_doi(value)
    except (TypeError, ValueError):
        return value.strip().casefold() or None


def _is_symlink_or_junction(path: Path) -> bool:
    return bool(
        path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    )


def _path_key(path: Path) -> str:
    return str(path.absolute()).replace("\\", "/").casefold()


def _safe_contained_file(
    raw_path: Path,
    *,
    roots: tuple[Path, ...],
) -> tuple[Path | None, str | None]:
    if not raw_path.is_absolute():
        return None, "UNSAFE_PATH"
    root_norm_keys = {os.path.normcase(str(r)) for r in roots}
    cur = raw_path
    while True:
        if _is_symlink_or_junction(cur):
            return None, "UNSAFE_SYMLINK"
        if os.path.normcase(str(cur)) in root_norm_keys:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    try:
        resolved = _normalize_resolved(raw_path.resolve())
    except OSError:
        return None, "MISSING_FILE"
    matching_roots = [r for r in roots if resolved.is_relative_to(r)]
    if not matching_roots:
        return None, "OUTSIDE_ROOT"
    for r in matching_roots:
        walk = r
        for part in resolved.relative_to(r).parts:
            walk = walk / part
            if _is_symlink_or_junction(walk):
                return None, "UNSAFE_SYMLINK"
    if not raw_path.is_file() or not resolved.is_file():
        return None, "MISSING_FILE"
    return resolved, None


def _safe_contained_dir(raw_dir: Path, *, roots: tuple[Path, ...]) -> bool:
    if _is_symlink_or_junction(raw_dir):
        return False
    try:
        resolved = _normalize_resolved(raw_dir.resolve())
    except OSError:
        return False
    matching_roots = [r for r in roots if resolved.is_relative_to(r)]
    if not matching_roots:
        return False
    for r in matching_roots:
        walk = r
        for part in resolved.relative_to(r).parts:
            walk = walk / part
            if _is_symlink_or_junction(walk):
                return False
    return resolved.is_dir()


def _read_strict_json(path: Path) -> tuple[Any, str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None, "UNREADABLE"
    if not text.strip():
        return None, "INVALID_JSON"
    try:
        return json.loads(text, parse_constant=_reject_json_constant), None
    except (json.JSONDecodeError, ValueError):
        return None, "INVALID_JSON"


def validate_inventory_payload(
    payload: Any,
    *,
    expected_doi: str | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate structure, nested types, and count semantics of ``.si-inventory.json``.

    Returns ``(payload, [])`` on success, or ``(None, errors)`` without raising
    on any malformed input.
    """
    errors: list[dict[str, Any]] = []

    def _err(code: str, field: str, message: str) -> None:
        errors.append({"code": code, "field": field, "message": message})

    if not isinstance(payload, dict):
        _err("INVALID_TYPE", "root", "inventory payload must be an object")
        return None, errors

    if payload.get("schema") != _INVENTORY_SCHEMA:
        _err("SCHEMA_MISMATCH", "schema", "unsupported inventory schema")

    if "doi" in payload and payload["doi"] is not None:
        if not isinstance(payload["doi"], str):
            _err("INVALID_TYPE", "doi", "doi must be a string or null")
        elif (
            expected_doi
            and payload["doi"].strip()
            and _doi_key(payload["doi"]) != _doi_key(expected_doi)
        ):
            _err("DOI_MISMATCH", "doi", "inventory DOI does not match expected DOI")

    discovery = payload.get("discovery")
    if not isinstance(discovery, dict):
        _err("INVALID_TYPE", "discovery", "discovery must be an object")
    else:
        if not _is_nonempty_str(discovery.get("status")):
            _err(
                "INVALID_TYPE",
                "discovery.status",
                "discovery.status must be a non-empty string",
            )
        if "issues" in discovery:
            issues = discovery["issues"]
            if not isinstance(issues, list) or not all(
                isinstance(i, dict) for i in issues
            ):
                _err(
                    "INVALID_TYPE",
                    "discovery.issues",
                    "discovery.issues must be a list of objects",
                )

    delivery = payload.get("delivery")
    delivery_ok = False
    if not isinstance(delivery, dict):
        _err("INVALID_TYPE", "delivery", "delivery must be an object")
    else:
        delivery_ok = True
        if not _is_nonempty_str(delivery.get("status")):
            _err(
                "INVALID_TYPE",
                "delivery.status",
                "delivery.status must be a non-empty string",
            )
            delivery_ok = False
        for bkey in ("all_selected_candidates_delivered", "persisted", "cancelled"):
            if bkey in delivery and type(delivery[bkey]) is not bool:
                _err(
                    "INVALID_TYPE",
                    f"delivery.{bkey}",
                    f"delivery.{bkey} must be a boolean",
                )
        if "stop_reason" in delivery and delivery["stop_reason"] is not None:
            if not isinstance(delivery["stop_reason"], str):
                _err(
                    "INVALID_TYPE",
                    "delivery.stop_reason",
                    "delivery.stop_reason must be a string or null",
                )
        if (
            "persistence_error" in delivery
            and delivery["persistence_error"] is not None
        ):
            if not isinstance(delivery["persistence_error"], dict):
                _err(
                    "INVALID_TYPE",
                    "delivery.persistence_error",
                    "delivery.persistence_error must be an object",
                )

    counts = payload.get("counts")
    counts_ok = False
    if not isinstance(counts, dict):
        _err("INVALID_TYPE", "counts", "counts must be an object")
    else:
        counts_ok = True
        for ikey in (
            "unique_delivered_files",
            "discovered_candidates",
            "selected_candidates",
            "non_material_candidates",
            "delivered_candidates",
        ):
            if ikey in counts:
                val = counts[ikey]
                if not _is_int(val) or val < 0:
                    _err(
                        "INVALID_TYPE",
                        f"counts.{ikey}",
                        f"counts.{ikey} must be a non-negative integer",
                    )
                    counts_ok = False
        if "by_status" in counts:
            by_status = counts["by_status"]
            if not isinstance(by_status, dict) or not all(
                isinstance(k, str) and _is_int(v) and v >= 0
                for k, v in by_status.items()
            ):
                _err(
                    "INVALID_TYPE",
                    "counts.by_status",
                    "counts.by_status must map strings to non-negative integers",
                )
                counts_ok = False

    if "sources" in payload:
        sources = payload["sources"]
        if not isinstance(sources, list):
            _err("INVALID_TYPE", "sources", "sources must be a list")
        else:
            for idx, src in enumerate(sources):
                if not isinstance(src, dict) or not _is_nonempty_str(src.get("id")):
                    _err(
                        "INVALID_TYPE",
                        f"sources[{idx}]",
                        "source entry must be an object with id",
                    )
                    continue
                if "attempts" in src:
                    attempts = src["attempts"]
                    if not isinstance(attempts, list) or not all(
                        isinstance(a, dict) for a in attempts
                    ):
                        _err(
                            "INVALID_TYPE",
                            f"sources[{idx}].attempts",
                            "attempts must be a list of objects",
                        )

    if "manifests" in payload:
        manifests = payload["manifests"]
        if not isinstance(manifests, list):
            _err("INVALID_TYPE", "manifests", "manifests must be a list")
        else:
            for idx, man in enumerate(manifests):
                if not isinstance(man, dict):
                    _err(
                        "INVALID_TYPE",
                        f"manifests[{idx}]",
                        "manifest entry must be an object",
                    )
                    continue
                if "status" in man and not _is_nonempty_str(man["status"]):
                    _err(
                        "INVALID_TYPE",
                        f"manifests[{idx}].status",
                        "manifest status must be a non-empty string",
                    )
                for ikey in ("discovered_count", "delivered_count", "excluded_count"):
                    if ikey in man and (not _is_int(man[ikey]) or man[ikey] < 0):
                        _err(
                            "INVALID_TYPE",
                            f"manifests[{idx}].{ikey}",
                            f"manifest {ikey} must be a non-negative integer",
                        )

    entries = payload.get("entries")
    entries_ok = False
    if not isinstance(entries, list):
        _err("INVALID_TYPE", "entries", "entries must be a list")
    else:
        entries_ok = True
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                _err("INVALID_TYPE", f"entries[{idx}]", "entry must be an object")
                entries_ok = False
                continue
            if not _is_nonempty_str(entry.get("id")):
                _err(
                    "INVALID_TYPE",
                    f"entries[{idx}].id",
                    "entry.id must be a non-empty string",
                )
                entries_ok = False
            if not _is_nonempty_str(entry.get("role")):
                _err(
                    "INVALID_TYPE",
                    f"entries[{idx}].role",
                    "entry.role must be a non-empty string",
                )
                entries_ok = False
            edeliv = entry.get("delivery")
            if not isinstance(edeliv, dict) or not _is_nonempty_str(
                edeliv.get("status")
            ):
                _err(
                    "INVALID_TYPE",
                    f"entries[{idx}].delivery",
                    "entry.delivery must be an object with status",
                )
                entries_ok = False
                continue
            for skey in ("sha256", "path", "source_record", "reason", "error"):
                if (
                    skey in edeliv
                    and edeliv[skey] is not None
                    and not isinstance(edeliv[skey], str)
                ):
                    _err(
                        "INVALID_TYPE",
                        f"entries[{idx}].delivery.{skey}",
                        f"delivery.{skey} must be a string or null",
                    )
                    entries_ok = False

    if (
        entries_ok
        and counts_ok
        and isinstance(entries, list)
        and isinstance(counts, dict)
    ):
        if (
            len(entries) > 0
            or (isinstance(delivery, dict) and delivery.get("status") == "COMPLETED")
        ) and "unique_delivered_files" not in counts:
            _err(
                "MISSING_FIELD",
                "counts.unique_delivered_files",
                "counts.unique_delivered_files is required when entries is non-empty or delivery is COMPLETED",
            )
        delivered_entries = [
            e for e in entries if e["delivery"]["status"] in _DELIVERED_STATUSES
        ]
        unique_files = {
            (e["role"], e["delivery"].get("sha256") or e["id"])
            for e in delivered_entries
        }
        material_entries = [
            e for e in entries if e["delivery"]["status"] not in _NON_MATERIAL_STATUSES
        ]
        if "unique_delivered_files" in counts and counts[
            "unique_delivered_files"
        ] != len(unique_files):
            _err(
                "COUNT_MISMATCH",
                "counts.unique_delivered_files",
                "unique_delivered_files does not match delivered entries",
            )
        if "delivered_candidates" in counts and counts["delivered_candidates"] != len(
            delivered_entries
        ):
            _err(
                "COUNT_MISMATCH",
                "counts.delivered_candidates",
                "delivered_candidates does not match delivered entries",
            )
        if "discovered_candidates" in counts and counts["discovered_candidates"] != len(
            entries
        ):
            _err(
                "COUNT_MISMATCH",
                "counts.discovered_candidates",
                "discovered_candidates does not match entries length",
            )
        if "selected_candidates" in counts and counts["selected_candidates"] != len(
            material_entries
        ):
            _err(
                "COUNT_MISMATCH",
                "counts.selected_candidates",
                "selected_candidates does not match material entries",
            )
        if "non_material_candidates" in counts and counts[
            "non_material_candidates"
        ] != sum(1 for e in entries if e["delivery"]["status"] == "REFERENCE_ONLY"):
            _err(
                "COUNT_MISMATCH",
                "counts.non_material_candidates",
                "non_material_candidates does not match REFERENCE_ONLY entries",
            )
        if "by_status" in counts:
            actual_by_status = dict(Counter(e["delivery"]["status"] for e in entries))
            nonzero_declared = {k: v for k, v in counts["by_status"].items() if v > 0}
            if nonzero_declared != actual_by_status:
                _err(
                    "COUNT_MISMATCH",
                    "counts.by_status",
                    "by_status does not match entry delivery statuses",
                )

    if (
        entries_ok
        and delivery_ok
        and isinstance(entries, list)
        and isinstance(delivery, dict)
    ):
        delivered_entries = [
            e for e in entries if e["delivery"]["status"] in _DELIVERED_STATUSES
        ]
        material_entries = [
            e for e in entries if e["delivery"]["status"] not in _NON_MATERIAL_STATUSES
        ]
        all_material_delivered = bool(material_entries) and all(
            e["delivery"]["status"] in _DELIVERED_STATUSES for e in material_entries
        )
        if delivery.get("all_selected_candidates_delivered") is True:
            if (
                delivery.get("stop_reason") is not None
                or delivery.get("status")
                in {"PARTIAL", "CANCELLED", "ABORTED", "FAILED", "NOT_DELIVERED"}
                or not all_material_delivered
            ):
                _err(
                    "DELIVERY_STATUS_MISMATCH",
                    "delivery.all_selected_candidates_delivered",
                    "all_selected_candidates_delivered=True contradicts delivery status or entries",
                )
        if delivery.get("status") == "COMPLETED":
            if (
                delivery.get("all_selected_candidates_delivered") is False
                or not delivered_entries
                or not all_material_delivered
            ):
                _err(
                    "DELIVERY_STATUS_MISMATCH",
                    "delivery.status",
                    "delivery.status=COMPLETED contradicts entries or coverage flag",
                )

    if errors:
        return None, errors
    return payload, []


def verify_attachment_receipt_file(
    receipt_path: Path,
    *,
    expected_parent: ParserInput | None = None,
    expected_doi: str | None = None,
    expected_role: str | None = None,
    expected_sha256: str | None = None,
    file_path: Path | None = None,
    roots: tuple[Path, ...] = (),
    standalone: bool = False,
) -> dict[str, Any]:
    """Verify a single ``.attachment.json`` or ``.standalone.json`` receipt (and optional file)."""
    from aletheia_nexus.services.supplements import _SUFFIXES, _validate_attachment

    def _fail(
        issue: str,
        reason: str,
        *,
        file_issue: str | None = None,
        schema: str | None = None,
        data: dict[str, Any] | None = None,
        role: str | None = None,
        sha256: str | None = None,
        resolved_file: Path | None = None,
        source_url_sha256: str | None = None,
        doi: str | None = None,
    ) -> dict[str, Any]:
        return {
            "valid": False,
            "issue": issue,
            "file_issue": file_issue,
            "reason": reason,
            "schema": schema,
            "data": data,
            "role": role,
            "sha256": sha256,
            "file_path": str(resolved_file) if resolved_file is not None else None,
            "source_url_sha256": source_url_sha256,
            "doi": doi,
        }

    rp = Path(receipt_path)
    if not rp.exists() and not _is_symlink_or_junction(rp):
        return _fail(
            "MISSING_RECEIPT", "SI 单件来源回执缺失，无法证明附件来源，请人工核对。"
        )

    if roots:
        safe_rp, rp_err = _safe_contained_file(rp, roots=roots)
        if safe_rp is None:
            if rp_err == "MISSING_FILE":
                return _fail(
                    "MISSING_RECEIPT",
                    "SI 单件来源回执缺失，无法证明附件来源，请人工核对。",
                )
            return _fail(
                "INVALID_RECEIPT", "SI 单件来源回执路径不安全或为符号链接，请人工核对。"
            )
    else:
        if any(_is_symlink_or_junction(p) for p in (rp, *rp.parents)):
            return _fail(
                "INVALID_RECEIPT",
                "SI 单件来源回执路径包含符号链接或目录联接，请人工核对。",
            )
        if not rp.is_file():
            return _fail(
                "MISSING_RECEIPT", "SI 单件来源回执缺失，无法证明附件来源，请人工核对。"
            )
        safe_rp = _normalize_resolved(rp.resolve())

    raw_data, read_err = _read_strict_json(safe_rp)
    if read_err is not None or not isinstance(raw_data, dict):
        return _fail("INVALID_RECEIPT", "SI 单件来源回执格式无效或已损坏，请人工核对。")

    schema = raw_data.get("schema")
    if not isinstance(schema, str):
        return _fail(
            "INVALID_RECEIPT",
            "SI 单件来源回执缺少 schema 字段，请人工核对。",
            data=raw_data,
        )

    role = raw_data.get("role")
    sha256 = raw_data.get("sha256")
    url_sha = (
        raw_data.get("source_url_sha256")
        if isinstance(raw_data.get("source_url_sha256"), str)
        else None
    )
    rec_doi: str | None = None

    if standalone:
        if (
            schema != _STANDALONE_SCHEMA
            or raw_data.get("association_status") != "DOI_ONLY"
        ):
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 来源回执 schema 或 association_status 无效，请人工核对。",
                schema=schema,
                data=raw_data,
            )
        if (
            not isinstance(role, str)
            or role not in _STANDALONE_ROLES
            or not _is_nonempty_str(sha256)
        ):
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 来源回执缺少有效的 role 或 sha256，请人工核对。",
                schema=schema,
                data=raw_data,
            )
        raw_doi = raw_data.get("doi")
        if not _is_nonempty_str(raw_doi):
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 来源回执缺少有效的 DOI，请人工核对。",
                schema=schema,
                data=raw_data,
            )
        try:
            rec_doi = normalize_doi(raw_doi)
        except (TypeError, ValueError):
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 来源回执包含非法 DOI 格式，请人工核对。",
                schema=schema,
                data=raw_data,
            )

        file_name = raw_data.get("file_name")
        if (
            not isinstance(file_name, str)
            or not file_name.strip()
            or Path(file_name).name != file_name
            or "\\" in file_name
            or "/" in file_name
            or file_name in {".", ".."}
        ):
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 来源回执文件名字段非法，请人工核对。",
                schema=schema,
                data=raw_data,
                doi=rec_doi,
            )

        if not _is_nonempty_str(url_sha) or not _is_nonempty_str(raw_data.get("id")):
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 来源回执缺少有效的 id 或 source_url_sha256，请人工核对。",
                schema=schema,
                data=raw_data,
                doi=rec_doi,
            )

        for opt_str in (
            "title",
            "candidate_id",
            "acquired_at",
            "source_url",
            "source_page",
        ):
            if (
                opt_str in raw_data
                and raw_data[opt_str] is not None
                and not isinstance(raw_data[opt_str], str)
            ):
                return _fail(
                    "INVALID_RECEIPT",
                    f"独立 SI 回执字段 {opt_str} 类型无效。",
                    schema=schema,
                    data=raw_data,
                    doi=rec_doi,
                )
        if "main_pdf" in raw_data and raw_data["main_pdf"] is not None:
            return _fail(
                "INVALID_RECEIPT",
                "独立 SI 回执不允许绑定 main_pdf。",
                schema=schema,
                data=raw_data,
                doi=rec_doi,
            )

        expected_dir_hash = hashlib.sha256(rec_doi.encode()).hexdigest()[:16]
        if safe_rp.parent.name != expected_dir_hash:
            return _fail(
                "PARENT_MISMATCH",
                "独立 SI 回执所在目录与 DOI 哈希不一致，请人工核对。",
                schema=schema,
                data=raw_data,
                role=role,
                sha256=sha256,
                source_url_sha256=url_sha,
                doi=rec_doi,
            )
        if expected_doi is not None and _doi_key(expected_doi) != rec_doi:
            return _fail(
                "PARENT_MISMATCH",
                "独立 SI 回执 DOI 与目标论文不一致，请人工核对。",
                schema=schema,
                data=raw_data,
                role=role,
                sha256=sha256,
                source_url_sha256=url_sha,
                doi=rec_doi,
            )

        assert isinstance(url_sha, str) and isinstance(sha256, str)
        expected_id = (
            "si_"
            + hashlib.sha256(
                f"{rec_doi}:{role}:{url_sha}:{sha256}".encode()
            ).hexdigest()[:24]
        )
        if (
            raw_data["id"] != expected_id
            or safe_rp.name != f"{expected_id}.standalone.json"
        ):
            return _fail(
                "RECEIPT_MISMATCH",
                "独立 SI 回执 ID 或文件名与内容哈希不一致，请人工核对。",
                schema=schema,
                data=raw_data,
                role=role,
                sha256=sha256,
                source_url_sha256=url_sha,
                doi=rec_doi,
            )
    else:
        if schema not in {_ATTACHMENT_SCHEMA, _LOCAL_ATTACHMENT_SCHEMA}:
            return _fail(
                "INVALID_RECEIPT",
                "SI 单件来源回执 schema 无效，请人工核对。",
                schema=schema,
                data=raw_data,
            )
        if (
            not isinstance(role, str)
            or role not in _BOUND_ROLES
            or not _is_nonempty_str(sha256)
        ):
            return _fail(
                "INVALID_RECEIPT",
                "SI 单件来源回执缺少有效的 role 或 sha256，请人工核对。",
                schema=schema,
                data=raw_data,
            )
        for opt_str in (
            "status",
            "source_url_sha256",
            "source_url",
            "candidate_id",
            "acquired_at",
            "created_at",
        ):
            if (
                opt_str in raw_data
                and raw_data[opt_str] is not None
                and not isinstance(raw_data[opt_str], str)
            ):
                return _fail(
                    "INVALID_RECEIPT",
                    f"SI 单件来源回执字段 {opt_str} 类型无效，请人工核对。",
                    schema=schema,
                    data=raw_data,
                )
        for opt_dict in ("validation", "retrieval"):
            if (
                opt_dict in raw_data
                and raw_data[opt_dict] is not None
                and not isinstance(raw_data[opt_dict], dict)
            ):
                return _fail(
                    "INVALID_RECEIPT",
                    f"SI 单件来源回执字段 {opt_dict} 类型无效，请人工核对。",
                    schema=schema,
                    data=raw_data,
                )

        rparent = raw_data.get("parent")
        if not isinstance(rparent, dict):
            return _fail(
                "PARENT_MISMATCH",
                "SI 来源回执缺少父论文绑定信息，请人工核对。",
                schema=schema,
                data=raw_data,
                role=role,
                sha256=sha256,
                source_url_sha256=url_sha,
            )
        for pkey in ("article_id", "pdf_sha256", "sidecar_sha256"):
            if not _is_nonempty_str(rparent.get(pkey)):
                return _fail(
                    "INVALID_RECEIPT",
                    f"SI 来源回执缺少有效的 parent.{pkey}，请人工核对。",
                    schema=schema,
                    data=raw_data,
                    role=role,
                    sha256=sha256,
                    source_url_sha256=url_sha,
                )
        if (
            "doi" in rparent
            and rparent["doi"] is not None
            and not isinstance(rparent["doi"], str)
        ):
            return _fail(
                "INVALID_RECEIPT",
                "SI 来源回执 parent.doi 字段类型无效，请人工核对。",
                schema=schema,
                data=raw_data,
                role=role,
                sha256=sha256,
                source_url_sha256=url_sha,
            )
        if (
            "doi" in rparent
            and isinstance(rparent["doi"], str)
            and not rparent["doi"].strip()
        ):
            return _fail(
                "INVALID_RECEIPT",
                "SI 来源回执 parent.doi 字段为空，请人工核对。",
                schema=schema,
                data=raw_data,
                role=role,
                sha256=sha256,
                source_url_sha256=url_sha,
            )
        rec_doi = _doi_key(rparent.get("doi"))

        exp_doi_key = _doi_key(
            expected_doi
            if expected_doi is not None
            else getattr(expected_parent, "doi", None)
        )
        if expected_parent is not None:
            if (
                rparent["pdf_sha256"] != expected_parent.pdf_sha256
                or rparent["article_id"] != expected_parent.article_id
                or rparent["sidecar_sha256"] != expected_parent.sidecar_sha256
            ):
                return _fail(
                    "PARENT_MISMATCH",
                    "SI 来源回执的父论文身份与当前正文冲突，请人工核对。",
                    schema=schema,
                    data=raw_data,
                    role=role,
                    sha256=sha256,
                    source_url_sha256=url_sha,
                    doi=rec_doi,
                )
        if schema == _ATTACHMENT_SCHEMA:
            # Backward-compatible: legacy attachment-source/v1 receipts omitted parent["doi"]
            # when binding solely by (article_id, pdf_sha256, sidecar_sha256). When "doi" is
            # explicitly present (or when expected_parent is absent), validate it strictly.
            if "doi" in rparent:
                if (exp_doi_key or rec_doi) and rec_doi != exp_doi_key:
                    return _fail(
                        "PARENT_MISMATCH",
                        "SI 来源回执的 DOI 与当前正文冲突，请人工核对。",
                        schema=schema,
                        data=raw_data,
                        role=role,
                        sha256=sha256,
                        source_url_sha256=url_sha,
                        doi=rec_doi,
                    )
            elif expected_parent is None and exp_doi_key is not None:
                return _fail(
                    "PARENT_MISMATCH",
                    "SI 来源回执缺少 parent.doi，请人工核对。",
                    schema=schema,
                    data=raw_data,
                    role=role,
                    sha256=sha256,
                    source_url_sha256=url_sha,
                    doi=rec_doi,
                )
        else:
            # local-attachment/v1: parent.doi is optional, validate only if explicitly present & non-empty
            if (
                rec_doi is not None
                and exp_doi_key is not None
                and rec_doi != exp_doi_key
            ):
                return _fail(
                    "PARENT_MISMATCH",
                    "SI 本地附件回执的 DOI 与当前正文冲突，请人工核对。",
                    schema=schema,
                    data=raw_data,
                    role=role,
                    sha256=sha256,
                    source_url_sha256=url_sha,
                    doi=rec_doi,
                )

    if expected_role is not None and role != expected_role:
        return _fail(
            "RECEIPT_MISMATCH",
            "SI 来源回执附件角色与预期不一致，请人工核对。",
            schema=schema,
            data=raw_data,
            role=role,
            sha256=sha256,
            source_url_sha256=url_sha,
            doi=rec_doi,
        )
    if expected_sha256 is not None and sha256 != expected_sha256:
        return _fail(
            "RECEIPT_MISMATCH",
            "SI 来源回执文件哈希与交付记录不一致，请人工核对。",
            schema=schema,
            data=raw_data,
            role=role,
            sha256=sha256,
            source_url_sha256=url_sha,
            doi=rec_doi,
        )

    resolved_file: Path | None = None
    file_issue: str | None = None
    validation_meta: dict[str, Any] | None = None
    if file_path is not None:
        fp = Path(file_path)
        if not fp.exists() and not _is_symlink_or_junction(fp):
            file_issue = "MISSING_FILE"
        elif roots:
            safe_fp, fp_err = _safe_contained_file(fp, roots=roots)
            if safe_fp is None:
                file_issue = (
                    "MISSING_FILE" if fp_err == "MISSING_FILE" else "CORRUPT_FILE"
                )
            else:
                resolved_file = safe_fp
        else:
            if (
                any(_is_symlink_or_junction(p) for p in (fp, *fp.parents))
                or not fp.is_file()
            ):
                file_issue = "CORRUPT_FILE"
            else:
                resolved_file = _normalize_resolved(fp.resolve())

        if resolved_file is not None:
            try:
                actual_file_sha = sha256_file(resolved_file)
            except OSError:
                file_issue = "CORRUPT_FILE"
                resolved_file = None
            else:
                if actual_file_sha != sha256:
                    file_issue = "CORRUPT_FILE"
                    resolved_file = None
                else:
                    suffix = resolved_file.suffix.lower()
                    if suffix not in _SUFFIXES:
                        file_issue = "CORRUPT_FILE"
                        resolved_file = None
                    else:
                        try:
                            validation_meta = _validate_attachment(
                                resolved_file, suffix
                            )
                        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                            file_issue = "CORRUPT_FILE"
                            resolved_file = None

    if file_issue is not None:
        return _fail(
            file_issue,
            "SI 附件文件缺失或校验失败。",
            file_issue=file_issue,
            schema=schema,
            data=raw_data,
            role=role,
            sha256=sha256,
            resolved_file=resolved_file,
            source_url_sha256=url_sha,
            doi=rec_doi,
        )

    return {
        "valid": True,
        "issue": None,
        "file_issue": None,
        "reason": None,
        "schema": schema,
        "data": raw_data,
        "role": role,
        "sha256": sha256,
        "file_path": str(resolved_file) if resolved_file is not None else None,
        "source_url_sha256": url_sha,
        "doi": rec_doi,
        "validation": validation_meta,
    }


def _resolve_library_path(library: Any, raw: Any) -> Path | None:
    if not isinstance(raw, str) or not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p
    if library is not None and getattr(library, "root", None) is not None:
        return Path(library.root) / p
    return p


def verify_bound_supplements(
    main: ParserInput,
    supplements_data: dict | None,
    *,
    library=None,
    root: Path,
    include_si: bool = True,
    force_recheck_si: bool = False,
) -> dict[str, Any]:
    """Verify 4-layer SI delivery evidence for ``main`` without mutating disk.

    Never raises on malformed disk files or library failures; per-paper errors
    are isolated into structured return values.
    """
    from aletheia_nexus.services.supplements import _SUFFIXES, _validate_attachment

    supp = supplements_data if isinstance(supplements_data, dict) else {}
    raw_si_status = supp.get("status")
    if not include_si:
        return {
            "category": "COMPLETE",
            "si_status": "NOT_REQUESTED",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_not_requested",
            "reason": "未请求获取补充材料（SI）。",
            "resolved_inventory_path": None,
            "resolved_items": [],
            "evidence_issue": None,
            "evidence_status": "NOT_REQUESTED",
            "needs_network": False,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    root_resolved = _normalize_resolved(Path(root).resolve())
    library_root = (
        _normalize_resolved(Path(library.root).resolve())
        if library is not None and getattr(library, "root", None) is not None
        else None
    )
    containment_roots = (
        (root_resolved, library_root)
        if library_root is not None and library_root != root_resolved
        else (root_resolved,)
    )

    main_dir = main.pdf_path.parent
    si_dir = main_dir / "SI"
    si_json_dir = si_dir / "json"
    si_dir_exists = _safe_contained_dir(si_dir, roots=containment_roots)
    si_json_exists = _safe_contained_dir(si_json_dir, roots=containment_roots)

    # 1. Layer 3 Library association lookup & raw bindings snapshot
    matched_paper: dict[str, Any] | None = None
    other_attachment_paths: set[str] = set()
    raw_bindings: dict[str, dict[str, Any]] | None = None
    library_unavailable = False

    if library is not None:
        lib_items: list[Any] = []
        if hasattr(library, "scan"):
            try:
                scan_res = library.scan()
                if not isinstance(scan_res, dict) or not isinstance(
                    scan_res.get("items"), list
                ):
                    library_unavailable = True
                else:
                    lib_items = scan_res["items"]
            except Exception:
                library_unavailable = True
        if hasattr(library, "attachment_bindings_snapshot"):
            try:
                snap = library.attachment_bindings_snapshot()
                if not isinstance(snap, dict):
                    library_unavailable = True
                else:
                    raw_bindings = snap
            except Exception:
                library_unavailable = True

        if not library_unavailable:
            main_sidecar_resolved = main.sidecar_path.resolve()
            main_pdf_resolved = main.pdf_path.resolve()
            for row in lib_items:
                if not isinstance(row, dict):
                    continue
                row_pdf = row.get("pdf_path")
                row_sidecar = row.get("sidecar_path")
                is_match = (
                    row.get("pdf_sha256") == main.pdf_sha256
                    and row.get("article_id") == main.article_id
                    and (
                        (
                            isinstance(row_sidecar, str)
                            and Path(row_sidecar).resolve() == main_sidecar_resolved
                        )
                        or (
                            isinstance(row_pdf, str)
                            and Path(row_pdf).resolve() == main_pdf_resolved
                        )
                    )
                )
                if is_match and matched_paper is None:
                    matched_paper = row
                else:
                    row_atts = row.get("attachments")
                    if isinstance(row_atts, (list, tuple)):
                        for att in row_atts:
                            if isinstance(att, dict) and isinstance(
                                att.get("path"), str
                            ):
                                other_attachment_paths.add(_path_key(Path(att["path"])))

    if library_unavailable:
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_library_unavailable",
            "reason": "文库索引不可读或扫描失败，无法核验 SI 归属证据，请先修复文库索引后再核对。",
            "resolved_inventory_path": None,
            "resolved_items": [],
            "evidence_issue": "LIBRARY_UNAVAILABLE",
            "evidence_status": "UNKNOWN",
            "needs_network": False,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    main_in_library_root = bool(
        library_root is not None
        and _normalize_resolved(main.pdf_path.resolve()).is_relative_to(library_root)
    )
    require_library_binding = library is not None and (
        matched_paper is not None or main_in_library_root
    )

    lib_by_sha_role: dict[tuple[str, str], dict[str, Any]] = {}
    lib_by_source: dict[str, dict[str, Any]] = {}
    lib_by_path: dict[str, dict[str, Any]] = {}
    if matched_paper is not None:
        matched_atts = matched_paper.get("attachments")
        if isinstance(matched_atts, (list, tuple)):
            for att in matched_atts:
                if not isinstance(att, dict):
                    continue
                sha = att.get("sha256")
                role = att.get("role")
                if isinstance(sha, str) and isinstance(role, str):
                    lib_by_sha_role[(sha, role)] = att
                src = att.get("source")
                if isinstance(src, str) and src:
                    lib_by_source[_path_key(Path(src))] = att
                apath = att.get("path")
                if isinstance(apath, str) and apath:
                    lib_by_path[_path_key(Path(apath))] = att

    # 2. Layer 4 Check .si-inventory.json at main's current path using validate_inventory_payload
    expected_inv_path = si_json_dir / f"{main.pdf_path.stem}.si-inventory.json"
    inv_payload: dict[str, Any] | None = None
    inv_validation_errors: list[dict[str, Any]] = []
    resolved_inventory_path: str | None = None
    inventory_corrupt = False
    if expected_inv_path.exists() or _is_symlink_or_junction(expected_inv_path):
        safe_inv, _ = _safe_contained_file(expected_inv_path, roots=containment_roots)
        if safe_inv is None:
            inventory_corrupt = True
        else:
            parsed_inv, inv_read_err = _read_strict_json(safe_inv)
            if inv_read_err is not None:
                inventory_corrupt = True
            else:
                validated_inv, inv_validation_errors = validate_inventory_payload(
                    parsed_inv, expected_doi=main.doi
                )
                if validated_inv is None:
                    inventory_corrupt = True
                else:
                    inv_payload = validated_inv
                    resolved_inventory_path = str(safe_inv)

    # 3. Check .commits/*.commit.json strictly scoped to main
    from aletheia_nexus.services.supplements import (
        _TEMP_REGISTRY_LOCK,
        _read_journal_json,
    )

    commits_dir = si_json_dir / ".commits"
    has_unproven_commit = False
    has_pending_commit = False
    with _TEMP_REGISTRY_LOCK:
        if _safe_contained_dir(commits_dir, roots=containment_roots):
            for commit_file in sorted(commits_dir.glob("*.commit.json")):
                if _is_symlink_or_junction(commit_file):
                    has_unproven_commit = True
                    continue
                try:
                    cdata = _read_journal_json(commit_file)
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                    has_unproven_commit = True
                    continue
                if not isinstance(cdata, dict) or cdata.get("schema") != _COMMIT_SCHEMA:
                    has_unproven_commit = True
                    continue
                cparent = cdata.get("parent")
                if not isinstance(cparent, dict):
                    has_unproven_commit = True
                    continue
                if (
                    cparent.get("pdf_sha256") != main.pdf_sha256
                    or cparent.get("article_id") != main.article_id
                    or cparent.get("sidecar_sha256") != main.sidecar_sha256
                ):
                    continue
                if cdata.get("stage") in {
                    "CONFLICT_PRESERVED",
                    "UNPROVEN_COMMIT_ARTIFACT",
                }:
                    has_unproven_commit = True
                else:
                    has_pending_commit = True

    if has_unproven_commit:
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_unproven_commit_artifact",
            "reason": "检测到无法证明归属的 SI 提交冲突文件，原件已保留，请人工核对后再继续。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": [],
            "evidence_issue": "UNPROVEN_COMMIT_ARTIFACT",
            "evidence_status": "NEEDS_REVIEW",
            "needs_network": False,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    # 4. Collect expected attachments & receipts strictly scoped to main
    raw_supp_items = supp.get("items")
    supp_items = [
        it
        for it in (raw_supp_items if isinstance(raw_supp_items, (list, tuple)) else ())
        if isinstance(it, dict) and it.get("status") in _DELIVERED_STATUSES
    ]
    inv_entries_raw = (inv_payload or {}).get("entries")
    inv_delivered_entries = [
        e
        for e in (inv_entries_raw if isinstance(inv_entries_raw, list) else ())
        if isinstance(e, dict)
        and isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") in _DELIVERED_STATUSES
    ]

    referenced_receipt_keys: set[str] = set()
    for it in supp_items:
        sr = it.get("source_record")
        if isinstance(sr, str) and sr:
            referenced_receipt_keys.add(_path_key(Path(sr)))
    for e in inv_delivered_entries:
        sr = (e.get("delivery") or {}).get("source_record")
        if isinstance(sr, str) and sr:
            referenced_receipt_keys.add(_path_key(Path(sr)))
    referenced_receipt_keys.update(lib_by_source.keys())

    # Scan SI/json/*.attachment.json scoped strictly to main
    main_stem_prefix = f"{main.pdf_path.stem}__"
    disk_receipts_for_main: list[tuple[Path, dict[str, Any] | None, str | None]] = []
    disk_receipts_by_key: dict[str, dict[str, Any]] = {}
    if si_json_exists:
        for rp in sorted(si_json_dir.glob("*.attachment.json")):
            rp_key = _path_key(rp)
            suffix_after_prefix = (
                rp.name[len(main_stem_prefix) :]
                if rp.name.startswith(main_stem_prefix)
                else ""
            )
            matches_main_naming = bool(
                suffix_after_prefix
                and _ROLE_RECEIPT_SUFFIX_RE.fullmatch(suffix_after_prefix)
            )
            is_explicitly_mine = (
                rp_key in referenced_receipt_keys or matches_main_naming
            )
            safe_rp, rp_err = _safe_contained_file(rp, roots=containment_roots)
            parsed_rp: dict[str, Any] | None = None
            if safe_rp is not None:
                raw_rp, _ = _read_strict_json(safe_rp)
                if isinstance(raw_rp, dict):
                    parsed_rp = raw_rp
            if not is_explicitly_mine:
                if not isinstance(parsed_rp, dict):
                    continue
                rparent = parsed_rp.get("parent")
                if not isinstance(rparent, dict):
                    continue
                if not (
                    rparent.get("pdf_sha256") == main.pdf_sha256
                    and rparent.get("article_id") == main.article_id
                    and rparent.get("sidecar_sha256") == main.sidecar_sha256
                ):
                    continue
            disk_receipts_for_main.append((rp, parsed_rp, rp_err))
            if isinstance(parsed_rp, dict):
                disk_receipts_by_key[rp_key] = parsed_rp

    unified: list[dict[str, Any]] = []
    seen_unified_keys: set[tuple[str | None, str | None, str | None]] = set()

    def _add_expected(
        *,
        path_candidates: list[str],
        historical_path: str | None,
        sha256: str | None,
        role: str | None,
        source_record: str | None,
    ) -> None:
        lib_att = (
            lib_by_sha_role.get((sha256, role))
            if isinstance(sha256, str) and isinstance(role, str)
            else None
        )
        if lib_att is None and isinstance(source_record, str) and source_record:
            lib_att = lib_by_source.get(_path_key(Path(source_record)))
        if lib_att is None:
            for cand in path_candidates:
                lib_att = lib_by_path.get(_path_key(Path(cand)))
                if lib_att is not None:
                    break
        all_paths = list(path_candidates)
        if lib_att is not None and isinstance(lib_att.get("path"), str):
            if lib_att["path"] not in all_paths:
                all_paths.insert(0, lib_att["path"])
        effective_source = source_record or (
            lib_att.get("source") if isinstance(lib_att, dict) else None
        )
        dedup_key = (
            sha256,
            role,
            _path_key(Path(effective_source))
            if isinstance(effective_source, str) and effective_source
            else (all_paths[0] if all_paths else None),
        )
        if dedup_key in seen_unified_keys:
            return
        seen_unified_keys.add(dedup_key)
        unified.append(
            {
                "path_candidates": all_paths,
                "historical_path": historical_path,
                "sha256": sha256,
                "role": role,
                "source_record": effective_source,
                "lib_att": lib_att,
            }
        )

    for it in supp_items:
        it_path = it.get("path") if isinstance(it.get("path"), str) else None
        cands = [it_path] if it_path else []
        _add_expected(
            path_candidates=cands,
            historical_path=it_path,
            sha256=it.get("sha256") if isinstance(it.get("sha256"), str) else None,
            role=it.get("role") if isinstance(it.get("role"), str) else None,
            source_record=it.get("source_record")
            if isinstance(it.get("source_record"), str)
            else None,
        )

    # Always inspect inv_delivered_entries even when supp_items is non-empty!
    for e in inv_delivered_entries:
        d = e["delivery"]
        d_path = d.get("path") if isinstance(d.get("path"), str) else None
        d_sha = d.get("sha256") if isinstance(d.get("sha256"), str) else None
        e_role = e.get("role") if isinstance(e.get("role"), str) else None
        d_sr = (
            d.get("source_record") if isinstance(d.get("source_record"), str) else None
        )
        # Only add if not already represented in unified by source_record or (sha, role)
        already_in_unified = any(
            (
                isinstance(d_sr, str)
                and d_sr
                and isinstance(u.get("source_record"), str)
                and _path_key(Path(u["source_record"])) == _path_key(Path(d_sr))
            )
            or (
                d_sha is not None
                and e_role is not None
                and u.get("sha256") == d_sha
                and u.get("role") == e_role
            )
            for u in unified
        )
        if not already_in_unified:
            _add_expected(
                path_candidates=[d_path] if d_path else [],
                historical_path=d_path,
                sha256=d_sha,
                role=e_role,
                source_record=d_sr,
            )

    if not unified and matched_paper is not None:
        matched_atts = matched_paper.get("attachments")
        if isinstance(matched_atts, (list, tuple)):
            for att in matched_atts:
                if isinstance(att, dict) and isinstance(att.get("path"), str):
                    _add_expected(
                        path_candidates=[att["path"]],
                        historical_path=att["path"],
                        sha256=att.get("sha256")
                        if isinstance(att.get("sha256"), str)
                        else None,
                        role=att.get("role")
                        if isinstance(att.get("role"), str)
                        else None,
                        source_record=att.get("source")
                        if isinstance(att.get("source"), str)
                        else None,
                    )

    active_manifest_receipt_keys: set[str] = set()
    active_url_replacements: dict[tuple[str, str], set[str]] = {}
    for e in inv_delivered_entries:
        d = e.get("delivery") or {}
        sr = d.get("source_record")
        if isinstance(sr, str) and sr:
            sr_key = _path_key(Path(sr))
            active_manifest_receipt_keys.add(sr_key)
            url_sha = e.get("source_url_sha256") or (
                (disk_receipts_by_key.get(sr_key) or {}).get("source_url_sha256")
            )
            erole = e.get("role")
            if isinstance(erole, str) and isinstance(url_sha, str) and url_sha:
                active_url_replacements.setdefault((erole, url_sha), set()).add(sr_key)
    for it in supp_items:
        sr = it.get("source_record")
        if isinstance(sr, str) and sr:
            sr_key = _path_key(Path(sr))
            active_manifest_receipt_keys.add(sr_key)
            rec = disk_receipts_by_key.get(sr_key)
            if isinstance(rec, dict) and rec.get("schema") == _ATTACHMENT_SCHEMA:
                url_sha = rec.get("source_url_sha256")
                irole = rec.get("role") or it.get("role")
                if isinstance(irole, str) and isinstance(url_sha, str) and url_sha:
                    active_url_replacements.setdefault((irole, url_sha), set()).add(
                        sr_key
                    )

    for rp, parsed_rp, _ in disk_receipts_for_main:
        rp_key = _path_key(rp)
        already = any(
            isinstance(u.get("source_record"), str)
            and _path_key(Path(u["source_record"])) == rp_key
            for u in unified
        )
        if not already:
            sha = (
                parsed_rp.get("sha256")
                if isinstance(parsed_rp, dict)
                and isinstance(parsed_rp.get("sha256"), str)
                else None
            )
            role = (
                parsed_rp.get("role")
                if isinstance(parsed_rp, dict)
                and isinstance(parsed_rp.get("role"), str)
                else None
            )
            sibling_file = si_dir / rp.name.removesuffix(".attachment.json")
            if isinstance(sha, str) and isinstance(role, str):
                matching_u = next(
                    (
                        u
                        for u in unified
                        if u.get("sha256") == sha and u.get("role") == role
                    ),
                    None,
                )
                if matching_u is not None:
                    sibling_str = str(sibling_file)
                    if sibling_str not in matching_u["path_candidates"]:
                        matching_u["path_candidates"].append(sibling_str)
                    continue
            if (
                rp_key not in active_manifest_receipt_keys
                and isinstance(parsed_rp, dict)
                and parsed_rp.get("schema") == _ATTACHMENT_SCHEMA
                and isinstance(parsed_rp.get("parent"), dict)
                and parsed_rp["parent"].get("pdf_sha256") == main.pdf_sha256
                and parsed_rp["parent"].get("article_id") == main.article_id
                and parsed_rp["parent"].get("sidecar_sha256") == main.sidecar_sha256
                and (
                    "doi" not in parsed_rp["parent"]
                    or (
                        not (
                            getattr(main, "doi", None) or parsed_rp["parent"].get("doi")
                        )
                        or (
                            isinstance(
                                parsed_rp["parent"].get("doi"), (str, type(None))
                            )
                            and _doi_key(parsed_rp["parent"].get("doi"))
                            == _doi_key(getattr(main, "doi", None))
                        )
                    )
                )
            ):
                rp_url_sha = parsed_rp.get("source_url_sha256")
                if isinstance(role, str) and isinstance(rp_url_sha, str) and rp_url_sha:
                    replacers = active_url_replacements.get((role, rp_url_sha))
                    if replacers and rp_key not in replacers:
                        continue
            _add_expected(
                path_candidates=[str(sibling_file)],
                historical_path=str(sibling_file),
                sha256=sha,
                role=role,
                source_record=str(rp),
            )

    # Also detect orphan AN-named SI files belonging to main that lack any receipt/inventory/library entry
    if si_dir_exists:
        covered_paths = {
            _path_key(Path(cand)) for u in unified for cand in u["path_candidates"]
        }
        for fp in sorted(si_dir.iterdir()):
            if not fp.is_file() and not _is_symlink_or_junction(fp):
                continue
            if not fp.name.startswith(main_stem_prefix):
                continue
            rem = fp.name[len(main_stem_prefix) :]
            if not _ROLE_FILE_SUFFIX_RE.fullmatch(rem):
                continue
            if _path_key(fp) in covered_paths:
                continue
            expected_rp = si_json_dir / (fp.name + ".attachment.json")
            if expected_rp.exists() or _is_symlink_or_junction(expected_rp):
                # Receipt exists on disk (already evaluated or superseded in disk_receipts_for_main)
                continue
            _add_expected(
                path_candidates=[str(fp)],
                historical_path=str(fp),
                sha256=None,
                role=None,
                source_record=None,
            )

    has_an_named_files = any(
        any(
            Path(cand).name.startswith(main_stem_prefix)
            and bool(
                _ROLE_FILE_SUFFIX_RE.fullmatch(Path(cand).name[len(main_stem_prefix) :])
            )
            for cand in u["path_candidates"]
        )
        for u in unified
    )
    receipt_required_globally = bool(
        si_json_exists
        or inv_payload is not None
        or "inventory_path" in supp
        or "inventory" in supp
        or any(u.get("source_record") for u in unified)
        or (matched_paper is not None and bool(matched_paper.get("attachments")))
        or has_an_named_files
    )

    # Index raw_bindings for Layer 3 orphan/conflict detection
    matched_paper_id = matched_paper.get("id") if matched_paper is not None else None
    raw_bindings_by_path: dict[str, list[dict[str, Any]]] = {}
    raw_bindings_by_source: dict[str, list[dict[str, Any]]] = {}
    if isinstance(raw_bindings, dict):
        for b in raw_bindings.values():
            if not isinstance(b, dict):
                continue
            bp = _resolve_library_path(library, b.get("path"))
            if bp is not None:
                raw_bindings_by_path.setdefault(_path_key(bp), []).append(b)
            bs = _resolve_library_path(library, b.get("source"))
            if bs is not None:
                raw_bindings_by_source.setdefault(_path_key(bs), []).append(b)

    # 5. Verify every unified attachment (Layer 1, Layer 2, Layer 3)
    needs_review_issue: str | None = None
    needs_review_reason: str | None = None
    incomplete_file_issue: str | None = None
    library_binding_missing = False
    resolved_items: list[dict[str, Any]] = []
    valid_item_count = 0

    def _flag_review(issue: str, reason: str) -> None:
        nonlocal needs_review_issue, needs_review_reason
        if needs_review_issue is None:
            needs_review_issue = issue
            needs_review_reason = reason

    for u in unified:
        resolved_file: Path | None = None
        actual_sha: str | None = None
        file_issue: str | None = None
        for raw_cand in u["path_candidates"]:
            cand_path = Path(raw_cand)
            if not cand_path.exists() and not _is_symlink_or_junction(cand_path):
                continue
            safe_f, err = _safe_contained_file(cand_path, roots=containment_roots)
            if safe_f is None:
                file_issue = "CORRUPT_FILE"
                continue
            try:
                cand_sha = sha256_file(safe_f)
            except OSError:
                file_issue = "CORRUPT_FILE"
                continue
            if u["sha256"] and cand_sha != u["sha256"]:
                file_issue = "CORRUPT_FILE"
                continue
            suffix = safe_f.suffix.lower()
            if suffix not in _SUFFIXES:
                file_issue = "CORRUPT_FILE"
                continue
            try:
                _validate_attachment(safe_f, suffix)
            except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                file_issue = "CORRUPT_FILE"
                continue
            resolved_file = safe_f
            actual_sha = cand_sha
            file_issue = None
            break

        if resolved_file is None and file_issue is None:
            file_issue = "MISSING_FILE"

        # Layer 2: Verify single receipt using shared verify_attachment_receipt_file
        receipt_issue: str | None = None
        src_rec = u.get("source_record")
        verified_receipt: dict[str, Any] | None = None
        if receipt_required_globally:
            if not isinstance(src_rec, str) or not src_rec:
                receipt_issue = "MISSING_RECEIPT"
                _flag_review(
                    "MISSING_RECEIPT",
                    "SI 单件来源回执（.attachment.json）缺失，无法证明附件来源，请人工核对。",
                )
            else:
                rp_res = verify_attachment_receipt_file(
                    Path(src_rec),
                    expected_parent=main,
                    expected_role=u.get("role"),
                    expected_sha256=u.get("sha256"),
                    file_path=None,
                    roots=containment_roots,
                    standalone=False,
                )
                if (
                    not rp_res["valid"]
                    and resolved_file is not None
                    and Path(src_rec).name.endswith(".attachment.json")
                    and _safe_contained_file(Path(src_rec), roots=containment_roots)[1]
                    in {"OUTSIDE_ROOT", "MISSING_FILE"}
                ):
                    relocated_rp = (
                        resolved_file.parent
                        / "json"
                        / f"{resolved_file.name}.attachment.json"
                    )
                    relocated_res = verify_attachment_receipt_file(
                        relocated_rp,
                        expected_parent=main,
                        expected_role=u.get("role"),
                        expected_sha256=u.get("sha256"),
                        file_path=None,
                        roots=containment_roots,
                        standalone=False,
                    )
                    if relocated_res["valid"]:
                        src_p_orig = Path(src_rec)
                        orig_matches = True
                        if src_p_orig.exists() and not _is_symlink_or_junction(
                            src_p_orig
                        ):
                            try:
                                orig_matches = sha256_file(relocated_rp) == sha256_file(
                                    src_p_orig
                                )
                            except OSError:
                                orig_matches = False
                        if orig_matches:
                            rp_res = relocated_res
                            src_rec = str(relocated_rp)
                if not rp_res["valid"]:
                    receipt_issue = str(rp_res["issue"] or "INVALID_RECEIPT")
                    _flag_review(
                        receipt_issue,
                        str(
                            rp_res["reason"] or "SI 单件来源回执校验失败，请人工核对。"
                        ),
                    )
                else:
                    verified_receipt = rp_res["data"]
                    if actual_sha is not None and rp_res["sha256"] != actual_sha:
                        file_issue = "CORRUPT_FILE"
                        resolved_file = None

        effective_sha = (
            u["sha256"]
            or (
                verified_receipt.get("sha256")
                if isinstance(verified_receipt, dict)
                else None
            )
            or actual_sha
        )
        effective_role = u["role"] or (
            verified_receipt.get("role") if isinstance(verified_receipt, dict) else None
        )

        # Layer 3: Library index consistency & conflict detection
        if library is not None:
            cand_raw_bindings: list[dict[str, Any]] = []
            if resolved_file is not None:
                if _path_key(resolved_file) in other_attachment_paths:
                    _flag_review(
                        "LIBRARY_CONFLICT",
                        "SI 附件文件在文库中被登记到其他父论文名下，存在归属冲突，请人工核对。",
                    )
                cand_raw_bindings.extend(
                    raw_bindings_by_path.get(_path_key(resolved_file), ())
                )
            if isinstance(src_rec, str) and src_rec:
                for b in raw_bindings_by_source.get(_path_key(Path(src_rec)), ()):
                    if b not in cand_raw_bindings:
                        cand_raw_bindings.append(b)
            for raw_cand in u["path_candidates"]:
                for b in raw_bindings_by_path.get(_path_key(Path(raw_cand)), ()):
                    if b not in cand_raw_bindings:
                        cand_raw_bindings.append(b)

            valid_raw_binding_found = False
            for b in cand_raw_bindings:
                b_parent = b.get("parent_id")
                b_sha = b.get("sha256")
                b_role = b.get("role")
                b_src = _resolve_library_path(library, b.get("source"))
                if matched_paper_id is None or b_parent != matched_paper_id:
                    _flag_review(
                        "LIBRARY_CONFLICT",
                        "文库附件绑定指向缺失或错误的父论文（parent_not_found / other_parent），请人工核对。",
                    )
                    break
                if effective_sha is not None and b_sha != effective_sha:
                    _flag_review(
                        "LIBRARY_CONFLICT",
                        "文库索引中的 SI 附件哈希与实际文件或来源回执不一致，请人工核对。",
                    )
                    break
                if effective_role is not None and b_role != effective_role:
                    _flag_review(
                        "LIBRARY_CONFLICT",
                        "文库索引中的 SI 附件角色与来源回执不一致，请人工核对。",
                    )
                    break
                if (
                    b_src is not None
                    and isinstance(src_rec, str)
                    and src_rec
                    and _path_key(b_src) != _path_key(Path(src_rec))
                ):
                    src_p = Path(src_rec)
                    identical_relocated_copy = False
                    try:
                        safe_b_src, _ = _safe_contained_file(
                            b_src, roots=containment_roots
                        )
                        if (
                            safe_b_src is not None
                            and not _is_symlink_or_junction(src_p)
                            and src_p.is_file()
                            and sha256_file(safe_b_src) == sha256_file(src_p)
                        ):
                            identical_relocated_copy = True
                    except OSError:
                        identical_relocated_copy = False
                    if not identical_relocated_copy:
                        _flag_review(
                            "LIBRARY_CONFLICT",
                            "文库索引中的 SI 来源回执路径与当前记录不一致，请人工核对。",
                        )
                        break
                valid_raw_binding_found = True

            # Also check matched_paper["attachments"] (supports mock libraries without attachment_bindings_snapshot)
            lib_att = u.get("lib_att")
            if lib_att is None and matched_paper is not None:
                if isinstance(effective_sha, str) and isinstance(effective_role, str):
                    lib_att = lib_by_sha_role.get((effective_sha, effective_role))
                if lib_att is None and isinstance(src_rec, str) and src_rec:
                    lib_att = lib_by_source.get(_path_key(Path(src_rec)))
                if lib_att is None and resolved_file is not None:
                    lib_att = lib_by_path.get(_path_key(resolved_file))
            if isinstance(lib_att, dict):
                if effective_sha is not None and lib_att.get("sha256") != effective_sha:
                    _flag_review(
                        "LIBRARY_CONFLICT",
                        "文库索引中的 SI 附件哈希与实际文件或来源回执不一致，请人工核对。",
                    )
                elif (
                    effective_role is not None and lib_att.get("role") != effective_role
                ):
                    _flag_review(
                        "LIBRARY_CONFLICT",
                        "文库索引中的 SI 附件角色与来源回执不一致，请人工核对。",
                    )
            elif (
                require_library_binding
                and receipt_required_globally
                and not valid_raw_binding_found
            ):
                if resolved_file is not None and receipt_issue is None:
                    library_binding_missing = True

        item_ok = (
            resolved_file is not None and file_issue is None and receipt_issue is None
        )
        if item_ok:
            valid_item_count += 1
        elif file_issue is not None and incomplete_file_issue is None:
            incomplete_file_issue = file_issue

        hist_path = u.get("historical_path") or (
            u["path_candidates"][0] if u["path_candidates"] else None
        )
        resolved_items.append(
            {
                "path": str(resolved_file) if resolved_file is not None else hist_path,
                "resolved_path": str(resolved_file)
                if resolved_file is not None
                else None,
                "historical_path": hist_path,
                "sha256": effective_sha,
                "role": effective_role,
                "source_record": src_rec,
                "valid": item_ok,
                "file_issue": file_issue,
                "receipt_issue": receipt_issue,
            }
        )

    # 5b. Layer 4 independent cross-check of inv_delivered_entries against unified/receipts
    if inv_payload is not None and inv_delivered_entries:
        for e in inv_delivered_entries:
            d = e["delivery"]
            e_role = e.get("role")
            e_sha = d.get("sha256")
            e_sr = d.get("source_record")
            e_path = d.get("path")
            # Match against resolved_items or disk receipts
            matched_item = None
            if isinstance(e_sr, str) and e_sr:
                e_sr_key = _path_key(Path(e_sr))
                matched_item = next(
                    (
                        ri
                        for ri in resolved_items
                        if isinstance(ri.get("source_record"), str)
                        and _path_key(Path(ri["source_record"])) == e_sr_key
                    ),
                    None,
                )
            if matched_item is None and isinstance(e_path, str) and e_path:
                e_path_key = _path_key(Path(e_path))
                matched_item = next(
                    (
                        ri
                        for ri in resolved_items
                        if (
                            isinstance(ri.get("historical_path"), str)
                            and _path_key(Path(ri["historical_path"])) == e_path_key
                        )
                        or (
                            isinstance(ri.get("resolved_path"), str)
                            and _path_key(Path(ri["resolved_path"])) == e_path_key
                        )
                    ),
                    None,
                )
            if matched_item is not None:
                if (
                    isinstance(e_sha, str)
                    and isinstance(matched_item.get("sha256"), str)
                    and e_sha != matched_item["sha256"]
                ) or (
                    isinstance(e_role, str)
                    and isinstance(matched_item.get("role"), str)
                    and e_role != matched_item["role"]
                ):
                    _flag_review(
                        "INVENTORY_MISMATCH",
                        "批次清单（.si-inventory.json）中的附件哈希或角色与单件来源回执矛盾，请人工核对。",
                    )
                    break

    # 6. If any receipt/parent/library/inventory-contradiction tampering detected -> NEEDS_REVIEW
    if needs_review_issue is not None:
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": f"si_{needs_review_issue.lower()}",
            "reason": needs_review_reason or "SI 交付证据核验失败，请人工核对。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": needs_review_issue,
            "evidence_status": "NEEDS_REVIEW",
            "needs_network": False,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    # 7. Check inventory completeness / persistence
    inv_required_evidence = bool(
        "inventory_path" in supp
        or si_json_exists
        or supp.get("inventory_persisted") is False
        or raw_si_status == "PERSISTENCE_INCOMPLETE"
    )
    inv_delivery = (
        inv_payload.get("delivery", {}) if isinstance(inv_payload, dict) else {}
    )
    inv_disc = inv_payload.get("discovery", {}) if isinstance(inv_payload, dict) else {}
    inv_counts = inv_payload.get("counts", {}) if isinstance(inv_payload, dict) else {}
    truncated = bool(supp.get("truncated"))

    inventory_issue: str | None = None
    if (
        raw_si_status == "PERSISTENCE_INCOMPLETE"
        or supp.get("inventory_persisted") is False
        or inv_delivery.get("persisted") is False
    ):
        inventory_issue = "PERSISTENCE_INCOMPLETE"
    elif inventory_corrupt:
        inventory_issue = "INVALID_INVENTORY"
    elif inv_payload is None and inv_required_evidence:
        inventory_issue = "MISSING_INVENTORY"
    elif inv_payload is not None:
        inv_entries = inv_payload.get("entries") or []
        material_undelivered = any(
            e["delivery"]["status"]
            not in (_DELIVERED_STATUSES | _NON_MATERIAL_STATUSES)
            for e in inv_entries
        )
        if inv_delivery.get("stop_reason") is not None or inv_delivery.get(
            "status"
        ) in {
            "PARTIAL",
            "CANCELLED",
            "ABORTED",
            "FAILED",
        }:
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif (bool(inv_entries) or raw_si_status == "COMPLETED") and (
            inv_delivery.get("status") != "COMPLETED"
            or inv_delivery.get("all_selected_candidates_delivered") is False
            or material_undelivered
        ):
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif inv_delivery.get("all_selected_candidates_delivered") is False and unified:
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif (
            raw_si_status == "COMPLETED"
            and inv_counts.get("unique_delivered_files", 0) == 0
        ):
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif unified:
            # Verify every valid resolved item is represented in inv_delivered_entries
            # (matching by source_record or (role, sha256) to support legal library rename/relocation)
            delivered_sr_keys = {
                _path_key(Path(e["delivery"]["source_record"]))
                for e in inv_delivered_entries
                if isinstance(e["delivery"].get("source_record"), str)
                and e["delivery"]["source_record"]
            }
            delivered_content_keys = {
                (e.get("role"), e["delivery"].get("sha256"))
                for e in inv_delivered_entries
                if isinstance(e.get("role"), str)
                and isinstance(e["delivery"].get("sha256"), str)
            }
            for ri in resolved_items:
                if not ri["valid"]:
                    continue
                sr_ok = (
                    isinstance(ri.get("source_record"), str)
                    and ri["source_record"]
                    and _path_key(Path(ri["source_record"])) in delivered_sr_keys
                )
                content_ok = (
                    ri.get("role"),
                    ri.get("sha256"),
                ) in delivered_content_keys
                if not (sr_ok or content_ok):
                    inventory_issue = "INCOMPLETE_INVENTORY"
                    break

    # 8. Check file missing / corrupt / pending commit
    if incomplete_file_issue is not None:
        effective_si = (
            "PARTIAL"
            if valid_item_count > 0
            else (
                raw_si_status
                if isinstance(raw_si_status, str)
                and raw_si_status in {"FAILED", "CANCELLED", "PARTIAL", "NOT_ATTEMPTED"}
                else "FAILED"
            )
        )
        return {
            "category": "SI_INCOMPLETE",
            "si_status": effective_si,
            "can_retry": True,
            "selected": True,
            "reason_code": f"si_{incomplete_file_issue.lower()}",
            "reason": "已记录的 SI 附件文件缺失或校验失败，将复用已有有效附件并仅补取缺失或损坏文件。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": incomplete_file_issue,
            "evidence_status": "MISSING"
            if incomplete_file_issue == "MISSING_FILE"
            else "CORRUPT",
            "needs_network": True,
            "library_binding_missing": library_binding_missing,
            "inventory_reconstructible": False,
        }

    if has_pending_commit:
        return {
            "category": "SI_INCOMPLETE",
            "si_status": "PARTIAL" if valid_item_count > 0 else "FAILED",
            "can_retry": True,
            "selected": True,
            "reason_code": "si_pending_commit",
            "reason": "检测到上次异常退出遗留的未完成 SI 提交记录；重试将安全恢复登记并补齐清单，无需重复下载已交付文件。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": "PENDING_COMMIT",
            "evidence_status": "REBUILDABLE_INVENTORY",
            "needs_network": False,
            "library_binding_missing": library_binding_missing,
            "inventory_reconstructible": bool(
                unified and valid_item_count == len(unified)
            ),
        }

    # 9. Checked zero SI (SI_NOT_FOUND)
    if raw_si_status == "SI_NOT_FOUND" and not unified:
        raw_supp_inv = supp.get("inventory")
        supp_disc = (
            raw_supp_inv.get("discovery") if isinstance(raw_supp_inv, dict) else None
        )
        has_material_inv_entry = (
            any(
                e["delivery"]["status"] not in _NON_MATERIAL_STATUSES
                for e in (inv_payload.get("entries") or [])
            )
            if inv_payload is not None
            else False
        )
        checked_zero_valid = (
            _discovery_ok_for_completed(
                inv_disc if inv_payload is not None else supp_disc,
                sources=(
                    inv_payload.get("sources")
                    if inv_payload is not None
                    else (
                        raw_supp_inv.get("sources")
                        if isinstance(raw_supp_inv, dict)
                        else None
                    )
                ),
            )
            and not has_material_inv_entry
            and not truncated
            and inventory_issue is None
            and (inv_payload is not None or not inv_required_evidence)
        )
        if checked_zero_valid:
            return {
                "category": "COMPLETE",
                "si_status": "SI_NOT_FOUND",
                "can_retry": force_recheck_si,
                "selected": False,
                "reason_code": "si_checked_zero_recheck"
                if force_recheck_si
                else "si_checked_zero",
                "reason": (
                    "正文来源有效且已完成 SI 路线检查（未发现 SI）；已启用手动强制重查。"
                    if force_recheck_si
                    else "正文来源有效且已完成 SI 路线检查（未发现 SI），默认不重复调度。"
                ),
                "resolved_inventory_path": resolved_inventory_path,
                "resolved_items": resolved_items,
                "evidence_issue": None,
                "evidence_status": "VERIFIED",
                "needs_network": force_recheck_si,
                "library_binding_missing": False,
                "inventory_reconstructible": False,
            }
        return {
            "category": "SI_INCOMPLETE",
            "si_status": "SI_NOT_FOUND",
            "can_retry": True,
            "selected": True,
            "reason_code": f"si_{(inventory_issue or 'incomplete_discovery').lower()}",
            "reason": "复用已验证正文，仅继续发现或核对 SI 清单；已有附件仍由原服务检查后复用。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": inventory_issue or "INCOMPLETE_DISCOVERY",
            "evidence_status": "MISSING",
            "needs_network": True,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    # 9b. Valid files & receipts, missing only library binding
    if library_binding_missing and unified and valid_item_count == len(unified):
        return {
            "category": "SI_INCOMPLETE",
            "si_status": "PARTIAL"
            if raw_si_status == "COMPLETED"
            else (
                raw_si_status
                if isinstance(raw_si_status, str) and raw_si_status
                else "PARTIAL"
            ),
            "can_retry": True,
            "selected": True,
            "reason_code": "si_missing_library_binding",
            "reason": (
                f"已有 {valid_item_count} 份 SI 附件文件与来源回执完整有效，仅缺少文库索引登记；"
                "重试将安全补齐文库登记，无需重新下载。"
            ),
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": "MISSING_LIBRARY_BINDING",
            "evidence_status": "REBUILDABLE_LIBRARY_BINDING",
            "needs_network": inventory_issue is not None,
            "library_binding_missing": True,
            "inventory_reconstructible": inventory_issue is not None,
        }

    # 10. Files & receipts valid, only inventory missing / invalid / incomplete
    if inventory_issue in {
        "PERSISTENCE_INCOMPLETE",
        "MISSING_INVENTORY",
        "INVALID_INVENTORY",
        "INCOMPLETE_INVENTORY",
    }:
        effective_si = (
            "PERSISTENCE_INCOMPLETE"
            if inventory_issue == "PERSISTENCE_INCOMPLETE"
            else (
                raw_si_status
                if isinstance(raw_si_status, str) and raw_si_status
                else "PARTIAL"
            )
        )
        reconstructible = bool(unified and valid_item_count == len(unified))
        if reconstructible:
            reason = (
                f"已有 {valid_item_count} 份附件与来源回执完整，但批次 SI 清单未完整持久化（{inventory_issue}）；"
                "重试将基于可信证据重建清单，无需重复下载。"
            )
            ev_status = "REBUILDABLE_INVENTORY"
        else:
            reason = "批次 SI 清单缺失或无效，需要重新核对并重建清单。"
            ev_status = "MISSING"
        return {
            "category": "SI_INCOMPLETE",
            "si_status": effective_si,
            "can_retry": True,
            "selected": True,
            "reason_code": f"si_{inventory_issue.lower()}",
            "reason": reason,
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": inventory_issue,
            "evidence_status": ev_status,
            "needs_network": True,
            "library_binding_missing": library_binding_missing,
            "inventory_reconstructible": reconstructible,
        }

    # 11. Complete check
    inv_checked_ok = inv_payload is None or _discovery_ok_for_completed(
        inv_disc, sources=inv_payload.get("sources")
    )
    complete_si = (
        raw_si_status == "COMPLETED"
        and not truncated
        and inventory_issue is None
        and inv_checked_ok
        and not library_binding_missing
        and bool(unified)
        and valid_item_count == len(unified)
    )
    if complete_si:
        return {
            "category": "COMPLETE",
            "si_status": "COMPLETED",
            "can_retry": force_recheck_si,
            "selected": False,
            "reason_code": "si_complete_recheck" if force_recheck_si else "si_complete",
            "reason": (
                "正文来源与 SI 证据均完整有效；已启用手动强制重查。"
                if force_recheck_si
                else "正文来源与检查点当前有效，完整完成项不重复调度。"
            ),
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": None,
            "evidence_status": "VERIFIED",
            "needs_network": force_recheck_si,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    if (
        (not inv_checked_ok or raw_si_status == "PARTIAL")
        and not truncated
        and not inventory_issue
        and not library_binding_missing
        and valid_item_count > 0
        and valid_item_count == len(unified)
        and inv_delivery.get("status") == "COMPLETED"
        and inv_delivery.get("all_selected_candidates_delivered") is True
        and not inv_disc.get("truncated")
        and only_discovery_pending(inv_payload, supp)
    ):
        return {
            **_discovery_gap(inv_payload, valid_item_count),
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "library_binding_missing": False,
            "inventory_reconstructible": False,
        }

    # Fallback: SI incomplete
    effective_si = (
        raw_si_status
        if isinstance(raw_si_status, str)
        and raw_si_status
        and raw_si_status != "COMPLETED"
        else ("PARTIAL" if valid_item_count > 0 else "NOT_ATTEMPTED")
    )
    return {
        "category": "SI_INCOMPLETE",
        "si_status": effective_si,
        "can_retry": True,
        "selected": True,
        "reason_code": f"si_{(inventory_issue or effective_si).lower()}",
        "reason": "复用已验证正文，仅继续发现或获取未完整取得的 SI；已有附件仍由原服务检查后复用。",
        "resolved_inventory_path": resolved_inventory_path,
        "resolved_items": resolved_items,
        "evidence_issue": inventory_issue,
        "evidence_status": "PARTIAL" if valid_item_count > 0 else "MISSING",
        "needs_network": True,
        "library_binding_missing": library_binding_missing,
        "inventory_reconstructible": False,
    }


_CLEAR_SOURCE_STATUSES = frozenset({"DISCOVERED", "NOT_FOUND", "COMPLETED", "CLEAR"})
_BOUNDED_EXCLUSION_REASONS = frozenset(
    {"ROLE_EXCLUDED", "PEER_REVIEW_EXCLUDED", "EXPLICITLY_EXCLUDED"}
)


_OPTIONAL_DISCOVERY_ISSUES = frozenset(
    {
        "INTERACTION_REQUIRED",
        "SOURCE_ERRORS",
        "UNRESOLVED_LINKS",
        "BROWSER_PAGE_UNAVAILABLE",
        "PAGE_FAILED",
    }
)
_DISCOVERY_ERRORS = frozenset(
    {
        "PAGE_FAILED",
        "INTERACTION_REQUIRED",
        "BROWSER_PAGE_UNAVAILABLE",
        "UNHANDLED_ATTACHMENT",
        "DISCOVERY_INCOMPLETE",
    }
)


def _unconfirmed_alternate(inventory: Mapping, result: Mapping | None) -> bool:
    """An earlier rejected page supplied no file. A later official article must
    independently list every delivered candidate, with no outstanding error.
    """
    if result is None or result.get("status") != "PARTIAL":
        return False
    errors = result.get("errors")
    entries = inventory.get("entries")
    sources = inventory.get("sources")
    if not (
        isinstance(errors, list)
        and errors
        and isinstance(entries, list)
        and entries
        and isinstance(sources, list)
    ):
        return False
    for source in sources:
        if not isinstance(source, Mapping) or source.get("kind") != "official_article":
            continue
        attempts = source.get("attempts")
        if not isinstance(attempts, list) or len(attempts) < 2:
            continue
        last = attempts[-1]
        if not (
            isinstance(last, Mapping)
            and last.get("status") == "DISCOVERED"
            and not last.get("truncated")
            and not last.get("errors")
            and isinstance(last.get("page"), str)
            and last["page"]
            and isinstance(last.get("candidate_ids"), list)
            and all(
                isinstance(e, Mapping)
                and isinstance(e.get("id"), str)
                and e["id"] in last["candidate_ids"]
                for e in entries
            )
        ):
            continue
        rejected = {
            a["page"]
            for a in attempts[:-1]
            if isinstance(a, Mapping)
            and a.get("status") == "IDENTITY_NOT_CONFIRMED"
            and not a.get("candidate_ids")
            and isinstance(a.get("page"), str)
            and a["page"]
            and a["page"] != last["page"]
        }
        if all(
            isinstance(err, Mapping)
            and err.get("status") == "IDENTITY_NOT_CONFIRMED"
            and isinstance(err.get("page"), str)
            and err["page"] in rejected
            for err in errors
        ):
            return True
    return False


def only_discovery_pending(inventory: object, result: Mapping | None = None) -> bool:
    """Check coverage only. Callers must independently verify the files and receipts."""
    if not isinstance(inventory, Mapping):
        return False
    delivery = inventory.get("delivery")
    disc = inventory.get("discovery")
    if not (
        isinstance(delivery, Mapping)
        and delivery.get("status") == "COMPLETED"
        and delivery.get("all_selected_candidates_delivered") is True
        and delivery.get("persisted") is not False
        and delivery.get("stop_reason") is None
        and not delivery.get("file_limit")
        and isinstance(disc, Mapping)
        and disc.get("status") in ("INCOMPLETE", "CHECKED")
        and not disc.get("truncated")
    ):
        return False
    # A declared file missing from a publisher manifest is a real gap,
    # even if every candidate discovered so far was saved.
    manifests = inventory.get("manifests", [])
    if not isinstance(manifests, list) or any(
        not isinstance(manifest, Mapping)
        or manifest.get("status") not in ("MATCHED", "MATCHED_ALL_EXCLUDED")
        or manifest.get("unresolved_declared_count")
        for manifest in manifests
    ):
        return False
    issues = disc.get("issues")
    entries = inventory.get("entries")
    if not isinstance(issues, list) or not isinstance(entries, list):
        return False
    if disc.get("status") == "CHECKED":
        if issues or not _unconfirmed_alternate(inventory, result):
            return False
    elif not issues:
        return False
    if not all(
        isinstance(issue, Mapping)
        and isinstance(issue.get("reason"), str)
        and issue["reason"] in _OPTIONAL_DISCOVERY_ISSUES
        for issue in issues
    ):
        return False
    if any(issue["reason"] == "UNRESOLVED_LINKS" for issue in issues):
        # A second link on the article page can be a real missing target.
        # With no independent completed listing, keep it in recovery.
        if not any(
            m.get("status") == "MATCHED"
            and m.get("listing_complete") is True
            and type(m.get("delivered_count")) is int
            and m["delivered_count"] > 0
            and type(m.get("expected_count")) is int
            and m["expected_count"] == m["delivered_count"]
            for m in manifests
        ):
            return False
    delivered = False
    for entry in entries:
        item = entry.get("delivery") if isinstance(entry, Mapping) else None
        if not isinstance(item, Mapping):
            return False
        state = item.get("status")
        if not isinstance(state, str):
            return False
        if state in _DELIVERED_STATUSES:
            delivered = True
        elif state not in _NON_MATERIAL_STATUSES:
            return False
    return delivered


def _selection_valid(result: Mapping[str, Any]) -> bool:
    if (
        result.get("status") not in ("PARTIAL", "COMPLETED")
        or result.get("needs_review")
        or result.get("conflict_count")
        or result.get("interaction_skipped")
        or result.get("truncated")
        or result.get("inventory_persisted") is not True
        or result.get("inventory_error")
        or not only_discovery_pending(result.get("inventory"), result)
    ):
        return False
    items = result.get("items")
    errors = result.get("errors", [])
    if (
        not isinstance(items, list)
        or not items
        or not all(
            isinstance(x, dict)
            and x.get("status") in ("SAVED", "REUSED", "REFERENCE_ONLY", "EXCLUDED")
            for x in items
        )
        or not any(x["status"] in ("SAVED", "REUSED") for x in items)
        or not isinstance(errors, list)
        or not all(
            isinstance(e, dict)
            and isinstance(e.get("status"), str)
            and (
                e["status"] in _DISCOVERY_ERRORS
                or (
                    e["status"] == "IDENTITY_NOT_CONFIRMED"
                    and result["inventory"]["discovery"]["status"] == "CHECKED"
                )
            )
            for e in errors
        )
    ):
        return False
    return True


def has_verified_selection(result: object) -> bool:
    """Project a verified selection, retaining strict per-source status."""
    return (
        isinstance(result, dict)
        and result.get("status") == "PARTIAL"
        and result.get("task_status") == "COMPLETED"
        and result.get("delivery_status") == "VERIFIED"
        and result.get("discovery_status") == "INCOMPLETE"
        and isinstance(result.get("coverage_notice"), str)
        and bool(result["coverage_notice"])
        and _selection_valid(result)
    )


def clear_delivery_summary(result: dict) -> None:
    for key in (
        "task_status",
        "delivery_status",
        "coverage_notice",
        "discovery_reasons",
        "discovery_status",
    ):
        result.pop(key, None)


def verified_delivery_fields(evidence: dict | None, result: dict) -> dict[str, Any]:
    """Only derive completion after the on-disk receipt and file checks."""
    if (
        not evidence
        or evidence.get("task_status") != "COMPLETED"
        or evidence.get("delivery_status") != "VERIFIED"
        or evidence.get("reason_code") != "si_discovery_incomplete"
    ):
        return {}
    # Legacy jobs did not record the write flag. Require the live verifier
    # to have reopened their on-disk inventory, never infer a write from
    # the cached task status or override an explicit failed write.
    if (
        "inventory_persisted" not in result
        and result.get("status") == "COMPLETED"
        and evidence.get("resolved_inventory_path")
    ):
        result = {**result, "inventory_persisted": True}
    if not _selection_valid(result):
        return {}
    return {
        "task_status": "COMPLETED",
        "delivery_status": "VERIFIED",
        "discovery_status": "INCOMPLETE",
        "discovery_reasons": evidence["discovery_reasons"],
        "coverage_notice": evidence["reason"],
    }


def with_delivery_summary(batch: dict) -> dict:
    """Keep strict coverage and the outcome of the requested selection separate."""
    rows = batch["items"]
    delivered = [r for r in rows if has_verified_selection(r)]
    if delivered:
        batch["strict_status"] = batch["status"]
        batch["si_coverage_warning_count"] = len(delivered)
        batch["warnings"] = [
            *batch.get("warnings", []),
            f"{len(delivered)} 篇已取得并核验所选附件，部分来源未核完。可按需继续查找。",
        ]
        if (
            batch["status"] == "PARTIAL"
            and not batch["persistence_incomplete"]
            and not batch["needs_review"]
            and len(delivered)
            + sum(
                r["status"] in {"COMPLETED", "SI_NOT_FOUND"}
                and not r.get("discovery_incomplete")
                for r in rows
            )
            == len(rows)
        ):
            batch["status"] = "COMPLETED"
    return batch


def _discovery_gap(inventory: Mapping[str, Any], count: int) -> dict[str, Any]:
    """The chosen attachments are verified. Further source discovery is opt-in."""
    discovery = inventory["discovery"]
    reasons = sorted(
        {
            issue["reason"]
            for issue in discovery.get("issues") or ()
            if isinstance(issue, dict)
            and isinstance(issue.get("reason"), str)
            and issue["reason"] not in _BOUNDED_EXCLUSION_REASONS
            and issue.get("status") != "EXPLICITLY_EXCLUDED"
        }
    )
    descriptions = {
        "INTERACTION_REQUIRED": "部分来源需要人工验证",
        "SOURCE_ERRORS": "部分来源访问失败",
        "UNRESOLVED_LINKS": "仍有链接未解析",
        "BROWSER_PAGE_UNAVAILABLE": "部分论文页面未能读取",
        "PAGE_FAILED": "部分网页访问失败",
    }
    if discovery["status"] == "CHECKED":
        reasons = ["ALTERNATE_PAGE_UNCONFIRMED"]
        descriptions[reasons[0]] = (
            "附件已由正式论文页列出，另一个未确认身份的页面未用于交付"
        )
    detail = (
        "、".join(descriptions[k] for k in reasons if k in descriptions)
        or "其他来源尚未查完"
    )
    return {
        "category": "SI_INCOMPLETE",
        "si_status": "PARTIAL",
        "selected": False,
        "can_retry": True,
        "needs_network": True,
        "reason_code": "si_discovery_incomplete",
        "task_status": "COMPLETED",
        "evidence_issue": "DISCOVERY_INCOMPLETE",
        "evidence_status": "PARTIAL",
        "delivery_status": "VERIFIED",
        "verified_local_count": count,
        "discovery_status": "INCOMPLETE",
        "discovery_reasons": reasons,
        "reason": f"清单已选的 {count} 份附件及来源回执均已核验。{detail}。如需查找更多附件，请勾选后继续联网。",
    }


def discovery_allows_completion(
    discovery: Mapping[str, Any] | None,
    *,
    sources: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    """Return True iff discovery scope completed cleanly or under explicit bounded scope."""
    if not isinstance(discovery, Mapping):
        return False
    if isinstance(discovery.get("discovery"), Mapping):
        inv_disc: Mapping[str, Any] = discovery["discovery"]
        resolved_sources = sources if sources is not None else discovery.get("sources")
    else:
        inv_disc = discovery
        resolved_sources = sources if sources is not None else inv_disc.get("sources")

    if bool(inv_disc.get("truncated")):
        return False
    status = inv_disc.get("status")
    raw_issues = inv_disc.get("issues")
    if raw_issues is None:
        issues: list[Any] = []
    elif isinstance(raw_issues, (list, tuple)):
        issues = list(raw_issues)
    else:
        return False

    effective_issues: list[Mapping[str, Any]] = []
    for iss in issues:
        if not isinstance(iss, Mapping):
            return False
        if (
            iss.get("reason") in _BOUNDED_EXCLUSION_REASONS
            or iss.get("status") == "EXPLICITLY_EXCLUDED"
        ):
            continue
        effective_issues.append(iss)

    if isinstance(resolved_sources, (list, tuple)):
        source_dicts = [s for s in resolved_sources if isinstance(s, Mapping)]
        has_valid_sources_list = bool(source_dicts)
        clear_sources = [
            s
            for s in source_dicts
            if s.get("status") in _CLEAR_SOURCE_STATUSES
            and s.get("excluded") is not True
        ]
    else:
        has_valid_sources_list = False
        clear_sources = []

    if status == "CHECKED":
        if effective_issues:
            return False
        if has_valid_sources_list:
            return bool(clear_sources)
        return True

    if status == "INCOMPLETE":
        if not effective_issues:
            return bool(clear_sources) if has_valid_sources_list else False
        if not all(
            iss.get("reason") == "NOT_CHECKED"
            and iss.get("attempt_reason") == "EXPLICIT_PAGE_SCOPE"
            for iss in effective_issues
        ):
            return False
        if not has_valid_sources_list:
            return False
        return any(
            s.get("id") == "article"
            or s.get("kind") in {"official_article", "article", "supplement_directory"}
            for s in clear_sources
        )

    return False


def _discovery_ok_for_completed(
    inv_disc: Mapping[str, Any] | None,
    *,
    sources: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    return discovery_allows_completion(inv_disc, sources=sources)


def finalize_si_outcome(
    items: Sequence[Mapping[str, Any]],
    errors: Sequence[Mapping[str, Any]],
    *,
    truncated: bool = False,
    discovery: Mapping[str, Any] | None = None,
    inventory: Mapping[str, Any] | None = None,
    inventory_persisted: bool = True,
    evidence_check: Mapping[str, Any] | None = None,
) -> str:
    """One canonical execution outcome contract for bound and standalone SI."""
    item_list = [it for it in (items or ()) if isinstance(it, Mapping)]
    err_list = [er for er in (errors or ()) if isinstance(er, Mapping)]
    saved = sum(1 for item in item_list if item.get("status") in _DELIVERED_STATUSES)
    if not inventory_persisted:
        return "PERSISTENCE_INCOMPLETE" if saved > 0 else "FAILED"
    if (
        isinstance(evidence_check, Mapping)
        and evidence_check.get("category") == "NEEDS_REVIEW"
    ):
        return "NEEDS_REVIEW"

    inv_disc = (
        discovery
        if discovery is not None
        else (inventory.get("discovery") if isinstance(inventory, Mapping) else None)
    )
    inv_sources = (
        inventory.get("sources")
        if isinstance(inventory, Mapping)
        else (discovery.get("sources") if isinstance(discovery, Mapping) else None)
    )
    disc_ok = (
        discovery_allows_completion(inv_disc, sources=inv_sources)
        if inv_disc is not None
        else True
    )

    inv_truncated = False
    delivery_ok = True
    if isinstance(inventory, Mapping):
        if isinstance(inv_disc, Mapping) and inv_disc.get("truncated"):
            inv_truncated = True
        raw_entries = inventory.get("entries")
        if isinstance(raw_entries, (list, tuple)):
            for entry in raw_entries:
                if not isinstance(entry, Mapping):
                    continue
                deliv = entry.get("delivery")
                if isinstance(deliv, Mapping) and deliv.get("reason") == "FILE_LIMIT":
                    inv_truncated = True
                    break
        raw_entries_for_deliv = inventory.get("entries")
        has_material_entry = isinstance(raw_entries_for_deliv, (list, tuple)) and any(
            isinstance(e, Mapping)
            and isinstance(e.get("delivery"), Mapping)
            and e["delivery"].get("status") not in _NON_MATERIAL_STATUSES
            for e in raw_entries_for_deliv
        )
        raw_deliv = inventory.get("delivery")
        if isinstance(raw_deliv, Mapping):
            if raw_deliv.get("stop_reason") is not None or raw_deliv.get("status") in {
                "PARTIAL",
                "FAILED",
                "CANCELLED",
                "ABORTED",
            }:
                delivery_ok = False
            elif raw_deliv.get("all_selected_candidates_delivered") is False and (
                has_material_entry or raw_deliv.get("status") != "NOT_DELIVERED"
            ):
                delivery_ok = False

    effective_truncated = bool(truncated) or inv_truncated
    material_items = [
        item for item in item_list if item.get("status") != "REFERENCE_ONLY"
    ]

    if any(
        item.get("status") == "NEEDS_REVIEW"
        or (
            isinstance(item.get("status"), str)
            and item.get("reason") == "FILE_CONFLICT"
        )
        for item in item_list
    ):
        return "PARTIAL" if saved > 0 else "NEEDS_REVIEW"

    if saved > 0:
        return (
            "COMPLETED"
            if (
                saved == len(material_items)
                and not err_list
                and not effective_truncated
                and disc_ok
                and delivery_ok
            )
            else "PARTIAL"
        )
    if item_list and not material_items and not err_list:
        return "PARTIAL"
    if any(
        entry.get("status") == "INTERACTION_REQUIRED"
        for entry in [*item_list, *err_list]
    ):
        return "INTERACTION_REQUIRED"
    if effective_truncated:
        return "PARTIAL"
    if item_list and not err_list and disc_ok:
        for status in ("SKIPPED_TOO_LARGE", "SKIPPED"):
            if all(item.get("status") == status for item in item_list):
                return status
    if item_list or err_list or not disc_ok or not delivery_ok:
        return "FAILED"
    return "SI_NOT_FOUND"


def _inventory_covers_all_selected(
    inv_payload: dict[str, Any],
    valid_items: list[dict[str, Any]],
    *,
    include_peer_review: bool = False,
) -> bool:
    """Return True if a prior CHECKED inventory proves all selected candidates are delivered locally."""
    disc = inv_payload.get("discovery")
    if not isinstance(disc, dict) or disc.get("status") != "CHECKED":
        return False
    entries = inv_payload.get("entries")
    if not isinstance(entries, list):
        return False
    if include_peer_review:
        for e in entries:
            if (
                isinstance(e, dict)
                and e.get("role") == "PEER_REVIEW"
                and isinstance(e.get("delivery"), dict)
                and e["delivery"].get("status") == "EXCLUDED"
            ):
                return False
    material = [
        e
        for e in entries
        if isinstance(e, dict)
        and isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") not in _NON_MATERIAL_STATUSES
    ]
    if not material:
        return False
    valid_by_sr = {
        _path_key(Path(it["source_record"]))
        for it in valid_items
        if isinstance(it.get("source_record"), str) and it["source_record"]
    }
    valid_by_content = {
        (it.get("role"), it.get("sha256"))
        for it in valid_items
        if isinstance(it.get("role"), str) and isinstance(it.get("sha256"), str)
    }
    for e in material:
        d = e["delivery"]
        if d.get("status") not in _DELIVERED_STATUSES:
            return False
        sr = d.get("source_record")
        sha = d.get("sha256")
        role = e.get("role")
        if not (
            (isinstance(sr, str) and sr and _path_key(Path(sr)) in valid_by_sr)
            or (
                isinstance(role, str)
                and isinstance(sha, str)
                and (role, sha) in valid_by_content
            )
        ):
            return False
    return True


def _standalone_entry_matches_conflict(
    entry: Mapping[str, Any], conflict_items: Sequence[Mapping[str, Any]]
) -> bool:
    deliv = entry.get("delivery")
    if not isinstance(deliv, Mapping):
        return False
    if deliv.get("status") == "NEEDS_REVIEW" and deliv.get("reason") == "FILE_CONFLICT":
        return True
    e_sr = deliv.get("source_record")
    e_sr_key = _path_key(Path(e_sr)) if isinstance(e_sr, str) and e_sr else None
    e_path = deliv.get("path")
    e_path_key = _path_key(Path(e_path)) if isinstance(e_path, str) and e_path else None
    e_role = entry.get("role")
    e_url_sha = entry.get("source_url_sha256")
    e_sha = deliv.get("sha256")
    e_cid = entry.get("id")
    for ci in conflict_items:
        ci_sr = ci.get("source_record")
        if (
            e_sr_key is not None
            and isinstance(ci_sr, str)
            and ci_sr
            and _path_key(Path(ci_sr)) == e_sr_key
        ):
            return True
        if (
            isinstance(e_cid, str)
            and e_cid
            and isinstance(ci.get("candidate_id"), str)
            and ci["candidate_id"] == e_cid
        ):
            return True
        if (
            isinstance(e_role, str)
            and isinstance(e_url_sha, str)
            and e_url_sha
            and ci.get("role") == e_role
            and ci.get("source_url_sha256") == e_url_sha
        ):
            return True
        if (
            isinstance(e_role, str)
            and isinstance(e_sha, str)
            and e_sha
            and ci.get("role") == e_role
            and ci.get("sha256") == e_sha
        ):
            return True
        ci_hist = ci.get("historical_path")
        if (
            e_path_key is not None
            and isinstance(ci_hist, str)
            and ci_hist
            and _path_key(Path(ci_hist)) == e_path_key
        ):
            return True
    return False


def _standalone_relocations(
    entries: list[dict[str, Any]],
    si_dir: Path,
    doi: str,
    root: Path,
    moves: dict,
) -> dict[str, dict]:
    """Use recorded library moves only. Never open an old root to locate evidence."""
    from aletheia_nexus.storage_paths import relocate_path

    if not moves:
        return {}
    aliases: dict[str, dict] = {}
    invalid: set[str] = set()
    for entry in entries:
        delivery = entry["delivery"]
        sr, fp = delivery.get("source_record"), delivery.get("path")
        if not _is_nonempty_str(sr) or not _is_nonempty_str(fp):
            continue
        old = Path(sr)
        if old.parent == si_dir:
            continue
        key = _path_key(old)
        try:
            local = relocate_path(old, moves)
        except ValueError:
            invalid.add(key)
            continue
        if (
            not old.is_absolute()
            or ".." in old.parts
            or local.parent != si_dir
            or local.name != old.name
            or Path(fp).parent != old.parent
            or not all(
                _is_nonempty_str(v)
                for v in (
                    entry.get("role"),
                    delivery.get("sha256"),
                    entry.get("source_url_sha256"),
                )
            )
        ):
            invalid.add(key)
            continue
        check = verify_attachment_receipt_file(
            local,
            expected_doi=doi,
            expected_role=entry["role"],
            expected_sha256=delivery["sha256"],
            roots=(root,),
            standalone=True,
        )
        data = check.get("data") or {}
        if (
            not check["valid"]
            or data.get("file_name") != Path(fp).name
            or local.name != f"{data.get('id')}.standalone.json"
            or check.get("source_url_sha256") != entry["source_url_sha256"]
            or (entry.get("id") and entry["id"] != data.get("candidate_id"))
            or (key in aliases and aliases[key] != data)
        ):
            invalid.add(key)
            continue
        aliases[key] = data
    return {key: value for key, value in aliases.items() if key not in invalid}


def verify_standalone_supplements(
    doi: str,
    *,
    library,
    supplements_data: dict | None = None,
    prior_inventory: dict | None = None,
    include_peer_review: bool = False,
    force_recheck_si: bool = False,
) -> dict[str, Any]:
    """Verify 4-layer evidence for standalone ``DOI_ONLY`` supplements without mutating disk."""
    try:
        norm_doi = normalize_doi(doi)
    except (TypeError, ValueError):
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_invalid_doi",
            "reason": "独立 SI 记录的 DOI 格式无效，请人工核对。",
            "resolved_inventory_path": None,
            "resolved_items": [],
            "conflict_items": [],
            "conflict_count": 0,
            "evidence_issue": "INVALID_DOI",
            "evidence_status": "NEEDS_REVIEW",
            "verified_local_count": 0,
            "saved_count": 0,
            "reused_count": 0,
            "inventory_exists": False,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": False,
            "needs_manual_review": True,
        }

    supp = supplements_data if isinstance(supplements_data, dict) else {}
    raw_si_status = supp.get("status") if isinstance(supp.get("status"), str) else None
    library_root = (
        _normalize_resolved(Path(library.root).resolve())
        if library is not None and getattr(library, "root", None) is not None
        else None
    )
    if library_root is None:
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_library_unavailable",
            "reason": "缺少有效的独立 SI 文库路径，请人工核对。",
            "resolved_inventory_path": None,
            "resolved_items": [],
            "conflict_items": [],
            "conflict_count": 0,
            "evidence_issue": "LIBRARY_UNAVAILABLE",
            "evidence_status": "UNKNOWN",
            "verified_local_count": 0,
            "saved_count": 0,
            "reused_count": 0,
            "inventory_exists": False,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": False,
            "needs_manual_review": True,
        }

    doi_hash = hashlib.sha256(norm_doi.encode()).hexdigest()[:16]
    si_dir = library_root / "SI" / "independent" / doi_hash
    si_json_dir = si_dir / "json"
    containment_roots = (library_root,)

    if (si_dir.exists() or _is_symlink_or_junction(si_dir)) and not _safe_contained_dir(
        si_dir, roots=containment_roots
    ):
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_unsafe_path",
            "reason": "独立 SI 目录包含不安全的符号链接或目录联接，请人工核对。",
            "resolved_inventory_path": None,
            "resolved_items": [],
            "conflict_items": [],
            "conflict_count": 0,
            "evidence_issue": "INVALID_RECEIPT",
            "evidence_status": "NEEDS_REVIEW",
            "verified_local_count": 0,
            "saved_count": 0,
            "reused_count": 0,
            "inventory_exists": False,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": False,
            "needs_manual_review": True,
        }

    si_dir_exists = _safe_contained_dir(si_dir, roots=containment_roots)
    si_json_exists = _safe_contained_dir(si_json_dir, roots=containment_roots)

    # 1. Check .commits/*.commit.json
    from aletheia_nexus.services.supplements import (
        _TEMP_REGISTRY_LOCK,
        _read_journal_json,
    )

    commits_dir = si_json_dir / ".commits"
    has_unproven_commit = False
    has_pending_commit = False
    with _TEMP_REGISTRY_LOCK:
        if _safe_contained_dir(commits_dir, roots=containment_roots):
            for commit_file in sorted(commits_dir.glob("*.commit.json")):
                if _is_symlink_or_junction(commit_file):
                    has_unproven_commit = True
                    continue
                try:
                    cdata = _read_journal_json(commit_file)
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                    has_unproven_commit = True
                    continue
                if not isinstance(cdata, dict) or cdata.get("schema") != _COMMIT_SCHEMA:
                    has_unproven_commit = True
                    continue
                if (
                    not _is_nonempty_str(cdata.get("doi"))
                    or not _is_nonempty_str(cdata.get("stage"))
                    or not _is_nonempty_str(cdata.get("target_path"))
                    or not _is_nonempty_str(cdata.get("receipt_path"))
                ):
                    has_unproven_commit = True
                    continue
                if _doi_key(cdata["doi"]) != norm_doi:
                    continue
                if cdata.get("stage") in {
                    "CONFLICT_PRESERVED",
                    "UNPROVEN_COMMIT_ARTIFACT",
                }:
                    has_unproven_commit = True
                else:
                    has_pending_commit = True

    if has_unproven_commit:
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_unproven_commit_artifact",
            "reason": "检测到无法证明归属的独立 SI 提交冲突文件，原件已保留，请人工核对。",
            "resolved_inventory_path": None,
            "resolved_items": [],
            "conflict_items": [],
            "conflict_count": 0,
            "evidence_issue": "UNPROVEN_COMMIT_ARTIFACT",
            "evidence_status": "NEEDS_REVIEW",
            "verified_local_count": 0,
            "saved_count": 0,
            "reused_count": 0,
            "inventory_exists": False,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": False,
            "needs_manual_review": True,
        }

    # 2. Check disk .si-inventory.json
    expected_inv_path = si_json_dir / f"{doi_hash}.si-inventory.json"
    inv_payload: dict[str, Any] | None = None
    resolved_inventory_path: str | None = None
    inventory_corrupt = False
    inventory_exists = expected_inv_path.exists() or _is_symlink_or_junction(
        expected_inv_path
    )
    if inventory_exists:
        safe_inv, _ = _safe_contained_file(expected_inv_path, roots=containment_roots)
        if safe_inv is None:
            inventory_corrupt = True
        else:
            parsed_inv, inv_read_err = _read_strict_json(safe_inv)
            if inv_read_err is not None:
                inventory_corrupt = True
            else:
                validated_inv, _ = validate_inventory_payload(
                    parsed_inv, expected_doi=norm_doi
                )
                if validated_inv is None:
                    inventory_corrupt = True
                else:
                    inv_payload = validated_inv
                    resolved_inventory_path = str(safe_inv)

    # Validate optional prior_inventory snapshot
    valid_prior_inv: dict[str, Any] | None = None
    if prior_inventory is not None:
        valid_prior_inv, _ = validate_inventory_payload(
            prior_inventory, expected_doi=norm_doi
        )
    if valid_prior_inv is None and isinstance(supp.get("inventory"), dict):
        valid_prior_inv, _ = validate_inventory_payload(
            supp.get("inventory"), expected_doi=norm_doi
        )

    # 3. Collect all receipts & delivered items
    raw_supp_items = supp.get("items")
    supp_items = [
        it
        for it in (raw_supp_items if isinstance(raw_supp_items, (list, tuple)) else ())
        if isinstance(it, dict) and it.get("status") in _DELIVERED_STATUSES
    ]
    inv_delivered_entries = [
        e
        for e in ((inv_payload or {}).get("entries") or ())
        if isinstance(e, dict)
        and isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") in _DELIVERED_STATUSES
    ]
    prior_delivered_entries = [
        e
        for e in ((valid_prior_inv or {}).get("entries") or ())
        if isinstance(e, dict)
        and isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") in _DELIVERED_STATUSES
    ]

    disk_receipts: list[Path] = (
        sorted(si_dir.glob("*.standalone.json")) if si_dir_exists else []
    )
    relocations = _standalone_relocations(
        inv_delivered_entries,
        si_dir,
        norm_doi,
        library_root,
        getattr(library, "relocations", {}),
    )
    expected_records: dict[str, dict[str, Any]] = {}

    def _add_expected_rec(
        *,
        source_record: str | None,
        file_path: str | None,
        role: str | None,
        sha256: str | None,
    ) -> None:
        key = (
            _path_key(Path(source_record))
            if source_record
            else f"missing:{file_path}:{role}:{sha256}"
        )
        if key in relocations:
            data = relocations[key]
            if (
                (sha256 and sha256 != data["sha256"])
                or (role and role != data["role"])
                or (file_path and Path(file_path).name != data["file_name"])
            ):
                source_record = None
            else:
                # The local record is already queued for the full byte check.
                return
        if key not in expected_records:
            expected_records[key] = {
                "source_record": source_record,
                "file_path": file_path,
                "role": role,
                "sha256": sha256,
            }

    for rp in disk_receipts:
        _add_expected_rec(source_record=str(rp), file_path=None, role=None, sha256=None)
    for it in supp_items:
        _add_expected_rec(
            source_record=it.get("source_record")
            if isinstance(it.get("source_record"), str)
            else None,
            file_path=it.get("path") if isinstance(it.get("path"), str) else None,
            role=it.get("role") if isinstance(it.get("role"), str) else None,
            sha256=it.get("sha256") if isinstance(it.get("sha256"), str) else None,
        )
    for e in inv_delivered_entries:
        d = e["delivery"]
        _add_expected_rec(
            source_record=d.get("source_record")
            if isinstance(d.get("source_record"), str)
            else None,
            file_path=d.get("path") if isinstance(d.get("path"), str) else None,
            role=e.get("role") if isinstance(e.get("role"), str) else None,
            sha256=d.get("sha256") if isinstance(d.get("sha256"), str) else None,
        )
    for e in prior_delivered_entries:
        d = e["delivery"]
        _add_expected_rec(
            source_record=d.get("source_record")
            if isinstance(d.get("source_record"), str)
            else None,
            file_path=d.get("path") if isinstance(d.get("path"), str) else None,
            role=e.get("role") if isinstance(e.get("role"), str) else None,
            sha256=d.get("sha256") if isinstance(d.get("sha256"), str) else None,
        )

    needs_review_issue: str | None = None
    needs_review_reason: str | None = None
    incomplete_file_issue: str | None = None
    resolved_items: list[dict[str, Any]] = []
    valid_items: list[dict[str, Any]] = []

    for rec_info in expected_records.values():
        sr = rec_info["source_record"]
        if not isinstance(sr, str) or not sr:
            if needs_review_issue is None:
                needs_review_issue = "MISSING_RECEIPT"
                needs_review_reason = (
                    "独立 SI 单件来源回执（.standalone.json）缺失，请人工核对。"
                )
            resolved_items.append(
                {
                    "path": rec_info["file_path"],
                    "resolved_path": None,
                    "historical_path": rec_info["file_path"],
                    "sha256": rec_info["sha256"],
                    "role": rec_info["role"],
                    "source_record": None,
                    "valid": False,
                    "file_issue": None,
                    "receipt_issue": "MISSING_RECEIPT",
                }
            )
            continue

        rp = Path(sr)
        rc_check = verify_attachment_receipt_file(
            rp,
            expected_doi=norm_doi,
            expected_role=rec_info["role"],
            expected_sha256=rec_info["sha256"],
            file_path=None,
            roots=containment_roots,
            standalone=True,
        )
        if not rc_check["valid"]:
            issue = str(rc_check["issue"] or "INVALID_RECEIPT")
            if needs_review_issue is None:
                needs_review_issue = issue
                needs_review_reason = str(
                    rc_check["reason"] or "独立 SI 回执校验失败，请人工核对。"
                )
            resolved_items.append(
                {
                    "path": rec_info["file_path"],
                    "resolved_path": None,
                    "historical_path": rec_info["file_path"],
                    "sha256": rec_info["sha256"],
                    "role": rec_info["role"],
                    "source_record": sr,
                    "valid": False,
                    "file_issue": None,
                    "receipt_issue": issue,
                }
            )
            continue

        rdata = rc_check["data"]
        assert isinstance(rdata, dict)
        target_file = si_dir / rdata["file_name"]
        file_check = verify_attachment_receipt_file(
            rp,
            expected_doi=norm_doi,
            file_path=target_file,
            roots=containment_roots,
            standalone=True,
        )
        raw_f_issue = file_check["file_issue"]
        if raw_f_issue == "CORRUPT_FILE":
            disk_sha: str | None = None
            try:
                if target_file.is_file() and not _is_symlink_or_junction(target_file):
                    disk_sha = sha256_file(target_file)
            except OSError:
                disk_sha = None
            f_issue = (
                "CORRUPT_FILE"
                if (disk_sha is not None and disk_sha == rdata.get("sha256"))
                else "FILE_CONFLICT"
            )
        else:
            f_issue = raw_f_issue
        if f_issue is not None and incomplete_file_issue is None:
            incomplete_file_issue = f_issue
        item_valid = bool(file_check["valid"])
        resolved_path = file_check["file_path"]
        hist_path = rec_info["file_path"] or str(target_file)
        is_conflict = f_issue == "FILE_CONFLICT"
        row_obj = {
            "path": resolved_path or hist_path,
            "resolved_path": resolved_path,
            "historical_path": hist_path,
            "sha256": rdata["sha256"],
            "role": rdata["role"],
            "source_record": sr,
            "source_url_sha256": rdata.get("source_url_sha256"),
            "candidate_id": rdata.get("candidate_id"),
            "valid": item_valid,
            "file_issue": f_issue,
            "receipt_issue": None,
            "conflict": is_conflict,
            "can_retry": False if is_conflict else (not item_valid),
            "selected": False if is_conflict else (not item_valid),
        }
        resolved_items.append(row_obj)
        if item_valid:
            valid_items.append(row_obj)

    conflict_items = [it for it in resolved_items if it.get("conflict")]
    missing_items = [
        it for it in resolved_items if it.get("file_issue") == "MISSING_FILE"
    ]

    # Cross-check inv_delivered_entries against valid_items
    if inv_payload is not None and inv_delivered_entries:
        by_sr = {
            _path_key(Path(it["source_record"])): it
            for it in resolved_items
            if isinstance(it.get("source_record"), str) and it["source_record"]
        }
        for e in inv_delivered_entries:
            d = e["delivery"]
            sr = d.get("source_record")
            if isinstance(sr, str) and sr:
                matched = by_sr.get(_path_key(Path(sr)))
                if matched is not None:
                    if (
                        isinstance(d.get("sha256"), str)
                        and matched.get("sha256")
                        and d["sha256"] != matched["sha256"]
                    ) or (
                        isinstance(e.get("role"), str)
                        and matched.get("role")
                        and e["role"] != matched["role"]
                    ):
                        if needs_review_issue is None:
                            needs_review_issue = "INVENTORY_MISMATCH"
                            needs_review_reason = (
                                "独立 SI 批次清单中的条目与单件回执矛盾，请人工核对。"
                            )
                        break

    verified_count = len(valid_items)
    if needs_review_issue is not None:
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": f"si_{needs_review_issue.lower()}",
            "reason": needs_review_reason or "独立 SI 证据校验失败，请人工核对。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": len(conflict_items),
            "evidence_issue": needs_review_issue,
            "evidence_status": "NEEDS_REVIEW",
            "verified_local_count": verified_count,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": False,
            "needs_manual_review": True,
        }

    inv_delivery = (
        inv_payload.get("delivery", {}) if isinstance(inv_payload, dict) else {}
    )
    inv_disc = inv_payload.get("discovery", {}) if isinstance(inv_payload, dict) else {}
    inv_counts = inv_payload.get("counts", {}) if isinstance(inv_payload, dict) else {}
    truncated = bool(supp.get("truncated"))
    inv_required = bool(
        "inventory_path" in supp
        or si_json_exists
        or supp.get("inventory_persisted") is False
        or raw_si_status == "PERSISTENCE_INCOMPLETE"
        or bool(valid_items)
    )

    inventory_issue: str | None = None
    if (
        raw_si_status == "PERSISTENCE_INCOMPLETE"
        or supp.get("inventory_persisted") is False
        or inv_delivery.get("persisted") is False
    ):
        inventory_issue = "PERSISTENCE_INCOMPLETE"
    elif inventory_corrupt:
        inventory_issue = "INVALID_INVENTORY"
    elif inv_payload is None and inv_required:
        inventory_issue = "MISSING_INVENTORY"
    elif inv_payload is not None:
        inv_entries = inv_payload.get("entries") or []
        material_undelivered = any(
            e["delivery"]["status"]
            not in (_DELIVERED_STATUSES | _NON_MATERIAL_STATUSES)
            for e in inv_entries
        )
        if inv_delivery.get("stop_reason") is not None or inv_delivery.get(
            "status"
        ) in {
            "PARTIAL",
            "CANCELLED",
            "ABORTED",
            "FAILED",
        }:
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif (bool(inv_entries) or raw_si_status == "COMPLETED") and (
            inv_delivery.get("status") != "COMPLETED"
            or inv_delivery.get("all_selected_candidates_delivered") is False
            or material_undelivered
        ):
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif (
            inv_delivery.get("all_selected_candidates_delivered") is False
            and valid_items
        ):
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif (
            raw_si_status == "COMPLETED"
            and inv_counts.get("unique_delivered_files", 0) == 0
        ):
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif valid_items:
            delivered_sr_keys = {
                _path_key(Path(e["delivery"]["source_record"]))
                for e in inv_delivered_entries
                if isinstance(e["delivery"].get("source_record"), str)
                and e["delivery"]["source_record"]
            }
            delivered_content_keys = {
                (e.get("role"), e["delivery"].get("sha256"))
                for e in inv_delivered_entries
                if isinstance(e.get("role"), str)
                and isinstance(e["delivery"].get("sha256"), str)
            }
            for vi in valid_items:
                sr_ok = (
                    isinstance(vi.get("source_record"), str)
                    and vi["source_record"]
                    and _path_key(Path(vi["source_record"])) in delivered_sr_keys
                )
                content_ok = (
                    vi.get("role"),
                    vi.get("sha256"),
                ) in delivered_content_keys
                if not (sr_ok or content_ok):
                    inventory_issue = "INCOMPLETE_INVENTORY"
                    break

    if conflict_items:
        ref_inv = inv_payload if inv_payload is not None else valid_prior_inv
        ref_entries = (
            (ref_inv.get("entries") or ()) if isinstance(ref_inv, dict) else ()
        )
        has_pending_non_conflicting = any(
            isinstance(e, dict)
            and isinstance(e.get("delivery"), dict)
            and e["delivery"].get("status")
            not in (_DELIVERED_STATUSES | _NON_MATERIAL_STATUSES | {"NEEDS_REVIEW"})
            and not _standalone_entry_matches_conflict(e, conflict_items)
            for e in ref_entries
        )
        has_incomplete_discovery = bool(
            inv_payload is not None
            and not _discovery_ok_for_completed(
                inv_disc, sources=inv_payload.get("sources")
            )
        )
        if missing_items or has_pending_non_conflicting or has_incomplete_discovery:
            eff_conflict_issue = "MISSING_FILE" if missing_items else "FILE_CONFLICT"
            return {
                "category": "SI_INCOMPLETE",
                "si_status": "PARTIAL"
                if verified_count > 0
                else (raw_si_status or "PARTIAL"),
                "can_retry": True,
                "selected": True,
                "reason_code": f"si_{eff_conflict_issue.lower()}",
                "reason": (
                    "检测到部分独立 SI 目标文件与来源回执冲突（FILE_CONFLICT），已保留本地原件并跳过冲突文件；"
                    "重试仅补取其余缺失或未完成候选。"
                ),
                "resolved_inventory_path": resolved_inventory_path,
                "resolved_items": resolved_items,
                "conflict_items": conflict_items,
                "conflict_count": len(conflict_items),
                "evidence_issue": eff_conflict_issue,
                "evidence_status": "MISSING" if missing_items else "CONFLICT",
                "verified_local_count": verified_count,
                "saved_count": 0,
                "reused_count": verified_count,
                "inventory_exists": inventory_exists,
                "inventory_reconstructible": False,
                "local_repair_only": False,
                "needs_network": True,
                "needs_manual_review": True,
            }
        return {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_file_conflict",
            "reason": "检测到独立 SI 目标文件与来源回执内容不一致（FILE_CONFLICT），已保留本地文件；请核对、移走或重命名冲突文件后再重新获取。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": len(conflict_items),
            "evidence_issue": "FILE_CONFLICT",
            "evidence_status": "NEEDS_REVIEW",
            "verified_local_count": verified_count,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": False,
            "needs_manual_review": True,
        }

    if incomplete_file_issue is not None:
        return {
            "category": "SI_INCOMPLETE",
            "si_status": "PARTIAL"
            if verified_count > 0
            else (raw_si_status or "FAILED"),
            "can_retry": True,
            "selected": True,
            "reason_code": f"si_{incomplete_file_issue.lower()}",
            "reason": "独立 SI 附件文件缺失或校验失败，将复用有效文件并仅补取缺失项。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": 0,
            "evidence_issue": incomplete_file_issue,
            "evidence_status": "MISSING"
            if incomplete_file_issue == "MISSING_FILE"
            else "CORRUPT",
            "verified_local_count": verified_count,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": True,
            "needs_manual_review": False,
        }

    if has_pending_commit:
        return {
            "category": "SI_INCOMPLETE",
            "si_status": "PARTIAL" if verified_count > 0 else "FAILED",
            "can_retry": True,
            "selected": True,
            "reason_code": "si_pending_commit",
            "reason": "检测到未完成的独立 SI 提交记录；恢复将安全清理并补齐清单。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": 0,
            "evidence_issue": "PENDING_COMMIT",
            "evidence_status": "REBUILDABLE_INVENTORY",
            "verified_local_count": verified_count,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": bool(valid_items),
            "local_repair_only": bool(
                valid_items
                and valid_prior_inv is not None
                and _inventory_covers_all_selected(
                    valid_prior_inv,
                    valid_items,
                    include_peer_review=include_peer_review,
                )
            ),
            "needs_network": not bool(
                valid_items
                and valid_prior_inv is not None
                and _inventory_covers_all_selected(
                    valid_prior_inv,
                    valid_items,
                    include_peer_review=include_peer_review,
                )
            ),
            "needs_manual_review": False,
        }

    if raw_si_status == "SI_NOT_FOUND" and not resolved_items:
        prior_disc = (
            valid_prior_inv.get("discovery")
            if isinstance(valid_prior_inv, dict)
            else None
        )
        has_material_inv_entry = (
            any(
                e["delivery"]["status"] not in _NON_MATERIAL_STATUSES
                for e in (inv_payload.get("entries") or [])
            )
            if inv_payload is not None
            else False
        )
        checked_zero_valid = (
            _discovery_ok_for_completed(
                inv_disc if inv_payload is not None else prior_disc,
                sources=(
                    inv_payload.get("sources")
                    if inv_payload is not None
                    else (
                        valid_prior_inv.get("sources")
                        if isinstance(valid_prior_inv, dict)
                        else None
                    )
                ),
            )
            and not has_material_inv_entry
            and not truncated
            and inventory_issue is None
            and (inv_payload is not None or not inv_required)
        )
        if checked_zero_valid:
            return {
                "category": "COMPLETE",
                "si_status": "SI_NOT_FOUND",
                "can_retry": force_recheck_si,
                "selected": False,
                "reason_code": "si_checked_zero_recheck"
                if force_recheck_si
                else "si_checked_zero",
                "reason": (
                    "已完成独立 SI 路线检查（未发现 SI）；已启用手动强制重查。"
                    if force_recheck_si
                    else "已完成独立 SI 路线检查（未发现 SI），默认不重复调度。"
                ),
                "resolved_inventory_path": resolved_inventory_path,
                "resolved_items": resolved_items,
                "conflict_items": conflict_items,
                "conflict_count": 0,
                "evidence_issue": None,
                "evidence_status": "VERIFIED",
                "verified_local_count": 0,
                "saved_count": 0,
                "reused_count": 0,
                "inventory_exists": inventory_exists,
                "inventory_reconstructible": False,
                "local_repair_only": False,
                "needs_network": force_recheck_si,
                "needs_manual_review": False,
            }

    if inventory_issue is not None or (valid_items and inv_payload is None):
        eff_issue = inventory_issue or "MISSING_INVENTORY"
        covers_all = bool(
            valid_items
            and valid_prior_inv is not None
            and _inventory_covers_all_selected(
                valid_prior_inv, valid_items, include_peer_review=include_peer_review
            )
        )
        reconstructible = bool(valid_items and len(valid_items) == len(resolved_items))
        return {
            "category": "SI_INCOMPLETE",
            "si_status": (
                "PERSISTENCE_INCOMPLETE"
                if eff_issue == "PERSISTENCE_INCOMPLETE"
                else (raw_si_status or ("PARTIAL" if verified_count > 0 else "FAILED"))
            ),
            "can_retry": True,
            "selected": True,
            "reason_code": f"si_{eff_issue.lower()}",
            "reason": (
                f"已有 {verified_count} 份独立 SI 附件与回执完整有效，可仅在本地重建清单（无需联网）。"
                if covers_all and reconstructible
                else f"已有 {verified_count} 份独立 SI 附件与回执完整有效，恢复后将复用存量并继续核对/重建清单。"
                if verified_count > 0
                else "独立 SI 清单缺失或尚未完成，需要继续获取与核对。"
            ),
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": 0,
            "evidence_issue": eff_issue,
            "evidence_status": "REBUILDABLE_INVENTORY"
            if reconstructible
            else "MISSING",
            "verified_local_count": verified_count,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": reconstructible,
            "local_repair_only": covers_all and reconstructible,
            "needs_network": not (covers_all and reconstructible),
            "needs_manual_review": False,
        }

    complete_si = (
        inv_payload is not None
        and inv_delivery.get("status") == "COMPLETED"
        and _discovery_ok_for_completed(inv_disc, sources=inv_payload.get("sources"))
        and not truncated
        and (raw_si_status in {None, "COMPLETED"})
        and bool(valid_items)
        and len(valid_items) == len(resolved_items)
    )
    if complete_si:
        return {
            "category": "COMPLETE",
            "si_status": "COMPLETED",
            "can_retry": force_recheck_si,
            "selected": False,
            "reason_code": "si_complete_recheck" if force_recheck_si else "si_complete",
            "reason": (
                "独立 SI 文件、来源回执与批次清单均完整有效；已启用手动强制重查。"
                if force_recheck_si
                else "独立 SI 文件、来源回执与批次清单全部完整有效。"
            ),
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": 0,
            "evidence_issue": None,
            "evidence_status": "VERIFIED",
            "verified_local_count": verified_count,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_network": force_recheck_si,
            "needs_manual_review": False,
        }

    if (
        inv_payload is not None
        and not inventory_issue
        and not truncated
        and not inv_disc.get("truncated")
        and verified_count > 0
        and verified_count == len(resolved_items)
        and inv_delivery.get("status") == "COMPLETED"
        and inv_delivery.get("all_selected_candidates_delivered") is True
        and only_discovery_pending(inv_payload, supp)
    ):
        return {
            **_discovery_gap(inv_payload, verified_count),
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "conflict_items": conflict_items,
            "conflict_count": 0,
            "saved_count": 0,
            "reused_count": verified_count,
            "inventory_exists": inventory_exists,
            "inventory_reconstructible": False,
            "local_repair_only": False,
            "needs_manual_review": False,
        }
    eff_si = raw_si_status or ("PARTIAL" if verified_count > 0 else "NOT_ATTEMPTED")
    if eff_si == "COMPLETED":
        eff_si = "PARTIAL"
    return {
        "category": "SI_INCOMPLETE",
        "si_status": eff_si,
        "can_retry": True,
        "selected": True,
        "reason_code": f"si_{eff_si.lower()}",
        "reason": "独立 SI 尚未完整完成，将复用已核验存量并继续获取。",
        "resolved_inventory_path": resolved_inventory_path,
        "resolved_items": resolved_items,
        "conflict_items": conflict_items,
        "conflict_count": 0,
        "evidence_issue": inventory_issue,
        "evidence_status": "PARTIAL" if verified_count > 0 else "MISSING",
        "verified_local_count": verified_count,
        "saved_count": 0,
        "reused_count": verified_count,
        "inventory_exists": inventory_exists,
        "inventory_reconstructible": bool(valid_items),
        "local_repair_only": False,
        "needs_network": True,
        "needs_manual_review": False,
    }


def _safe_inspect_guidance(issue_codes: list[str], *, standalone: bool) -> str | None:
    if not issue_codes:
        return None
    if "FILE_CONFLICT" in issue_codes:
        return "检测到独立 SI 目标文件与来源回执不一致（存在本地修改或同名冲突），已保留原件；请核对、移走或重命名冲突文件后再重试或重新核对。"
    if any(
        code in issue_codes
        for code in (
            "MAIN_EVIDENCE_MISSING",
            "MAIN_EVIDENCE_CORRUPT",
            "MISSING_RECEIPT",
            "INVALID_RECEIPT",
            "PARENT_MISMATCH",
            "RECEIPT_MISMATCH",
            "LIBRARY_CONFLICT",
            "INVENTORY_MISMATCH",
            "UNPROVEN_COMMIT_ARTIFACT",
        )
    ):
        return (
            "独立 SI 本地文件、来源回执或清单证据与历史记录不一致，请点击恢复/核对入口检查明细并人工确认。"
            if standalone
            else "当前磁盘正文或 SI 来源回执、父论文归属与历史记录不一致，请点击“继续 / 修复 / 核对 SI”进入恢复核查，无需重新下载有效正文。"
        )
    if "DISCOVERY_INCOMPLETE" in issue_codes:
        return "历史任务已保存部分附件，但附件发现范围尚未完整核验；请通过恢复入口仅补齐或核对 SI，无需重新下载有效正文。"
    if "PERSISTENCE_INCOMPLETE" in issue_codes:
        return "已交付 SI 附件与单件回执，但批次清单持久化未完成；恢复目录写入权限后可从恢复入口重建清单，无需重复下载。"
    return "检测到当前磁盘附件或清单证据已发生变化，请通过恢复/核对入口安全补齐或重建清单，无需重复下载已验证文件。"


def _relocated_job_main(
    old_pdf: Path,
    *,
    library: Any,
    root: Path | None,
    paper_id: Any,
    expected_sha: Any,
    doi: Any,
    sidecar_sha: Any,
) -> tuple[ParserInput | None, str | None]:
    """Resolve a missing historical path by stable library identity, never by title."""
    issue = "MAIN_EVIDENCE_CORRUPT" if old_pdf.exists() else "MAIN_EVIDENCE_MISSING"
    if (
        root is None
        or not isinstance(paper_id, str)
        or not paper_id
        or not isinstance(expected_sha, str)
        or not expected_sha
        or not callable(getattr(library, "get", None))
        or _safe_contained_file(old_pdf, roots=(root,))[1] != "MISSING_FILE"
    ):
        return None, issue
    try:
        # Invalid files disappear from the validated library scan. The rename
        # ledger can refine the reason, never authorize a replacement.
        recorded = getattr(library, "has_relocated_main_files", None)
        if callable(recorded) and recorded(paper_id, old_pdf):
            issue = "MAIN_EVIDENCE_CORRUPT"
        row = library.get(paper_id)
        if (
            not isinstance(row, Mapping)
            or row.get("id") != paper_id
            or row.get("pdf_sha256") != expected_sha
            or not isinstance(row.get("pdf_path"), str)
            or not isinstance(row.get("sidecar_path"), str)
        ):
            return None, issue
        pdf, _ = _safe_contained_file(Path(row["pdf_path"]), roots=(root,))
        sidecar, _ = _safe_contained_file(Path(row["sidecar_path"]), roots=(root,))
        if not pdf or not sidecar or pdf == old_pdf:
            return None, issue
        issue = "MAIN_EVIDENCE_CORRUPT"
        main = validate_parser_input(pdf, sidecar_path=sidecar, requested_doi=doi)
        if (
            main.document_role != "ARTICLE"
            or main.pdf_sha256 != expected_sha
            or (sidecar_sha and sidecar_sha != main.sidecar_sha256)
            or (doi and _doi_key(doi) != _doi_key(main.doi))
        ):
            return None, issue
        return main, None
    except (OSError, KeyError, TypeError, ValueError):
        return None, issue


def inspect_job_evidence(
    job: Mapping[str, Any] | None,
    *,
    library: Any = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Read-only live disk evidence check for acquisition / si_acquisition jobs."""
    empty: dict[str, Any] = {
        "checked": False,
        "status": "NOT_APPLICABLE",
        "needs_review": False,
        "needs_recovery": False,
        "can_retry": False,
        "needs_network": False,
        "issues": [],
        "issue_codes": [],
        "affected_count": 0,
        "guidance": None,
        "resolved_items_by_path": {},
        "items": [],
    }
    if not isinstance(job, Mapping):
        return empty
    kind = str(job.get("kind") or "").strip().lower()
    if kind not in {"acquisition", "acquire", "si_acquisition"}:
        return empty

    effective_library: Any = None
    effective_root: Path | None = Path(root) if root is not None else None
    if library is not None:
        raw_lib_root = getattr(library, "root", None)
        has_scan = callable(getattr(library, "scan", None))
        has_get = callable(getattr(library, "get", None))
        if raw_lib_root is not None or has_scan or has_get:
            effective_library = library
            if raw_lib_root is not None:
                try:
                    effective_root = _normalize_resolved(Path(raw_lib_root).resolve())
                except OSError:
                    effective_root = Path(raw_lib_root)

    params = job.get("parameters")
    params_dict: Mapping[str, Any] = params if isinstance(params, Mapping) else {}
    raw_reqs = params_dict.get("requests")
    raw_pids = params_dict.get("paper_ids")
    raw_result = job.get("result")
    result_dict: Mapping[str, Any] = (
        raw_result if isinstance(raw_result, Mapping) else {}
    )
    raw_items = result_dict.get("items")
    if isinstance(raw_items, list):
        # Preserve the original one-based position through filtering and DOI
        # deduplication. UI rows must not inherit another paper's issue.
        items_stream: list[tuple[int | None, Mapping[str, Any]]] = [
            (pos, it) for pos, it in enumerate(raw_items, 1) if isinstance(it, Mapping)
        ]
    else:
        latest: dict[object, dict[str, Any]] = {}
        raw_recs = job.get("records")
        for idx, rec in enumerate(raw_recs if isinstance(raw_recs, list) else ()):
            if not isinstance(rec, Mapping):
                continue
            nested = rec.get("result")
            merged = {
                **rec,
                **(nested if isinstance(nested, Mapping) else {}),
            }
            key = rec.get("item_id", f"__idx_{idx}")
            latest[key] = merged
        items_stream = [(None, it) for it in latest.values()]

    job_top_items = job.get("items")
    has_bound_stream_hint = any(
        isinstance(it, Mapping)
        and (
            isinstance(it.get("pdf_path"), str)
            or isinstance(it.get("pdf"), str)
            or isinstance(it.get("new_path"), str)
            or (isinstance(it.get("paper_id"), str) and bool(it["paper_id"].strip()))
            or (
                isinstance(it.get("item_id"), str)
                and it["item_id"].startswith("paper_")
            )
        )
        for _, it in items_stream
    ) or (
        isinstance(job_top_items, list)
        and any(
            isinstance(it, Mapping)
            and (
                (isinstance(it.get("paper_id"), str) and bool(it["paper_id"].strip()))
                or (isinstance(it.get("id"), str) and it["id"].startswith("paper_"))
            )
            for it in job_top_items
        )
    )
    is_bound_paper_ids = (
        kind == "si_acquisition"
        and not raw_reqs
        and (
            (isinstance(raw_pids, (list, tuple)) and bool(raw_pids))
            or has_bound_stream_hint
        )
    )
    is_standalone_si = kind == "si_acquisition" and not is_bound_paper_ids
    include_peer_review = bool(params_dict.get("include_peer_review", False))
    job_status = str(job.get("status") or "")

    issues: list[dict[str, Any]] = []
    issue_codes: list[str] = []
    resolved_items_by_path: dict[str, dict[str, Any]] = {}
    item_summaries: list[dict[str, Any]] = []
    checked_count = 0
    any_needs_review = False
    any_needs_recovery = False
    any_can_retry = False
    any_needs_network = False

    coverage_notices: list[str] = []

    def _add_code(code: str | None) -> None:
        if isinstance(code, str) and code and code not in issue_codes:
            issue_codes.append(code)

    def _index_resolved_items(resolved_list: Sequence[Any]) -> None:
        for ri in resolved_list:
            if not isinstance(ri, Mapping):
                continue
            summary = {
                "valid": bool(ri.get("valid")),
                "file_issue": ri.get("file_issue"),
                "receipt_issue": ri.get("receipt_issue"),
                "conflict": bool(ri.get("conflict")),
                "resolved_path": ri.get("resolved_path"),
                "historical_path": ri.get("historical_path"),
            }
            for p_key in ("resolved_path", "historical_path", "path"):
                raw_p = ri.get(p_key)
                if isinstance(raw_p, str) and raw_p:
                    resolved_items_by_path[_path_key(Path(raw_p))] = summary

    if is_standalone_si:
        if effective_root is None:
            return {**empty, "status": "NOT_CHECKED"}
        lib_proxy = (
            effective_library
            if getattr(effective_library, "root", None) is not None
            else SimpleNamespace(root=effective_root)
        )
        entries_to_check: list[tuple[int | None, str, dict[str, Any]]] = []
        seen_dois: set[str] = set()
        for position, entry in items_stream:
            raw_d = entry.get("doi") or (
                entry.get("request", {}).get("doi")
                if isinstance(entry.get("request"), Mapping)
                else None
            )
            if not isinstance(raw_d, str) or not raw_d.strip():
                continue
            try:
                norm_d = normalize_doi(raw_d)
            except (TypeError, ValueError):
                continue
            if norm_d in seen_dois:
                continue
            # Bound synthetic relocation rows in unit tests may use paper_id without standalone directory
            if (
                isinstance(entry.get("paper_id"), str)
                and entry["paper_id"]
                and effective_library is not None
                and callable(getattr(effective_library, "get", None))
            ):
                d_hash = hashlib.sha256(norm_d.encode()).hexdigest()[:16]
                if not (effective_root / "SI" / "independent" / d_hash).exists():
                    continue
            seen_dois.add(norm_d)
            entries_to_check.append((position, norm_d, dict(entry)))
        if not entries_to_check and isinstance(raw_reqs, list):
            for req in raw_reqs:
                raw_d = (
                    req.get("doi")
                    if isinstance(req, Mapping)
                    else (req if isinstance(req, str) else None)
                )
                if not isinstance(raw_d, str) or not raw_d.strip():
                    continue
                try:
                    norm_d = normalize_doi(raw_d)
                except (TypeError, ValueError):
                    continue
                if norm_d in seen_dois:
                    continue
                seen_dois.add(norm_d)
                entries_to_check.append((None, norm_d, {}))

        if not entries_to_check:
            return {**empty, "status": "NOT_CHECKED"}

        for position, norm_d, entry_dict in entries_to_check:
            prior_inv = (
                entry_dict.get("inventory")
                if isinstance(entry_dict.get("inventory"), dict)
                else None
            )
            ev = verify_standalone_supplements(
                norm_d,
                library=lib_proxy,
                supplements_data=entry_dict,
                prior_inventory=prior_inv,
                include_peer_review=include_peer_review,
            )
            checked_count += 1
            _index_resolved_items(ev.get("resolved_items") or ())
            cat = str(ev.get("category") or "")
            ev_issue = ev.get("evidence_issue")
            disc_incomplete = False
            if (
                job_status == "COMPLETED"
                and isinstance(prior_inv, Mapping)
                and not discovery_allows_completion(prior_inv)
            ):
                disc_incomplete = True
            coverage = verified_delivery_fields(ev, entry_dict)
            if coverage:
                coverage_notices.append(coverage["coverage_notice"])
            elif cat != "COMPLETE" or disc_incomplete:
                eff_issue = str(
                    ev_issue
                    or ("DISCOVERY_INCOMPLETE" if disc_incomplete else "SI_INCOMPLETE")
                )
                _add_code(eff_issue)
                if disc_incomplete:
                    _add_code("DISCOVERY_INCOMPLETE")
                item_can_retry = bool(ev.get("can_retry")) or disc_incomplete
                item_needs_net = bool(ev.get("needs_network")) or disc_incomplete
                any_needs_review = True
                any_needs_recovery = True
                any_can_retry |= item_can_retry
                any_needs_network |= item_needs_net
                issues.append(
                    {
                        "receipt_index": position,
                        "doi": norm_d,
                        "category": cat,
                        "evidence_issue": eff_issue,
                        "si_status": ev.get("si_status"),
                        "can_retry": item_can_retry,
                        "needs_network": item_needs_net,
                        "conflict_count": int(ev.get("conflict_count") or 0),
                    }
                )
            item_summaries.append(
                {
                    "doi": norm_d,
                    **coverage,
                    "category": cat,
                    "evidence_issue": ev_issue,
                    "si_status": ev.get("si_status"),
                    "can_retry": bool(ev.get("can_retry")),
                    "needs_network": bool(ev.get("needs_network")),
                }
            )
    else:
        bound_entries = list(items_stream)
        if (
            not bound_entries
            and is_bound_paper_ids
            and callable(getattr(effective_library, "get", None))
        ):
            for pid in raw_pids or ():
                if isinstance(pid, str) and pid.strip():
                    try:
                        p_row = effective_library.get(pid)
                    except Exception:
                        p_row = None
                    if isinstance(p_row, Mapping):
                        bound_entries.append(
                            (
                                None,
                                {
                                    "paper_id": pid,
                                    "request": {
                                        "doi": p_row.get("doi"),
                                        "title": p_row.get("title"),
                                    },
                                    "status": "VERIFIED",
                                    "main_status": "VERIFIED",
                                    "pdf": p_row.get("pdf_path"),
                                },
                            )
                        )

        for position, entry in bound_entries:
            pdf_raw = (
                entry.get("new_path")
                or entry.get("pdf")
                or entry.get("pdf_path")
                or (
                    entry.get("document", {}).get("pdf")
                    if isinstance(entry.get("document"), Mapping)
                    else None
                )
            )
            entry_pid = entry.get("paper_id") or entry.get("item_id") or entry.get("id")
            if (
                (not isinstance(pdf_raw, str) or not pdf_raw)
                and isinstance(entry_pid, str)
                and callable(getattr(effective_library, "get", None))
            ):
                try:
                    p_row = effective_library.get(entry_pid)
                    if isinstance(p_row, Mapping) and isinstance(
                        p_row.get("pdf_path"), str
                    ):
                        pdf_raw = p_row["pdf_path"]
                except Exception:
                    pdf_raw = None
            if not isinstance(pdf_raw, str) or not pdf_raw:
                continue
            pdf_p = Path(pdf_raw)
            if not pdf_p.is_absolute():
                if effective_root is None:
                    continue
                pdf_p = effective_root / pdf_p
            raw_req = entry.get("request")
            req_dict = raw_req if isinstance(raw_req, Mapping) else {}
            entry_doi = req_dict.get("doi") or entry.get("doi")
            checked_count += 1
            raw_src = entry.get("source")
            src_meta = raw_src if isinstance(raw_src, Mapping) else {}
            expected_pdf_sha = src_meta.get("pdf_sha256") or entry.get("pdf_sha256")
            relocation_issue = None
            try:
                main = validate_parser_input(pdf_p)
            except (OSError, ValueError):
                bindings = params_dict.get("main_bindings")
                key = entry.get("id")
                binding = (
                    bindings.get(key)
                    if isinstance(bindings, Mapping) and isinstance(key, str)
                    else None
                )
                main, relocation_issue = _relocated_job_main(
                    pdf_p,
                    library=effective_library,
                    root=effective_root,
                    paper_id=entry_pid,
                    expected_sha=expected_pdf_sha,
                    doi=entry_doi,
                    sidecar_sha=src_meta.get("sidecar_sha256")
                    or entry.get("sidecar_sha256")
                    or (
                        binding.get("sidecar_sha256")
                        if isinstance(binding, Mapping)
                        else None
                    ),
                )
            if main is None:
                code = relocation_issue or "MAIN_EVIDENCE_CORRUPT"
                _add_code(code)
                any_needs_review = True
                any_needs_recovery = True
                any_can_retry = True
                any_needs_network = True
                issues.append(
                    {
                        "receipt_index": position,
                        "paper_id": entry_pid,
                        "doi": entry_doi,
                        "category": "NEEDS_REVIEW",
                        "evidence_issue": code,
                        "si_status": entry.get("si_status"),
                        "can_retry": True,
                        "needs_network": True,
                    }
                )
                item_summaries.append(
                    {
                        "paper_id": entry_pid,
                        "doi": entry_doi,
                        "category": "NEEDS_REVIEW",
                        "evidence_issue": code,
                        "si_status": entry.get("si_status"),
                        "can_retry": True,
                        "needs_network": True,
                    }
                )
                continue

            if (
                isinstance(expected_pdf_sha, str)
                and expected_pdf_sha
                and main.pdf_sha256 != expected_pdf_sha
            ):
                code = "MAIN_EVIDENCE_CORRUPT"
                _add_code(code)
                any_needs_review = True
                any_needs_recovery = True
                any_can_retry = True
                any_needs_network = True
                issues.append(
                    {
                        "receipt_index": position,
                        "paper_id": entry_pid,
                        "doi": main.doi or entry_doi,
                        "category": "NEEDS_REVIEW",
                        "evidence_issue": code,
                        "si_status": entry.get("si_status"),
                        "can_retry": True,
                        "needs_network": True,
                    }
                )
                item_summaries.append(
                    {
                        "paper_id": entry_pid,
                        "doi": main.doi or entry_doi,
                        "category": "NEEDS_REVIEW",
                        "evidence_issue": code,
                        "si_status": entry.get("si_status"),
                        "can_retry": True,
                        "needs_network": True,
                    }
                )
                continue

            raw_supp = entry.get("supplements")
            if isinstance(raw_supp, Mapping):
                supp_data = dict(raw_supp)
            elif is_bound_paper_ids and (
                "items" in entry
                or "inventory" in entry
                or "inventory_path" in entry
                or str(entry.get("status") or "")
                in {"COMPLETED", "SI_NOT_FOUND", "PARTIAL", "FAILED", "NEEDS_REVIEW"}
            ):
                supp_data = dict(entry)
            else:
                supp_data = {}
            if "status" not in supp_data and isinstance(entry.get("si_status"), str):
                supp_data["status"] = entry["si_status"]
            item_include_si = bool(
                params_dict.get("include_si", True)
                or (
                    isinstance(raw_supp, Mapping)
                    and raw_supp.get("status") not in {None, "NOT_REQUESTED"}
                )
                or entry.get("si_status") not in {None, "NOT_REQUESTED"}
                or is_bound_paper_ids
            )
            check_root = effective_root or main.pdf_path.parent
            ev = verify_bound_supplements(
                main,
                supp_data,
                library=effective_library,
                root=check_root,
                include_si=item_include_si,
            )
            _index_resolved_items(ev.get("resolved_items") or ())
            cat = str(ev.get("category") or "")
            ev_issue = ev.get("evidence_issue")
            supp_inv = (
                supp_data.get("inventory")
                if isinstance(supp_data.get("inventory"), Mapping)
                else None
            )
            disc_incomplete = bool(
                job_status == "COMPLETED"
                and item_include_si
                and supp_inv is not None
                and not discovery_allows_completion(supp_inv)
            )
            coverage = verified_delivery_fields(ev, supp_data)
            if coverage:
                coverage_notices.append(coverage["coverage_notice"])
            elif cat != "COMPLETE" or disc_incomplete:
                eff_issue = str(
                    ev_issue
                    or ("DISCOVERY_INCOMPLETE" if disc_incomplete else "SI_INCOMPLETE")
                )
                _add_code(eff_issue)
                if disc_incomplete:
                    _add_code("DISCOVERY_INCOMPLETE")
                item_can_retry = bool(ev.get("can_retry")) or disc_incomplete
                item_needs_net = bool(ev.get("needs_network")) or disc_incomplete
                any_needs_review = True
                any_needs_recovery = True
                any_can_retry |= item_can_retry
                any_needs_network |= item_needs_net
                issues.append(
                    {
                        "receipt_index": position,
                        "paper_id": entry_pid,
                        "doi": main.doi or entry_doi,
                        "category": cat,
                        "evidence_issue": eff_issue,
                        "si_status": ev.get("si_status"),
                        "can_retry": item_can_retry,
                        "needs_network": item_needs_net,
                    }
                )
            item_summaries.append(
                {
                    "paper_id": entry_pid,
                    "doi": main.doi or entry_doi,
                    **coverage,
                    "category": cat,
                    "evidence_issue": ev_issue,
                    "si_status": ev.get("si_status"),
                    "can_retry": bool(ev.get("can_retry")),
                    "needs_network": bool(ev.get("needs_network")),
                }
            )

    if checked_count == 0:
        return {**empty, "status": "NOT_CHECKED"}

    if not issues:
        return {
            "checked": True,
            "status": "VERIFIED",
            "needs_review": False,
            "needs_recovery": False,
            "can_retry": False,
            "needs_network": False,
            "issues": [],
            "issue_codes": [],
            "affected_count": 0,
            "coverage_warning_count": len(coverage_notices),
            "guidance": f"{len(coverage_notices)} 篇所选附件均已核验，部分来源未核完。可按需继续查找。"
            if coverage_notices
            else None,
            "resolved_items_by_path": resolved_items_by_path,
            "items": item_summaries,
        }

    review_codes = {
        "FILE_CONFLICT",
        "MISSING_RECEIPT",
        "INVALID_RECEIPT",
        "PARENT_MISMATCH",
        "RECEIPT_MISMATCH",
        "LIBRARY_CONFLICT",
        "INVENTORY_MISMATCH",
        "UNPROVEN_COMMIT_ARTIFACT",
        "MAIN_EVIDENCE_MISSING",
        "MAIN_EVIDENCE_CORRUPT",
    }
    overall_status = (
        "NEEDS_REVIEW" if any(c in review_codes for c in issue_codes) else "DEGRADED"
    )
    return {
        "checked": True,
        "status": overall_status,
        "needs_review": any_needs_review,
        "needs_recovery": any_needs_recovery,
        "can_retry": any_can_retry,
        "needs_network": any_needs_network,
        "issues": issues,
        "issue_codes": issue_codes,
        "affected_count": len(issues),
        "guidance": _safe_inspect_guidance(issue_codes, standalone=is_standalone_si),
        "resolved_items_by_path": resolved_items_by_path,
        "items": item_summaries,
    }


__all__ = [
    "discovery_allows_completion",
    "finalize_si_outcome",
    "inspect_job_evidence",
    "validate_inventory_payload",
    "verify_attachment_receipt_file",
    "verify_bound_supplements",
    "verify_standalone_supplements",
]
