"""Single-existing-Edge access and explicit cooperative benchmark controls."""

from __future__ import annotations

import json
import time
from urllib.parse import urlsplit


def safe(value):
    from aletheia_nexus.core.urls import redact_url_for_record

    if isinstance(value, dict):
        return {key: safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe(item) for item in value]
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return redact_url_for_record(value)
    return value


def save(path, value):
    temporary = path.with_name(path.name + ".pending")
    temporary.write_text(
        json.dumps(safe(value), ensure_ascii=False, indent=2, default=str) + "\n",
        "utf-8",
    )
    # Windows observers may briefly hold a read handle without DELETE sharing.
    # Keep the complete pending event and retry the same atomic replacement.
    for attempt in range(20):
        try:
            temporary.replace(path)
            break
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.025)


class BenchmarkContext:
    def __init__(self, root):
        self.root = root
        self.case = self.stage = None
        self.wait_started = None
        self.wait_seconds = 0.0

    def state(self, status, **details):
        event = {
            "time": time.time(),
            "case": self.case,
            "stage": self.stage,
            "status": status,
            **details,
        }
        save(self.root / "state.json", event)
        with (self.root / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(safe(event), ensure_ascii=False, default=str) + "\n"
            )

    def checkpoint(self, **_):
        from aletheia_nexus.workbench.jobs import TaskCancelled

        if (self.root / "cancel").exists():
            raise TaskCancelled()

    def begin_interaction(self, details):
        if self.wait_started is None:
            self.wait_started = time.monotonic()
        self.state("WAITING_FOR_USER", **details)

    def finish_interaction(self, resolution):
        if self.wait_started is not None:
            self.wait_seconds += time.monotonic() - self.wait_started
            self.wait_started = None
        self.state("RUNNING", resolution=resolution)

    def poll_interaction(self, **_):
        self.checkpoint()
        control = self.root / "control.txt"
        if control.exists() and control.read_text("utf-8").strip() == "skip":
            control.unlink()
            return "skip"
        return None

    def wait_interaction(self, details, timeout=None, pump=None):
        self.begin_interaction(details)
        started = time.monotonic()
        while timeout is None or time.monotonic() - started < timeout:
            if self.poll_interaction() == "skip":
                self.finish_interaction("explicit_skip")
                return "skip"
            control = self.root / "control.txt"
            if control.exists() and control.read_text("utf-8").strip() == "continue":
                control.unlink()
                self.finish_interaction("explicit_recheck")
                return "continue"
            if pump:
                pump(0.25)
            else:
                time.sleep(0.25)
        self.finish_interaction("timeout")
        return None


def existing_edge(profile="human-handoff"):
    from aletheia_nexus.acquire.access import BrowserAccessConfig, browser_profile_dir
    from aletheia_nexus.acquire.access.browser import BrowserSession
    from aletheia_nexus.acquire.access.browser_engine.launcher import _active_endpoint

    base = BrowserAccessConfig(profile_name=profile, channel="msedge")
    endpoint = None
    for attempt in range(3):
        endpoint = _active_endpoint(browser_profile_dir(base))
        if endpoint:
            break
        if attempt < 2:
            time.sleep(0.5)
    if not endpoint:
        raise RuntimeError(
            "Original AN Edge control endpoint is unavailable; benchmark will not launch another browser"
        )
    return BrowserSession(
        BrowserAccessConfig(
            profile_name=profile,
            channel="msedge",
            cdp_endpoint=f"http://127.0.0.1:{urlsplit(endpoint).port}",
            cdp_resume_existing_page=False,
        )
    )
