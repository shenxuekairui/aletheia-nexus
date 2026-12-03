"""Numeric KPI metric card component with optional interactive navigation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def stat_card(
    label: str,
    value: str | int,
    *,
    subtitle: str = "",
    icon: str | None = None,
    tone: str = "neutral",
    on_click: Callable[[], Any] | None = None,
):
    """Render a compact statistic card with tabular numerals, semantic icon, and optional click target."""
    from nicegui import ui

    is_interactive = on_click is not None
    tag = "button" if is_interactive else "div"
    cls = "an-card an-stat-card is-clickable" if is_interactive else "an-card an-stat-card"

    card = ui.element(tag).classes(cls)
    if is_interactive:
        card.props("type=button")
        card.on("click", on_click)

    with card:
        with ui.element("div").classes("an-stat-top"):
            ui.label(label).classes("an-stat-label")
            with ui.row().classes("items-center gap-1.5"):
                if is_interactive:
                    ui.icon("north_east", size="14px").classes("an-stat-arrow").props("aria-hidden=true")
                if icon:
                    with ui.element("span").classes(f"an-stat-icon tone-{tone}"):
                        ui.icon(icon, size="16px").props("aria-hidden=true")
        ui.label(str(value)).classes("an-stat-value")
        if subtitle:
            ui.label(subtitle).classes("an-stat-meta")
    return card
