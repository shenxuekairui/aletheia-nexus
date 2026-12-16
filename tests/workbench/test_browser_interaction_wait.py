"""Human control waits service an owned event loop without locking UI controls."""

import json
import os
import time
from threading import Event, Thread, get_ident
from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access import BrowserAccessConfig, BrowserSession
from aletheia_nexus.acquire.access.browser_engine.runtime import fixed_portable_browser
from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport
from aletheia_nexus.workbench.jobs import TaskCancelled, TaskManager
from aletheia_nexus.workbench.supplement_interaction import SIInteraction, SIWaitStopped


def terminal(manager, job_id):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        receipt = manager.get(job_id)
        if receipt["status"] in {"COMPLETED", "CANCELLED", "FAILED"}:
            return receipt
        time.sleep(0.01)
    raise AssertionError(manager.get(job_id))


def test_event_pump_runs_on_waiting_worker_outside_task_control_lock(tmp_path):
    manager = TaskManager(tmp_path)
    processed = []

    def work(context):
        owner = get_ident()

        def pump(seconds):
            processed.append((get_ident(), seconds))
            completed = Event()

            def continue_from_ui():
                manager.control(context.job_id, "continue")
                completed.set()

            thread = Thread(target=continue_from_ui)
            thread.start()
            assert completed.wait(1), "event pump held the task control lock"
            thread.join()

        action = context.wait_interaction({"stage": "fixture"}, pump=pump)
        assert processed[0][0] == owner
        return {"decision": action}

    try:
        job = manager.submit("fixture", "wait", [], work)
        receipt = terminal(manager, job["id"])
        assert receipt["status"] == "COMPLETED", receipt
        assert receipt["result"]["decision"] == "continue"
        assert processed[0][1] == 0.25
    finally:
        manager.close(wait=True)


@pytest.mark.parametrize("action", ["skip", "cancel", "cancel_and_continue", "timeout"])
def test_pumped_wait_preserves_skip_cancel_timeout_and_cancel_priority(
    tmp_path, action
):
    manager = TaskManager(tmp_path)

    def work(context):
        def pump(seconds):
            if action == "timeout":
                time.sleep(seconds)
            elif action == "cancel_and_continue":
                with manager._condition:
                    manager.control(context.job_id, "cancel")
                    manager.control(context.job_id, "continue")
            else:
                manager.control(context.job_id, action)

        decision = context.wait_interaction(
            {"stage": "fixture"},
            timeout=0.02 if action == "timeout" else None,
            pump=pump,
        )
        return {"decision": decision}

    try:
        job = manager.submit("fixture", "wait", [], work)
        receipt = terminal(manager, job["id"])
        if action.startswith("cancel"):
            assert receipt["status"] == "CANCELLED"
        else:
            assert receipt["result"]["decision"] == "skip"
            assert receipt["interaction_resolution"] == (
                "timeout_skip" if action == "timeout" else "skip"
            )
    finally:
        manager.close(wait=True)


@pytest.mark.parametrize(
    "action,expected", [("resume", "COMPLETED"), ("cancel", "CANCELLED")]
)
def test_pause_after_human_continue_keeps_events_and_controls_responsive(
    tmp_path, action, expected
):
    manager = TaskManager(tmp_path)
    paused_pump = Event()

    def work(context):
        def interact_pump(seconds):
            manager.control(context.job_id, "pause")
            manager.control(context.job_id, "continue")

        assert context.wait_interaction({}, pump=interact_pump) == "continue"

        def pause_pump(seconds):
            paused_pump.set()
            time.sleep(seconds)

        context.checkpoint(pump=pause_pump)
        return {"resumed": True}

    try:
        job = manager.submit("fixture", "wait", [], work)
        assert paused_pump.wait(2)
        assert manager.get(job["id"])["status"] == "PAUSED"
        manager.control(job["id"], action)
        assert terminal(manager, job["id"])["status"] == expected
    finally:
        manager.close(wait=True)


def test_failed_pump_is_a_real_task_failure_without_raw_url_in_diagnostics(tmp_path):
    manager = TaskManager(tmp_path)

    def work(context):
        def pump(seconds):
            raise RuntimeError("https://private:password@example.test/?ticket=secret")

        return context.wait_interaction({}, pump=pump)

    try:
        job = manager.submit("fixture", "wait", [], work)
        receipt = terminal(manager, job["id"])
        assert receipt["status"] == "FAILED"
        assert receipt["interaction_resolution"] == "event_processing_failed"
        assert receipt["interaction_error_type"] == "RuntimeError"
        assert "password" not in json.dumps(receipt)
    finally:
        manager.close(wait=True)


@pytest.mark.parametrize("paused", [False, True])
def test_cancel_wins_over_simultaneous_event_pump_error(tmp_path, paused):
    manager = TaskManager(tmp_path)

    def work(context):
        def pump(seconds):
            manager.control(context.job_id, "cancel")
            raise RuntimeError("browser closed")

        if paused:
            manager.control(context.job_id, "pause")
            context.checkpoint(pump=pump)
        else:
            context.wait_interaction({}, pump=pump)

    try:
        job = manager.submit("fixture", "wait", [], work)
        assert terminal(manager, job["id"])["status"] == "CANCELLED"
    finally:
        manager.close(wait=True)


def test_session_event_pump_only_waits_on_a_live_page_and_checks_owner_thread(
    monkeypatch,
):
    waits = []
    sleeps = []
    monkeypatch.setattr(
        "aletheia_nexus.acquire.access.browser.time.sleep", sleeps.append
    )
    session = BrowserSession()
    closed = SimpleNamespace(is_closed=lambda: True)
    page = SimpleNamespace(is_closed=lambda: False, wait_for_timeout=waits.append)
    session._context = SimpleNamespace(pages=[closed, page])
    session._event_thread_id = get_ident()
    session.pump_events(0.025)
    assert waits == [25]
    assert sleeps == []

    errors = []

    def foreign_thread():
        try:
            session.pump_events(0.01)
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=foreign_thread)
    worker.start()
    worker.join(1)
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    assert waits == [25]
    session._context.pages = [closed]
    # P1-03: when no live page remains in the context, pump_events falls back
    # cleanly to time.sleep instead of crashing the PAUSED/waiting worker.
    session.pump_events(0.01)
    assert waits == [25]
    assert sleeps == [0.01]


def test_dormant_event_pump_never_starts_a_browser(monkeypatch):
    sleeps = []
    monkeypatch.setattr(
        "aletheia_nexus.acquire.access.browser.time.sleep", sleeps.append
    )
    session = BrowserSession()
    session.pump_events(0.01)
    assert sleeps == [0.01] and not session.active
    with pytest.raises(ValueError, match="finite"):
        session.pump_events(float("inf"))


@pytest.mark.browser_live
@pytest.mark.parametrize("pumped", [False, True], ids=["legacy-blocking", "event-pump"])
def test_ordinary_submit_completes_before_ui_continue_only_with_event_pump(
    tmp_path, pumped
):
    pytest.importorskip("playwright.sync_api")
    manager = TaskManager(tmp_path / "tasks")
    waiting, submitted = Event(), Event()
    observations = []
    fixture_origin = "https://an-interaction.example.test"

    def work(context):
        config = BrowserAccessConfig(
            profile_root=tmp_path / "fresh-profile",
            executable_path=os.environ.get("AN_TEST_BROWSER_EXECUTABLE")
            or fixed_portable_browser(),
            launch_mode="managed",
            headless=True,
            interactive=False,
            navigation_timeout=10,
        )
        with BrowserSession(config) as session:
            browser_context = session._ensure_started()

            def fixture(route):
                path = route.request.url.removeprefix(fixture_origin)
                if path == "/completed":
                    route.fulfill(body="complete", content_type="text/plain")
                    submitted.set()
                elif path == "/submit":
                    assert route.request.method == "POST"
                    route.fulfill(body="accepted", content_type="text/plain")
                else:
                    route.fulfill(
                        content_type="text/html",
                        body="""<!doctype html><title>Local ordinary form fixture</title>
                        <button id="submit">Submit a normal request</button>
                        <script>document.querySelector('#submit').onclick = async () => {
                          await fetch('/submit', {method: 'POST', body: 'fixture'});
                          await fetch('/completed');
                        };</script>""",
                    )

            # This fixture never continues a request to a network. Production URL
            # guards remain installed; only this exact test origin is fulfilled.
            browser_context.route(fixture_origin + "/**", fixture)
            page = browser_context.new_page()
            page.goto(fixture_origin + "/form", wait_until="domcontentloaded")
            page.evaluate(
                "setTimeout(() => document.querySelector('#submit').click(), 200)"
            )
            waiting.set()
            action = context.wait_interaction(
                {"stage": "ordinary_local_form"},
                timeout=6,
                pump=session.pump_events if pumped else None,
            )
            observed = submitted.is_set()
            observations.append(
                {
                    "mode": "event-pump" if pumped else "legacy-blocking",
                    "submitted_before_continue": observed,
                    "browser_version": browser_context.browser.version,
                }
            )
            return {"decision": action, "submitted_before_continue": observed}

    try:
        job = manager.submit("fixture", "local form submission", [], work)
        startup_deadline = time.monotonic() + 20
        while not waiting.wait(0.05):
            receipt = manager.get(job["id"])
            assert receipt["status"] not in {"FAILED", "CANCELLED"}, receipt
            assert time.monotonic() < startup_deadline, receipt
        if pumped:
            assert submitted.wait(4), "the dispatcher stalled during the human wait"
        else:
            assert not submitted.wait(0.75), (
                "legacy blocking unexpectedly serviced events"
            )
        manager.control(job["id"], "continue")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            receipt = manager.get(job["id"])
            if receipt["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.01)
        assert receipt["status"] == "COMPLETED", receipt
        assert receipt["result"]["submitted_before_continue"] is pumped
        assert receipt["result"]["decision"] == "continue"
        print(json.dumps(observations[0], ensure_ascii=False))
    finally:
        manager.close(wait=True)


@pytest.mark.parametrize("action", [None, "continue", "skip", "cancel"])
def test_si_wait_shares_mature_poll_controls_and_does_not_treat_continue_as_clear(
    action,
):
    events = []

    def poll(**_):
        if action == "cancel":
            raise TaskCancelled("cancelled_during_interaction")
        return action

    context = SimpleNamespace(
        checkpoint=lambda **_: None,
        begin_interaction=lambda details: events.append(details),
        poll_interaction=poll,
        finish_interaction=lambda status: events.append(status),
    )
    observer = SIInteraction(context, "10.1000/si", 0)
    config = observer.config(
        BrowserAccessConfig(),
        SimpleNamespace(pump_events=lambda *_: None),
        "si_article_page",
    )
    gate = ChallengeReport(ChallengeKind.CAPTCHA)
    config.interaction_callback(gate, "https://www.nature.com/article")
    assert config.wait_for_interaction and events[0]["auto_monitoring"] is True
    if action in {"skip", "cancel"}:
        with pytest.raises(SIWaitStopped) as error:
            config.interaction_poll_callback(
                "poll", gate, "https://www.nature.com/article"
            )
        assert isinstance(error.value.error, TaskCancelled) == (action == "cancel")
    else:
        config.interaction_poll_callback("poll", gate, "https://www.nature.com/article")
        assert observer.active and len(events) == 1
        config.interaction_poll_callback(
            "resolved",
            ChallengeReport(ChallengeKind.NONE),
            "https://www.nature.com/article",
        )
        assert events[-1] == "auto_detected" and not observer.active


def test_headless_si_does_not_enter_an_invisible_human_wait():
    config = BrowserAccessConfig(headless=True, interactive=False)
    assert SIInteraction(None, "10.1000/si", 0).config(config, object(), "si") is config
