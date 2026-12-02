"""SI inventory reconciliation viewer built on si_inventory_presenter."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.web.presenters.si_inventory_presenter import (
    summarize_si_inventory,
)

from .status_chip import status_chip


def render_si_inventory_panel(inventory: dict[str, Any] | None) -> None:
    """Render honest SI discovery, manifest matching, and delivery accounting."""
    from nicegui import ui

    summary = summarize_si_inventory(inventory)
    if summary is None:
        return

    with ui.card().classes("an-card w-full p-4 gap-3"):
        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("fact_check", color="secondary", size="20px")
                ui.label(f"SI 来源清单对账 · {summary['doi']}").classes("font-bold text-sm")
            with ui.row().classes("gap-1.5 flex-wrap"):
                status_chip("supplement", summary["discovery_spec"].code)
                status_chip("supplement", summary["delivery_spec"].code)
                status_chip("supplement", summary["completeness_spec"].code)

        ui.label(summary["completeness_notice"]).classes("an-info-banner w-full text-xs")

        with ui.row().classes("w-full gap-4 flex-wrap text-xs"):
            expected = (
                f"{summary['expected_count']} 份"
                if summary["expected_count"] is not None
                else "未声明"
            )
            ui.label(f"官方清单声明数：{expected}").classes("font-semibold")
            ui.label(f"发现候选：{summary['discovered_candidates']} 项")
            ui.label(f"唯一交付文件：{summary['unique_delivered_files']} 份")
            if summary["skipped_too_large_count"]:
                ui.label(f"超限跳过（≥单文件上限）：{summary['skipped_too_large_count']} 项").classes(
                    "text-[var(--an-tone-warn-fg)] font-medium"
                )
            if summary["excluded_count"]:
                ui.label(f"按范围排除（如审稿材料）：{summary['excluded_count']} 项")

        if summary["incomplete_errors"]:
            with ui.column().classes("w-full gap-1"):
                for err in summary["incomplete_errors"][:3]:
                    ui.label(f"路线未穷尽：{err}").classes("an-warn-banner w-full text-xs")

        if summary["route_rows"]:
            with ui.expansion(
                f"各来源路线检查明细（{len(summary['route_rows'])} 条）",
                icon="alt_route",
            ).classes("w-full"):
                for r in summary["route_rows"]:
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-1 border-b border-[var(--an-border-subtle)] text-xs"
                    ):
                        ui.label(f"{r['kind']} ({r['transport']}) · {r['id']}").classes(
                            "truncate grow min-w-0"
                        )
                        ui.label(f"候选 {r['candidate_count']}").classes("an-muted")
                        status_chip("supplement", r["status_spec"].code)
