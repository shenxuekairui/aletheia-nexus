"""Shared workbench fixtures, fake stores, and real TaskManager wait helpers."""

from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.research import WorkbenchResearch
from an_testkit.pdf import write_pdf


class Library:
    def __init__(self, root, rows):
        self.root, self.rows = root, rows

    def get(self, key):
        return next(r for r in self.rows if r["id"] == key)

    def scan(self):
        return {"items": self.rows}

    def update_metadata(self, key, **fields):
        self.get(key).setdefault("metadata", {}).update(fields)


@pytest.fixture
def research(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    rows = []
    for key, title in (("p1", "Alpha catalysis"), ("p2", "Beta measurement")):
        incoming = tmp_path / (key + ".pdf")
        write_pdf(
            incoming,
            [
                [
                    (50, 730, 15, title),
                    (50, 650, 12, "A sample was measured at 25 C for 2 h."),
                ]
            ],
            title=title,
        )
        pdf = register_local_pdf(incoming, output_dir=root, title=title)
        rows.append(
            {
                "id": key,
                "pdf_path": str(pdf),
                "sidecar_path": str(acquisition_sidecar_path(pdf)),
                "attachments": [],
            }
        )
    service = WorkbenchResearch(Library(root, rows), tmp_path / "workspace")
    yield service
    service.close()


class FakeStore:
    def __init__(self):
        self.values, self.reads, self.writes = {}, [], []

    def read(self, target):
        self.reads.append(target)
        return self.values.get(target)

    def write(self, target, value):
        self.writes.append(target)
        self.values[target] = value


def wait_job(jobs, job_id: str, timeout: float = 10.0, poll_interval: float = 0.02):
    """Poll TaskManager.get(job_id) until the job reaches a terminal status."""
    deadline = time.monotonic() + timeout
    while True:
        receipt = jobs.get(job_id)
        if receipt is not None and receipt.get("status") in TERMINAL:
            return receipt
        if time.monotonic() >= deadline:
            status = receipt.get("status") if receipt is not None else None
            raise TimeoutError(
                f"Job {job_id!r} did not reach a terminal status within {timeout}s (last={status!r})"
            )
        time.sleep(poll_interval)


@contextmanager
def workbench_app_context(
    tmp_path: Path,
    *,
    library_dir: Path | None = None,
    workspace_dir: Path | None = None,
    library_state_dir: Path | None = None,
):
    """Create a real AppContext via create_context and reliably close jobs and research."""
    from aletheia_nexus.ui_cli import create_context
    from aletheia_nexus.workbench.file_delivery import FileRegistry
    from aletheia_nexus.workbench.web.drafts import DraftStore
    from aletheia_nexus.workbench.web.live import ClientSnapshotHub
    from aletheia_nexus.workbench.web.selection import SelectionBasket
    from aletheia_nexus.workbench.web.shell import AppContext

    lib = library_dir or (tmp_path / "lib")
    ws = workspace_dir or (tmp_path / "ws")
    lib.mkdir(parents=True, exist_ok=True)
    raw = create_context(lib, ws, library_state_dir=library_state_dir)
    try:
        leased = raw.lease()
        drafts = DraftStore(ws, leased.library.root)
        yield AppContext(
            raw_context=raw,
            lease=leased,
            files=FileRegistry([leased.library.root, ws]),
            drafts=drafts,
            basket=SelectionBasket(leased, drafts),
            hub=ClientSnapshotHub(leased, client=None),
        )
    finally:
        try:
            raw.jobs.close(wait=True)
        finally:
            if hasattr(raw, "research"):
                raw.research.close()
