"""Pure Python presenter for the /tasks center and safe task control state machine."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.task_view import (
    attachment_rows,
    browser_connection_summaries,
    task_costs,
    task_counts,
    task_rows,
    task_stage_text,
)
from aletheia_nexus.workbench.web.components.stage_progress import compute_task_stages
from aletheia_nexus.workbench.web.status_registry import status_spec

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
        dim = "human" if st == "INTERACTION_REQUIRED" else "acquisition"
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

    def job_details(self, job: dict[str, Any]) -> dict[str, Any]:
        rows = task_rows(job)
        att_rows = attachment_rows(job)
        counts = task_counts(rows)
        costs = task_costs(job)
        controls = allowed_job_controls(job)
        st = str(job.get("status") or "QUEUED")
        dim = "human" if st == "INTERACTION_REQUIRED" else "acquisition"
        return {
            "job": job,
            "status_spec": status_spec(dim, st),
            "stage_text": task_stage_text(job),
            "stages": compute_task_stages(job),
            "controls": controls,
            "rows": rows,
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
