"""Pure Python presenter for the /tasks center and safe task control state machine."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from aletheia_nexus.workbench.jobs import TERMINAL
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
    job_status_dimension,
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
    return {
        "current": current,
        "total": total,
        "pct": pct,
        "text": f"{current}/{total}",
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
    known = attention_set | paused_hold_set | running_set | completed_set | cancelled_set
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
    inter_stage = str(interaction.get("stage") or "") if isinstance(interaction, dict) else ""
    inter_kind = str(interaction.get("kind") or "") if isinstance(interaction, dict) else ""

    is_atomic_rename = kind in {"rename", "rollback"} and status not in TERMINAL
    is_paper_boundary = (
        phase == "paper_boundary"
        or inter_stage == "paper_boundary"
        or inter_kind == "paper_boundary"
    )
    can_pause = (
        status in {"RUNNING", "QUEUED", "INTERACTION_REQUIRED"}
        and not is_atomic_rename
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
    can_refresh_acq = kind in {"acquisition", "acquire"} and status in TERMINAL and has_requests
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


def extract_job_inventories(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect any supplement_inventory reconciliation dicts stored in a job receipt."""
    out: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()

    def _add(inv: Any, *, container: dict[str, Any] | None = None) -> None:
        if not isinstance(inv, dict) or not inv:
            return
        raw_delivery = inv.get("delivery")
        delivery: dict[str, Any] = raw_delivery if isinstance(raw_delivery, dict) else {}
        if (
            isinstance(container, dict)
            and container.get("inventory_persisted") is False
            and delivery.get("persisted") is not False
        ):
            inv = deepcopy(inv)
            deliv_copy = inv.setdefault("delivery", {})
            if isinstance(deliv_copy, dict):
                deliv_copy["persisted"] = False
                if container.get("inventory_error") is not None:
                    deliv_copy.setdefault(
                        "persistence_error", deepcopy(container["inventory_error"])
                    )
            delivery = deliv_copy if isinstance(deliv_copy, dict) else delivery
        raw_counts = inv.get("counts")
        counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}
        raw_entries = inv.get("entries")
        entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
        pers_err = delivery.get("persistence_error")
        sig = (
            str(inv.get("doi") or ""),
            str(delivery.get("status") or ""),
            str(delivery.get("stop_reason") or ""),
            delivery.get("persisted"),
            str(pers_err.get("status") if isinstance(pers_err, dict) else ""),
            int(counts.get("discovered_candidates") or len(entries)),
            int(counts.get("unique_delivered_files") or 0),
            tuple(
                (
                    str(e.get("id") or ""),
                    str((e.get("delivery") or {}).get("status") or ""),
                )
                for e in entries
                if isinstance(e, dict)
            ),
        )
        if sig not in seen_keys:
            seen_keys.add(sig)
            out.append(inv)

    _add(job.get("inventory"), container=job)
    result = job.get("result")
    has_result_items = isinstance(result, dict) and isinstance(result.get("items"), list)
    if isinstance(result, dict):
        _add(result.get("inventory"), container=result)
        for item in result.get("items") or []:
            if isinstance(item, dict):
                _add(item.get("inventory"), container=item)
                supp = item.get("supplements")
                if isinstance(supp, dict):
                    _add(supp.get("inventory"), container=supp)

    if not has_result_items:
        latest_records: dict[object, dict[str, Any]] = {}
        for idx, rec in enumerate(job.get("records") or []):
            if not isinstance(rec, dict):
                continue
            key = rec.get("item_id", f"__idx_{idx}")
            latest_records[key] = rec
        for rec in latest_records.values():
            _add(rec.get("inventory"), container=rec)
            supp = rec.get("supplements")
            if isinstance(supp, dict):
                _add(supp.get("inventory"), container=supp)
            rec_res = rec.get("result")
            if isinstance(rec_res, dict):
                _add(rec_res.get("inventory"), container=rec_res)
                for sub in rec_res.get("items") or []:
                    if isinstance(sub, dict):
                        _add(sub.get("inventory"), container=sub)
                        sub_supp = sub.get("supplements")
                        if isinstance(sub_supp, dict):
                            _add(sub_supp.get("inventory"), container=sub_supp)
    return out


class TasksPresenter:
    """Computes /tasks lists, detail projections, file transactions, and native CLI runs."""

    def __init__(self, ctx):
        self.ctx = ctx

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
                        *(job.get(k) for k in ("id", "label", "kind", "stage", "current_item", "status")),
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
        dim = job_status_dimension(job.get("kind"), st)
        spec = status_spec(dim, st)
        lineage = task_lineage(job)
        return {
            "id": str(job.get("id") or ""),
            "label": str(job.get("label") or job.get("kind") or "未命名任务"),
            "kind": str(job.get("kind") or ""),
            "status": st,
            "status_spec": spec,
            "stage_text": task_stage_text(job),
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
        reused_count = sum(1 for r in rows if r.get("reused"))
        if not reused_count:
            return None
        normalized = str(kind or "").strip().lower()
        unit = "份" if normalized in {"parse", "si_acquisition"} else "篇"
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
        anchor_ratio = (
            anchor_cov.get("ratio") if isinstance(anchor_cov, dict) else None
        )

        no_text_warnings = [
            w for w in warnings if isinstance(w, dict) and w.get("code") == "PAGE_WITHOUT_TEXT"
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
            key=lambda g: (severity_order.get(g["category"], 9), -g["count"], g["code"]),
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
            safe_ordinary_error_entry(err, kind=kind)
            for err in errors
            if err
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
                "stage": note.get("stage") if note.get("stage") in {"main", "si"} else None,
                "label": sanitize_ordinary_text(note.get("label") or "", allow_empty=True),
                "detail": sanitize_ordinary_text(note.get("detail") or "", allow_empty=True),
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
        att_rows = attachment_rows(job)
        counts = task_counts(rows)
        costs = task_costs(job)
        controls = allowed_job_controls(job)
        lineage = task_lineage(job)
        st = str(job.get("status") or "QUEUED")
        dim = job_status_dimension(job.get("kind"), st)
        raw_result = job.get("result")
        result_dict: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        inventories = extract_job_inventories(job)
        has_needs_review = bool(result_dict.get("needs_review")) or any(
            r.get("status") == "NEEDS_REVIEW" for r in rows
        )
        needs_review_notice = (
            "正文依据在排队或执行前发生变化，需要重新核对；请刷新文库或重新打开恢复预览。"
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
        return {
            "job": job,
            "status_spec": status_spec(dim, st),
            "stage_text": task_stage_text(job),
            "stages": compute_task_stages(job),
            "progress": compute_job_progress(job),
            "lineage": lineage,
            "controls": controls,
            "rows": rows,
            "reused_summary": self.reused_summary(job.get("kind"), rows),
            "attachment_rows": att_rows,
            "counts": counts,
            "costs": costs,
            "browser_cards": browser_connection_summaries(job),
            "inventories": inventories,
            "needs_review": has_needs_review,
            "needs_review_notice": needs_review_notice,
            "persistence_incomplete": has_persistence_incomplete,
            "persistence_incomplete_notice": persistence_incomplete_notice,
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
