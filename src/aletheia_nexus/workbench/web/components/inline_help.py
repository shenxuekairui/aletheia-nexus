"""Collapsible inline contextual help panel."""

from __future__ import annotations


def inline_help(title: str, body: str, *, icon: str = "help_outline"):
    """Render an unobtrusive expandable guidance panel."""
    from nicegui import ui

    with ui.expansion(title, icon=icon).classes("w-full an-card") as exp:
        ui.label(body).classes("an-muted text-xs leading-relaxed")
    return exp
