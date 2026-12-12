"""SI uses the same stable challenge wait as main acquisition."""

from dataclasses import replace


def _browser_session_label(session) -> str:
    config = getattr(session, "config", None)
    if config is None:
        return "AN 默认浏览器会话"
    profile_name = getattr(config, "profile_name", None) or "default"
    if getattr(config, "cdp_endpoint", None):
        return f"cdp:{profile_name}"
    if getattr(config, "headless", False):
        return f"headless:{profile_name}"
    launch_mode = getattr(config, "launch_mode", None) or "normal"
    return f"{launch_mode}:{profile_name}"


class SIWaitStopped(BaseException):
    """Pass cooperative controls through legacy Exception-as-retry handlers."""

    def __init__(self, error=None):
        self.error = error


class SIInteraction:
    def __init__(self, context, doi, timeout):
        self.context, self.doi, self.timeout = context, doi, timeout
        self.active = False

    def config(self, config, session, stage):
        if config.headless or not config.interactive:
            return config

        def entered(report, url):
            if self.context is None:
                return
            try:
                self.context.checkpoint(pump=session.pump_events)
                self.context.begin_interaction(
                    {
                        "paper": {"doi": self.doi},
                        "source": url,
                        "challenge": report.kind.value,
                        "stage": stage,
                        "auto_monitoring": True,
                        "browser_session": _browser_session_label(session),
                    }
                )
                self.active = True
            except Exception as exc:
                raise SIWaitStopped(exc) from exc

        def polled(event, report, _url):
            if not self.active:
                return
            try:
                if event == "resolved":
                    self.context.finish_interaction(
                        "auto_detected" if report.kind.value == "NONE" else "not_ready"
                    )
                    self.active = False
                elif event == "poll":
                    if (
                        self.context.poll_interaction(pump=session.pump_events)
                        == "skip"
                    ):
                        self.active = False
                        raise SIWaitStopped()
            except Exception as exc:
                raise SIWaitStopped(exc) from exc

        return replace(
            config,
            interactive=True,
            wait_for_interaction=self.timeout == 0,
            interaction_timeout=self.timeout or 180,
            interaction_callback=entered,
            interaction_poll_callback=polled,
        )

    def close(self):
        if self.active:
            self.context.finish_interaction("stopped")
            self.active = False


__all__ = [
    "SIWaitStopped",
    "SIInteraction",
]
