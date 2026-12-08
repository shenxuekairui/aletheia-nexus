"""Collapsible inline contextual help panel (lightweight recessed strip)."""

from __future__ import annotations


def inline_help(title: str, body: str, *, icon: str = "help_outline"):
    """Render an unobtrusive expandable guidance strip."""
    from nicegui import ui

    with ui.expansion(title, icon=icon).classes("w-full an-inline-help") as exp:
        ui.label(body).classes("an-muted text-xs leading-relaxed")
    return exp
