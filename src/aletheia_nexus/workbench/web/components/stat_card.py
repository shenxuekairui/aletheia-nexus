"""Numeric KPI metric card component."""

from __future__ import annotations


def stat_card(label: str, value: str | int, *, subtitle: str = ""):
    """Render a compact statistic card with tabular numerals."""
    from nicegui import ui

    with ui.element("div").classes("an-card an-stat-card") as card:
        ui.label(label).classes("an-stat-label")
        ui.label(str(value)).classes("an-stat-value")
        if subtitle:
            ui.label(subtitle).classes("an-stat-meta")
    return card
