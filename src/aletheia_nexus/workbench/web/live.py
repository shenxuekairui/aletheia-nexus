"""Single per-client live job snapshot dispatcher replacing scattered ui.timers."""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.jobs import TERMINAL


def job_snapshot_digest(jobs: list[dict[str, Any]]) -> str:
    """Compute a deterministic digest of task states relevant to UI views."""
    compact = [
        {
            "id": j.get("id"),
            "status": j.get("status"),
            "stage": j.get("stage"),
            "progress": j.get("progress"),
            "current_index": j.get("current_index"),
            "total": j.get("total"),
            "current_item": j.get("current_item"),
            "interaction": j.get("interaction"),
            "records_len": len(j.get("records") or []),
            "updated_at": j.get("updated_at"),
        }
        for j in jobs
    ]
    encoded = json.dumps(compact, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_job_counts(jobs: list[dict[str, Any]]) -> dict[str, int]:
    active = [j for j in jobs if j.get("status") not in TERMINAL]
    interaction = [j for j in active if j.get("status") == "INTERACTION_REQUIRED"]
    return {
        "total": len(jobs),
        "active_count": len(active),
        "interaction_count": len(interaction),
    }


class ClientSnapshotHub:
    """Owns at most one ui.timer per browser client and fans out changed snapshots."""

    def __init__(self, ctx, client=None, *, interval: float = 1.5):
        self.ctx = ctx
        self.client = client
        self.interval = interval
        self._shell_subscribers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._page_subscribers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._last_digest: str | None = None
        self._last_snapshot: dict[str, Any] | None = None
        self._timer = None
        self._busy = False
        self._closed = False

    def subscribe_shell(
        self, key: str, callback: Callable[[dict[str, Any]], Any]
    ) -> Callable[[], None]:
        self._shell_subscribers[key] = callback
        return lambda: self._shell_subscribers.pop(key, None)

    def subscribe_page(
        self, key: str, callback: Callable[[dict[str, Any]], Any]
    ) -> Callable[[], None]:
        self._page_subscribers[key] = callback
        return lambda: self._page_subscribers.pop(key, None)

    def clear_page_subscribers(self) -> None:
        self._page_subscribers.clear()

    def latest_snapshot(self) -> dict[str, Any]:
        if self._last_snapshot is None:
            jobs = self.ctx.jobs.list()
            self._last_digest = job_snapshot_digest(jobs)
            self._last_snapshot = {
                "jobs": jobs,
                "digest": self._last_digest,
                **compute_job_counts(jobs),
            }
        return self._last_snapshot

    async def poll_once(self, *, force: bool = False) -> bool:
        if self._closed or self._busy:
            return False
        if self.client is not None and getattr(self.client, "is_deleted", False):
            self.stop()
            return False
        storage = getattr(self.ctx, "storage", None)
        if storage is not None and storage.restart_required:
            self.stop()
            # Other open tabs must also abandon their previous lease.
            if self.client is not None:
                self.client.run_javascript("window.location.reload()")
            return False
        if storage is not None and storage.busy:
            return False
        self._busy = True
        try:
            jobs = self.ctx.jobs.list()
            digest = job_snapshot_digest(jobs)
            if not force and digest == self._last_digest:
                return False
            self._last_digest = digest
            snapshot = {
                "jobs": jobs,
                "digest": digest,
                **compute_job_counts(jobs),
            }
            self._last_snapshot = snapshot
            for callback in (
                *list(self._shell_subscribers.values()),
                *list(self._page_subscribers.values()),
            ):
                if self._closed or (
                    self.client is not None
                    and getattr(self.client, "is_deleted", False)
                ):
                    break
                result = callback(snapshot)
                if inspect.isawaitable(result):
                    await result
            return True
        finally:
            self._busy = False

    def start(self) -> None:
        if self._timer is not None or self._closed:
            return
        from nicegui import ui

        self._timer = ui.timer(self.interval, self.poll_once)
        if self.client is not None and hasattr(self.client, "on_delete"):
            self.client.on_delete(self.stop)

    def stop(self) -> None:
        self._closed = True
        self._shell_subscribers.clear()
        self._page_subscribers.clear()
        if self._timer is not None:
            try:
                self._timer.deactivate()
            except Exception:
                pass
            self._timer = None
