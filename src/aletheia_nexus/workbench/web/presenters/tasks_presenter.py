"""Pure Python presenter for the /tasks center and safe task control state machine."""

from __future__ import annotations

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
    task_rows,
    task_stage_text,
)
from aletheia_nexus.workbench.web.components.stage_progress import compute_task_stages
from aletheia_nexus.workbench.web.status_registry import (
    job_status_dimension,
    status_spec,
)

ATTENTION_STATUSES = {"INTERACTION_REQUIRED", "PARTIAL", "FAILED", "INTERRUPTED"}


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
            "rollback_safe": False,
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
    can_pause = status in {"RUNNING", "QUEUED"} and not is_atomic_rename
    can_resume = status in {"PAUSED", "PAUSE_REQUESTED"}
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


def extract_job_inventories(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect any supplement_inventory reconciliation dicts stored in a job receipt."""
    out: list[dict[str, Any]] = []
    if isinstance(job.get("inventory"), dict):
        out.append(job["inventory"])
    result = job.get("result")
    if isinstance(result, dict):
        if isinstance(result.get("inventory"), dict):
            out.append(result["inventory"])
        for item in result.get("items") or []:
            if isinstance(item, dict):
                if isinstance(item.get("inventory"), dict):
                    out.append(item["inventory"])
                supp = item.get("supplements")
                if isinstance(supp, dict) and isinstance(supp.get("inventory"), dict):
                    out.append(supp["inventory"])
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
            if status_filter == "attention" and st not in ATTENTION_STATUSES:
                continue
            if status_filter == "done" and st not in TERMINAL:
                continue
            if needle:
                hay = " ".join(
                    str(job.get(k) or "")
                    for k in ("id", "label", "kind", "stage", "current_item", "status")
                ).casefold()
                if needle not in hay:
                    continue
            filtered.append(job)
        return filtered

    def job_summary_card(self, job: dict[str, Any]) -> dict[str, Any]:
        st = str(job.get("status") or "QUEUED")
        dim = job_status_dimension(job.get("kind"), st)
        spec = status_spec(dim, st)
        return {
            "id": str(job.get("id") or ""),
            "label": str(job.get("label") or job.get("kind") or "未命名任务"),
            "kind": str(job.get("kind") or ""),
            "status": st,
            "status_spec": spec,
            "stage_text": task_stage_text(job),
            "stages": compute_task_stages(job),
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
        raw = row.get("raw_item") if isinstance(row.get("raw_item"), dict) else {}
        quality = row.get("quality") if isinstance(row.get("quality"), dict) else {}
        warnings = row.get("warnings") if isinstance(row.get("warnings"), list) else []
        errors = row.get("errors") if isinstance(row.get("errors"), list) else []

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

        parser_meta = raw.get("parser") if isinstance(raw.get("parser"), dict) else {}
        doc_meta = raw.get("document") if isinstance(raw.get("document"), dict) else {}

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
        att_rows = attachment_rows(job)
        counts = task_counts(rows)
        costs = task_costs(job)
        controls = allowed_job_controls(job)
        st = str(job.get("status") or "QUEUED")
        dim = job_status_dimension(job.get("kind"), st)
        return {
            "job": job,
            "status_spec": status_spec(dim, st),
            "stage_text": task_stage_text(job),
            "stages": compute_task_stages(job),
            "controls": controls,
            "rows": rows,
            "reused_summary": self.reused_summary(job.get("kind"), rows),
            "attachment_rows": att_rows,
            "counts": counts,
            "costs": costs,
            "browser_cards": browser_connection_summaries(job),
            "inventories": extract_job_inventories(job),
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
