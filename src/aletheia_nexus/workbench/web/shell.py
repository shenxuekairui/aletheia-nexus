"""Persistent Atelier Monograph shell: warm limestone rail, translucent topbar, basket drawer, SPA frame."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aletheia_nexus.workbench.file_delivery import FileRegistry
from aletheia_nexus.workbench.jobs import TERMINAL

from .components.action_guard import action_guard
from .components.command_palette import CommandPalette
from .copy import (
    BASKET_COPY,
    BRAND_EN,
    BRAND_SHORT,
    BRAND_SUBTITLE,
    NAV_GROUPS,
    STORAGE_LOCK_MESSAGE,
)
from .drafts import DraftStore
from .live import ClientSnapshotHub
from .router import (
    build_route_table,
    normalize_route_base,
    route_density_class,
    route_title,
)
from .selection import SelectionBasket
from .tokens import apply_theme


@dataclass
class AppContext:
    """Per-client bound workbench context passed into pages and shell."""

    raw_context: Any
    lease: Any
    files: FileRegistry
    drafts: DraftStore
    basket: SelectionBasket
    hub: ClientSnapshotHub


_ROUTE_SUBTITLES: dict[str, str] = {
    "/": "科研总览工作区",
    "/acquire": "文献获取、SI 池与本地导入",
    "/library": "分类索引与高密度核对台",
    "/search": "关键词检索与原文上下文直读",
    "/research": "科研目标、材料快照与策略编排",
    "/results": "结构化成果与分屏原页核对",
    "/tasks": "后台执行流与断点续取控制台",
    "/settings": "偏好配置与本地环境诊断",
    "/guide": "连续阅读协议手册",
}


def format_shell_task_indicator(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Compute topbar/sidebar active task counts across all non-terminal states."""
    jobs = snapshot.get("jobs")
    job_list = (
        [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []
    )
    non_terminal = [j for j in job_list if j.get("status") not in TERMINAL]
    active = (
        int(snapshot["active_count"])
        if snapshot.get("active_count") is not None
        else len(non_terminal)
    )
    interaction = (
        int(snapshot["interaction_count"])
        if snapshot.get("interaction_count") is not None
        else sum(1 for j in non_terminal if j.get("status") == "INTERACTION_REQUIRED")
    )
    paused = sum(
        1 for j in non_terminal if j.get("status") in {"PAUSED", "PAUSE_REQUESTED"}
    )
    if interaction > 0:
        suffix = f"（{interaction} 待确认）"
    elif paused > 0:
        suffix = f"（{paused} 已暂停）"
    else:
        suffix = ""
    return {
        "active_count": active,
        "interaction_count": interaction,
        "paused_count": paused,
        "visible": active > 0,
        "attention": interaction > 0,
        "badge_text": str(active),
        "chip_text": f"任务 {active}{suffix}" if active > 0 else "运行任务 0",
    }


class AppShell:
    """Top-level SPA shell hosting floating Clerestory rail, glass topbar, basket drawer, and sub_pages."""

    def __init__(self, app_ctx: AppContext, *, initial_path: str = "/"):
        self.app_ctx = app_ctx
        self.current_route = normalize_route_base(initial_path)
        self.sidebar_collapsed = False
        self.nav_buttons: dict[str, Any] = {}
        self.task_badge: Any = None
        self.topbar_task_chip: Any = None
        self.breadcrumb_label: Any = None
        self.breadcrumb_sub_label: Any = None
        self.basket_btn: Any = None
        self.basket_drawer: Any = None
        self.basket_body: Any = None
        self.shell_el: Any = None
        self.viewport_el: Any = None
        self.command_palette: CommandPalette | None = None
        self._unsubscribers: list[Any] = []

    def build(self) -> None:
        from nicegui import ui

        density = str(
            self.app_ctx.lease.settings.get("row_height", "standard") or "standard"
        )
        apply_theme(density=density)
        ui.page_title(f"{BRAND_SHORT} · {BRAND_EN}")
        self.command_palette = CommandPalette(
            self.app_ctx,
            on_open_basket=self._toggle_basket,
        )
        self.command_palette.mount()

        with (
            ui.right_drawer(value=False, fixed=True, elevated=True)
            .props("bordered overlay behavior=mobile width=360")
            .classes("an-basket-drawer") as drawer
        ):
            self.basket_drawer = drawer
            self._build_basket_drawer_header()
            self.basket_body = ui.column().classes("w-full gap-3 p-4")

        self.shell_el = ui.element("div").classes("an-shell")
        with self.shell_el:
            self._build_sidebar()
            with ui.element("div").classes("an-workspace-col"):
                self._build_topbar()
                self.viewport_el = ui.element("main").classes(
                    f"an-main-viewport {route_density_class(self.current_route)}"
                )
                with self.viewport_el:
                    routes = build_route_table(self.app_ctx)
                    ui.sub_pages(routes).classes("w-full flex flex-col")

        self._render_basket_contents()
        self._sync_nav_state(self.current_route)

        client = ui.context.client
        if hasattr(client, "sub_pages_router"):
            client.sub_pages_router.on_path_changed(self._on_route_changed)

        self._unsubscribers.append(
            self.app_ctx.basket.subscribe(self._render_basket_contents)
        )
        self._unsubscribers.append(
            self.app_ctx.hub.subscribe_shell("shell_tasks", self._on_task_snapshot)
        )
        self._on_task_snapshot(self.app_ctx.hub.latest_snapshot())
        self.app_ctx.hub.start()

    def _build_sidebar(self) -> None:
        from nicegui import ui

        with ui.element("aside").props('aria-label="主导航"').classes("an-sidebar"):
            with ui.element("div").classes("an-brand-lockup"):
                with ui.element("div").classes("an-brand-mark"):
                    ui.html(
                        '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" '
                        'stroke="currentColor" stroke-width="1.65" stroke-linecap="round" '
                        'stroke-linejoin="round" aria-hidden="true">'
                        '<rect x="3.5" y="3.5" width="17" height="17" rx="4.5" stroke-opacity="0.9"/>'
                        '<path d="M9 3.5V20.5" stroke-opacity="0.55"/>'
                        '<path d="M9 11.5C12.2 11.5 14.5 9.2 17.5 6.8"/>'
                        '<path d="M9 12C12.8 12 15.2 14.5 17.5 17.2" stroke-opacity="0.72"/>'
                        '<circle cx="9" cy="12" r="2.1" fill="currentColor" stroke="none"/>'
                        "</svg>",
                        sanitize=False,
                    )
                with ui.column().classes("gap-0 an-hide-collapsed min-w-0"):
                    ui.label(BRAND_SHORT).classes("an-brand-zh")
                    ui.label(BRAND_EN).classes("an-brand-en")
                    ui.label(BRAND_SUBTITLE).classes(
                        "text-[10px] an-brand-en opacity-85"
                    )

            for group in NAV_GROUPS:
                if group.get("group"):
                    ui.label(group["group"]).classes(
                        "an-nav-group-label an-hide-collapsed"
                    )
                for item in group["items"]:
                    route = item["route"]
                    btn = ui.element("button").classes("an-nav-item")
                    btn.props(f'type=button aria-label="{item["label"]}"')
                    btn.tooltip(item["label"])
                    with btn:
                        ui.icon(item["icon"], size="18px")
                        ui.label(item["label"]).classes("an-hide-collapsed truncate")
                        if item.get("badge"):
                            badge = ui.label("0").classes(
                                "an-nav-badge an-hide-collapsed"
                            )
                            badge.set_visibility(False)
                            self.task_badge = badge
                    btn.on("click", lambda r=route: ui.navigate.to(r))
                    self.nav_buttons[route] = btn

            with ui.element("div").classes("an-rail-foot an-hide-collapsed"):
                ui.label("全流程仅在本地 127.0.0.1 运行")

    def _build_topbar(self) -> None:
        from nicegui import ui

        lib_root = self.app_ctx.lease.library.root
        lib_name = lib_root.name or str(lib_root)
        with ui.element("header").classes("an-topbar"):
            ui.button(
                icon="menu_open",
                on_click=self._toggle_sidebar,
            ).props("flat round dense").tooltip("折叠或展开导航栏")

            with ui.row().classes("items-baseline gap-1.5 min-w-0"):
                self.breadcrumb_label = ui.label(
                    route_title(self.current_route)
                ).classes("an-breadcrumb shrink-0")
                self.breadcrumb_sub_label = ui.label(
                    "/ " + _ROUTE_SUBTITLES.get(self.current_route, "")
                ).classes("an-breadcrumb-sub truncate max-sm:hidden")
            ui.element("div").classes("grow")

            with (
                ui.element("button")
                .props("type=button")
                .classes("an-cmd-trigger")
                .on(
                    "click",
                    lambda: (
                        self.command_palette.open() if self.command_palette else None
                    ),
                )
            ):
                ui.icon("search", size="15px").props("aria-hidden=true")
                ui.label("搜索论文、DOI 或命令…").classes("truncate")
                ui.label("Ctrl K").classes("an-kbd")

            ui.label(f"文库/{lib_name}").classes("an-library-pill").tooltip(
                str(lib_root)
            )
            self.topbar_task_chip = (
                ui.button(
                    "运行任务 0",
                    icon="pending_actions",
                    on_click=lambda: ui.navigate.to("/tasks"),
                )
                .props("flat dense")
                .classes("an-topbar-btn")
            )
            self.topbar_task_chip.set_visibility(False)

            self.basket_btn = (
                ui.button(
                    "选材篮 (0)",
                    icon="shopping_basket",
                    on_click=self._toggle_basket,
                )
                .props("outline dense")
                .classes("an-topbar-btn")
            )

    def _build_basket_drawer_header(self) -> None:
        from nicegui import ui

        with ui.row().classes(
            "w-full items-center justify-between px-4 py-3 border-b border-[var(--an-border-hairline)] bg-[var(--an-bg-subtle)]"
        ):
            with ui.row().classes("items-center gap-2"):
                ui.icon("shopping_basket", color="primary", size="18px")
                ui.label(BASKET_COPY["title"]).classes("font-semibold text-sm")
            ui.button(
                icon="close",
                on_click=lambda: self.basket_drawer.hide(),
            ).props("flat round dense")

    def _toggle_sidebar(self) -> None:
        self.sidebar_collapsed = not self.sidebar_collapsed
        if self.sidebar_collapsed:
            self.shell_el.classes(add="is-collapsed")
        else:
            self.shell_el.classes(remove="is-collapsed")

    def _toggle_basket(self) -> None:
        if self.basket_drawer is not None:
            self.basket_drawer.toggle()

    def _on_route_changed(self, new_path: str) -> None:
        from nicegui import ui

        self.app_ctx.hub.clear_page_subscribers()
        ui.run_javascript(
            "document.querySelectorAll('.q-notification').forEach((el) => el.remove());"
        )
        base = normalize_route_base(new_path)
        self._sync_nav_state(base)

    def _sync_nav_state(self, base_route: str) -> None:
        self.current_route = base_route
        for route, btn in self.nav_buttons.items():
            if route == base_route:
                btn.classes(add="is-active")
            else:
                btn.classes(remove="is-active")
        if self.breadcrumb_label is not None:
            self.breadcrumb_label.set_text(route_title(base_route))
        if self.breadcrumb_sub_label is not None:
            sub = _ROUTE_SUBTITLES.get(base_route, "")
            self.breadcrumb_sub_label.set_text(f"/ {sub}" if sub else "")
        if self.viewport_el is not None:
            self.viewport_el.classes(
                remove="an-zone-comfortable an-zone-compact",
                add=route_density_class(base_route),
            )

    def _on_task_snapshot(self, snapshot: dict[str, Any]) -> None:
        info = format_shell_task_indicator(snapshot)
        if self.task_badge is not None:
            if info["visible"]:
                self.task_badge.set_text(info["badge_text"])
                self.task_badge.set_visibility(True)
                if info["attention"]:
                    self.task_badge.classes(add="is-attention")
                else:
                    self.task_badge.classes(remove="is-attention")
            else:
                self.task_badge.set_visibility(False)
        if self.topbar_task_chip is not None:
            if info["visible"]:
                self.topbar_task_chip.set_text(info["chip_text"])
                self.topbar_task_chip.set_visibility(True)
                if info["attention"]:
                    self.topbar_task_chip.props("outline dense")
                    self.topbar_task_chip.classes(add="is-attention")
                else:
                    self.topbar_task_chip.props("flat dense")
                    self.topbar_task_chip.classes(remove="is-attention")
            else:
                self.topbar_task_chip.set_visibility(False)

    def _render_basket_contents(self) -> None:
        from nicegui import ui

        summary = self.app_ctx.basket.summary()
        paper_count = summary["paper_count"]
        source_count = summary["source_count"]
        if self.basket_btn is not None:
            self.basket_btn.set_text(f"选材篮 ({paper_count})")
        if self.basket_body is None or getattr(self.basket_body, "is_deleted", False):
            return

        self.basket_body.clear()
        with self.basket_body:
            ui.label(BASKET_COPY["subtitle"]).classes("text-xs an-muted")
            ui.label(f"已选 {paper_count} 篇文献 · {source_count} 份本地来源").classes(
                "text-sm font-semibold an-tabular"
            )
            if not summary["groups"]:
                ui.label(BASKET_COPY["empty"]).classes("an-info-banner w-full")
                return

            title_mode = str(
                self.app_ctx.lease.settings.get("title_mode", "bilingual")
                or "bilingual"
            )
            with ui.column().classes(
                "w-full gap-0 max-h-[52vh] overflow-y-auto pr-1 an-scroll-soft border-t border-[var(--an-border-hairline)]"
            ):
                from .presenters.library_presenter import view_title

                for group in summary["groups"]:
                    group_ids = [
                        str(group["id"]),
                        *(str(s) for s in group.get("sibling_ids") or []),
                    ]
                    display_title = view_title(
                        group, {"title_mode": title_mode}, default_mode=title_mode
                    ).replace("\n", " · ")
                    with ui.column().classes(
                        "w-full py-2.5 gap-1 border-b border-[var(--an-border-hairline)]"
                    ):
                        with ui.row().classes(
                            "w-full items-start justify-between gap-2 flex-nowrap"
                        ):
                            ui.label(
                                display_title or group.get("id") or "未命名文献"
                            ).classes(
                                "text-xs font-semibold leading-snug grow min-w-0 line-clamp-2 an-serif"
                            ).tooltip(display_title)
                            ui.button(
                                icon="close",
                                on_click=action_guard(
                                    lambda ids=group_ids: self.app_ctx.basket.set_ids(
                                        ids, mode="remove"
                                    )
                                ),
                            ).props("flat round dense size=xs").classes("shrink-0")
                        meta = f"来源 {group.get('source_count', 1)} 份 · 分类：{group.get('folder') or '根目录'}"
                        ui.label(meta).classes("text-[11px] an-muted")

            collection_input = (
                ui.input(placeholder=BASKET_COPY["collection_placeholder"])
                .props("outlined dense")
                .classes("w-full")
            )

            def save_collection():
                name = (collection_input.value or "").strip()
                if not name:
                    raise ValueError("请输入固定研究集合名称。")
                self.app_ctx.lease.library.save_collection(name, summary["ids"])
                collection_input.set_value("")
                ui.notify(f"已保存集合：{name}", type="positive")

            with ui.column().classes("w-full gap-2 mt-1"):
                ui.button(
                    "保存为固定研究集合",
                    icon="bookmark_add",
                    on_click=action_guard(save_collection),
                ).props("outline dense").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    ui.button(
                        "清空选材篮",
                        icon="delete_sweep",
                        on_click=action_guard(
                            lambda: (
                                self.app_ctx.basket.clear(),
                                ui.notify("已清空选材篮", type="info"),
                            )
                        ),
                    ).props("flat dense").classes("grow")
                    ui.button(
                        "发起研究",
                        icon="science",
                        on_click=lambda: (
                            self.basket_drawer.hide(),
                            ui.navigate.to("/research"),
                        ),
                    ).props("dense color=primary").classes("grow")


def render_storage_lock_page(context) -> None:
    """Render safe lock screen when storage relocation is busy or waiting restart."""
    from nicegui import ui

    apply_theme(density="standard")
    ui.page_title(f"{BRAND_SHORT} · {BRAND_EN}")
    with ui.column().classes("w-full min-h-screen items-center justify-center p-8"):
        with ui.card().classes("an-card max-w-xl w-full p-8 gap-4"):
            with ui.row().classes("items-center gap-3"):
                ui.icon("lock", color="warning", size="28px")
                with ui.column().classes("gap-0"):
                    ui.label(BRAND_SHORT).classes("text-xl font-bold")
                    ui.label(BRAND_EN).classes("text-xs an-muted")
            ui.label(STORAGE_LOCK_MESSAGE).classes("an-warn-banner w-full")
            ui.label(
                "请退出工作台服务并重新启动。仅刷新浏览器不会应用新路径。"
            ).classes("text-sm")
            paths = context.storage.paths
            for label, directory in (
                ("文库", paths.library),
                ("文库状态", paths.library_state_dir),
                ("工作区", paths.workspace),
            ):
                ui.label(f"{label} · {directory}").classes(
                    "text-xs an-muted break-all an-mono"
                )
