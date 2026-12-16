"""Pure Python presenter for the /library workbench page."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from aletheia_nexus.acquire.access.browser import browser_profile_dir
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.core.artifact_paths import find_json_path
from aletheia_nexus.services.supplement_evidence import (
    only_discovery_pending,
    validate_inventory_payload,
)
from aletheia_nexus.workbench.acquisition_workflow import (
    reacquire_supplements_for_papers,
)
from aletheia_nexus.workbench.catalog_groups import catalog_groups
from aletheia_nexus.workbench.defaults import validate_browser_profile_policy
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.labels import value_label
from aletheia_nexus.workbench.scientific_text import (
    scientific_filename_text as display_scientific_text,
)
from aletheia_nexus.workbench.title_rules import needs_chinese_title
from aletheia_nexus.workbench.web.components.ag_table import (
    SELECTION_COLUMN,
    metadata_column_state,
    status_pill_cell_renderer,
    title_cell_renderer,
)
from aletheia_nexus.workbench.web.presenters.si_inventory_presenter import (
    summarize_si_inventory,
)
from aletheia_nexus.workbench.web.status_registry import status_spec

BADGE_COLUMNS = {
    "source_badge": "正文状态",
    "si_badge": "SI 状态",
    "parse_badge": "解析状态",
}

COLUMNS = {
    "title": "显示标题",
    "source_badge": "正文状态",
    "si_badge": "SI 状态",
    "parse_badge": "解析状态",
    "title_original": "原题",
    "title_zh": "中文译名",
    "custom_name": "自定义名称",
    "first_author": "第一作者",
    "authors": "作者列表",
    "year": "年份",
    "journal": "期刊",
    "doi": "DOI",
    "source_count": "本范围来源数",
    "tags": "标签",
    "folder": "分类目录",
    "collections": "研究集合",
    "filename": "真实文件名",
    "path": "磁盘路径",
    "size": "大小（字节）",
    "si_count": "SI 数量",
    "integrity": "文件完整性",
    "identity_basis": "来源身份",
    "download_source": "获取来源",
    "download_time": "获取时间",
    "parse_status": "解析明细",
    "ocr_status": "OCR 状态",
    "reading_status": "阅读状态",
    "research_tasks": "科研任务",
}

DEFAULT_VISIBLE_COLUMNS = [
    "title",
    "source_badge",
    "si_badge",
    "parse_badge",
    "year",
    "journal",
    "folder",
    "tags",
]


def view_title(
    row: dict[str, Any], view: dict[str, Any], *, default_mode: str = "bilingual"
) -> str:
    mode = view.get("title_mode", default_mode)
    original = display_scientific_text(
        row.get("title_original") or row.get("title") or ""
    )
    zh = display_scientific_text(row.get("title_zh") or "")
    custom = display_scientific_text(row.get("custom_name") or "")
    if mode == "bilingual" and zh and zh != original:
        return zh + "\n" + original
    if mode == "zh":
        return zh or original
    if mode == "custom":
        return custom or zh or original
    return original


def _group_row_key(row: dict[str, Any]) -> str:
    return json.dumps(
        [row.get("catalog_key", row["id"]), row.get("member_ids", [row["id"]])],
        separators=(",", ":"),
    )


def resolve_selected_member_ids(
    selected_rows: list[dict],
    visible_rows: list[dict],
    *,
    scoped_member_ids_by_row_key: dict[str, list[str]] | None = None,
) -> list[str]:
    """Expand selected rows to server-held member IDs, honoring per-row source scope."""
    known = {row["id"]: row for row in visible_rows}
    ids = list(dict.fromkeys(row.get("id") for row in selected_rows))
    if not ids:
        raise ValueError("请先在文献列表左侧勾选要处理的论文。")
    if any(paper_id not in known for paper_id in ids):
        raise ValueError("表格选择已过期，请刷新文献列表后重新勾选。")
    scoped_map = scoped_member_ids_by_row_key or {}
    out: list[str] = []
    seen: set[str] = set()
    for paper_id in ids:
        grp = known[paper_id]
        server_members = [str(m) for m in grp.get("member_ids", [paper_id])]
        row_key = _group_row_key(grp)
        scoped = scoped_map.get(row_key)
        if scoped is not None:
            allowed = set(server_members)
            chosen = [str(m) for m in scoped if str(m) in allowed]
        else:
            chosen = server_members
        for member in chosen:
            if member not in seen:
                seen.add(member)
                out.append(member)
    if not out:
        raise ValueError("当前勾选范围没有可处理的文献来源，请重新勾选。")
    return out


def resolve_selected_rows(
    selected_rows: list[dict[str, Any]],
    visible_rows: list[dict[str, Any]],
    *,
    scoped_member_ids_by_row_key: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Return shallow copies of selected rows narrowed to scoped source members when active."""
    known = {row["id"]: row for row in visible_rows}
    if not selected_rows:
        raise ValueError("请先在文献列表左侧勾选要处理的论文。")
    scoped_map = scoped_member_ids_by_row_key or {}
    resolved: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in selected_rows:
        paper_id = row.get("id")
        if paper_id not in known:
            raise ValueError("表格选择已过期，请刷新文献列表后重新勾选。")
        if paper_id in seen_ids:
            continue
        seen_ids.add(paper_id)
        grp = known[paper_id]
        server_members = [str(m) for m in grp.get("member_ids", [paper_id])]
        row_key = _group_row_key(grp)
        scoped = scoped_map.get(row_key)
        if scoped is not None:
            allowed = set(server_members)
            chosen = [str(m) for m in scoped if str(m) in allowed]
            if not chosen:
                continue
            narrowed = dict(row)
            narrowed["member_ids"] = chosen
            if str(narrowed.get("id")) not in chosen:
                narrowed["id"] = chosen[0]
            narrowed["is_catalog_group"] = len(chosen) > 1
            resolved.append(narrowed)
        else:
            narrowed = dict(row)
            narrowed["member_ids"] = server_members
            resolved.append(narrowed)
    if not resolved:
        raise ValueError("当前勾选范围没有可处理的文献来源，请重新勾选。")
    return resolved


def prune_scoped_selection_for_keys(
    scoped_member_ids_by_row_key: dict[str, list[str]] | None,
    row_keys_to_clear: list[str] | set[str],
) -> dict[str, list[str]]:
    """Remove narrowed source scopes only for the given row keys, keeping other pages intact."""
    if not scoped_member_ids_by_row_key:
        return {}
    clear_set = {str(k) for k in row_keys_to_clear}
    return {
        rk: list(mids)
        for rk, mids in scoped_member_ids_by_row_key.items()
        if str(rk) not in clear_set
    }


def marked_library_ids(
    selected_rows: list[dict], visible_rows: list[dict]
) -> list[str]:
    """Expand only server-held matching member IDs, never client-supplied IDs."""
    return resolve_selected_member_ids(selected_rows, visible_rows)


def _source_code(row: dict[str, Any]) -> str:
    integrity = row.get("integrity")
    if integrity == "missing":
        return "missing"
    if integrity == "hash_mismatch":
        return "hash_mismatch"
    if integrity == "verified":
        if row.get("identity_basis") == "acquisition_verified":
            return "VERIFIED"
        return row.get("identity_basis") or "local_declared"
    return "UNKNOWN"


def _pill_payload(
    dimension: str,
    code: str,
    custom_text: str | None = None,
    *,
    extra_tooltip: str | None = None,
) -> dict[str, str]:
    spec = status_spec(dimension, code)  # type: ignore[arg-type]
    tooltip = f"[{spec.dimension}:{spec.code}] {spec.explanation}"
    if extra_tooltip:
        tooltip = f"{tooltip}（{extra_tooltip}）"
    return {
        "text": f"{spec.dimension_label} · {custom_text}"
        if custom_text
        else spec.badge_text,
        "tone": spec.tone,
        "tooltip": tooltip,
    }


_SI_FAILED_CODES = {
    "FAILED",
    "BROWSER_UNAVAILABLE",
    "RUNNER_ERROR",
    "ACCESS_DENIED",
    "ACCESS_BLOCKED",
    "NETWORK_ERROR",
    "REQUEST_ERROR",
    "SERVICE_ERROR",
    "RATE_LIMITED",
    "REDIRECT_ERROR",
    "UNSAFE_URL",
    "ENTITLEMENT_REQUIRED",
    "INVALID_PDF",
    "SUPPLEMENT_PAGE_FAILED",
    "INTERACTION_REQUIRED",
    "SKIPPED_TOO_LARGE",
}


def _norm_doi(value: Any) -> str:
    text = str(value or "").strip().casefold()
    if text.startswith("https://doi.org/"):
        text = text[len("https://doi.org/") :]
    elif text.startswith("http://doi.org/"):
        text = text[len("http://doi.org/") :]
    elif text.startswith("doi:"):
        text = text[4:]
    return text.strip()


def _safe_jobs_list(ctx: Any) -> list[dict[str, Any]]:
    jobs_svc = getattr(ctx, "jobs", None)
    if jobs_svc is None or not callable(getattr(jobs_svc, "list", None)):
        return []
    try:
        raw = jobs_svc.list()
        return [j for j in raw if isinstance(j, dict)] if isinstance(raw, list) else []
    except Exception:
        return []


def _inspect_si_inventory_for_variants(
    variants: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Load on-disk .si-inventory.json for variants and report disk status."""
    saw_invalid = False
    saw_missing = False
    for v in variants:
        if v.get("si_inventory_status") == "INVALID_INVENTORY":
            saw_invalid = True
        raw_pdf = v.get("pdf_path") or v.get("path")
        if not raw_pdf:
            continue
        try:
            pdf_path = Path(str(raw_pdf))
            si_dir = pdf_path.parent / "SI"
            if si_dir.is_symlink() or (
                hasattr(si_dir, "is_junction") and si_dir.is_junction()
            ):
                saw_invalid = True
                continue
            cand = find_json_path(si_dir / f"{pdf_path.stem}.si-inventory.json")
            has_entry = (
                cand.exists()
                or cand.is_symlink()
                or (hasattr(cand, "is_junction") and cand.is_junction())
            )
            if not has_entry:
                saw_missing = True
                continue
            if cand.is_symlink() or not cand.is_file():
                saw_invalid = True
                continue
            resolved_cand = cand.resolve()
            if not resolved_cand.is_relative_to(pdf_path.parent.resolve()):
                saw_invalid = True
                continue
            payload = json.loads(resolved_cand.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload:
                return payload, "PRESENT"
            saw_invalid = True
        except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            saw_invalid = True
            continue
    if saw_invalid:
        return None, "INVALID_INVENTORY"
    if saw_missing:
        return None, "MISSING"
    return None, "UNAVAILABLE"


def _load_si_inventory_for_variants(
    variants: list[dict[str, Any]],
) -> dict[str, Any] | None:
    payload, _status = _inspect_si_inventory_for_variants(variants)
    return payload


def _match_job_for_paper(
    variants: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not jobs:
        return None
    paper_ids = {str(v["id"]) for v in variants if v.get("id")}
    pdf_paths = {
        str(v.get("pdf_path") or v.get("path"))
        for v in variants
        if v.get("pdf_path") or v.get("path")
    }
    dois = {_norm_doi(v.get("doi")) for v in variants if _norm_doi(v.get("doi"))}
    titles = {
        str(v.get("title_original") or v.get("title") or "").strip().casefold()
        for v in variants
        if str(v.get("title_original") or v.get("title") or "").strip()
    }

    def _matches_item(entry: dict[str, Any]) -> bool:
        if entry.get("paper_id") and str(entry["paper_id"]) in paper_ids:
            return True
        doc = entry.get("document") if isinstance(entry.get("document"), dict) else {}
        for pkey in (
            entry.get("new_path"),
            entry.get("pdf"),
            doc.get("pdf"),
            entry.get("path"),
        ):
            if pkey and str(pkey) in pdf_paths:
                return True
        req = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        src = entry.get("source") if isinstance(entry.get("source"), dict) else {}
        for dval in (req.get("doi"), entry.get("doi"), src.get("doi")):
            nd = _norm_doi(dval)
            if nd and nd in dois:
                return True
        if not dois:
            for tval in (
                req.get("title"),
                entry.get("title_original"),
                entry.get("title"),
            ):
                nt = str(tval or "").strip().casefold()
                if nt and nt in titles:
                    return True
        return False

    def _matches_req(req: Any) -> bool:
        if not isinstance(req, dict):
            return False
        nd = _norm_doi(req.get("doi"))
        if nd and nd in dois:
            return True
        if not dois:
            nt = str(req.get("title") or "").strip().casefold()
            if nt and nt in titles:
                return True
        return False

    relevant = [
        j
        for j in jobs
        if isinstance(j, dict)
        and j.get("kind") in {"acquisition", "acquire", "si_acquisition"}
    ]
    if not relevant:
        return None
    if any(j.get("updated_at") or j.get("created_at") for j in relevant):
        relevant = sorted(
            relevant,
            key=lambda j: str(j.get("updated_at") or j.get("created_at") or ""),
            reverse=True,
        )
    relevant = sorted(
        relevant,
        key=lambda j: 0 if j.get("status") not in TERMINAL else 1,
    )

    for job in relevant:
        is_si_job = job.get("kind") == "si_acquisition"
        params = (
            job.get("parameters") if isinstance(job.get("parameters"), dict) else {}
        )
        include_si = True if is_si_job else bool(params.get("include_si", False))
        job_status = str(job.get("status") or "")

        matched_item: dict[str, Any] | None = None
        result = job.get("result") if isinstance(job.get("result"), dict) else {}
        raw_res_items = result.get("items")
        for it in raw_res_items if isinstance(raw_res_items, list) else []:
            if not isinstance(it, dict):
                continue
            cand = (
                {**it, **(it.get("result") or {})}
                if is_si_job and isinstance(it.get("result"), dict)
                else it
            )
            if _matches_item(cand):
                matched_item = cand
                break
        if matched_item is None:
            raw_recs = job.get("records")
            for rec in reversed(raw_recs) if isinstance(raw_recs, list) else []:
                if not isinstance(rec, dict):
                    continue
                cand = (
                    {**rec, **(rec.get("result") or {})}
                    if is_si_job and isinstance(rec.get("result"), dict)
                    else rec
                )
                if _matches_item(cand):
                    matched_item = cand
                    break

        interaction_matched = False
        interaction = job.get("interaction")
        if isinstance(interaction, dict):
            inter_paper = (
                interaction.get("paper")
                if isinstance(interaction.get("paper"), dict)
                else {}
            )
            interaction_matched = _matches_item(
                {**interaction, "request": inter_paper}
            ) or _matches_req(inter_paper)

        raw_reqs = params.get("requests") or job.get("items")
        req_matched = any(
            _matches_req(r) for r in (raw_reqs if isinstance(raw_reqs, list) else [])
        )

        if matched_item is None and not req_matched and not interaction_matched:
            continue

        item_si_status = ""
        item_inventory: dict[str, Any] | None = None
        if matched_item is not None:
            if is_si_job:
                item_si_status = str(matched_item.get("status") or "")
                if isinstance(matched_item.get("inventory"), dict):
                    item_inventory = matched_item["inventory"]
            else:
                supp = (
                    matched_item.get("supplements")
                    if isinstance(matched_item.get("supplements"), dict)
                    else {}
                )
                item_si_status = str(
                    matched_item.get("si_status") or supp.get("status") or ""
                )
                if isinstance(supp.get("inventory"), dict):
                    item_inventory = supp["inventory"]
                elif isinstance(matched_item.get("inventory"), dict):
                    item_inventory = matched_item["inventory"]

        if not include_si and (not item_si_status or item_si_status == "NOT_REQUESTED"):
            continue

        live_si_state = None
        if job_status not in TERMINAL and item_si_status not in {
            "COMPLETED",
            "SI_NOT_FOUND",
            "SKIPPED",
        }:
            if job_status == "INTERACTION_REQUIRED" and (
                interaction_matched
                or is_si_job
                or item_si_status == "INTERACTION_REQUIRED"
            ):
                live_si_state = "INTERACTION_REQUIRED"
            elif job_status in {"PAUSED", "PAUSE_REQUESTED"}:
                live_si_state = "PAUSED"
            elif job_status == "CANCEL_REQUESTED":
                live_si_state = "CANCEL_REQUESTED"
            elif job_status == "RUNNING":
                live_si_state = "RUNNING"
            elif job_status == "QUEUED":
                live_si_state = "QUEUED"

        return {
            "job_id": job.get("id"),
            "job_status": job_status,
            "include_si": include_si,
            "is_si_job": is_si_job,
            "item_si_status": item_si_status,
            "item_inventory": item_inventory,
            "live_si_state": live_si_state,
        }
    return None


def _all_deliveries_verified(inventory: dict, attachments: list[dict]) -> bool:
    """A verified subset must not hide an unregistered or missing file."""
    identities = {
        (a["role"], a["sha256"])
        for a in attachments
        if a.get("integrity_status") == "VERIFIED"
        and a.get("source_status") == "PRESENT"
        and a.get("valid") is True
        and a.get("exists") is True
        and isinstance(a.get("role"), str)
        and isinstance(a.get("sha256"), str)
        and a.get("sha256")
    }
    for entry in inventory["entries"]:
        delivery = entry["delivery"]
        if delivery["status"] in {"SAVED", "REUSED"}:
            role = entry.get("role")
            digest = delivery.get("sha256")
            if (
                not isinstance(role, str)
                or not isinstance(digest, str)
                or (role, digest) not in identities
            ):
                return False
    return bool(identities)


def reconcile_paper_si_status(
    row: dict[str, Any],
    *,
    jobs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reconcile per-paper SI state from (a) local files, (b) .si-inventory.json, and (c) job receipts."""
    raw_variants = row.get("matched_variants") or row.get("variants") or [row]
    variants = (
        [v for v in raw_variants if isinstance(v, dict)]
        if isinstance(raw_variants, list)
        else [row]
    ) or [row]
    if any("si_count" in v for v in variants):
        si_total = sum(
            v["si_count"]
            if type(v.get("si_count")) is int and v["si_count"] >= 0
            else 0
            for v in variants
        )
    else:
        raw_attachments = row.get("attachments")
        attachments = raw_attachments if isinstance(raw_attachments, list) else []
        si_total = sum(
            1
            for a in attachments
            if isinstance(a, dict) and a.get("role", "SUPPLEMENT") == "SUPPLEMENT"
        )

    variant_attachments: list[dict[str, Any]] = []
    for v in variants:
        raw_v_atts = v.get("attachments")
        if isinstance(raw_v_atts, list):
            variant_attachments.extend(a for a in raw_v_atts if isinstance(a, dict))
    if not variant_attachments and isinstance(row.get("attachments"), list):
        variant_attachments = [a for a in row["attachments"] if isinstance(a, dict)]

    disk_inventory, disk_inv_status = _inspect_si_inventory_for_variants(variants)
    job_info = _match_job_for_paper(variants, jobs or [])
    has_real_attachments = any(
        a.get("role", "SUPPLEMENT") == "SUPPLEMENT" for a in variant_attachments
    )
    missing_disk_inventory = (
        disk_inv_status == "MISSING"
        and si_total > 0
        and (has_real_attachments or job_info is not None)
    )
    disk_inventory_invalid = disk_inv_status == "INVALID_INVENTORY"
    if disk_inventory_invalid or missing_disk_inventory:
        raw_inventory = None
    else:
        raw_inventory = disk_inventory or (
            job_info.get("item_inventory") if job_info else None
        )
    inv_valid = False
    if isinstance(raw_inventory, dict) and raw_inventory:
        validated_inv, _ = validate_inventory_payload(raw_inventory)
        inv_valid = validated_inv is not None
        inv_summary = summarize_si_inventory(raw_inventory)
    else:
        inv_summary = None
    completeness_notice = (
        inv_summary["completeness_notice"]
        if inv_summary and inv_summary["completeness_spec"].code != "CONFIRMED"
        else None
    )
    if inv_summary and not inv_valid and inv_summary.get("validation_notice"):
        completeness_notice = str(inv_summary["validation_notice"])

    def _safe_entries(inv_obj: Any) -> list[dict[str, Any]]:
        if not isinstance(inv_obj, dict):
            return []
        raw_entries = inv_obj.get("entries")
        if not isinstance(raw_entries, list):
            return []
        return [e for e in raw_entries if isinstance(e, dict)]

    def _entry_delivery_status(entry: dict[str, Any]) -> Any:
        deliv = entry.get("delivery")
        return deliv.get("status") if isinstance(deliv, dict) else None

    live_state = job_info.get("live_si_state") if job_info else None
    degraded_attachments: list[dict[str, Any]] = []
    for v in variants:
        raw_atts = v.get("attachments")
        if not isinstance(raw_atts, list):
            continue
        for att in raw_atts:
            if not isinstance(att, dict):
                continue
            src_st = att.get("source_status")
            int_st = att.get("integrity_status")
            if (
                att.get("exists") is False
                or att.get("valid") is False
                or (src_st is not None and src_st != "PRESENT")
                or (int_st is not None and int_st != "VERIFIED")
            ):
                degraded_attachments.append(att)

    has_attachment_degradation = bool(degraded_attachments) or any(
        v.get("si_integrity_status") not in (None, "VERIFIED") for v in variants
    )
    has_conflict = bool(inv_summary and int(inv_summary.get("conflict_count") or 0) > 0)

    if live_state in {
        "INTERACTION_REQUIRED",
        "PAUSED",
        "CANCEL_REQUESTED",
        "RUNNING",
        "QUEUED",
    } and (si_total == 0 or live_state in {"INTERACTION_REQUIRED", "PAUSED"}):
        code = live_state
        custom_map = {
            "INTERACTION_REQUIRED": "待人工验证",
            "PAUSED": "已暂停",
            "CANCEL_REQUESTED": "等待安全取消",
            "RUNNING": "获取中",
            "QUEUED": "待调度",
        }
        custom_label = custom_map[code]
    elif has_attachment_degradation or has_conflict or disk_inventory_invalid:
        code = "NEEDS_REVIEW"
        if has_conflict and not degraded_attachments and not disk_inventory_invalid:
            custom_label = "存在冲突需核对"
        elif disk_inventory_invalid and not degraded_attachments and not has_conflict:
            custom_label = "清单损坏需核对"
        else:
            custom_label = "证据异常需核对"
        reasons: list[str] = []
        if any(
            a.get("exists") is False or a.get("integrity_status") == "MISSING_FILE"
            for a in degraded_attachments
        ):
            reasons.append("部分 SI 附件文件在磁盘上缺失")
        if any(
            a.get("integrity_status") in {"CORRUPT_FILE", "FILE_CONFLICT"}
            for a in degraded_attachments
        ):
            reasons.append("部分 SI 附件内容已变化或损坏")
        if any(
            (a.get("source_status") is not None and a.get("source_status") != "PRESENT")
            or a.get("integrity_status")
            in {"MISSING_RECEIPT", "INVALID_RECEIPT", "UNSAFE_PATH"}
            for a in degraded_attachments
        ):
            reasons.append("SI 附件来源回执缺失、损坏或路径不安全")
        if any(
            a.get("integrity_status") in {"INVENTORY_MISMATCH", "LIBRARY_CONFLICT"}
            for a in degraded_attachments
        ):
            reasons.append("SI 批次清单或文库索引归属存在冲突")
        if disk_inventory_invalid:
            reasons.append("磁盘 SI 批次清单（.si-inventory.json）损坏或格式无效")
        if has_conflict:
            reasons.append("存在文件内容冲突（FILE_CONFLICT）")
        detail_msg = (
            "、".join(dict.fromkeys(reasons)) or "SI 附件文件或来源回执核验未通过"
        )
        completeness_notice = f"{detail_msg}；正文与 SI 独立核对，请点击“核对 / 补取 SI（仅 SI）”或检查磁盘原件。"
    elif si_total > 0:
        if missing_disk_inventory:
            code = "SI_INCOMPLETE"
            custom_label = "清单缺失 / 待核对"
            completeness_notice = (
                "磁盘 SI 批次清单（.si-inventory.json）缺失，无法核对交付与发现完整性；"
                "请点击“核对 / 补取 SI（仅 SI）”重建或核查清单。"
            )
        else:
            has_unresolved = False
            has_entry_issue = False
            if inv_summary is not None:
                entries = _safe_entries(raw_inventory)
                has_entry_issue = any(
                    _entry_delivery_status(e)
                    in {
                        "FAILED",
                        "INTERACTION_REQUIRED",
                        "SKIPPED_TOO_LARGE",
                        "NOT_ATTEMPTED",
                        "UNHANDLED_ATTACHMENT",
                    }
                    for e in entries
                )
                has_unresolved = (
                    not inv_valid
                    or inv_summary["delivery_spec"].code == "PARTIAL"
                    or inv_summary["discovery_spec"].code
                    in {"INCOMPLETE", "DISCOVERY_INCOMPLETE"}
                    or bool(inv_summary.get("discovery_incomplete"))
                    or bool(inv_summary["incomplete_errors"])
                    or inv_summary["skipped_too_large_count"] > 0
                    or any(
                        m["status_spec"].code == "MISMATCH"
                        for m in inv_summary["manifest_rows"]
                    )
                    or has_entry_issue
                )
            elif job_info and job_info.get("item_si_status") in {
                "PARTIAL",
                "FAILED",
                "SKIPPED_TOO_LARGE",
                "INTERACTION_REQUIRED",
            }:
                has_unresolved = True

            if (
                inv_valid
                and inv_summary is not None
                and disk_inventory
                and only_discovery_pending(disk_inventory)
                and not has_entry_issue
                and not inv_summary["skipped_too_large_count"]
                and not any(
                    m["status_spec"].code == "MISMATCH"
                    for m in inv_summary["manifest_rows"]
                )
                and _all_deliveries_verified(disk_inventory, variant_attachments)
            ):
                code = "MAIN_LINKED"
                custom_label = f"已交付 {si_total} 份，来源未核完"
                completeness_notice = "已核验所选附件。部分来源未核完，可按需继续查找。"
            elif has_unresolved:
                code = "PARTIAL"
                custom_label = f"部分交付 ({si_total} 份)"
            else:
                code = "MAIN_LINKED"
                custom_label = f"已交付 {si_total} 份"
            if completeness_notice is None:
                completeness_notice = (
                    "已交付本地 SI 文件；仍不保证已穷尽整篇论文全部潜在补充材料。"
                )
    elif inv_summary is not None:
        entries = _safe_entries(raw_inventory)
        has_failed_entry = any(
            _entry_delivery_status(e)
            in {"FAILED", "INTERACTION_REQUIRED", "UNHANDLED_ATTACHMENT"}
            for e in entries
        )
        discovery_incomplete = (
            inv_summary["discovery_spec"].code in {"INCOMPLETE", "DISCOVERY_INCOMPLETE"}
            or bool(inv_summary.get("discovery_incomplete"))
            or bool(inv_summary["incomplete_errors"])
        )
        job_failed = bool(
            job_info
            and (
                job_info.get("item_si_status") in _SI_FAILED_CODES
                or job_info.get("item_si_status") == "PARTIAL"
            )
        )
        if not inv_valid:
            code = "NEEDS_REVIEW"
            custom_label = "清单损坏需核对"
        elif (
            has_failed_entry
            or discovery_incomplete
            or job_failed
            or inv_summary["skipped_too_large_count"] > 0
        ):
            code = "FAILED"
            custom_label = "获取失败"
        elif inv_summary["discovery_spec"].code == "CHECKED" or inv_summary.get(
            "discovery_complete"
        ):
            code = "SI_NOT_FOUND"
            custom_label = "已查路线未见"
            if completeness_notice is None:
                completeness_notice = inv_summary["completeness_notice"]
        else:
            code = "NOT_REQUESTED"
            custom_label = "未请求"
    elif job_info is not None:
        item_st = job_info.get("item_si_status") or ""
        job_st = job_info.get("job_status") or ""
        if item_st == "SI_NOT_FOUND":
            code = "SI_NOT_FOUND"
            custom_label = "已查路线未见"
            completeness_notice = (
                "仅表示已核对适用路线未发现可交付 SI，不代表整篇论文绝对无 SI。"
            )
        elif (
            item_st in _SI_FAILED_CODES
            or item_st == "PARTIAL"
            or (job_st in {"FAILED", "INTERRUPTED"} and job_info.get("include_si"))
        ):
            code = "FAILED"
            custom_label = "获取失败"
        elif item_st in {"NOT_ATTEMPTED", "SKIPPED"} and job_info.get("include_si"):
            code = "NOT_ATTEMPTED"
            custom_label = "尚未尝试"
        else:
            code = "NOT_REQUESTED"
            custom_label = "未请求"
    else:
        code = "NOT_REQUESTED"
        custom_label = "未请求"

    spec = status_spec("supplement", code)
    badge = _pill_payload(
        "supplement",
        code,
        custom_text=custom_label,
        extra_tooltip=completeness_notice,
    )
    return {
        "code": code,
        "spec": spec,
        "custom_label": custom_label,
        "badge": badge,
        "si_total": si_total,
        "raw_inventory": raw_inventory,
        "inventory_summary": inv_summary,
        "completeness_notice": completeness_notice,
    }


def library_table_row(
    row: dict[str, Any],
    title: str,
    *,
    jobs: list[dict[str, Any]] | None = None,
    si_reconciled: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Project a catalog group or source row into a compact AG Grid row dict."""
    variants = row.get("matched_variants", [row])
    count = len(variants)
    si_total = sum(int(v.get("si_count") or 0) for v in variants)
    src_code = _source_code(row)
    reconciled = (
        si_reconciled
        if si_reconciled is not None
        else reconcile_paper_si_status(row, jobs=jobs)
    )
    parse_code = row.get("parse_status") or "UNPARSED"
    parse_display_code = (
        "PARSED_REVIEW"
        if parse_code == "PARSED" and row.get("parse_manual_review_required")
        else parse_code
    )

    result = {
        **row,
        "_view_row_key": _group_row_key(row),
        "title": title,
        "source_badge": _pill_payload("source", src_code),
        "si_badge": reconciled["badge"],
        "si_status_code": reconciled["code"],
        "si_completeness_notice": reconciled["completeness_notice"],
        "parse_badge": _pill_payload("parse", parse_display_code),
        "year": str(row.get("year") or "").strip() or "—",
        "title_original": display_scientific_text(
            row.get("title_original") or row.get("title") or ""
        ),
        "title_zh": display_scientific_text(row.get("title_zh") or ""),
        "journal": display_scientific_text(row.get("journal") or ""),
        "path": row["pdf_path"],
        "tags": ", ".join(row.get("tags", [])),
        "authors": "; ".join(str(a) for a in row.get("authors", [])),
        "collections": ", ".join(row.get("collections", [])),
        "parse_status": status_spec("parse", parse_display_code).label,
        "integrity": status_spec("source", row.get("integrity") or "UNKNOWN").label,
        "identity_basis": value_label(row.get("identity_basis")),
        "ocr_status": {
            "NOT_REQUESTED": "未启用",
            "CONFIGURED": "已配置，需核对",
            "USED": "实际使用",
            "UNKNOWN": "未记录",
        }.get(row.get("ocr_status", "UNKNOWN"), "未记录"),
        "research_tasks": "；".join(
            f"{item.get('task_id') or item.get('job_id', '')}（{value_label(item.get('status'))}）"
            if isinstance(item, dict)
            else str(item)
            for item in row.get("research_tasks", [])
        ),
    }
    if row.get("is_catalog_group"):
        total = row["all_source_count"]
        result["title"] += f"\n〔{total} 条来源；本筛选 {count} 条〕"
    if count > 1:
        result["path"] = "\n".join(v["pdf_path"] for v in variants)
        result["filename"] = "\n".join(Path(v["pdf_path"]).name for v in variants)
        result["si_count"] = si_total
        result["parse_status"] = " · ".join(
            f"{status_spec('parse', status or 'UNPARSED').label} {number}"
            for status, number in Counter(
                v.get("parse_status") for v in variants
            ).items()
        )
        for field, label in (
            ("folder", "分类目录"),
            ("tags", "标签"),
            ("collections", "集合"),
            ("ocr_status", "OCR 状态"),
            ("reading_status", "阅读状态"),
        ):
            if field in row.get("mixed_fields", []):
                result[field] = f"各来源{label}不同，双击查看"
    for key in ("variants", "matched_variants", "metadata_conflicts"):
        result.pop(key, None)
    return result


def build_library_columns(
    visible: list[str], *, wrap: bool = True
) -> list[dict[str, Any]]:
    columns: list[dict[str, Any]] = [
        {
            "colId": SELECTION_COLUMN,
            "headerName": "",
            "pinned": "left",
            "checkboxSelection": True,
            "headerCheckboxSelection": True,
            "headerCheckboxSelectionCurrentPageOnly": True,
            "lockVisible": True,
            "lockPosition": "left",
            "suppressMovable": True,
            "width": 46,
            "minWidth": 46,
            "maxWidth": 46,
            "resizable": False,
            "sortable": False,
        }
    ]
    order = {key: n for n, key in enumerate(visible)}
    badge_renderer = status_pill_cell_renderer()
    title_renderer = title_cell_renderer()
    data = []
    for key, label in COLUMNS.items():
        width = (
            300
            if key == "title"
            else 110
            if key == "source_badge"
            else 124
            if key == "si_badge"
            else 124
            if key == "parse_badge"
            else 86
            if key == "year"
            else 128
            if key == "journal"
            else 190
            if key.startswith("title")
            else 130
        )
        min_width = (
            230
            if key == "title"
            else 96
            if key == "source_badge"
            else 96
            if key == "si_badge"
            else 112
            if key == "parse_badge"
            else 76
            if key == "year"
            else 104
            if key == "journal"
            else 96
        )
        col: dict[str, Any] = {
            "field": key,
            "headerName": label,
            "hide": key not in visible,
            "sortable": key not in BADGE_COLUMNS,
            "resizable": True,
            "minWidth": min_width,
            "width": width,
        }
        if key in {"title", "title_original", "title_zh"}:
            col["wrapText"] = wrap
            col["autoHeight"] = wrap
        if key == "title":
            col[":cellRenderer"] = title_renderer
            col["flex"] = 2
        if key == "year":
            col["cellDataType"] = "text"
        if key == "journal":
            col["flex"] = 1
        if key == "tags":
            col["flex"] = 1
        if key in BADGE_COLUMNS:
            col[":cellRenderer"] = badge_renderer
        data.append(col)
    data.sort(key=lambda c: order.get(c["field"], len(order)))
    return [*columns, *data]


class LibraryPresenter:
    """Pure Python controller for /library filtering, grouping, views, and URL sync."""

    def __init__(self, ctx):
        self.ctx = ctx

    @staticmethod
    def parse_query_params(query_params) -> dict[str, Any]:
        get = query_params.get if hasattr(query_params, "get") else {}.get
        getlist = (
            query_params.getlist
            if hasattr(query_params, "getlist")
            else lambda k: [query_params[k]] if k in query_params else []
        )
        raw_tags: list[str] = []
        for entry in getlist("tag"):
            raw_tags.extend(t.strip() for t in str(entry).split(",") if t.strip())
        parsed_raw = get("parsed") or None
        untranslated_raw = str(get("untranslated") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        source_view_raw = str(get("source_view") or "").lower() in {"1", "true", "yes"}
        return {
            "query": str(get("q") or ""),
            "folder": str(get("folder") or "") or None,
            "tags": list(dict.fromkeys(raw_tags)),
            "tag_mode": "OR" if str(get("tag_mode") or "").upper() == "OR" else "AND",
            "collection": str(get("collection") or "") or None,
            "parsed": parsed_raw,
            "untranslated": untranslated_raw,
            "view": str(get("view") or "") or None,
            "source_view": source_view_raw,
            "paper": str(get("paper") or "").strip() or None,
        }

    @staticmethod
    def serialize_query_params(
        filters: dict[str, Any],
        *,
        view: str | None = None,
        source_view: bool = False,
        paper: str | None = None,
    ) -> str:
        params: list[tuple[str, str]] = []
        if filters.get("query"):
            params.append(("q", filters["query"]))
        if filters.get("folder"):
            params.append(("folder", filters["folder"]))
        for tag in filters.get("tags") or ():
            params.append(("tag", tag))
        if filters.get("tags") and filters.get("tag_mode") == "OR":
            params.append(("tag_mode", "OR"))
        if filters.get("collection"):
            params.append(("collection", filters["collection"]))
        if filters.get("parsed"):
            params.append(("parsed", str(filters["parsed"])))
        if filters.get("untranslated"):
            params.append(("untranslated", "1"))
        if view:
            params.append(("view", view))
        if source_view:
            params.append(("source_view", "1"))
        paper_val = paper if paper is not None else filters.get("paper")
        if paper_val:
            params.append(("paper", str(paper_val)))
        return ("?" + urlencode(params)) if params else ""

    @staticmethod
    def untranslated_candidates(
        visible_groups: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute the exact missing-Chinese-title candidate set in current filter scope.

        Uses the shared ``needs_chinese_title`` predicate so the topbar counter,
        cross-page row selection, and batch translation submission stay identical.
        """
        candidate_groups: list[dict[str, Any]] = []
        candidate_row_keys: list[str] = []
        candidate_member_ids: list[str] = []
        member_ids_by_row_key: dict[str, list[str]] = {}
        seen_members: set[str] = set()
        for grp in visible_groups:
            variants = grp.get("matched_variants") or [grp]
            needing = [v for v in variants if needs_chinese_title(v)]
            if not needing:
                continue
            row_key = _group_row_key(grp)
            candidate_groups.append(grp)
            candidate_row_keys.append(row_key)
            row_members: list[str] = []
            for v in needing:
                pid = str(v["id"])
                if pid not in row_members:
                    row_members.append(pid)
                if pid not in seen_members:
                    seen_members.add(pid)
                    candidate_member_ids.append(pid)
            member_ids_by_row_key[row_key] = row_members
        return {
            "paper_count": len(candidate_groups),
            "source_count": len(candidate_member_ids),
            "groups": candidate_groups,
            "row_keys": candidate_row_keys,
            "member_ids": candidate_member_ids,
            "member_ids_by_row_key": member_ids_by_row_key,
        }

    @staticmethod
    def locate_paper_in_result(paper_id: str, result: dict[str, Any]) -> dict[str, Any]:
        """Locate a target paper_id inside current-filter matches vs full library.

        Distinguishes a source that actually matched the active filter
        (``member_ids``) from a sibling source filtered out while its merged
        catalog group remains visible via another member (``all_member_ids``).
        """
        target = str(paper_id or "").strip()
        if not target:
            return {
                "found": False,
                "in_current_filter": False,
                "same_group_visible": False,
                "paper_id": "",
            }
        visible_groups = result.get("visible_groups") or []
        grid_rows = result.get("grid_rows") or []
        # Pass 1: actual current-filter matches (member_ids only)
        for idx, grp in enumerate(visible_groups):
            matched_members = {
                str(m) for m in (grp.get("member_ids") or (grp.get("id"),))
            }
            if target in matched_members:
                row_key = (
                    grid_rows[idx]["_view_row_key"] if idx < len(grid_rows) else None
                )
                return {
                    "found": True,
                    "in_current_filter": True,
                    "same_group_visible": True,
                    "group_index": idx,
                    "row_key": row_key,
                    "paper_id": target,
                    "group_id": str(grp.get("id") or target),
                }
        # Pass 2: target was filtered out, though a merged sibling is visible
        for idx, grp in enumerate(visible_groups):
            all_members = {str(m) for m in (grp.get("all_member_ids") or ())}
            if target in all_members:
                row_key = (
                    grid_rows[idx]["_view_row_key"] if idx < len(grid_rows) else None
                )
                return {
                    "found": True,
                    "in_current_filter": False,
                    "same_group_visible": True,
                    "group_index": idx,
                    "row_key": row_key,
                    "paper_id": target,
                    "group_id": str(grp.get("id") or target),
                }
        all_rows = result.get("all_rows") or []
        if any(str(r.get("id") or "") == target for r in all_rows):
            return {
                "found": True,
                "in_current_filter": False,
                "same_group_visible": False,
                "paper_id": target,
            }
        return {
            "found": False,
            "in_current_filter": False,
            "same_group_visible": False,
            "paper_id": target,
        }

    @staticmethod
    def build_scan_kwargs(filters: dict[str, Any]) -> dict[str, Any]:
        parsed_val = filters.get("parsed")
        if parsed_val == "ANY_PARSED":
            parsed_arg: bool | str | None = True
        elif parsed_val == "NOT_PARSED":
            parsed_arg = False
        else:
            parsed_arg = parsed_val or None
        return {
            "query": (filters.get("query") or "").strip() or None,
            "folder": filters.get("folder") or None,
            "tags": tuple(filters.get("tags") or ()),
            "tag_mode": filters.get("tag_mode") or "AND",
            "parsed": parsed_arg,
            "untranslated": bool(filters.get("untranslated")),
            "collection": filters.get("collection") or None,
        }

    def filter_tree(self, all_rows: list[dict[str, Any]]) -> dict[str, Any]:
        folder_counts = Counter(row.get("folder") or "" for row in all_rows)
        nodes: dict[str, dict[str, Any]] = {}
        for folder, count in folder_counts.items():
            parts = [
                part.strip()
                for part in str(folder or "").replace("\\", "/").split("/")
                if part.strip()
            ]
            if not parts:
                root = nodes.setdefault(
                    "",
                    {"name": "文库根目录", "value": "", "count": 0, "children": []},
                )
                root["count"] += count
                continue
            for depth, _name in enumerate(parts):
                value = "/".join(parts[: depth + 1])
                node = nodes.setdefault(
                    value,
                    {"name": parts[depth], "value": value, "count": 0, "children": []},
                )
                node["count"] += count
        folders = []
        for value, node in sorted(nodes.items(), key=lambda item: item[0].casefold()):
            if "/" in value:
                nodes[value.rsplit("/", 1)[0]]["children"].append(node)
            else:
                folders.append(node)
        collections_map = self.ctx.library.collections()
        collections = [
            {"name": name, "count": len(ids)}
            for name, ids in sorted(
                collections_map.items(), key=lambda kv: kv[0].casefold()
            )
        ]
        tag_groups = [
            {"name": name, "tags": list(tags)}
            for name, tags in sorted(
                self.ctx.library.tag_groups().items(), key=lambda kv: kv[0].casefold()
            )
        ]
        saved_filters = [
            {"name": name, "rules": rules}
            for name, rules in sorted(
                self.ctx.library.filters().items(), key=lambda kv: kv[0].casefold()
            )
        ]
        all_tags = sorted(
            {tag for row in all_rows for tag in row.get("tags", [])},
            key=str.casefold,
        )
        return {
            "all_count": len(all_rows),
            "folders": folders,
            "collections": collections,
            "tag_groups": tag_groups,
            "saved_filters": saved_filters,
            "all_tags": all_tags,
        }

    def query(
        self,
        filters: dict[str, Any],
        *,
        source_view: bool = False,
        view_name: str | None = None,
    ) -> dict[str, Any]:
        scan_kwargs = self.build_scan_kwargs(filters)
        all_scan = self.ctx.library.scan()
        all_rows = all_scan["items"]
        has_filters = any(
            [
                scan_kwargs["query"],
                scan_kwargs["folder"],
                scan_kwargs["tags"],
                scan_kwargs["parsed"] is not None,
                scan_kwargs["untranslated"],
                scan_kwargs["collection"],
            ]
        )
        matched_scan = self.ctx.library.scan(**scan_kwargs) if has_filters else all_scan
        matched_rows = matched_scan["items"]
        matched_ids = [row["id"] for row in matched_rows]

        views = self.ctx.library.views()
        active_view_name = (
            view_name or self.ctx.settings.get("active_view") or "默认视图"
        )
        view_cfg = views.get(active_view_name) or {
            "columns": list(DEFAULT_VISIBLE_COLUMNS),
            "wrap": True,
            "title_mode": self.ctx.settings.get("title_mode", "bilingual"),
        }
        default_title_mode = self.ctx.settings.get("title_mode", "bilingual")

        if source_view:
            visible_groups = [
                {**row, "member_ids": [row["id"]], "matched_variants": [row]}
                for row in matched_rows
            ]
        else:
            visible_groups = catalog_groups(all_rows, matching_ids=matched_ids)

        jobs = _safe_jobs_list(self.ctx)
        grid_rows = [
            library_table_row(
                grp,
                view_title(grp, view_cfg, default_mode=default_title_mode),
                jobs=jobs,
            )
            for grp in visible_groups
        ]
        visible_cols = view_cfg.get("columns") or list(DEFAULT_VISIBLE_COLUMNS)
        # Ensure new 6-dim badge columns stay visible in default views if none stored explicitly
        if "columns" not in view_cfg:
            visible_cols = list(DEFAULT_VISIBLE_COLUMNS)
        column_defs = build_library_columns(
            visible_cols, wrap=bool(view_cfg.get("wrap", True))
        )

        return {
            "all_rows": all_rows,
            "matched_rows": matched_rows,
            "visible_groups": visible_groups,
            "grid_rows": grid_rows,
            "column_defs": column_defs,
            "view_name": active_view_name,
            "view_config": view_cfg,
            "views": views,
            "warnings": matched_scan.get("warnings") or [],
            "tree": self.filter_tree(all_rows),
            "untranslated_candidates": self.untranslated_candidates(visible_groups),
            "counts": {
                "matched_papers": len(visible_groups),
                "matched_sources": len(matched_rows),
                "total_sources": len(all_rows),
            },
        }

    def save_view_columns(
        self, view_name: str, column_state: list[dict], *, title_mode: str | None = None
    ) -> dict:
        clean_state = metadata_column_state(column_state, set(COLUMNS))
        visible = [c["colId"] for c in clean_state if not c.get("hide")]
        existing = self.ctx.library.views().get(view_name) or {}
        updated = {
            **existing,
            "columns": visible or list(DEFAULT_VISIBLE_COLUMNS),
            "column_state": clean_state,
        }
        if title_mode:
            updated["title_mode"] = title_mode
        saved = self.ctx.library.save_view(view_name, updated)
        self.ctx.settings.set("active_view", view_name)
        return saved

    def paper_details(self, paper_id: str) -> dict[str, Any] | None:
        paper = self.ctx.library.get(paper_id)
        if not paper:
            return None
        parse_status = paper.get("parse_status") or "UNPARSED"
        parse_display = (
            "PARSED_REVIEW"
            if parse_status == "PARSED" and paper.get("parse_manual_review_required")
            else parse_status
        )
        jobs = _safe_jobs_list(self.ctx)
        si_reconciled = reconcile_paper_si_status(paper, jobs=jobs)
        return {
            **paper,
            "display_title": display_scientific_text(
                paper.get("title_zh")
                or paper.get("title_original")
                or paper.get("title")
                or ""
            ),
            "source_spec": status_spec("source", _source_code(paper)),
            "parse_spec": status_spec("parse", parse_display),
            "si_spec": si_reconciled["spec"],
            "si_status_code": si_reconciled["code"],
            "si_badge": si_reconciled["badge"],
            "si_custom_label": si_reconciled["custom_label"],
            "si_inventory": si_reconciled["raw_inventory"],
            "si_inventory_summary": si_reconciled["inventory_summary"],
            "si_completeness_notice": si_reconciled["completeness_notice"],
        }

    def submit_reacquire_si(
        self,
        paper_ids: list[str],
        *,
        include_peer_review: bool = False,
        browser_profile: str | None = None,
        public_only: bool | None = None,
        browser_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Submit a background job to re-acquire SI for existing library papers."""
        if isinstance(paper_ids, (str, bytes)) or not isinstance(
            paper_ids, (list, tuple, set)
        ):
            raise ValueError("论文编号列表必须为非空字符串序列。")
        if public_only is not None and type(public_only) is not bool:
            raise ValueError("public_only 必须为布尔值或 None。")
        if browser_enabled is not None and type(browser_enabled) is not bool:
            raise ValueError("browser_enabled 必须为布尔值或 None。")
        clean_ids = list(
            dict.fromkeys(
                str(pid).strip() for pid in paper_ids if str(pid or "").strip()
            )
        )
        if not clean_ids:
            raise ValueError("请先选择至少一篇需要补抓 SI 的论文。")

        clean_profile: str | None = None
        if browser_profile is not None:
            if not isinstance(browser_profile, str) or not browser_profile.strip():
                raise ValueError("浏览器会话名称必须为非空字符串或 None。")
            stripped = browser_profile.strip()
            browser_profile_dir(BrowserAccessConfig(profile_name=stripped))
            clean_profile = stripped

        acq_settings = self.ctx.settings.get("acquisition") or {}
        if not isinstance(acq_settings, dict):
            acq_settings = {}
        eff_public_only = (
            public_only
            if public_only is not None
            else bool(acq_settings.get("public_only", False))
        )
        eff_browser_enabled = (
            browser_enabled
            if browser_enabled is not None
            else bool(acq_settings.get("browser_enabled", False))
        )
        browser_allowed = bool(eff_browser_enabled and not eff_public_only)
        if browser_allowed:
            raw_browser = (
                acq_settings.get("browser")
                if isinstance(acq_settings.get("browser"), dict)
                else {}
            )
            profile_root = raw_browser.get("profile_root")
            target_profile = (
                clean_profile
                if clean_profile is not None
                else raw_browser.get("profile_name")
            )
            if target_profile is not None or "profile_name" in raw_browser:
                validate_browser_profile_policy(
                    target_profile, profile_root=profile_root
                )
            effective_profile = clean_profile
        else:
            effective_profile = None

        allow_fake_ip = bool(acq_settings.get("allow_fake_ip", False))
        raw_max_files = int(acq_settings.get("max_si_files", 20) or 20)
        max_files = min(100, max(1, raw_max_files))
        raw_max_bytes = int(
            acq_settings.get("si_max_bytes", 100 * 1024 * 1024) or (100 * 1024 * 1024)
        )
        max_bytes = max(1, raw_max_bytes)
        interaction_timeout = max(
            0.0, float(acq_settings.get("interaction_timeout", 0.0) or 0.0)
        )
        auto_resume_interaction = bool(
            acq_settings.get("auto_resume_interaction", True)
        )

        policy_kwargs = (
            {
                "public_only": eff_public_only,
                "browser_enabled": eff_browser_enabled,
            }
            if public_only is not None or browser_enabled is not None
            else {}
        )

        return self.ctx.jobs.submit(
            "si_acquisition",
            f"文献库补抓 SI（{len(clean_ids)} 篇）",
            [{"paper_id": pid} for pid in clean_ids],
            lambda _job_ctx: reacquire_supplements_for_papers(
                self.ctx,
                clean_ids,
                include_peer_review=bool(include_peer_review),
                browser_profile=effective_profile,
                max_files=max_files,
                max_bytes=max_bytes,
                interaction_timeout=interaction_timeout,
                auto_resume_interaction=auto_resume_interaction,
                allow_fake_ip=allow_fake_ip,
                context=_job_ctx,
                **policy_kwargs,
            ),
            parameters={
                "paper_ids": clean_ids,
                "include_peer_review": bool(include_peer_review),
                "browser_profile": effective_profile,
                "browser_allowed": browser_allowed,
                "public_only": eff_public_only,
                "browser_enabled": eff_browser_enabled,
                "allow_fake_ip": allow_fake_ip,
            },
        )

    def submit_bound_si_reacquire(
        self,
        paper_id: str,
        *,
        include_peer_review: bool = False,
    ) -> dict[str, Any]:
        """Submit a bound SI-only acquisition/repair job (`paper_ids`) without re-downloading main PDF."""
        if not isinstance(paper_id, str) or not paper_id.strip():
            raise ValueError("缺少有效的文献 ID，无法发起 SI 修复任务。")
        pid = paper_id.strip()
        paper = self.ctx.library.get(pid)
        if not isinstance(paper, dict):
            raise ValueError("未在文献库中找到该论文记录，请刷新后重试。")
        if paper.get("integrity") in {"missing", "hash_mismatch"}:
            raise ValueError(
                "该论文正文文件缺失或指纹不符，请先核对或恢复正文后再修复 SI。"
            )
        if not paper.get("doi"):
            raise ValueError("该论文缺少 DOI，无法执行在线 SI 核对与补取。")

        settings_store = getattr(self.ctx, "settings", None)
        acq_cfg = (
            settings_store.get("acquisition")
            if settings_store is not None and hasattr(settings_store, "get")
            else None
        )
        raw_max_files = (
            acq_cfg.get("max_si_files", 20) if isinstance(acq_cfg, dict) else 20
        )
        max_files = (
            raw_max_files
            if type(raw_max_files) is int and 1 <= raw_max_files <= 100
            else 20
        )
        raw_max_bytes = (
            acq_cfg.get("si_max_bytes", 100 * 1024 * 1024)
            if isinstance(acq_cfg, dict)
            else 100 * 1024 * 1024
        )
        max_bytes = (
            raw_max_bytes
            if type(raw_max_bytes) is int and raw_max_bytes >= 1
            else 100 * 1024 * 1024
        )

        display_title = display_scientific_text(
            paper.get("title_zh")
            or paper.get("title_original")
            or paper.get("title")
            or paper.get("doi")
            or pid
        )
        lib_root = str(Path(self.ctx.library.root).resolve())
        submit_params: dict[str, Any] = {
            "library": lib_root,
            "paper_ids": [pid],
            "max_files": max_files,
            "max_bytes": max_bytes,
            "include_peer_review": bool(include_peer_review),
        }
        items_payload = [
            {
                "id": pid,
                "paper_id": pid,
                "doi": paper.get("doi"),
                "title": paper.get("title"),
            }
        ]
        return self.ctx.jobs.submit(
            "si_acquisition",
            f"核对 / 修复关联 SI（{display_title}）",
            items_payload,
            lambda job_ctx: reacquire_supplements_for_papers(
                self.ctx,
                [pid],
                include_peer_review=bool(include_peer_review),
                max_files=max_files,
                max_bytes=max_bytes,
                context=job_ctx,
            ),
            parameters=submit_params,
        )
