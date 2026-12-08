"""Closed-code browser connection diagnostic cards backed by workbench.task_view."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.task_view import browser_connection_summaries


def render_browser_diagnostic_cards(
    job: dict[str, Any],
    *,
    on_retry_open: Callable[[], Any] | None = None,
) -> None:
    """Render sanitized browser CDP diagnostic cards without echoing raw URLs or exceptions."""
    from nicegui import ui

    cards = browser_connection_summaries(job)
    if not cards:
        return

    with ui.column().classes("w-full gap-2"):
        for card in cards:
            with ui.card().classes("an-card w-full p-4 gap-2"):
                with ui.row().classes(
                    "w-full items-center justify-between gap-2 flex-wrap"
                ):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("web_asset_off", color="warning", size="20px")
                        ui.label(card["heading"]).classes("font-bold text-sm")
                    ui.label(
                        f"影响 {card['affected_count']} 篇（正文 {card['main_unavailable_count']} / 仅 SI {card['si_only_count']}）"
                    ).classes("an-status-chip tone-warn")

                ui.label(card["summary"]).classes("text-xs font-medium")
                ui.label(card["observations"]).classes("an-muted text-xs")
                for line in card.get("instructions") or ():
                    ui.label(f"• {line}").classes("text-xs an-muted")

                if card.get("retry_available") and on_retry_open is not None:
                    with ui.row().classes("w-full justify-end pt-1"):
                        ui.button(
                            "重试获取失败 / 补取 SI",
                            icon="replay",
                            on_click=on_retry_open,
                        ).props("outline dense color=primary")
