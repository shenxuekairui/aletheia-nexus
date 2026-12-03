"""Compact tabular metric segment component supporting inline pulse strip & navigation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def stat_card(
    label: str,
    value: str | int,
    *,
    subtitle: str = "",
    icon: str | None = None,  # noqa: ARG001 - kept for API compatibility
    tone: str = "neutral",
    on_click: Callable[[], Any] | None = None,
):
    """Render an inline-friendly statistic segment preserving .an-stat-card for tests."""
    from nicegui import ui

    is_interactive = on_click is not None
    tag = "button" if is_interactive else "div"
    cls = "an-stat-card is-clickable" if is_interactive else "an-stat-card"

    card = ui.element(tag).classes(cls)
    if is_interactive:
        card.props("type=button")
        card.on("click", on_click)

    with card:
        with ui.element("div").classes("an-stat-top"):
            with ui.row().classes("items-center gap-1.5"):
                ui.element("span").classes(f"an-status-dot tone-{tone}").style(
                    "background: var(--an-primary)"
                    if tone == "acquisition"
                    else "background: var(--an-dim-si-fg)"
                    if tone == "supplement"
                    else "background: var(--an-dim-parse-fg)"
                    if tone == "parse"
                    else "background: var(--an-dim-human-fg)"
                    if tone == "human"
                    else "background: var(--an-dim-source-fg)"
                    if tone == "source"
                    else ""
                )
                ui.label(label).classes("an-stat-label")
            if is_interactive:
                ui.icon("north_east", size="13px").classes("an-stat-arrow").props("aria-hidden=true")
        ui.label(str(value)).classes("an-stat-value")
        if subtitle:
            ui.label(subtitle).classes("an-stat-meta truncate")
    return card
