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
                ui.label(f"SI 来源清单对账 · {summary['doi']}").classes(
                    "font-bold text-sm"
                )
            with ui.row().classes("gap-1.5 flex-wrap"):
                status_chip("supplement", summary["discovery_spec"].code)
                status_chip("supplement", summary["delivery_spec"].code)
                if (
                    summary.get("cancelled")
                    and summary["delivery_spec"].code != "CANCELLED"
                ):
                    status_chip("supplement", "CANCELLED")
                status_chip("supplement", summary["completeness_spec"].code)

        if summary.get("inventory_write_failed"):
            ui.label(
                "对账清单（.si-inventory.json）写入失败：已落盘附件与单件回执已保留，但对账持久化未完成；请检查磁盘权限并执行清单重建（无需重新下载）。"
            ).classes("an-warn-banner w-full text-xs")
        if summary.get("cancelled"):
            ui.label(
                f"任务已取消（CANCELLED）：已在安全边界停止，已保存的 {summary['unique_delivered_files']} 份附件与回执保持完整。"
            ).classes("an-warn-banner w-full text-xs")
        elif summary.get("stop_reason"):
            ui.label(
                f"停止原因：{summary['stop_reason_label'] or summary['stop_reason']}"
            ).classes("an-warn-banner w-full text-xs")
        if summary.get("file_limit_hint"):
            ui.label(str(summary["file_limit_hint"])).classes(
                "an-warn-banner w-full text-xs"
            )

        with ui.row().classes("w-full items-center gap-1.5 text-xs an-muted"):
            ui.icon("info", size="14px").props("aria-hidden=true")
            ui.label("已核对适用路线与已知清单（MATCHED ≠ 整篇绝对完整）。").classes(
                "grow min-w-0"
            )
            ui.label("?").classes("an-help-dot").tooltip(summary["completeness_notice"])

        expected = (
            f"{summary['expected_count']} 份"
            if summary["expected_count"] is not None
            else "未声明"
        )
        with ui.element("div").classes("an-metric-strip w-full"):
            with ui.element("div").classes("an-metric-cell"):
                ui.label("官方清单声明").classes("an-metric-label")
                ui.label(expected).classes("an-metric-val")
            with ui.element("div").classes("an-metric-cell"):
                ui.label("发现候选").classes("an-metric-label")
                ui.label(f"{summary['discovered_candidates']} 项").classes(
                    "an-metric-val"
                )
            with ui.element("div").classes("an-metric-cell"):
                ui.label("唯一交付文件").classes("an-metric-label")
                ui.label(f"{summary['unique_delivered_files']} 份").classes(
                    "an-metric-val"
                )
            if summary["skipped_too_large_count"]:
                with ui.element("div").classes("an-metric-cell"):
                    ui.label("超限跳过 (≥单文件上限)").classes("an-metric-label")
                    ui.label(f"{summary['skipped_too_large_count']} 项").classes(
                        "an-metric-val text-[var(--an-tone-warn-fg)]"
                    )
            if summary["excluded_count"]:
                with ui.element("div").classes("an-metric-cell"):
                    ui.label("按范围排除 (审稿等)").classes("an-metric-label")
                    ui.label(f"{summary['excluded_count']} 项").classes("an-metric-val")
            if summary.get("reference_only_count"):
                with ui.element("div").classes("an-metric-cell"):
                    ui.label("仅外部链接说明").classes("an-metric-label")
                    ui.label(f"{summary['reference_only_count']} 项").classes(
                        "an-metric-val"
                    ).tooltip(
                        "仅包含外部链接或说明的压缩包/条目，不含实际可交付 SI 文件"
                    )
            if summary.get("cancelled_count"):
                with ui.element("div").classes("an-metric-cell"):
                    ui.label("取消中断").classes("an-metric-label")
                    ui.label(f"{summary['cancelled_count']} 项").classes(
                        "an-metric-val text-[var(--an-tone-warn-fg)]"
                    )
            if summary.get("not_attempted_count"):
                with ui.element("div").classes("an-metric-cell"):
                    ui.label("未尝试").classes("an-metric-label")
                    ui.label(f"{summary['not_attempted_count']} 项").classes(
                        "an-metric-val"
                    )

        if summary["incomplete_errors"]:
            with ui.column().classes("w-full gap-1"):
                for err in summary["incomplete_errors"][:3]:
                    ui.label(f"路线未穷尽：{err}").classes(
                        "an-warn-banner w-full text-xs"
                    )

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
