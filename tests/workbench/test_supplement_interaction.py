from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access.models import (
    BrowserAccessConfig,
    ChallengeKind,
    ChallengeReport,
)
from aletheia_nexus.workbench.jobs import TaskCancelled
from aletheia_nexus.workbench.supplement_interaction import SIInteraction, SIWaitStopped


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
