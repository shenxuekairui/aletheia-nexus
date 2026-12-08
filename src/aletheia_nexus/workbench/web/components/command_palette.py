"""Global keyboard-first Ctrl/Cmd+K command palette for navigation, actions, and papers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from aletheia_nexus.workbench.catalog_groups import catalog_groups
from aletheia_nexus.workbench.scientific_text import (
    scientific_filename_text as display_scientific_text,
)
from aletheia_nexus.workbench.web.components.action_guard import action_guard
from aletheia_nexus.workbench.web.copy import HERO_COPY, NAV_GROUPS


def build_palette_sections(
    app_ctx,
    query: str,
    *,
    limit_papers: int = 6,
) -> dict[str, list[dict[str, Any]]]:
    """Filter navigation routes, quick workbench actions, and local library papers."""
    q = (query or "").strip().lower()

    nav_items: list[dict[str, Any]] = []
    for group in NAV_GROUPS:
        for item in group["items"]:
            hay = f"{item['label']} {item['route']}".lower()
            if not q or q in hay:
                nav_items.append(
                    {
                        "kind": "route",
                        "label": f"跳转到 {item['label']}",
                        "hint": item["route"],
                        "icon": item["icon"],
                        "route": item["route"],
                    }
                )

    quick_actions = [
        {
            "kind": "action",
            "id": "open_basket",
            "label": "打开选材篮抽屉",
            "hint": "查看已选文献与研究集合",
            "icon": "shopping_basket",
        },
        {
            "kind": "action",
            "id": "example_doi",
            "label": "一键填入示例 DOI 并前往获取",
            "hint": HERO_COPY["example_doi"],
            "icon": "auto_fix_high",
        },
        {
            "kind": "route",
            "label": "筛选仅已解析的文献",
            "hint": "/library?parsed=ANY_PARSED",
            "icon": "article",
            "route": "/library?parsed=ANY_PARSED",
        },
        {
            "kind": "route",
            "label": "查看需人工确认的任务",
            "hint": "/tasks?filter=attention",
            "icon": "pan_tool",
            "route": "/tasks?filter=attention",
        },
    ]
    actions = [
        act
        for act in quick_actions
        if not q or q in f"{act['label']} {act['hint']}".lower()
    ]

    papers: list[dict[str, Any]] = []
    try:
        raw_items = app_ctx.lease.library.scan().get("items") or []
    except Exception:
        raw_items = []
    for grp in catalog_groups(raw_items):
        zh = display_scientific_text(grp.get("title_zh") or "")
        orig = display_scientific_text(
            grp.get("title_original") or grp.get("title") or ""
        )
        doi = str(grp.get("doi") or "")
        title = zh or orig or str(grp.get("id") or "未命名文献")
        hay = f"{zh} {orig} {doi} {grp.get('journal') or ''} {grp.get('folder') or ''}".lower()
        if not q or q in hay:
            papers.append(
                {
                    "kind": "paper",
                    "id": str(grp.get("id") or ""),
                    "label": title,
                    "hint": doi or orig or str(grp.get("folder") or "文献库"),
                    "icon": "description",
                    "query_text": orig or zh or doi,
                }
            )
        if len(papers) >= limit_papers:
            break

    return {
        "papers": papers,
        "actions": actions[:4],
        "routes": nav_items[:6],
    }


class CommandPalette:
    """Global Ctrl/Cmd+K modal launcher mounted once in AppShell."""

    def __init__(
        self,
        app_ctx,
        *,
        on_open_basket: Callable[[], None] | None = None,
    ):
        self.app_ctx = app_ctx
        self.on_open_basket = on_open_basket
        self.dialog: Any = None
        self.query_input: Any = None
        self.results_box: Any = None
        self._top_target: dict[str, Any] | None = None

    def mount(self) -> None:
        from nicegui import ui

        with (
            ui.dialog().props("position=top") as dlg,
            ui.card().classes("an-cmd-dialog p-0 gap-0"),
        ):
            self.dialog = dlg
            with ui.row().classes(
                "w-full items-center gap-2 px-4 py-3 border-b border-[var(--an-border-hairline)] flex-nowrap"
            ):
                ui.icon("search", size="19px").classes("an-muted shrink-0")
                inp = (
                    ui.input(placeholder="搜索论文标题 / DOI、跳转页面或快捷命令…")
                    .props("borderless dense autofocus clearable")
                    .classes("grow text-sm min-w-0")
                )
                self.query_input = inp
                ui.label("ESC").classes("an-kbd shrink-0")

            self.results_box = ui.column().classes(
                "w-full px-2.5 pt-2 pb-3 gap-0.5 max-h-[50vh] overflow-y-auto an-scroll-soft"
            )
            with ui.row().classes(
                "w-full items-center justify-between px-4 py-2 border-t border-[var(--an-border-hairline)] bg-[var(--an-bg-subtle)] text-[11px] an-muted"
            ):
                with ui.row().classes("items-center gap-2"):
                    ui.label("↵").classes("an-kbd")
                    ui.label("打开首项")
                    ui.label("ESC").classes("an-kbd ml-1")
                    ui.label("关闭")
                ui.label("溯光快捷索引").classes("text-[11px] an-muted")
            inp.on_value_change(lambda e: self._render_results(str(e.value or "")))
            # IME-safe Enter handler: never submit during CJK composition (Modern Web Guidance)
            inp.on(
                "keydown",
                action_guard(self._submit_top),
                js_handler="""(e) => {
                    if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
                        e.preventDefault();
                        emit(e);
                    }
                }""",
            )

        ui.run_javascript(
            """
            if (!window.__anCmdPaletteBound) {
              window.__anCmdPaletteBound = true;
              window.addEventListener('keydown', (e) => {
                if ((e.ctrlKey || e.metaKey) && e.key && e.key.toLowerCase() === 'k') {
                  e.preventDefault();
                  document.querySelector('.an-cmd-trigger')?.click();
                }
              });
            }
            """
        )

    def open(self) -> None:
        if self.dialog is None:
            return
        if self.query_input is not None:
            self.query_input.set_value("")
        self._render_results("")
        self.dialog.open()

    def _run_entry(self, entry: dict[str, Any]) -> None:
        from nicegui import ui

        if self.dialog is not None:
            self.dialog.close()
        kind = entry.get("kind")
        if kind == "route":
            ui.navigate.to(str(entry["route"]))
            return
        if kind == "paper":
            q = str(entry.get("query_text") or entry.get("label") or "")
            ui.navigate.to(f"/library?q={quote(q)}")
            return
        if kind == "action":
            act_id = entry.get("id")
            if act_id == "open_basket" and self.on_open_basket is not None:
                self.on_open_basket()
            elif act_id == "example_doi":
                self.app_ctx.drafts.save(
                    "acquire_input",
                    {"text": HERO_COPY["example_doi"], "example_prefilled": True},
                )
                ui.navigate.to("/acquire")

    def _submit_top(self) -> None:
        if self._top_target is not None:
            self._run_entry(self._top_target)

    def _render_results(self, query: str) -> None:
        from nicegui import ui

        if self.results_box is None or getattr(self.results_box, "is_deleted", False):
            return
        sections = build_palette_sections(self.app_ctx, query)
        ordered = [
            *sections["papers"],
            *sections["actions"],
            *sections["routes"],
        ]
        self._top_target = ordered[0] if ordered else None

        self.results_box.clear()
        with self.results_box:
            if not ordered:
                ui.label(
                    "未找到匹配论文或命令，可直接按 Enter 或尝试其他关键词。"
                ).classes("an-muted text-xs px-3 py-4 text-center w-full")
                return

            first_rendered = True
            for heading, items in (
                ("文献库匹配", sections["papers"]),
                ("快捷操作", sections["actions"]),
                ("页面导航", sections["routes"]),
            ):
                if not items:
                    continue
                ui.label(heading).classes("an-cmd-group")
                for entry in items:
                    cls = "an-cmd-item" + (" is-highlighted" if first_rendered else "")
                    first_rendered = False
                    with (
                        ui.element("button")
                        .classes(cls)
                        .on(
                            "click",
                            action_guard(lambda item=entry: self._run_entry(item)),
                        )
                    ):
                        with ui.row().classes(
                            "items-center gap-2.5 min-w-0 flex-1 flex-nowrap"
                        ):
                            ui.icon(entry["icon"], size="16px").classes(
                                "an-muted shrink-0"
                            )
                            ui.label(entry["label"]).classes(
                                "truncate text-[13px] font-medium"
                            )
                        ui.label(entry["hint"]).classes(
                            "an-muted text-[11px] truncate max-w-[180px] shrink-0"
                        )
