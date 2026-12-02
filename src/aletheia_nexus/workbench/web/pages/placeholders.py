"""Clean placeholder routes for Phase 4 business pages during Gate 2 review."""

from __future__ import annotations

from aletheia_nexus.workbench.web.copy import PLACEHOLDER_COPY, ROUTE_TITLES


def make_placeholder_page(route_key: str, description: str):
    """Build a navigable SPA placeholder page for routes wired in Phase 4."""

    def render(app_ctx) -> None:
        from nicegui import ui

        title = ROUTE_TITLES.get(route_key, route_key)
        with ui.column().classes("w-full gap-4"):
            with ui.card().classes("an-card w-full p-6 gap-3"):
                ui.label(title).classes("text-xl font-bold")
                ui.label(description).classes("an-muted text-sm")
                ui.label(PLACEHOLDER_COPY["notice"]).classes("an-info-banner w-full")
                with ui.row().classes("gap-2 mt-2"):
                    ui.button(
                        "返回主页",
                        icon="space_dashboard",
                        on_click=lambda: ui.navigate.to("/"),
                    ).props("color=primary")
                    ui.button(
                        "打开文献库",
                        icon="local_library",
                        on_click=lambda: ui.navigate.to("/library"),
                    ).props("outline")

    return render
