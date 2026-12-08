"""Centralized test marker gates, web UI marker injection, and slow-test reminders."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_GATES = {
    "browser_live": "AN_RUN_BROWSER_SMOKE",
    "browser_visible": "AN_RUN_VISIBLE_BROWSER_SMOKE",
    "ocr": "AN_RUN_OCR_SMOKE",
    "image_ocr": "AN_RUN_IMAGE_OCR_SMOKE",
}
_WEB = (Path(__file__).parent / "workbench" / "web").resolve()
_SLOW_THRESHOLD_SECONDS = 3.0
_SLOW_EXEMPT_MARKERS = frozenset(
    {"slow", "browser_live", "browser_visible", "ocr", "image_ocr"}
)
_UNMARKED_SLOW_KEY = pytest.StashKey[list[tuple[str, float]]]()


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_UNMARKED_SLOW_KEY] = []


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    for item in items:
        if Path(item.path).resolve().is_relative_to(_WEB):
            item.add_marker(pytest.mark.ui)
        for marker, env in _GATES.items():
            if marker in item.keywords and os.environ.get(env) != "1":
                item.add_marker(pytest.mark.skip(reason=f"set {env}=1 to run"))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]):
    outcome = yield
    report = outcome.get_result()
    if (
        report.when == "call"
        and report.passed
        and report.duration > _SLOW_THRESHOLD_SECONDS
        and not (_SLOW_EXEMPT_MARKERS & item.keywords.keys())
    ):
        item.config.stash.setdefault(_UNMARKED_SLOW_KEY, []).append(
            (item.nodeid, report.duration)
        )


def pytest_terminal_summary(
    terminalreporter, exitstatus: int, config: pytest.Config
) -> None:
    slow_items = config.stash.get(_UNMARKED_SLOW_KEY, [])
    if not slow_items:
        return
    terminalreporter.section("Unmarked slow tests (>3.0s)", sep="-")
    for nodeid, duration in sorted(slow_items, key=lambda pair: -pair[1]):
        terminalreporter.write_line(
            f"  {duration:5.2f}s  {nodeid}  (consider adding @pytest.mark.slow)"
        )
