"""Shared delivery evidence verification for bound supplements (R6)."""

from __future__ import annotations

import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

from aletheia_nexus.content.gate import ParserInput, sha256_file
from aletheia_nexus.core.identifiers.doi import normalize_doi

_ATTACHMENT_SCHEMA = "aletheia-nexus/attachment-source/v1"
_INVENTORY_SCHEMA = "aletheia-nexus/supplement-inventory/v1"
_COMMIT_SCHEMA = "aletheia-nexus/attachment-commit/v1"
_ROLE_RECEIPT_SUFFIX_RE = re.compile(
    r"^(?:SI|SourceData|PeerReview|ReportingSummary)-\d+\.[A-Za-z0-9]+\.attachment\.json$"
)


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
        path.is_symlink()
        or (hasattr(path, "is_junction") and path.is_junction())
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

    Checks:
      1. Physical file existence, containment, non-symlink, SHA-256, format validation.
      2. Immutable single-item receipt (``.attachment.json``) schema, role, sha256,
         and parent binding (``pdf_sha256``, ``article_id``, ``sidecar_sha256``, ``doi``).
      3. Library attachment binding (if ``library`` is supplied), supporting legal
         ``library.rename`` / ``organize_paper`` path relocations.
      4. Batch ``.si-inventory.json`` presence and completeness (and commit conflict check).

    Scans under shared ``SI/json/`` are strictly scoped to ``main`` so sibling
    papers sharing the same directory never cause cross-contamination.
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
    si_json_exists = _safe_contained_dir(si_json_dir, roots=containment_roots)

    # 1. Library association lookup (supports legal rename/relocation)
    matched_paper: dict[str, Any] | None = None
    other_attachment_paths: set[str] = set()
    if library is not None and hasattr(library, "scan"):
        try:
            lib_items = (library.scan() or {}).get("items") or []
        except Exception:
            lib_items = []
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
                    (isinstance(row_sidecar, str) and Path(row_sidecar).resolve() == main_sidecar_resolved)
                    or (isinstance(row_pdf, str) and Path(row_pdf).resolve() == main_pdf_resolved)
                )
            )
            if is_match and matched_paper is None:
                matched_paper = row
            else:
                for att in row.get("attachments") or ():
                    if isinstance(att, dict) and isinstance(att.get("path"), str):
                        other_attachment_paths.add(_path_key(Path(att["path"])))

    lib_by_sha_role: dict[tuple[str, str], dict[str, Any]] = {}
    lib_by_source: dict[str, dict[str, Any]] = {}
    if matched_paper is not None:
        for att in matched_paper.get("attachments") or ():
            if not isinstance(att, dict):
                continue
            sha = att.get("sha256")
            role = att.get("role")
            if isinstance(sha, str) and isinstance(role, str):
                lib_by_sha_role[(sha, role)] = att
            src = att.get("source")
            if isinstance(src, str) and src:
                lib_by_source[_path_key(Path(src))] = att

    # 2. Check .si-inventory.json at main's current path
    expected_inv_path = si_json_dir / f"{main.pdf_path.stem}.si-inventory.json"
    inv_payload: dict[str, Any] | None = None
    resolved_inventory_path: str | None = None
    inventory_corrupt = False
    if expected_inv_path.exists() or _is_symlink_or_junction(expected_inv_path):
        safe_inv, inv_err = _safe_contained_file(
            expected_inv_path, roots=containment_roots
        )
        if safe_inv is None:
            inventory_corrupt = True
        else:
            try:
                parsed_inv = json.loads(safe_inv.read_text(encoding="utf-8"))
                if (
                    not isinstance(parsed_inv, dict)
                    or parsed_inv.get("schema") != _INVENTORY_SCHEMA
                ):
                    inventory_corrupt = True
                elif main.doi and parsed_inv.get("doi") and _doi_key(
                    parsed_inv.get("doi")
                ) != _doi_key(main.doi):
                    inventory_corrupt = True
                else:
                    inv_payload = parsed_inv
                    resolved_inventory_path = str(safe_inv)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                inventory_corrupt = True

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
                    continue
                try:
                    cdata = _read_journal_json(commit_file)
                except (OSError, UnicodeError, json.JSONDecodeError):
                    continue
                if not isinstance(cdata, dict) or cdata.get("schema") != _COMMIT_SCHEMA:
                    continue
                cparent = cdata.get("parent")
                if not isinstance(cparent, dict):
                    continue
                if (
                    cparent.get("pdf_sha256") != main.pdf_sha256
                    or cparent.get("article_id") != main.article_id
                    or cparent.get("sidecar_sha256") != main.sidecar_sha256
                ):
                    continue
                if cdata.get("stage") in {"CONFLICT_PRESERVED", "UNPROVEN_COMMIT_ARTIFACT"}:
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
        }

    # 4. Collect expected attachments & receipts strictly scoped to main
    supp_items = [
        it
        for it in (supp.get("items") or ())
        if isinstance(it, dict) and it.get("status") in {"SAVED", "REUSED"}
    ]
    inv_delivered_entries = [
        e
        for e in ((inv_payload or {}).get("entries") or ())
        if isinstance(e, dict)
        and isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") in {"SAVED", "REUSED"}
    ]

    # Collect referenced source_records for scoping SI/json/*.attachment.json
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
            is_explicitly_mine = rp_key in referenced_receipt_keys or matches_main_naming
            safe_rp, rp_err = _safe_contained_file(rp, roots=containment_roots)
            parsed_rp: dict[str, Any] | None = None
            if safe_rp is not None:
                try:
                    raw_rp = json.loads(safe_rp.read_text(encoding="utf-8"))
                    if isinstance(raw_rp, dict):
                        parsed_rp = raw_rp
                except (OSError, UnicodeError, json.JSONDecodeError):
                    parsed_rp = None
            if not is_explicitly_mine:
                # Only include if valid parent metadata explicitly claims this main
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

    # Build unified list of expected attachments to verify
    unified: list[dict[str, Any]] = []
    seen_unified_keys: set[tuple[str | None, str | None, str | None]] = set()

    def _add_expected(
        *,
        path_candidates: list[str],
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
                "sha256": sha256,
                "role": role,
                "source_record": effective_source,
                "lib_att": lib_att,
            }
        )

    for it in supp_items:
        cands = [it["path"]] if isinstance(it.get("path"), str) else []
        _add_expected(
            path_candidates=cands,
            sha256=it.get("sha256"),
            role=it.get("role"),
            source_record=it.get("source_record"),
        )

    if not unified and inv_delivered_entries:
        for e in inv_delivered_entries:
            d = e["delivery"]
            cands = [d["path"]] if isinstance(d.get("path"), str) else []
            _add_expected(
                path_candidates=cands,
                sha256=d.get("sha256"),
                role=e.get("role"),
                source_record=d.get("source_record"),
            )

    if not unified and matched_paper is not None:
        for att in matched_paper.get("attachments") or ():
            if isinstance(att, dict) and isinstance(att.get("path"), str):
                _add_expected(
                    path_candidates=[att["path"]],
                    sha256=att.get("sha256"),
                    role=att.get("role"),
                    source_record=att.get("source"),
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
            sha = parsed_rp.get("sha256") if isinstance(parsed_rp, dict) else None
            role = parsed_rp.get("role") if isinstance(parsed_rp, dict) else None
            # Skip historical receipts superseded by a newer valid delivery for the same URL
            if (
                rp_key not in active_manifest_receipt_keys
                and isinstance(parsed_rp, dict)
                and parsed_rp.get("schema") == _ATTACHMENT_SCHEMA
                and isinstance(parsed_rp.get("parent"), dict)
                and parsed_rp["parent"].get("pdf_sha256") == main.pdf_sha256
                and parsed_rp["parent"].get("article_id") == main.article_id
                and parsed_rp["parent"].get("sidecar_sha256") == main.sidecar_sha256
                and (
                    not (main.doi or parsed_rp["parent"].get("doi"))
                    or _doi_key(parsed_rp["parent"].get("doi")) == _doi_key(main.doi)
                )
            ):
                rp_url_sha = parsed_rp.get("source_url_sha256")
                if isinstance(role, str) and isinstance(rp_url_sha, str) and rp_url_sha:
                    replacers = active_url_replacements.get((role, rp_url_sha))
                    if replacers and rp_key not in replacers:
                        continue
            # Also check if already covered by (sha, role) in unified (e.g. after rename)
            if (
                isinstance(sha, str)
                and isinstance(role, str)
                and any(u.get("sha256") == sha and u.get("role") == role for u in unified)
            ):
                continue
            sibling_file = si_dir / rp.name.removesuffix(".attachment.json")
            _add_expected(
                path_candidates=[str(sibling_file)],
                sha256=sha,
                role=role,
                source_record=str(rp),
            )

    receipt_required_globally = bool(
        si_json_exists
        or inv_payload is not None
        or "inventory_path" in supp
        or "inventory" in supp
        or any(u.get("source_record") for u in unified)
        or (matched_paper is not None and bool(matched_paper.get("attachments")))
    )

    # 5. Verify every unified attachment
    needs_review_issue: str | None = None
    needs_review_reason: str | None = None
    incomplete_file_issue: str | None = None
    resolved_items: list[dict[str, Any]] = []
    valid_item_count = 0

    for u in unified:
        resolved_file: Path | None = None
        file_issue: str | None = None
        for raw_cand in u["path_candidates"]:
            cand_path = Path(raw_cand)
            if not cand_path.exists() and not _is_symlink_or_junction(cand_path):
                continue
            safe_f, err = _safe_contained_file(cand_path, roots=containment_roots)
            if safe_f is None:
                file_issue = "CORRUPT_FILE"
                continue
            if u["sha256"] and sha256_file(safe_f) != u["sha256"]:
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
            file_issue = None
            break

        if resolved_file is None and file_issue is None:
            file_issue = "MISSING_FILE"

        if resolved_file is not None and _path_key(resolved_file) in other_attachment_paths:
            if needs_review_issue is None:
                needs_review_issue = "LIBRARY_CONFLICT"
                needs_review_reason = (
                    "SI 附件文件在文库中被登记到其他父论文名下，存在归属冲突，请人工核对。"
                )

        # Verify single receipt
        receipt_issue: str | None = None
        src_rec = u.get("source_record")
        if receipt_required_globally:
            if not isinstance(src_rec, str) or not src_rec:
                if needs_review_issue is None:
                    needs_review_issue = "MISSING_RECEIPT"
                    needs_review_reason = (
                        "SI 单件来源回执（.attachment.json）缺失，无法证明附件来源，请人工核对。"
                    )
                receipt_issue = "MISSING_RECEIPT"
            else:
                rp = Path(src_rec)
                if not rp.exists() and not _is_symlink_or_junction(rp):
                    receipt_issue = "MISSING_RECEIPT"
                    if needs_review_issue is None:
                        needs_review_issue = "MISSING_RECEIPT"
                        needs_review_reason = (
                            "SI 单件来源回执（.attachment.json）缺失，无法证明附件来源，请人工核对。"
                        )
                else:
                    safe_rp, rp_err = _safe_contained_file(rp, roots=containment_roots)
                    if safe_rp is None:
                        receipt_issue = "INVALID_RECEIPT"
                        if needs_review_issue is None:
                            needs_review_issue = "INVALID_RECEIPT"
                            needs_review_reason = (
                                "SI 单件来源回执路径不安全或为符号链接，请人工核对。"
                            )
                    else:
                        try:
                            rdata = json.loads(safe_rp.read_text(encoding="utf-8"))
                        except (OSError, UnicodeError, json.JSONDecodeError):
                            rdata = None
                        if (
                            not isinstance(rdata, dict)
                            or rdata.get("schema") != _ATTACHMENT_SCHEMA
                        ):
                            receipt_issue = "INVALID_RECEIPT"
                            if needs_review_issue is None:
                                needs_review_issue = "INVALID_RECEIPT"
                                needs_review_reason = (
                                    "SI 单件来源回执格式无效或已损坏，请人工核对。"
                                )
                        else:
                            rparent = rdata.get("parent")
                            if not isinstance(rparent, dict):
                                receipt_issue = "PARENT_MISMATCH"
                                if needs_review_issue is None:
                                    needs_review_issue = "PARENT_MISMATCH"
                                    needs_review_reason = (
                                        "SI 来源回执缺少父论文绑定信息，请人工核对。"
                                    )
                            elif (
                                rparent.get("pdf_sha256") != main.pdf_sha256
                                or rparent.get("article_id") != main.article_id
                                or rparent.get("sidecar_sha256") != main.sidecar_sha256
                                or (
                                    (main.doi or rparent.get("doi"))
                                    and _doi_key(rparent.get("doi")) != _doi_key(main.doi)
                                )
                            ):
                                receipt_issue = "PARENT_MISMATCH"
                                if needs_review_issue is None:
                                    needs_review_issue = "PARENT_MISMATCH"
                                    needs_review_reason = (
                                        "SI 来源回执的父论文身份或 DOI 与当前正文冲突，请人工核对。"
                                    )
                            elif (
                                (u.get("role") and rdata.get("role") != u.get("role"))
                                or (u.get("sha256") and rdata.get("sha256") != u.get("sha256"))
                            ):
                                receipt_issue = "RECEIPT_MISMATCH"
                                if needs_review_issue is None:
                                    needs_review_issue = "RECEIPT_MISMATCH"
                                    needs_review_reason = (
                                        "SI 来源回执的哈希或附件角色与交付记录不一致，请人工核对。"
                                    )

        item_ok = resolved_file is not None and file_issue is None and receipt_issue is None
        if item_ok:
            valid_item_count += 1
        elif file_issue is not None and incomplete_file_issue is None:
            incomplete_file_issue = file_issue

        resolved_items.append(
            {
                "path": str(resolved_file)
                if resolved_file is not None
                else (u["path_candidates"][0] if u["path_candidates"] else None),
                "sha256": u["sha256"],
                "role": u["role"],
                "source_record": src_rec,
                "valid": item_ok,
                "file_issue": file_issue,
                "receipt_issue": receipt_issue,
            }
        )

    # 6. If any receipt/parent/library tampering detected -> NEEDS_REVIEW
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
        }

    # 7. Check inventory completeness / persistence
    inv_required_evidence = bool(
        "inventory_path" in supp
        or si_json_exists
        or supp.get("inventory_persisted") is False
        or raw_si_status == "PERSISTENCE_INCOMPLETE"
    )
    inv_delivery = (inv_payload or {}).get("delivery") or {}
    inv_disc = (inv_payload or {}).get("discovery") or {}
    inv_counts = (inv_payload or {}).get("counts") or {}
    truncated = bool(supp.get("truncated"))

    inventory_issue: str | None = None
    if raw_si_status == "PERSISTENCE_INCOMPLETE" or supp.get("inventory_persisted") is False or inv_delivery.get("persisted") is False:
        inventory_issue = "PERSISTENCE_INCOMPLETE"
    elif inventory_corrupt:
        inventory_issue = "INVALID_INVENTORY"
    elif inv_payload is None and inv_required_evidence:
        inventory_issue = "MISSING_INVENTORY"
    elif inv_payload is not None:
        if inv_delivery.get("stop_reason") is not None or inv_delivery.get("status") in {
            "PARTIAL",
            "CANCELLED",
            "ABORTED",
            "FAILED",
        }:
            inventory_issue = "INCOMPLETE_INVENTORY"
        elif raw_si_status == "COMPLETED" and inv_counts.get("unique_delivered_files", 0) == 0:
            inventory_issue = "INCOMPLETE_INVENTORY"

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
            "evidence_status": "MISSING" if incomplete_file_issue == "MISSING_FILE" else "CORRUPT",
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
        }

    # 9. Checked zero SI (SI_NOT_FOUND)
    if raw_si_status == "SI_NOT_FOUND" and not unified:
        disc_status = (
            inv_disc.get("status")
            if inv_payload is not None
            else ((supp.get("inventory") or {}).get("discovery") or {}).get("status")
        )
        checked_zero_valid = (
            disc_status == "CHECKED"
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
                "reason_code": "si_checked_zero_recheck" if force_recheck_si else "si_checked_zero",
                "reason": (
                    "正文来源有效且已完成 SI 路线检查（未发现 SI）；已启用手动强制重查。"
                    if force_recheck_si
                    else "正文来源有效且已完成 SI 路线检查（未发现 SI），默认不重复调度。"
                ),
                "resolved_inventory_path": resolved_inventory_path,
                "resolved_items": resolved_items,
                "evidence_issue": None,
                "evidence_status": "VERIFIED",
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
        }

    # 10. Files & receipts valid, only inventory missing / persistence incomplete
    if inventory_issue in {"PERSISTENCE_INCOMPLETE", "MISSING_INVENTORY", "INVALID_INVENTORY"}:
        effective_si = (
            "PERSISTENCE_INCOMPLETE"
            if inventory_issue == "PERSISTENCE_INCOMPLETE"
            else (
                raw_si_status
                if isinstance(raw_si_status, str) and raw_si_status
                else "PARTIAL"
            )
        )
        if unified and valid_item_count == len(unified):
            reason = (
                f"已有 {valid_item_count} 份附件与来源回执完整，但批次 SI 清单未完成持久化（{inventory_issue}）；"
                "恢复写权限后重试将基于可信证据重建清单，无需重复下载。"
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
        }

    # 11. Complete check
    complete_si = (
        raw_si_status == "COMPLETED"
        and not truncated
        and inventory_issue is None
        and bool(unified)
        and valid_item_count == len(unified)
    )
    if complete_si:
        return {
            "category": "COMPLETE",
            "si_status": "COMPLETED",
            "can_retry": False,
            "selected": False,
            "reason_code": "si_complete",
            "reason": "正文来源与检查点当前有效，完整完成项不重复调度。",
            "resolved_inventory_path": resolved_inventory_path,
            "resolved_items": resolved_items,
            "evidence_issue": None,
            "evidence_status": "VERIFIED",
        }

    # Fallback: SI incomplete (PARTIAL, FAILED, CANCELLED, NOT_ATTEMPTED, truncated, etc.)
    effective_si = (
        raw_si_status
        if isinstance(raw_si_status, str) and raw_si_status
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
    }


__all__ = ["verify_bound_supplements"]
