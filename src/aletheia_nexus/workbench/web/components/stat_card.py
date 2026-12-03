"""Numeric KPI metric card component."""

from __future__ import annotations


def stat_card(
    label: str,
    value: str | int,
    *,
    subtitle: str = "",
    icon: str | None = None,
    tone: str = "neutral",
):
    """Render a compact statistic card with tabular numerals and optional semantic icon badge."""
    from nicegui import ui

    with ui.element("div").classes("an-card an-stat-card") as card:
        with ui.element("div").classes("an-stat-top"):
            ui.label(label).classes("an-stat-label")
            if icon:
                with ui.element("span").classes(f"an-stat-icon tone-{tone}"):
                    ui.icon(icon, size="16px").props("aria-hidden=true")
        ui.label(str(value)).classes("an-stat-value")
        if subtitle:
            ui.label(subtitle).classes("an-stat-meta")
    return card
