"""Pure Python presenter for the /tasks center and safe task control state machine."""

from __future__ import annotations

import json
import os
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

from aletheia_nexus.services import supplement_evidence as _supplement_evidence
from aletheia_nexus.storage_paths import relocate_path
from aletheia_nexus.workbench.file_delivery import FileRegistry, is_reparse_point
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.si_progress import (
    is_bound_paper_ids_si_job as is_bound_paper_ids_si_job,
)
from aletheia_nexus.workbench.si_progress import (
    sanitize_bound_si_text as _sanitize_bound_si_text,
)
from aletheia_nexus.workbench.task_view import (
    UNRECORDED_PAGE_LABEL,
    attachment_rows,
    browser_connection_summaries,
    parse_warning_info,
    reused_badge_label,
    safe_ordinary_error_entry,
    sanitize_ordinary_text,
    task_costs,
    task_counts,
    task_lineage,
    task_rows,
    task_stage_text,
)
from aletheia_nexus.workbench.web.components.stage_progress import compute_task_stages
from aletheia_nexus.workbench.web.status_registry import (
    job_status_summary,
    status_spec,
)

ATTENTION_STATUSES = {
    "INTERACTION_REQUIRED",
    "PAUSE_REQUESTED",
    "PAUSED",
    "CANCEL_REQUESTED",
    "PARTIAL",
    "FAILED",
    "INTERRUPTED",
    "PERSISTENCE_INCOMPLETE",
    "NEEDS_REVIEW",
}


def compute_job_progress(job: dict[str, Any]) -> dict[str, Any]:
    """Compute bounded progress from `progress` if present, else `current_index`/`total`."""
    status = str(job.get("status") or "")
    raw_progress = job.get("progress")
    if isinstance(raw_progress, dict) and (
        raw_progress.get("total") is not None
        or raw_progress.get("index") is not None
        or raw_progress.get("current") is not None
    ):
        raw_total = (
            raw_progress.get("total")
            if raw_progress.get("total") is not None
            else (job.get("total") or 0)
        )
        total = max(0, int(raw_total or 0))
        raw_cur = (
            raw_progress.get("index")
            if raw_progress.get("index") is not None
            else raw_progress.get("current")
            if raw_progress.get("current") is not None
            else (job.get("current_index") or 0)
        )
        current = max(0, min(int(raw_cur or 0), total)) if total > 0 else 0
    else:
        raw_total = job.get("total")
        if raw_total is None:
            items = job.get("items")
            raw_total = len(items) if isinstance(items, list) else 0
        total = max(0, int(raw_total or 0))
        raw_cur = int(job.get("current_index") or 0)
        current = max(0, min(raw_cur, total)) if total > 0 else 0

    if total == 0:
        pct = 0
    elif status in {"COMPLETED", "DONE"}:
        current = total
        pct = 100
    else:
        pct = max(0, min(100, round(100 * current / total)))

    summary_label = f"进度 {current}/{total}（{pct}%）"
    if status in {"FAILED", "PARTIAL", "CANCELLED", "INTERRUPTED"} and total > 0:
        res = job.get("result")
        res_items = res.get("items") if isinstance(res, dict) else None
        if isinstance(res_items, list) and res_items:
            ok_statuses = {
                "VERIFIED",
                "COMPLETED",
                "PARSED",
                "REGISTERED",
                "TRANSLATED",
                "CACHED",
                "SI_NOT_FOUND",
            }
            succeeded = sum(
                1
                for item in res_items
                if isinstance(item, dict)
                and str(item.get("status") or "") in ok_statuses
            )
            summary_label = f"已处理 {current}/{total}（成功 {succeeded}/{total}）"
    return {
        "current": current,
        "total": total,
        "pct": pct,
        "text": f"{current}/{total}",
        "summary_label": summary_label,
    }


def group_tasks_for_queue(
    jobs: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group jobs into explicit lifecycle buckets without misclassifying non-terminal or cancelled jobs."""
    attention_set = {
        "INTERACTION_REQUIRED",
        "FAILED",
        "PARTIAL",
        "INTERRUPTED",
        "PERSISTENCE_INCOMPLETE",
        "NEEDS_REVIEW",
    }
    paused_hold_set = {"PAUSED", "PAUSE_REQUESTED", "CANCEL_REQUESTED"}
    running_set = {"RUNNING", "QUEUED"}
    completed_set = {"COMPLETED"}
    cancelled_set = {"CANCELLED"}
    known = (
        attention_set | paused_hold_set | running_set | completed_set | cancelled_set
    )
    buckets = [
        ("需人工处理", [j for j in jobs if j.get("status") in attention_set]),
        ("已暂停 / 过渡中", [j for j in jobs if j.get("status") in paused_hold_set]),
        ("运行中", [j for j in jobs if j.get("status") in running_set]),
        ("已完成", [j for j in jobs if j.get("status") in completed_set]),
        ("已取消", [j for j in jobs if j.get("status") in cancelled_set]),
        ("其他", [j for j in jobs if j.get("status") not in known]),
    ]
    return [(title, rows) for title, rows in buckets if rows]


def allowed_job_controls(job: dict[str, Any] | None) -> dict[str, bool]:
    """Compute strict safe control flags (atomic rename/rollback, postprocess, paper_boundary)."""
    if not job:
        return {
            "pause": False,
            "resume": False,
            "continue": False,
            "skip": False,
            "cancel": False,
            "retry_acq": False,
            "refresh_acq": False,
            "is_atomic_rename": False,
        }
    status = str(job.get("status") or "")
    kind = str(job.get("kind") or "")
    phase = str(job.get("task_phase") or "")
    interaction = job.get("interaction")
    inter_stage = (
        str(interaction.get("stage") or "") if isinstance(interaction, dict) else ""
    )
    inter_kind = (
        str(interaction.get("kind") or "") if isinstance(interaction, dict) else ""
    )

    is_atomic_rename = kind in {"rename", "rollback"} and status not in TERMINAL
    is_paper_boundary = (
        phase == "paper_boundary"
        or inter_stage == "paper_boundary"
        or inter_kind == "paper_boundary"
    )
    can_pause = (
        status in {"RUNNING", "QUEUED", "INTERACTION_REQUIRED"} and not is_atomic_rename
    )
    can_resume = status == "PAUSED"
    can_cancel = (
        status not in TERMINAL
        and status != "CANCEL_REQUESTED"
        and not (is_atomic_rename and status != "QUEUED")
    )
    can_skip = (
        status == "INTERACTION_REQUIRED"
        and phase != "postprocess"
        and not is_paper_boundary
    )
    can_continue = status == "INTERACTION_REQUIRED"
    can_retry_acq = kind in {"acquisition", "acquire", "si_acquisition"} and status in {
        "PARTIAL",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
        "PERSISTENCE_INCOMPLETE",
        "NEEDS_REVIEW",
    }
    raw_params = job.get("parameters")
    has_requests = isinstance(raw_params, dict) and bool(raw_params.get("requests"))
    can_refresh_acq = (
        kind in {"acquisition", "acquire"} and status in TERMINAL and has_requests
    )
    return {
        "pause": can_pause,
        "resume": can_resume,
        "continue": can_continue,
        "skip": can_skip,
        "cancel": can_cancel,
        "retry_acq": can_retry_acq,
        "refresh_acq": can_refresh_acq,
        "is_atomic_rename": is_atomic_rename,
    }


_TEMP_DIAG_STATUSES = frozenset(
    {
        "FOREIGN_PART_RETAINED",
        "UNKNOWN_TEMP_ARTIFACT",
        "TEMP_CLEANUP_DEFERRED",
    }
)


def _collect_temp_diagnostics(
    *containers: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for cont in containers:
        if not isinstance(cont, dict):
            continue
        for key in ("temp_diagnostics", "cleanup_diagnostics", "diagnostics"):
            raw_list = cont.get(key)
            if not isinstance(raw_list, (list, tuple)):
                continue
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                st = str(entry.get("status") or entry.get("code") or "")
                if st not in _TEMP_DIAG_STATUSES:
                    continue
                name = str(
                    entry.get("filename")
                    or entry.get("name")
                    or entry.get("path")
                    or ""
                )
                sig = (st, name)
                if sig in seen:
                    continue
                seen.add(sig)
                collected.append(deepcopy(entry))
    return collected


def extract_job_inventories(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect any supplement_inventory reconciliation dicts stored in a job receipt."""
    out: list[dict[str, Any]] = []
    seen_indices: dict[tuple[Any, ...], int] = {}

    def _merge_temp_diags(
        target_inv: dict[str, Any], temp_diags: list[dict[str, Any]]
    ) -> None:
        if not temp_diags:
            return
        existing = target_inv.get("temp_diagnostics")
        merged: list[dict[str, Any]] = (
            [deepcopy(d) for d in existing if isinstance(d, dict)]
            if isinstance(existing, list)
            else []
        )
        seen = {
            (
                str(d.get("status") or d.get("code") or ""),
                str(d.get("filename") or d.get("name") or d.get("path") or ""),
            )
            for d in merged
        }
        for td in temp_diags:
            sig = (
                str(td.get("status") or td.get("code") or ""),
                str(td.get("filename") or td.get("name") or td.get("path") or ""),
            )
            if sig not in seen:
                seen.add(sig)
                merged.append(deepcopy(td))
        target_inv["temp_diagnostics"] = merged

    def _add(
        inv: Any,
        *,
        container: dict[str, Any] | None = None,
        extra_containers: tuple[dict[str, Any] | None, ...] = (),
    ) -> None:
        if not isinstance(inv, dict) or not inv:
            return
        raw_delivery = inv.get("delivery")
        delivery: dict[str, Any] = (
            raw_delivery if isinstance(raw_delivery, dict) else {}
        )
        temp_diags = _collect_temp_diagnostics(container, *extra_containers)
        copied = False
        if (
            isinstance(container, dict)
            and container.get("inventory_persisted") is False
            and delivery.get("persisted") is not False
        ):
            inv = deepcopy(inv)
            copied = True
            deliv_copy = inv.setdefault("delivery", {})
            if isinstance(deliv_copy, dict):
                deliv_copy["persisted"] = False
                if container.get("inventory_error") is not None:
                    deliv_copy.setdefault(
                        "persistence_error", deepcopy(container["inventory_error"])
                    )
            delivery = deliv_copy if isinstance(deliv_copy, dict) else delivery
        if temp_diags:
            if not copied:
                inv = deepcopy(inv)
                copied = True
            _merge_temp_diags(inv, temp_diags)
        raw_counts = inv.get("counts")
        counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}
        raw_entries = inv.get("entries")
        entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
        pers_err = delivery.get("persistence_error")
        raw_disc_cand = counts.get("discovered_candidates")
        disc_cand_count = (
            raw_disc_cand
            if type(raw_disc_cand) is int and raw_disc_cand >= 0
            else len(entries)
        )
        raw_uniq_deliv = counts.get("unique_delivered_files")
        uniq_deliv_count = (
            raw_uniq_deliv if type(raw_uniq_deliv) is int and raw_uniq_deliv >= 0 else 0
        )
        sig = (
            str(inv.get("doi") if isinstance(inv.get("doi"), str) else ""),
            str(
                delivery.get("status")
                if isinstance(delivery.get("status"), str)
                else ""
            ),
            str(
                delivery.get("stop_reason")
                if isinstance(delivery.get("stop_reason"), str)
                else ""
            ),
            delivery.get("persisted")
            if type(delivery.get("persisted")) is bool
            else None,
            str(pers_err.get("status") if isinstance(pers_err, dict) else ""),
            disc_cand_count,
            uniq_deliv_count,
            tuple(
                (
                    str(e.get("id") or ""),
                    str(
                        e["delivery"].get("status")
                        if isinstance(e.get("delivery"), dict)
                        else ""
                    ),
                )
                for e in entries
                if isinstance(e, dict)
            ),
        )
        if sig not in seen_indices:
            seen_indices[sig] = len(out)
            out.append(inv)
        elif temp_diags:
            idx = seen_indices[sig]
            existing_inv = deepcopy(out[idx])
            _merge_temp_diags(existing_inv, temp_diags)
            out[idx] = existing_inv

    result = job.get("result")
    res_dict = result if isinstance(result, dict) else None
    _add(job.get("inventory"), container=job, extra_containers=(res_dict,))
    has_result_items = isinstance(result, dict) and isinstance(
        result.get("items"), list
    )
    if isinstance(result, dict):
        _add(result.get("inventory"), container=result, extra_containers=(job,))
        raw_res_items = result.get("items")
        for item in raw_res_items if isinstance(raw_res_items, list) else []:
            if isinstance(item, dict):
                supp = item.get("supplements")
                supp_dict = supp if isinstance(supp, dict) else None
                _add(
                    item.get("inventory"),
                    container=item,
                    extra_containers=(supp_dict, res_dict, job),
                )
                if supp_dict is not None:
                    _add(
                        supp_dict.get("inventory"),
                        container=supp_dict,
                        extra_containers=(item, res_dict, job),
                    )

    if not has_result_items:
        latest_records: dict[object, dict[str, Any]] = {}
        raw_recs = job.get("records")
        for idx, rec in enumerate(raw_recs if isinstance(raw_recs, list) else []):
            if not isinstance(rec, dict):
                continue
            key = rec.get("item_id", f"__idx_{idx}")
            latest_records[key] = rec
        for rec in latest_records.values():
            supp = rec.get("supplements")
            supp_dict = supp if isinstance(supp, dict) else None
            _add(
                rec.get("inventory"),
                container=rec,
                extra_containers=(supp_dict, res_dict, job),
            )
            if supp_dict is not None:
                _add(
                    supp_dict.get("inventory"),
                    container=supp_dict,
                    extra_containers=(rec, res_dict, job),
                )
            rec_res = rec.get("result")
            if isinstance(rec_res, dict):
                _add(
                    rec_res.get("inventory"),
                    container=rec_res,
                    extra_containers=(rec, res_dict, job),
                )
                raw_sub_items = rec_res.get("items")
                for sub in raw_sub_items if isinstance(raw_sub_items, list) else []:
                    if isinstance(sub, dict):
                        sub_supp = sub.get("supplements")
                        sub_supp_dict = sub_supp if isinstance(sub_supp, dict) else None
                        _add(
                            sub.get("inventory"),
                            container=sub,
                            extra_containers=(
                                sub_supp_dict,
                                rec_res,
                                rec,
                                res_dict,
                                job,
                            ),
                        )
                        if sub_supp_dict is not None:
                            _add(
                                sub_supp_dict.get("inventory"),
                                container=sub_supp_dict,
                                extra_containers=(sub, rec_res, rec, res_dict, job),
                            )
    return out


def _mark_changed_deliveries(
    rows: list[dict], attachments: list[dict], issues: list[dict]
) -> None:
    """Project a failed live check only onto its own original receipt row."""
    changed = {
        str(att.get("id", "")).partition(":")[0]: "ATTACHMENT"
        for att in attachments
        if att.get("evidence_issue")
        and not str(att.get("id", "")).endswith(":coverage")
    }
    # A missing parent or inventory may fail before any individual file is checked.
    for issue in issues:
        if isinstance(issue, dict) and type(issue.get("receipt_index")) is int:
            changed[str(issue["receipt_index"])] = str(issue.get("evidence_issue"))
    notices = {}
    for row in rows:
        key = str(row.get("receipt_index"))
        if key not in changed:
            continue
        code = changed[key]
        main_changed = code in {"MAIN_EVIDENCE_MISSING", "MAIN_EVIDENCE_CORRUPT"}
        if row.get("si_status") != "COMPLETED" and not (
            main_changed and row.get("status") == "VERIFIED"
        ):
            continue
        if main_changed:
            notice = "正文文件或来源回执未通过当前核验，请先核对正文及其归属。"
        elif "INVENTORY" in code:
            notice = "附件清单缺失或未通过核验，请检查已保存的文件和回执后恢复清单。"
        else:
            notice = "当前附件文件或来源回执未通过核验，请查看附件详情并按需恢复。"
        notices[key] = notice
        row.update(
            coverage_notice="",
            needs_review=True,
            phase="正文需重新核对" if main_changed else "附件需重新核对",
            reason=notice,
        )
        if row.get("si_status") == "COMPLETED":
            row["si_status"] = "NEEDS_REVIEW"
        if row.get("job_kind") == "si_acquisition" or main_changed:
            row.update(
                status="NEEDS_REVIEW",
                display_status="NEEDS_REVIEW",
                reused=False,
                reused_label="",
                reused_tooltip="",
            )
    for att in attachments:
        key, _, suffix = str(att.get("id", "")).partition(":")
        if (
            key in notices
            and suffix == "coverage"
            and att.get("status") == "DISCOVERY_INCOMPLETE"
        ):
            att.update(status="NEEDS_REVIEW", reason=notices[key])


class TasksPresenter:
    """Computes /tasks lists, detail projections, file transactions, and native CLI runs."""

    def __init__(self, ctx):
        self.ctx = ctx

    def prepared_report_url(self, job_id: str, files: FileRegistry) -> str | None:
        """Register only the local report bound to this task and its native receipt."""
        try:
            job = self.ctx.jobs.get(job_id)
            if not (
                job.get("id") == job_id
                and job.get("kind") == "research"
                and job.get("status") == "COMPLETED"
                and job_status_summary(job)[0].code == "PREPARED"
            ):
                return None
            result = job["result"]
            native_id = job["native_job_id"]
            fingerprint = job["parameters"]["task_digest"]
            if not (
                re.fullmatch(r"[0-9a-f]{32}", native_id)
                and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                and job["task_fingerprint"] == fingerprint
                and job["parameters"]["mode"] == "local"
            ):
                return None

            research = self.ctx.research
            root = research.workspace
            run_id = Path(result["run_directory"]).name
            if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}", run_id):
                return None
            run = root / "research" / "runs" / run_id
            receipt = root / "jobs" / native_id / "status.json"
            manifest = run / "manifest.json"
            report = run / "report.md"
            for path in (receipt, manifest, report):
                if (
                    any(is_reparse_point(part) for part in (path, *path.parents))
                    or not path.is_file()
                ):
                    return None
            status = json.loads(receipt.read_text("utf-8-sig"))
            record = json.loads(manifest.read_text("utf-8-sig"))
            for entry in (result, status, record):
                if not (
                    isinstance(entry, dict)
                    and entry.get("status") == "PREPARED"
                    and entry.get("task_fingerprint") == fingerprint
                    and isinstance(entry.get("outputs"), list)
                    and "report.md" in entry["outputs"]
                    and relocate_path(entry["run_directory"], research.app.relocations)
                    == run
                ):
                    return None
            if not (
                status["job_id"] == result["job_id"] == native_id
                and record["schema"] == "aletheia-nexus/research-run/v1"
                and record["mode"] == "local"
                and record["run_id"] == run_id
            ):
                return None
            return files.register(report) + "?download=true"
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return None

    def filter_jobs(
        self,
        jobs: list[dict[str, Any]],
        *,
        status_filter: str = "all",
        query: str = "",
    ) -> list[dict[str, Any]]:
        needle = (query or "").strip().casefold()
        filtered = []
        for job in jobs:
            st = str(job.get("status") or "")
            if status_filter == "running" and st in TERMINAL:
                continue
            if status_filter == "paused" and st not in {"PAUSED", "PAUSE_REQUESTED"}:
                continue
            if status_filter == "attention" and st not in ATTENTION_STATUSES:
                continue
            if status_filter == "completed" and st != "COMPLETED":
                continue
            if status_filter == "cancelled" and st != "CANCELLED":
                continue
            if status_filter == "done" and st not in TERMINAL:
                continue
            if needle:
                lineage = task_lineage(job)
                hay = " ".join(
                    str(v or "")
                    for v in (
                        *(
                            job.get(k)
                            for k in (
                                "id",
                                "label",
                                "kind",
                                "stage",
                                "current_item",
                                "status",
                            )
                        ),
                        lineage.get("resume_of"),
                        lineage.get("lineage_root_id"),
                        lineage.get("recovery_scope"),
                    )
                ).casefold()
                if needle not in hay:
                    continue
            filtered.append(job)
        return filtered

    def job_summary_card(self, job: dict[str, Any]) -> dict[str, Any]:
        st = str(job.get("status") or "QUEUED")
        spec, notice = job_status_summary(job)
        lineage = task_lineage(job)
        stage_txt = notice or str(task_stage_text(job) or "")
        if is_bound_paper_ids_si_job(job):
            stage_txt = _sanitize_bound_si_text(stage_txt)
        return {
            "id": str(job.get("id") or ""),
            "label": str(job.get("label") or job.get("kind") or "未命名任务"),
            "kind": str(job.get("kind") or ""),
            "status": st,
            "status_spec": spec,
            "stage_text": stage_txt,
            "stages": compute_task_stages(job),
            "progress": compute_job_progress(job),
            "resume_of": lineage["resume_of"],
            "lineage_root_id": lineage["lineage_root_id"],
            "recovery_scope": lineage["recovery_scope"],
            "checkpoint_source": lineage["checkpoint_source"],
            "lineage": lineage,
            "updated_at": job.get("updated_at") or "",
        }

    @staticmethod
    def reused_summary(kind: str | None, rows: list[dict[str, Any]]) -> str | None:
        normalized = str(kind or "").strip().lower()
        if normalized == "si_acquisition":
            reused_files = sum(
                int(r["reused_count"])
                if type(r.get("reused_count")) is int and r["reused_count"] > 0
                else (1 if r.get("reused") else 0)
                for r in rows
            )
            if not reused_files:
                return None
            return f"其中 {reused_files} 份{reused_badge_label(kind)}"
        reused_count = sum(1 for r in rows if r.get("reused"))
        if not reused_count:
            return None
        unit = "份" if normalized == "parse" else "篇"
        return f"其中 {reused_count} {unit}{reused_badge_label(kind)}"

    @staticmethod
    def paginate_rows(
        rows: list[dict[str, Any]],
        *,
        page: int = 1,
        page_size: int = 30,
        show_all: bool = False,
    ) -> dict[str, Any]:
        total = len(rows)
        size = max(1, int(page_size))
        total_pages = max(1, (total + size - 1) // size)
        if show_all or total <= size:
            return {
                "items": list(rows),
                "total": total,
                "page": 1,
                "total_pages": total_pages,
                "page_size": size,
                "show_all": bool(show_all),
                "start": 1 if total else 0,
                "end": total,
            }
        safe_page = min(max(1, int(page)), total_pages)
        start_idx = (safe_page - 1) * size
        end_idx = min(start_idx + size, total)
        return {
            "items": list(rows[start_idx:end_idx]),
            "total": total,
            "page": safe_page,
            "total_pages": total_pages,
            "page_size": size,
            "show_all": False,
            "start": start_idx + 1 if total else 0,
            "end": end_idx,
        }

    @staticmethod
    def summarize_item_diagnostics(row: dict[str, Any]) -> dict[str, Any]:
        """Project structured diagnostics for a single per-paper task detail modal."""
        raw_item = row.get("raw_item")
        raw: dict[str, Any] = raw_item if isinstance(raw_item, dict) else {}
        raw_quality = row.get("quality")
        quality: dict[str, Any] = raw_quality if isinstance(raw_quality, dict) else {}
        raw_warnings = row.get("warnings")
        warnings: list[Any] = raw_warnings if isinstance(raw_warnings, list) else []
        raw_errors = row.get("errors")
        errors: list[Any] = raw_errors if isinstance(raw_errors, list) else []

        parsed_pages = None
        total_pages = None
        page_cov = quality.get("page_coverage")
        if isinstance(page_cov, dict):
            parsed_pages = page_cov.get("parsed")
            total_pages = page_cov.get("total")
        anchor_cov = quality.get("anchor_coverage")
        anchor_ratio = anchor_cov.get("ratio") if isinstance(anchor_cov, dict) else None

        no_text_warnings = [
            w
            for w in warnings
            if isinstance(w, dict) and w.get("code") == "PAGE_WITHOUT_TEXT"
        ]
        no_text_pages = {
            w["page"]
            for w in no_text_warnings
            if isinstance(w.get("page"), int) and not isinstance(w.get("page"), bool)
        }
        no_text_count = len(no_text_pages) if no_text_pages else len(no_text_warnings)

        raw_parser = raw.get("parser")
        parser_meta: dict[str, Any] = raw_parser if isinstance(raw_parser, dict) else {}
        raw_doc = raw.get("document")
        doc_meta: dict[str, Any] = raw_doc if isinstance(raw_doc, dict) else {}

        coverage = {
            "parsed_pages": parsed_pages,
            "total_pages": total_pages,
            "no_text_pages": no_text_count,
            "text_characters": quality.get("text_characters"),
            "anchor_ratio": anchor_ratio,
            "manual_review_required": bool(row.get("manual_review_required", False)),
            "ocr_blocks": quality.get("ocr_supplemented_blocks"),
            "parser_version": parser_meta.get("version"),
            "artifact_path": doc_meta.get("artifact") or raw.get("artifact"),
        }

        severity_order = {"incomplete": 0, "review": 1, "process": 2}
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        page_buckets: dict[int, list[dict[str, Any]]] = {}
        unrecorded_items: list[dict[str, Any]] = []

        for w in warnings:
            if not isinstance(w, dict):
                continue
            info = parse_warning_info(w)
            key = (info["code"], info["category"])
            bucket = grouped.setdefault(
                key,
                {
                    "code": info["code"],
                    "category": info["category"],
                    "label": info["label"],
                    "advice": info["advice"],
                    "count": 0,
                    "pages": set(),
                    "has_unrecorded_page": False,
                    "samples": [],
                },
            )
            bucket["count"] += 1
            if info["page"] is not None:
                bucket["pages"].add(info["page"])
                page_buckets.setdefault(info["page"], []).append(info)
            else:
                bucket["has_unrecorded_page"] = True
                unrecorded_items.append(info)
            if info["detail"] and len(bucket["samples"]) < 5:
                if info["detail"] not in bucket["samples"]:
                    bucket["samples"].append(info["detail"])

        warning_groups = sorted(
            [
                {
                    **item,
                    "pages": sorted(item["pages"]),
                }
                for item in grouped.values()
            ],
            key=lambda g: (
                severity_order.get(g["category"], 9),
                -g["count"],
                g["code"],
            ),
        )

        by_page: list[dict[str, Any]] = [
            {"page": p, "page_label": f"第 {p} 页", "items": page_buckets[p]}
            for p in sorted(page_buckets)
        ]
        if unrecorded_items:
            by_page.append(
                {
                    "page": None,
                    "page_label": UNRECORDED_PAGE_LABEL,
                    "items": unrecorded_items,
                }
            )

        kind = str(row.get("job_kind") or "")
        norm_errors: list[dict[str, Any]] = [
            safe_ordinary_error_entry(err, kind=kind) for err in errors if err
        ]

        translation_info = None
        if row.get("job_kind") in {"translation", "translate"} or any(
            k in raw
            for k in (
                "previous_title_zh",
                "new_title_zh",
                "override_policy",
                "cache_key",
            )
        ):
            translation_info = {
                "original": raw.get("title") or row.get("title") or "",
                "previous_title_zh": raw.get("previous_title_zh") or "",
                "previous_source": raw.get("previous_source"),
                "new_title_zh": raw.get("new_title_zh") or "",
                "override_policy": raw.get("override_policy"),
                "formula_hint": bool(raw.get("formula_hint", False)),
                "error": raw.get("error"),
                "detail": sanitize_ordinary_text(
                    raw.get("detail") or row.get("detail") or "",
                    allow_empty=True,
                ),
            }

        historical_notes = [
            {
                "code": str(note.get("code") or ""),
                "stage": note.get("stage")
                if note.get("stage") in {"main", "si"}
                else None,
                "label": sanitize_ordinary_text(
                    note.get("label") or "", allow_empty=True
                ),
                "detail": sanitize_ordinary_text(
                    note.get("detail") or "", allow_empty=True
                ),
            }
            for note in (row.get("historical_notes") or [])
            if isinstance(note, dict)
        ]

        return {
            "coverage": coverage,
            "warning_groups": warning_groups,
            "by_page": by_page,
            "errors": norm_errors,
            "historical_notes": historical_notes,
            "translation_info": translation_info,
            "paper_id": row.get("paper_id"),
        }

    def job_details(self, job: dict[str, Any]) -> dict[str, Any]:
        rows = task_rows(job)
        lib = getattr(self.ctx, "library", None)
        try:
            att_rows = attachment_rows(job, library=lib)  # type: ignore[call-arg]
        except TypeError as exc:
            if "unexpected keyword argument 'library'" not in str(exc):
                raise
            att_rows = attachment_rows(job)
        costs = task_costs(job)
        controls = allowed_job_controls(job)
        lineage = task_lineage(job)
        st = str(job.get("status") or "QUEUED")
        spec, notice = job_status_summary(job)
        raw_result = job.get("result")
        result_dict: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        inventories = extract_job_inventories(job)
        is_bound_paper_ids = is_bound_paper_ids_si_job(job)
        is_standalone_si = (
            str(job.get("kind") or "") == "si_acquisition" and not is_bound_paper_ids
        )
        has_needs_review = bool(result_dict.get("needs_review")) or any(
            r.get("status") == "NEEDS_REVIEW" for r in rows
        )
        already_needs_review = has_needs_review
        needs_review_notice = (
            (
                "独立 SI 附件来源回执、提交冲突或归属证据异常，需要人工核对；未修改既有附件，正文保持未请求。请重新打开恢复预览核查。"
                if is_standalone_si
                else (
                    "库内关联 SI 核对 / 补取（未重下正文）发现附件、来源回执或正文绑定证据异常，需要人工核对；请刷新文库或打开恢复预览核查。"
                    if is_bound_paper_ids
                    else "正文依据在排队或执行前发生变化，需要重新核对；请刷新文库或重新打开恢复预览。"
                )
            )
            if has_needs_review
            else None
        )
        has_persistence_incomplete = (
            st == "PERSISTENCE_INCOMPLETE"
            or bool(result_dict.get("persistence_incomplete"))
            or any(
                r.get("status") == "PERSISTENCE_INCOMPLETE"
                or r.get("si_status") == "PERSISTENCE_INCOMPLETE"
                for r in rows
            )
            or any(
                isinstance(inv.get("delivery"), dict)
                and inv["delivery"].get("persisted") is False
                for inv in inventories
            )
        )
        persistence_incomplete_notice = (
            "已交付 SI 附件与单件回执，但批次清单（.si-inventory.json）持久化未完成；恢复目录写入权限后可从恢复入口重建清单，无需重复下载。"
            if has_persistence_incomplete
            else None
        )
        si_rebuilt = bool(result_dict.get("inventory_rebuilt")) or any(
            bool(r.get("inventory_rebuilt")) for r in rows
        )
        si_needs_network = bool(result_dict.get("needs_network")) or any(
            bool(r.get("needs_network")) for r in rows
        )
        if st == "COMPLETED" and any(r.get("coverage_notice") for r in rows):
            # Network access is optional for further source discovery. Current
            # disk damage detected below still requires an explicit recovery.
            si_needs_network = any(bool(r.get("needs_network")) for r in rows)
        si_reused_count = (
            int(result_dict["reused_count"])
            if type(result_dict.get("reused_count")) is int
            else sum(int(r.get("reused_count") or 0) for r in rows)
        )
        si_saved_count = (
            int(result_dict["saved_count"])
            if type(result_dict.get("saved_count")) is int
            else sum(int(r.get("saved_count") or 0) for r in rows)
        )
        si_conflict_count = (
            int(result_dict["conflict_count"])
            if type(result_dict.get("conflict_count")) is int
            else sum(int(r.get("conflict_count") or 0) for r in rows)
        )

        kind = str(job.get("kind") or "")
        coverage_update = None
        live_evidence: dict[str, Any] = {
            "checked": False,
            "degraded": False,
            "status": "NOT_APPLICABLE",
            "needs_review": False,
            "needs_recovery": False,
            "can_retry": False,
            "needs_network": False,
            "issues": [],
            "issue_codes": [],
            "affected_count": 0,
            "guidance": None,
        }

        def _norm_ev_path(raw: Any) -> list[str]:
            if not isinstance(raw, str) or not raw.strip():
                return []
            out_keys = [os.path.normcase(os.path.normpath(raw))]
            try:
                res = os.path.normcase(str(Path(raw).resolve()))
                if res not in out_keys:
                    out_keys.append(res)
            except OSError:
                pass
            return out_keys

        inspect_fn = getattr(_supplement_evidence, "inspect_job_evidence", None)
        if (
            kind in {"acquisition", "acquire", "si_acquisition"}
            and callable(inspect_fn)
            and lib is not None
            and getattr(lib, "root", None) is not None
        ):
            try:
                ev_report = inspect_fn(job, library=lib)
            except Exception:
                ev_report = None
            if isinstance(ev_report, dict) and ev_report.get("checked"):
                ev_needs_review = bool(ev_report.get("needs_review"))
                ev_needs_recovery = bool(ev_report.get("needs_recovery"))
                issue_codes = [
                    str(c) for c in (ev_report.get("issue_codes") or ()) if c
                ]
                ev_status = str(ev_report.get("status") or "COMPLETE")
                ev_degraded = bool(
                    ev_needs_review
                    or ev_needs_recovery
                    or ev_status in {"NEEDS_REVIEW", "DEGRADED", "SI_INCOMPLETE"}
                    or issue_codes
                )
                safe_issues: list[dict[str, Any]] = []
                for iss in ev_report.get("issues") or ():
                    if isinstance(iss, dict):
                        code = str(
                            iss.get("code")
                            or iss.get("issue")
                            or iss.get("evidence_issue")
                            or "DEGRADED"
                        )
                        raw_msg = iss.get("message") or iss.get("reason") or ""
                        msg = sanitize_ordinary_text(
                            raw_msg,
                            fallback_code=code,
                            allow_empty=True,
                        )
                        safe_issues.append(
                            {
                                "code": code,
                                "label": status_spec("supplement", code).label,
                                "message": msg
                                or status_spec("supplement", code).explanation,
                            }
                        )
                    elif isinstance(iss, str) and iss:
                        safe_issues.append(
                            {
                                "code": iss,
                                "label": status_spec("supplement", iss).label,
                                "message": status_spec("supplement", iss).explanation,
                            }
                        )

                raw_guidance = ev_report.get("guidance")
                safe_guidance = sanitize_ordinary_text(
                    raw_guidance,
                    fallback_code=issue_codes[0] if issue_codes else None,
                    allow_empty=True,
                )
                if ev_degraded and not safe_guidance:
                    safe_guidance = (
                        "当前磁盘上的独立 SI 文件、来源回执或清单已发生变化，需要重新核对或恢复；未修改既有附件，正文保持未请求。"
                        if is_standalone_si
                        else (
                            "库内关联 SI 核对 / 补取（未重下正文）检测到磁盘附件、来源回执或正文绑定证据已发生变化，需要重新核对或恢复；请点击“核对证据 / 检查 SI”或恢复入口核查。"
                            if is_bound_paper_ids
                            else "当前磁盘上的 SI 附件、来源回执、清单或正文文件已发生变化，需要重新核对或恢复；请点击“核对证据 / 检查 SI”或恢复入口核查。"
                        )
                    )
                if is_standalone_si and safe_guidance and "正文依据" in safe_guidance:
                    safe_guidance = "当前磁盘上的独立 SI 证据已发生变化，需要人工核对；未修改既有附件，正文保持未请求。"

                live_evidence = {
                    "checked": True,
                    "degraded": ev_degraded,
                    "status": ev_status,
                    "needs_review": ev_needs_review or ev_degraded,
                    "needs_recovery": ev_needs_recovery or ev_degraded,
                    "can_retry": bool(ev_report.get("can_retry") or ev_degraded),
                    "needs_network": bool(ev_report.get("needs_network")),
                    "issues": safe_issues,
                    "issue_codes": issue_codes,
                    "affected_count": int(ev_report.get("affected_count") or 0),
                    "guidance": safe_guidance or None,
                }

                # Older receipts have no delivery summary. Show the current
                # read-only check separately from the original task outcome.
                if (
                    ev_status == "VERIFIED"
                    and not ev_degraded
                    and not has_needs_review
                    and not has_persistence_incomplete
                    and ev_report.get("coverage_warning_count")
                    and safe_guidance
                    and not any(r.get("coverage_notice") for r in rows)
                ):
                    coverage_update = (
                        f"本次复核显示，{safe_guidance}下方保留原任务记录。"
                    )
                preserve_prior_notice = already_needs_review and st != "COMPLETED"
                if ev_degraded:
                    has_needs_review = True
                    controls["retry_acq"] = True
                    if ev_report.get("needs_network"):
                        si_needs_network = True
                    if safe_guidance and not preserve_prior_notice:
                        needs_review_notice = safe_guidance
                    if "FILE_CONFLICT" in issue_codes and si_conflict_count == 0:
                        si_conflict_count = max(
                            1,
                            sum(
                                1
                                for v in (
                                    ev_report.get("resolved_items_by_path") or {}
                                ).values()
                                if isinstance(v, dict)
                                and (
                                    v.get("conflict")
                                    or v.get("file_issue") == "FILE_CONFLICT"
                                )
                            ),
                        )

                raw_by_path = ev_report.get("resolved_items_by_path")
                norm_lookup: dict[str, dict[str, Any]] = {}
                if isinstance(raw_by_path, dict):
                    for k_path, meta in raw_by_path.items():
                        if not isinstance(meta, dict):
                            continue
                        for nk in _norm_ev_path(k_path):
                            norm_lookup.setdefault(nk, meta)
                        for extra_key in (
                            meta.get("resolved_path"),
                            meta.get("historical_path"),
                        ):
                            for nk in _norm_ev_path(extra_key):
                                norm_lookup.setdefault(nk, meta)

                for att in att_rows:
                    if not isinstance(att, dict):
                        continue
                    is_cov = str(att.get("id") or "").endswith(":coverage")
                    res_p = att.get("resolved_path")
                    path_exists = False
                    if isinstance(res_p, str) and res_p:
                        try:
                            path_exists = Path(res_p).is_file()
                        except OSError:
                            path_exists = False
                    if not is_cov:
                        att["exists"] = path_exists
                        att["path_exists"] = path_exists

                    matched_meta: dict[str, Any] | None = None
                    for cand_p in (
                        att.get("resolved_path"),
                        att.get("historical_path"),
                        att.get("path"),
                    ):
                        for nk in _norm_ev_path(cand_p):
                            if nk in norm_lookup:
                                matched_meta = norm_lookup[nk]
                                break
                        if matched_meta is not None:
                            break

                    if matched_meta is not None:
                        f_issue = matched_meta.get("file_issue")
                        r_issue = matched_meta.get("receipt_issue")
                        is_conflict = bool(matched_meta.get("conflict"))
                        ev_issue = (
                            str(f_issue)
                            if f_issue
                            else (
                                str(r_issue)
                                if r_issue
                                else ("FILE_CONFLICT" if is_conflict else None)
                            )
                        )
                        att["file_issue"] = str(f_issue) if f_issue else None
                        att["receipt_issue"] = str(r_issue) if r_issue else None
                        att["evidence_issue"] = ev_issue
                        if matched_meta.get("valid") is True and not ev_issue:
                            att["validation_status"] = "VERIFIED"
                        else:
                            att["validation_status"] = ev_issue or "NEEDS_REVIEW"
                            if ev_issue:
                                att["status"] = ev_issue
                                att["reason"] = status_spec(
                                    "supplement", ev_issue
                                ).explanation
                    elif (
                        not is_cov
                        and ev_degraded
                        and att.get("status") in {"SAVED", "REUSED"}
                    ):
                        if not path_exists:
                            att["file_issue"] = "MISSING_FILE"
                            att["evidence_issue"] = "MISSING_FILE"
                            att["validation_status"] = "MISSING_FILE"
                            att["status"] = "MISSING_FILE"
                            att["reason"] = status_spec(
                                "supplement", "MISSING_FILE"
                            ).explanation
                        else:
                            att["validation_status"] = "UNKNOWN"

                if ev_degraded:
                    _mark_changed_deliveries(
                        rows, att_rows, ev_report.get("issues") or []
                    )

        discovery_incomplete = bool(result_dict.get("discovery_incomplete")) or (
            live_evidence.get("checked")
            and "DISCOVERY_INCOMPLETE" in (live_evidence.get("issue_codes") or ())
        )
        if not discovery_incomplete:
            allow_fn = getattr(
                _supplement_evidence, "discovery_allows_completion", None
            )
            if callable(allow_fn):
                for inv in inventories:
                    disc = inv.get("discovery") if isinstance(inv, dict) else None
                    if isinstance(disc, dict) and not allow_fn(disc):
                        discovery_incomplete = True
                        break
            else:
                for inv in inventories:
                    disc = inv.get("discovery") if isinstance(inv, dict) else None
                    if isinstance(disc, dict) and disc.get("status") == "INCOMPLETE":
                        discovery_incomplete = True
                        break

        if already_needs_review and st != "COMPLETED":
            guidance = (
                needs_review_notice
                or live_evidence.get("guidance")
                or persistence_incomplete_notice
            )
        else:
            guidance = (
                live_evidence.get("guidance")
                or needs_review_notice
                or persistence_incomplete_notice
            )
        stage_txt = notice or str(task_stage_text(job) or "")
        if is_bound_paper_ids:
            stage_txt = _sanitize_bound_si_text(stage_txt)
            if isinstance(needs_review_notice, str):
                needs_review_notice = _sanitize_bound_si_text(needs_review_notice)
            if isinstance(guidance, str):
                guidance = _sanitize_bound_si_text(guidance)
            if isinstance(live_evidence.get("guidance"), str):
                live_evidence["guidance"] = _sanitize_bound_si_text(
                    live_evidence["guidance"]
                )
            for iss in live_evidence.get("issues") or ():
                if isinstance(iss, dict):
                    for ikey in ("label", "message"):
                        if isinstance(iss.get(ikey), str):
                            iss[ikey] = _sanitize_bound_si_text(iss[ikey])
            for att in att_rows:
                if isinstance(att, dict) and isinstance(att.get("reason"), str):
                    att["reason"] = _sanitize_bound_si_text(att["reason"])
            sanitized_rows: list[dict[str, Any]] = []
            for row in rows:
                if isinstance(row, dict):
                    rcopy = dict(row)
                    for rkey in ("phase", "reason", "detail", "message"):
                        if isinstance(rcopy.get(rkey), str):
                            rcopy[rkey] = _sanitize_bound_si_text(rcopy[rkey])
                    if isinstance(rcopy.get("historical_notes"), list):
                        clean_notes: list[Any] = []
                        for note in rcopy["historical_notes"]:
                            if isinstance(note, dict):
                                ncopy = dict(note)
                                for nkey in ("label", "detail"):
                                    if isinstance(ncopy.get(nkey), str):
                                        ncopy[nkey] = _sanitize_bound_si_text(
                                            ncopy[nkey]
                                        )
                                clean_notes.append(ncopy)
                            else:
                                clean_notes.append(note)
                        rcopy["historical_notes"] = clean_notes
                    sanitized_rows.append(rcopy)
                else:
                    sanitized_rows.append(row)
            rows = sanitized_rows
        return {
            "job": job,
            "status_spec": spec,
            "stage_text": stage_txt,
            "stages": compute_task_stages(job),
            "progress": compute_job_progress(job),
            "lineage": lineage,
            "controls": controls,
            "rows": rows,
            "reused_summary": self.reused_summary(job.get("kind"), rows),
            "attachment_rows": att_rows,
            "counts": task_counts(rows),
            "costs": costs,
            "browser_cards": browser_connection_summaries(job),
            "inventories": inventories,
            "needs_review": has_needs_review,
            "needs_review_notice": needs_review_notice,
            "persistence_incomplete": has_persistence_incomplete,
            "persistence_incomplete_notice": persistence_incomplete_notice,
            "inventory_rebuilt": si_rebuilt,
            "needs_network": si_needs_network,
            "reused_count": si_reused_count,
            "saved_count": si_saved_count,
            "conflict_count": si_conflict_count,
            "discovery_incomplete": discovery_incomplete,
            "live_evidence": live_evidence,
            "coverage_update": coverage_update,
            "guidance": guidance,
            "is_bound_paper_ids": is_bound_paper_ids,
            "is_standalone_si": is_standalone_si,
        }

    def validate_and_control(self, job_id: str, action: str) -> dict[str, Any]:
        latest = self.ctx.jobs.get(job_id)
        controls = allowed_job_controls(latest)
        if not controls.get(action):
            raise ValueError(
                f"当前任务状态（{latest.get('status')}）不支持此操作，已保持安全不变。"
            )
        return self.ctx.jobs.control(job_id, action)

    def file_operations(self) -> list[dict[str, Any]]:
        try:
            ops = self.ctx.library.operations()
            return list(ops) if isinstance(ops, list) else []
        except Exception:
            return []

    def active_rename_transaction(self, jobs: list[dict[str, Any]]) -> bool:
        return any(
            j.get("kind") in {"rename", "rollback"} and j.get("status") not in TERMINAL
            for j in jobs
        )

    def native_research_history(self) -> list[dict[str, Any]]:
        try:
            items = self.ctx.research.history()
            return list(items) if isinstance(items, list) else []
        except Exception:
            return []
