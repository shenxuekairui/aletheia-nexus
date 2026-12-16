"""Durable local task receipts with honest cooperative control at safe boundaries."""

from __future__ import annotations

import builtins
import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Condition, Event, Lock, RLock
from typing import Any
from uuid import uuid4

from aletheia_nexus.core.diagnostics import project_task_for_diagnostics
from aletheia_nexus.core.logging_utils import (
    WorkspaceEventLogger,
    is_diagnostic_sensitive_key,
    redact_sensitive,
    sanitize_diagnostic_value,
    summarize_exception,
)
from aletheia_nexus.core.task_control import TaskCancelled as TaskCancelled
from aletheia_nexus.core.task_control import now as now
from aletheia_nexus.core.task_control import safe_data as safe_data
from aletheia_nexus.research_app import _lock_job_owner

from .settings import atomic_json, state_directory

TERMINAL = {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED", "INTERRUPTED"}


def _archive_interaction(receipt, resolution, control=None):
    details = receipt.get("interaction")
    if details is None:
        return {}
    previous = {
        **(deepcopy(details) if isinstance(details, dict) else {"detail": details}),
        "resolution": resolution,
        "started_at": receipt.get("interaction_started_at"),
        "finished_at": now(),
    }
    if receipt.get("interaction_error_type"):
        previous["error_type"] = receipt["interaction_error_type"]
    if receipt.get("interaction_recheck_requested_at"):
        previous["recheck_requested_at"] = receipt["interaction_recheck_requested_at"]
        previous["requested_action"] = "continue"
    if control is not None:
        if control["skip"] or control["continue"]:
            previous["requested_action"] = "skip" if control["skip"] else "continue"
        control["skip"] = control["continue"] = False
    return {
        "last_interaction": previous,
        "interaction": None,
        "interaction_started_at": None,
        "interaction_resolution": resolution,
        "interaction_error_type": None,
        "interaction_recheck_requested_at": None,
    }


_SI_PROJECTION_STATUSES = {
    "SAVED",
    "REUSED",
    "FAILED",
    "CANCELLED",
    "INTERACTION_REQUIRED",
    "SKIPPED_TOO_LARGE",
    "REFERENCE_ONLY",
    "SKIPPED",
}


def _items_from_inventory_entries(inventory: dict) -> list[dict]:
    items = []
    for entry in inventory.get("entries") or ():
        if not isinstance(entry, dict):
            continue
        delivery = entry.get("delivery")
        if not isinstance(delivery, dict):
            continue
        status = delivery.get("status")
        if status not in _SI_PROJECTION_STATUSES:
            continue
        item = {
            "status": status,
            "role": entry.get("role", "SUPPLEMENT"),
            "label": entry.get("label"),
            "url": entry.get("source_url", ""),
            "path": delivery.get("path", ""),
        }
        for key in (
            "sha256",
            "source_record",
            "size_bytes",
            "limit_bytes",
            "parseable",
            "unparseable_reason",
            "integrity_depth",
        ):
            if key in delivery:
                item[key] = delivery[key]
        reason = delivery.get("error") or delivery.get("reason")
        if reason is not None:
            item["error"] = reason
        items.append(item)
    return items


def _project_cancelled_partial_result(receipt: dict) -> dict | None:
    records = receipt.get("records")
    if not isinstance(records, list) or not records:
        return None
    has_partial_si = any(
        isinstance(rec, dict)
        and (
            isinstance(rec.get("inventory"), dict)
            or isinstance(rec.get("supplements"), dict)
            or (
                isinstance(rec.get("result"), dict)
                and (
                    isinstance(rec["result"].get("inventory"), dict)
                    or isinstance(rec["result"].get("items"), list)
                )
            )
            or "main_status" in rec
            or "si_status" in rec
        )
        for rec in records
    )
    if not has_partial_si:
        return None
    latest: dict[object, dict] = {}
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        key = rec.get("item_id", f"__idx_{index}")
        latest[key] = rec
    independent_si = receipt.get("kind") == "si_acquisition"
    projected_items: list[dict] = []
    for rec in latest.values():
        if independent_si:
            raw_nested = rec.get("result")
            nested: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
            entry = {
                **deepcopy(nested),
                **{
                    k: deepcopy(v)
                    for k, v in rec.items()
                    if k not in {"item_id", "at", "result"}
                },
            }
            inv = entry.get("inventory")
            if "items" not in entry and isinstance(inv, dict):
                entry["items"] = _items_from_inventory_entries(inv)
            if "doi" not in entry and isinstance(inv, dict) and inv.get("doi"):
                entry["doi"] = inv["doi"]
            projected_items.append(entry)
        else:
            supp = (
                deepcopy(rec["supplements"])
                if isinstance(rec.get("supplements"), dict)
                else None
            )
            inv = (
                supp.get("inventory")
                if isinstance(supp, dict) and isinstance(supp.get("inventory"), dict)
                else (
                    deepcopy(rec["inventory"])
                    if isinstance(rec.get("inventory"), dict)
                    else None
                )
            )
            if supp is None and inv is not None:
                supp = {
                    "status": rec.get("si_status") or "CANCELLED",
                    "inventory": inv,
                }
            if (
                isinstance(supp, dict)
                and not supp.get("items")
                and isinstance(inv, dict)
            ):
                supp["items"] = _items_from_inventory_entries(inv)
            entry = {
                k: deepcopy(v)
                for k, v in rec.items()
                if k not in {"item_id", "at", "inventory"}
            }
            if "id" not in entry and rec.get("item_id") is not None:
                entry["id"] = rec["item_id"]
            if supp is not None:
                entry["supplements"] = supp
            projected_items.append(entry)
    if not projected_items:
        return None
    return {"status": "CANCELLED", "items": projected_items}


class TaskContext:
    def __init__(self, manager: TaskManager, job_id: str):
        self.manager, self.job_id = manager, job_id

    @property
    def cancel_event(self) -> Event:
        return self.manager._cancel_event(self.job_id)

    def register_cancel_hook(self, callback):
        return self.manager._register_cancel_hook(self.job_id, callback)

    @property
    def cancelled(self) -> bool:
        with self.manager._condition:
            return self.manager._controls[self.job_id]["cancel"]

    @property
    def skip_requested(self) -> bool:
        with self.manager._condition:
            return self.manager._controls[self.job_id]["skip"]

    def should_skip(self, item_id=None) -> bool:
        with self.manager._condition:
            controls = self.manager._controls[self.job_id]
            skip = controls["skip"]
            controls["skip"] = False
            return skip

    def checkpoint(self, *, pump=None) -> None:
        manager = self.manager
        with manager._condition:
            control = manager._controls[self.job_id]
            if control["cancel"]:
                raise TaskCancelled("cancelled_at_safe_boundary")
            if not control["pause"]:
                return
            previous_stage = control.get(
                "stage_before_pause", manager._receipts[self.job_id].get("stage")
            )
            manager._update(
                self.job_id,
                status="PAUSED",
                stage="等待恢复；当前操作已到达安全边界",
            )
        while True:
            with manager._condition:
                if control["cancel"]:
                    raise TaskCancelled("cancelled_at_safe_boundary")
                if not control["pause"]:
                    waiting = (
                        manager._receipts[self.job_id].get("interaction") is not None
                    )
                    queued_for_resource = (
                        manager._receipts[self.job_id].get("waiting_reason")
                        == "materials_lock"
                    )
                    manager._update(
                        self.job_id,
                        status=(
                            "INTERACTION_REQUIRED"
                            if waiting
                            else ("QUEUED" if queued_for_resource else "RUNNING")
                        ),
                        stage=control.pop("stage_before_pause", previous_stage),
                    )
                    return
                if pump is None:
                    manager._condition.wait(timeout=1)
                    continue
            # Playwright's synchronous dispatcher belongs to this worker. Never
            # hold the task-control lock while processing browser callbacks.
            try:
                pump(0.25)
            except Exception:
                with manager._condition:
                    if control["cancel"]:
                        raise TaskCancelled("cancelled_at_safe_boundary") from None
                raise

    def progress(self, index=0, total=None, item=None, stage=None, **details):
        values = {"current_index": index, **details}
        if total is not None:
            values["total"] = total
        if item is not None:
            values["current_item"] = item
        if stage is not None:
            values["stage"] = stage
        self.manager._update(self.job_id, **values)

    def record(self, item_id, status, **details):
        with self.manager._condition:
            receipt = self.manager._receipts[self.job_id]
            receipt["records"].append(
                safe_data(
                    {"item_id": item_id, "status": status, "at": now(), **details}
                )
            )
            self.manager._save(receipt)

    def begin_interaction(self, details) -> None:
        """Publish an owned wait without blocking the core browser poll loop."""
        if not isinstance(details, dict):
            raise ValueError("人工交互详情必须是命名字段。")
        manager = self.manager
        with manager._condition:
            control = manager._controls[self.job_id]
            if control["cancel"]:
                raise TaskCancelled("cancelled_during_interaction")
            receipt = manager._receipts[self.job_id]
            # A repeated notification for the same live wait is not a new wait
            # and must not discard a pending explicit recheck/skip decision.
            if receipt.get("interaction") is not None and receipt[
                "interaction"
            ] == safe_data(details):
                return
            control["continue"] = False
            status = (
                ("PAUSED" if receipt["status"] == "PAUSED" else "PAUSE_REQUESTED")
                if control["pause"]
                else "INTERACTION_REQUIRED"
            )
            manager._update(
                self.job_id,
                status=status,
                interaction=deepcopy(details),
                interaction_started_at=now(),
                interaction_resolution=None,
                interaction_error_type=None,
                interaction_recheck_requested_at=None,
            )

    def finish_interaction(self, resolution) -> None:
        """Archive only the active wait; never release an explicit pause/cancel."""
        if not isinstance(resolution, str) or not resolution.strip():
            raise ValueError("请提供明确的人工交互结束原因。")
        manager = self.manager
        with manager._condition:
            receipt, control = (
                manager._receipts[self.job_id],
                manager._controls[self.job_id],
            )
            values = _archive_interaction(receipt, resolution, control)
            if not values:
                return
            if receipt["status"] in TERMINAL:
                status = receipt["status"]
            elif control["cancel"]:
                status = "CANCEL_REQUESTED"
            elif control["pause"]:
                status = (
                    "PAUSED" if receipt["status"] == "PAUSED" else "PAUSE_REQUESTED"
                )
            else:
                status = "RUNNING"
            manager._update(self.job_id, status=status, **values)

    def _finish_cancelled_interaction(self) -> None:
        try:
            self.finish_interaction("cancelled")
        except OSError as exc:
            self.manager._log_job_event(
                "task_receipt_save_failed",
                self.job_id,
                level="WARNING",
                error_code=type(exc).__name__,
                details={"phase": "finish_interaction_cancelled"},
            )

    def poll_interaction(self, *, pump=None) -> str | None:
        """Cooperate with controls; a recheck request never proves verification.

        ``pump`` is used only by a paused checkpoint on the owning worker. The
        mature core remains responsible for polling and deciding when the wait
        has actually ended; a plain None return carries no completion meaning.
        """
        manager = self.manager
        try:
            while True:
                self.checkpoint(pump=pump)
                with manager._condition:
                    control = manager._controls[self.job_id]
                    if control["cancel"]:
                        raise TaskCancelled("cancelled_during_interaction")
                    if control["pause"]:
                        continue
                    if control["skip"]:
                        self.finish_interaction("skip")
                        control["skip"] = control["continue"] = False
                        return "skip"
                    if control["continue"]:
                        control["continue"] = False
                        manager._update(
                            self.job_id,
                            interaction_resolution="recheck_requested",
                            interaction_recheck_requested_at=now(),
                        )
                        return "continue"
                    return None
        except TaskCancelled:
            self._finish_cancelled_interaction()
            raise

    def wait_interaction(self, details, timeout=None, *, pump=None) -> str:
        """Wait for a human decision, optionally servicing an owned event loop.

        ``pump(seconds)`` runs on the waiting worker, outside the control lock.
        It must only process events, never navigate or resolve a challenge.
        """
        if timeout is not None and timeout < 0:
            raise ValueError("interaction timeout cannot be negative")
        manager = self.manager
        deadline = None if timeout is None else time.monotonic() + timeout
        self.begin_interaction(details)
        while True:
            with manager._condition:
                control = manager._controls[self.job_id]
                if control["cancel"]:
                    self._finish_cancelled_interaction()
                    raise TaskCancelled("cancelled_during_interaction")
                if control["continue"] or control["skip"]:
                    action = "skip" if control["skip"] else "continue"
                    self.finish_interaction(action)
                    control["skip"] = control["continue"] = False
                    return action
                paused = control["pause"]
                if not paused and deadline is not None and time.monotonic() >= deadline:
                    self.finish_interaction("timeout_skip")
                    return "skip"
                delay = 0.25
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - time.monotonic()))
                if not paused and pump is None:
                    manager._condition.wait(timeout=delay)
                    continue
            try:
                if paused:
                    self.checkpoint(pump=pump)
                else:
                    pump(delay)
            except Exception as exc:
                with manager._condition:
                    if control["cancel"]:
                        self._finish_cancelled_interaction()
                        raise TaskCancelled("cancelled_during_interaction") from None
                    self.finish_interaction("event_processing_failed")
                    manager._update(
                        self.job_id,
                        interaction_error_type=type(exc).__name__,
                    )
                raise


class TaskManager:
    def __init__(self, state_dir: str | Path, max_workers=3, *, relocations=None):
        from aletheia_nexus.storage_paths import relocate_values

        self.directory = state_directory(state_dir, "tasks")
        self._event_logger = WorkspaceEventLogger(state_dir)
        if (self.directory / ".owner.lock").is_symlink():
            raise ValueError("任务归属锁不能使用符号链接")
        self._owner = _lock_job_owner(self.directory / ".owner.lock", create=True)
        if self._owner is None:
            raise RuntimeError("This workspace already has an active task manager")
        self._condition = Condition(RLock())
        # Existing engines are synchronous and do not share the library's file
        # transaction lock. Queue their material access against physical moves.
        self._materials = Lock()
        self._receipts: dict[str, dict[str, Any]] = {}
        self._controls: dict[str, dict[str, Any]] = {}
        self._futures: dict[str, Any] = {}
        self._cancel_events: dict[str, Event] = {}
        self._cancel_hooks: dict[str, dict[int, Callable[[], object]]] = {}
        self._hook_seq = 0
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="an-workbench"
        )
        self._closed = False
        self.storage_blocked = False
        for path in sorted(self.directory.glob("*.json")):
            try:
                if path.is_symlink():
                    continue
                receipt = json.loads(path.read_text(encoding="utf-8"))
                if relocations:
                    receipt = safe_data(relocate_values(receipt, relocations))
                if receipt.get("schema") != "aletheia-nexus/workbench-task/v1":
                    continue
                if receipt["id"] + ".json" != path.name:
                    continue
                if receipt["status"] not in TERMINAL:
                    receipt.update(
                        status="INTERRUPTED",
                        stage="后台进程已终止；须人工核对后创建恢复任务",
                        interrupted_at=now(),
                        billing_uncertain=bool(
                            receipt.get("billing_uncertain")
                            or receipt["kind"]
                            in {
                                "translation",
                                "research",
                                "planning",
                                "input_normalization",
                            }
                            or (
                                receipt.get("parameters", {}).get("postprocess") or {}
                            ).get("translate_titles")
                            or receipt.get("parameters", {}).get("translate_titles")
                            or (
                                (
                                    (
                                        receipt.get("parameters", {}).get("postprocess")
                                        or {}
                                    ).get("title_translation")
                                    or {}
                                ).get("enabled")
                            )
                            or (
                                (
                                    receipt.get("parameters", {}).get(
                                        "title_translation"
                                    )
                                    or {}
                                ).get("enabled")
                            )
                        ),
                    )
                    receipt.update(_archive_interaction(receipt, "interrupted"))
                    receipt["events"].append({"at": now(), "status": "INTERRUPTED"})
                    receipt = safe_data(receipt)
                    self._save(receipt)
                self._receipts[receipt["id"]] = receipt
            except (ValueError, KeyError, OSError):
                # A damaged receipt remains on disk for diagnostics.
                continue

    def _log_job_event(
        self,
        event: str,
        job_id: str,
        *,
        level: str = "ERROR",
        error_code: str | None = None,
        root_cause: dict | str | None = None,
        details: dict | None = None,
    ) -> None:
        try:
            ws_root = self.directory.parent
            with self._condition:
                receipt = self._receipts.get(job_id, {})
                raw_stage = receipt.get("stage")
                kind = receipt.get("kind")
            stage = (
                sanitize_diagnostic_value(raw_stage, max_str_len=256, workspace=ws_root)
                if isinstance(raw_stage, str)
                else raw_stage
            )
            filtered_details = (
                {
                    k: v
                    for k, v in details.items()
                    if not is_diagnostic_sensitive_key(str(k))
                }
                if isinstance(details, dict)
                else None
            )
            merged_details = (
                {"kind": kind, **(filtered_details or {})} if kind else filtered_details
            )
            self._event_logger.log_event(
                event,
                level=level,
                job_id=job_id,
                stage=stage,
                error_code=error_code,
                root_cause=root_cause,
                details=merged_details,
            )
        except (OSError, ValueError):
            pass

    def _save(self, receipt):
        receipt["updated_at"] = now()
        atomic_json(self.directory / (receipt["id"] + ".json"), receipt)

    def _apply_update(self, job_id, **values):
        with self._condition:
            receipt = self._receipts[job_id]
            if "status" in values and values["status"] != receipt["status"]:
                receipt["events"].append({"at": now(), "status": values["status"]})
            if values.get("status") in TERMINAL:
                values.update(
                    _archive_interaction(
                        receipt, values["status"].lower(), self._controls.get(job_id)
                    )
                )
            receipt.update(safe_data(values))
            return receipt

    def _update(self, job_id, **values):
        with self._condition:
            receipt = self._apply_update(job_id, **values)
            self._save(receipt)

    def submit(
        self,
        kind,
        label,
        items,
        worker,
        *,
        parameters=None,
        resume_of=None,
        job_id: str | None = None,
    ) -> dict:
        with self._condition:
            if self.storage_blocked:
                raise ValueError("存储位置正在切换，请完成后重新启动工作台")
            if self._closed:
                raise RuntimeError("task manager is closed")
            if resume_of is not None and resume_of == job_id:
                raise ValueError("resume_of cannot reference self")
            if resume_of is not None and resume_of not in self._receipts:
                raise ValueError("unknown previous task")
            if job_id is None:
                job_id = uuid4().hex
            else:
                if (
                    not isinstance(job_id, str)
                    or not job_id.strip()
                    or job_id in {".", ".."}
                    or any(c in job_id for c in ("/", "\\", "\x00"))
                    or any(ord(c) < 32 for c in job_id)
                ):
                    raise ValueError("invalid job_id")
                if (
                    self.directory / (job_id + ".json")
                ).resolve().parent != self.directory.resolve():
                    raise ValueError("invalid job_id")
                if job_id in self._receipts:
                    raise ValueError("duplicate job_id")
            receipt = {
                "schema": "aletheia-nexus/workbench-task/v1",
                "id": job_id,
                "kind": kind,
                "label": safe_data(label),
                "items": safe_data(items),
                "parameters": safe_data(parameters or {}),
                "resume_of": resume_of,
                "status": "QUEUED",
                "created_at": now(),
                "total": len(items),
                "current_index": 0,
                "records": [],
                "events": [{"at": now(), "status": "QUEUED"}],
            }
            self._receipts[job_id] = receipt
            self._controls[job_id] = {
                "pause": False,
                "cancel": False,
                "skip": False,
                "continue": False,
            }
            self._cancel_events[job_id] = Event()
            self._cancel_hooks[job_id] = {}
            self._save(receipt)
            self._futures[job_id] = self._pool.submit(self._run, job_id, worker)
            return deepcopy(receipt)

    def _run(self, job_id, worker):
        context = TaskContext(self, job_id)
        owns_materials = False
        try:
            context.checkpoint()
            if self._receipts[job_id]["kind"] in {
                "acquisition",
                "acquire",
                "si_acquisition",
                "parse",
                "research",
                "rename",
                "import",
                "organize",
                "rollback",
            }:
                if not self._materials.acquire(blocking=False):
                    with self._condition:
                        control = self._controls[job_id]
                        if not control["pause"] and not control["cancel"]:
                            self._update(
                                job_id,
                                stage="排队等待文献库与浏览器资源空闲（不会抢占正在运行的任务）",
                                waiting_reason="materials_lock",
                            )
                    while not self._materials.acquire(timeout=0.25):
                        context.checkpoint()
                owns_materials = True
                context.checkpoint()
            running_updates: dict[str, Any] = {"status": "RUNNING"}
            with self._condition:
                if self._receipts[job_id].get("waiting_reason") == "materials_lock":
                    running_updates["waiting_reason"] = None
                    running_updates["stage"] = None
            self._update(job_id, **running_updates)
            result = worker(context)
            if callable(result):
                callable_error = {
                    "type": "ValueError",
                    "code": "worker_returned_callable",
                    "cause_type": "ValueError",
                    "http_status": None,
                    "errno": None,
                    "message": "Worker returned a callable instead of executing it",
                }
                try:
                    self._log_job_event(
                        "job_failed",
                        job_id,
                        error_code="worker_returned_callable",
                        root_cause=callable_error,
                    )
                except Exception:
                    pass
                self._update(
                    job_id, status="FAILED", finished_at=now(), error=callable_error
                )
                return
            # A cancellation requested during an indivisible operation does not
            # undo a completed file transaction or hide delivered results.
            with self._condition:
                statuses = {r["status"] for r in self._receipts[job_id]["records"]}
            state = result.get("status") if isinstance(result, dict) else None
            _incomplete_si_tokens = {
                "SI_INCOMPLETE",
                "FILE_LIMIT",
                "DISCOVERY_INCOMPLETE",
                "FILE_CONFLICT",
            }
            _progress_tokens = {
                "VERIFIED",
                "COMPLETED",
                "PARTIAL",
                "PERSISTENCE_INCOMPLETE",
                "REGISTERED",
                "SAVED",
                "REUSED",
            }

            def _has_result_progress(res_obj: object) -> bool:
                if statuses & _progress_tokens:
                    return True
                if not isinstance(res_obj, dict):
                    return False
                if (
                    int(res_obj.get("saved_count") or 0) > 0
                    or int(res_obj.get("reused_count") or 0) > 0
                ):
                    return True
                for it in res_obj.get("items") or ():
                    if not isinstance(it, dict):
                        continue
                    if it.get("status") in _progress_tokens:
                        return True
                    if any(
                        isinstance(att, dict)
                        and att.get("status") in {"SAVED", "REUSED"}
                        for att in (it.get("items") or ())
                    ):
                        return True
                    supp_it = it.get("supplements")
                    if isinstance(supp_it, dict) and any(
                        isinstance(att, dict)
                        and att.get("status") in {"SAVED", "REUSED"}
                        for att in (supp_it.get("items") or ())
                    ):
                        return True
                return False

            def _result_discovery_complete(res_obj: object) -> bool:
                if not isinstance(res_obj, dict):
                    return True
                from aletheia_nexus.services.supplement_evidence import (
                    discovery_allows_completion,
                    has_verified_selection,
                )

                if res_obj.get("discovery_incomplete") and not (
                    res_obj.get("si_coverage_warning_count")
                    and any(
                        isinstance(it, dict) and has_verified_selection(it)
                        for it in res_obj.get("items") or ()
                    )
                ):
                    return False

                top_inv = res_obj.get("inventory")
                if isinstance(top_inv, dict) and isinstance(
                    top_inv.get("discovery"), dict
                ):
                    if not discovery_allows_completion(top_inv):
                        return False
                for it in res_obj.get("items") or ():
                    if not isinstance(it, dict):
                        continue
                    if has_verified_selection(it):
                        continue
                    if it.get("discovery_incomplete"):
                        return False
                    it_inv = it.get("inventory")
                    if isinstance(it_inv, dict) and isinstance(
                        it_inv.get("discovery"), dict
                    ):
                        if not discovery_allows_completion(it_inv):
                            return False
                    it_supp = it.get("supplements")
                    if isinstance(it_supp, dict):
                        if (
                            has_verified_selection(it_supp)
                            and it.get("si_task_status") == "COMPLETED"
                        ):
                            continue
                        if it_supp.get("discovery_incomplete"):
                            return False
                        supp_inv = it_supp.get("inventory")
                        if isinstance(supp_inv, dict) and isinstance(
                            supp_inv.get("discovery"), dict
                        ):
                            if not discovery_allows_completion(supp_inv):
                                return False
                return True

            def _result_has_needs_review(res_obj: object) -> bool:
                if state == "NEEDS_REVIEW" or bool(
                    statuses & {"NEEDS_REVIEW", "FILE_CONFLICT"}
                ):
                    return True
                if not isinstance(res_obj, dict):
                    return False
                if res_obj.get("needs_review"):
                    return True
                for it in res_obj.get("items") or ():
                    if not isinstance(it, dict):
                        continue
                    if (
                        it.get("needs_review")
                        or it.get("status") in {"NEEDS_REVIEW", "FILE_CONFLICT"}
                        or it.get("si_status") in {"NEEDS_REVIEW", "FILE_CONFLICT"}
                    ):
                        return True
                    supp_it = it.get("supplements")
                    if isinstance(supp_it, dict) and (
                        supp_it.get("needs_review")
                        or supp_it.get("status") in {"NEEDS_REVIEW", "FILE_CONFLICT"}
                    ):
                        return True
                return False

            needs_review = _result_has_needs_review(result)
            if (
                needs_review
                and isinstance(result, dict)
                and not result.get("needs_review")
            ):
                result = {**result, "needs_review": True}
            discovery_ok = _result_discovery_complete(result)

            if (
                self._receipts[job_id]["kind"] == "si_acquisition"
                and state == "INTERACTION_REQUIRED"
            ):
                # The live wait has ended; keep the retained browser page and
                # native reason in result, but never mark undelivered SI done.
                state = "FAILED"
            if state == "ROLLBACK_REQUIRED":
                self._update(job_id, needs_recovery=True)
                state = "FAILED"
            elif state == "SKIPPED_TOO_LARGE":
                state = "PARTIAL"
            elif state == "PERSISTENCE_INCOMPLETE":
                state = "PARTIAL"
            elif state == "NEEDS_REVIEW":
                state = "PARTIAL" if _has_result_progress(result) else "FAILED"
            elif state in _incomplete_si_tokens:
                state = "PARTIAL" if _has_result_progress(result) else "FAILED"
            elif state == "SI_NOT_FOUND":
                if discovery_ok:
                    state = "COMPLETED"
                else:
                    state = "PARTIAL" if _has_result_progress(result) else "FAILED"
            elif state == "ROLLED_BACK":
                state = (
                    "COMPLETED"
                    if self._receipts[job_id]["kind"] == "rollback"
                    else "FAILED"
                )
            if state == "COMPLETED" and (
                statuses
                & ({"PERSISTENCE_INCOMPLETE", "NEEDS_REVIEW"} | _incomplete_si_tokens)
                or needs_review
                or not discovery_ok
                or (isinstance(result, dict) and result.get("persistence_incomplete"))
            ):
                state = "PARTIAL" if _has_result_progress(result) else "FAILED"
            if state not in {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}:
                if state in _incomplete_si_tokens:
                    state = "PARTIAL" if _has_result_progress(result) else "FAILED"
                else:
                    state = (
                        "PARTIAL"
                        if (
                            statuses
                            & (
                                {
                                    "FAILED",
                                    "SKIPPED",
                                    "SKIPPED_TOO_LARGE",
                                    "PARTIAL",
                                    "PERSISTENCE_INCOMPLETE",
                                    "NEEDS_REVIEW",
                                }
                                | _incomplete_si_tokens
                            )
                            or needs_review
                            or not discovery_ok
                        )
                        else "COMPLETED"
                    )
            finish_updates: dict[str, Any] = {
                "status": state,
                "result": result,
                "finished_at": now(),
            }
            if needs_review:
                finish_updates["needs_review"] = True
            self._update(job_id, **finish_updates)
        except TaskCancelled:
            with self._condition:
                current_receipt = self._receipts[job_id]
                cancel_updates: dict[str, Any] = {
                    "status": "CANCELLED",
                    "finished_at": now(),
                    "stage": "已在安全边界取消；已完成结果保留",
                }
                if current_receipt.get("result") is None:
                    projected = _project_cancelled_partial_result(current_receipt)
                    if projected is not None:
                        cancel_updates["result"] = projected
                receipt = self._apply_update(job_id, **cancel_updates)
                try:
                    self._save(receipt)
                except OSError as exc:
                    self._log_job_event(
                        "task_receipt_save_failed",
                        job_id,
                        level="WARNING",
                        error_code=type(exc).__name__,
                        details={"phase": "task_cancelled_finalize"},
                    )
        except Exception as exc:
            error: dict | None = None
            try:
                summary = summarize_exception(exc)
                redacted = redact_sensitive(summary, max_str_len=1200)
                if isinstance(redacted, dict):
                    error = redacted
            except Exception:
                error = None
            if error is None:
                cause = getattr(exc, "__cause__", None) or getattr(
                    exc, "__context__", None
                )
                error = {
                    "type": type(exc).__name__,
                    "code": type(exc).__name__,
                    "cause_type": type(
                        cause if isinstance(cause, BaseException) else exc
                    ).__name__,
                    "http_status": None,
                    "errno": None,
                    "message": f"{type(exc).__name__} (diagnostic summary unavailable)",
                }
            try:
                self._log_job_event(
                    "job_failed",
                    job_id,
                    error_code=str(error.get("code") or type(exc).__name__),
                    root_cause=error,
                )
            except Exception:
                pass
            self._update(
                job_id,
                status="FAILED",
                finished_at=now(),
                error=error,
            )
        finally:
            with self._condition:
                self._cancel_hooks.pop(job_id, None)
            if owns_materials:
                self._materials.release()

    def _cancel_event(self, job_id: str) -> Event:
        with self._condition:
            return self._cancel_events.setdefault(job_id, Event())

    def _register_cancel_hook(
        self, job_id: str, callback: Callable[[], object]
    ) -> Callable[[], None]:
        token = 0
        already_cancelled = False
        with self._condition:
            controls = self._controls.get(job_id) or {}
            ev = self._cancel_events.setdefault(job_id, Event())
            if self._closed or controls.get("cancel") or ev.is_set():
                already_cancelled = True
            else:
                self._hook_seq += 1
                token = self._hook_seq
                self._cancel_hooks.setdefault(job_id, {})[token] = callback
        if already_cancelled:
            try:
                callback()
            except Exception:
                pass
            return lambda: None

        def unregister() -> None:
            with self._condition:
                hooks = self._cancel_hooks.get(job_id)
                if hooks is not None:
                    hooks.pop(token, None)

        return unregister

    def list(self) -> list[dict]:
        with self._condition:
            return deepcopy(
                sorted(
                    self._receipts.values(), key=lambda r: r["created_at"], reverse=True
                )
            )

    def get(self, job_id: str) -> dict:
        with self._condition:
            return deepcopy(self._receipts[job_id])

    def diagnostic_summary(self, job_id: str) -> dict:
        """Return an allowlist-projected, sanitized summary without mutating disk receipts."""
        with self._condition:
            receipt = deepcopy(self._receipts[job_id])
        return project_task_for_diagnostics(receipt, workspace=self.directory.parent)

    def diagnostic_summaries(self) -> builtins.list[dict]:
        """Return allowlist-projected diagnostic summaries for all tracked tasks."""
        with self._condition:
            receipts = deepcopy(
                sorted(
                    self._receipts.values(), key=lambda r: r["created_at"], reverse=True
                )
            )
        ws_root = self.directory.parent
        return [
            project_task_for_diagnostics(receipt, workspace=ws_root)
            for receipt in receipts
        ]

    def control(self, job_id: str, action: str) -> dict:
        hooks_to_run = []
        with self._condition:
            receipt = self._receipts[job_id]
            if receipt["status"] in TERMINAL:
                raise ValueError(
                    "A finished task cannot be resumed automatically; create a reviewed recovery task"
                )
            controls = self._controls[job_id]
            if action == "pause":
                if not controls["pause"]:
                    controls["stage_before_pause"] = receipt.get("stage")
                controls["pause"] = True
                self._apply_update(
                    job_id,
                    status="PAUSE_REQUESTED",
                    stage="将在当前操作结束后的安全边界暂停",
                )
            elif action == "resume":
                controls["pause"] = False
                if (
                    not controls["cancel"]
                    and receipt.get("interaction") is not None
                    and receipt["status"] in {"PAUSED", "PAUSE_REQUESTED"}
                ):
                    self._apply_update(
                        job_id,
                        status="INTERACTION_REQUIRED",
                        stage=controls.get("stage_before_pause"),
                    )
            elif action == "cancel":
                from .task_view import task_stage_text

                controls["cancel"] = True
                self._cancel_events.setdefault(job_id, Event()).set()
                hooks_to_run = list((self._cancel_hooks.get(job_id) or {}).values())
                self._apply_update(
                    job_id,
                    status="CANCEL_REQUESTED",
                    stage=task_stage_text({**receipt, "status": "CANCEL_REQUESTED"}),
                )
            elif action in {"skip", "continue"}:
                controls[action] = True
            else:
                raise ValueError("unsupported task control")
            receipt["events"].append({"at": now(), "action": action})
            try:
                self._save(receipt)
            except OSError as exc:
                if action != "cancel":
                    raise
                self._log_job_event(
                    "task_receipt_save_failed",
                    job_id,
                    level="WARNING",
                    error_code=type(exc).__name__,
                    details={"phase": "control_cancel"},
                )
            finally:
                self._condition.notify_all()
            snapshot = deepcopy(receipt)
        for hook in hooks_to_run:
            try:
                hook()
            except Exception:
                pass
        return snapshot

    def close(self, wait=False):
        with self._condition:
            self._closed = True
            for controls in self._controls.values():
                controls["cancel"] = True
            for ev in self._cancel_events.values():
                ev.set()
            hooks_to_run = [
                hook for hooks in self._cancel_hooks.values() for hook in hooks.values()
            ]
            self._condition.notify_all()
        for hook in hooks_to_run:
            try:
                hook()
            except Exception:
                pass
        self._pool.shutdown(wait=wait, cancel_futures=False)
        # Retain ownership until workers actually terminate, even after UI close.
        if wait or all(f.done() for f in self._futures.values()):
            self._owner.close()
