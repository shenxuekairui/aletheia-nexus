"""Explicit SPA route table, density zones, and route normalization."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .copy import ROUTE_TITLES
from .pages import (
    make_placeholder_page,
    render_acquire_page,
    render_guide_page,
    render_home_page,
    render_library_page,
    render_tasks_page,
)

SPA_PAGE_PATHS: tuple[str, ...] = (
    "/",
    "/acquire",
    "/library",
    "/search",
    "/research",
    "/research/{task_id}",
    "/results",
    "/results/{artifact_id}",
    "/tasks",
    "/settings",
    "/guide",
)

COMFORTABLE_ROUTES = {"/", "/acquire", "/settings", "/guide"}
COMPACT_ROUTES = {"/library", "/search", "/research", "/results", "/tasks"}

_PLACEHOLDER_DESCRIPTIONS: dict[str, str] = {
    "/acquire": "支持粘贴文献清单/DOI、机构浏览核验与本地批量 PDF 导入（含同名分类 SI 配对预览）。",
    "/search": "全文本地解析控制、关键词段落匹配检索，以及前后多段上下文与原页图预览。",
    "/research": "锁定选材篮材料快照、配置研究方案、本地规划与显式成本确认，或执行自定义规则。",
    "/results": "左屏结构化成果表格、右屏原页对照核对、人工修订新版本保存，以及审计数据导出。",
    "/tasks": "所有获取、入库、解析与研究任务的安全暂停/恢复/取消、阶段进度与断点日志。",
    "/settings": "默认文库路径、数据存储切换、科研命名与 AI 模型配置管理。",
    "/guide": "本地零费用边界说明、共享 SI/ 目录规则与十分钟快速上手指南。",
}


def normalize_route_base(path: str | None) -> str:
    """Normalize a URL path (including query strings and detail IDs) to its nav route."""
    raw = str(path or "/").split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    if raw != "/":
        raw = raw.rstrip("/") or "/"
    if raw == "/research" or raw.startswith("/research/"):
        return "/research"
    if raw == "/results" or raw.startswith("/results/"):
        return "/results"
    if raw in ROUTE_TITLES:
        return raw
    return "/"


def route_title(path: str | None) -> str:
    """Return localized Chinese page title for breadcrumb and document title."""
    base = normalize_route_base(path)
    return ROUTE_TITLES.get(base, ROUTE_TITLES["/"])


def route_density_class(path: str | None) -> str:
    """Return CSS density zone class for a route."""
    base = normalize_route_base(path)
    if base in COMPACT_ROUTES:
        return "an-zone-compact"
    return "an-zone-comfortable"


def build_route_table(app_ctx) -> dict[str, Callable[..., Any]]:
    """Build explicit ui.sub_pages route mapping for the SPA shell."""
    from nicegui import PageArguments

    def home_view() -> None:
        render_home_page(app_ctx)

    def acquire_view(args: PageArguments) -> None:
        params = dict(args.query_parameters) if args and args.query_parameters else {}
        render_acquire_page(app_ctx, query_params=params)

    def library_view(args: PageArguments) -> None:
        params = dict(args.query_parameters) if args and args.query_parameters else {}
        render_library_page(app_ctx, query_params=params)

    def tasks_view(args: PageArguments) -> None:
        params = dict(args.query_parameters) if args and args.query_parameters else {}
        render_tasks_page(app_ctx, query_params=params)

    def guide_view() -> None:
        render_guide_page(app_ctx)

    acquire_view.__annotations__ = {"args": PageArguments, "return": None}
    library_view.__annotations__ = {"args": PageArguments, "return": None}
    tasks_view.__annotations__ = {"args": PageArguments, "return": None}

    routes: dict[str, Callable[..., Any]] = {
        "/": home_view,
        "/acquire": acquire_view,
        "/library": library_view,
        "/tasks": tasks_view,
        "/guide": guide_view,
    }
    for route_key, desc in _PLACEHOLDER_DESCRIPTIONS.items():
        if route_key in routes:
            continue
        placeholder = make_placeholder_page(route_key, desc)

        def _make_handler(fn=placeholder):
            def _view() -> None:
                fn(app_ctx)

            return _view

        routes[route_key] = _make_handler()

    research_ph = make_placeholder_page(
        "/research", _PLACEHOLDER_DESCRIPTIONS["/research"]
    )
    results_ph = make_placeholder_page("/results", _PLACEHOLDER_DESCRIPTIONS["/results"])

    def research_detail_view(args: PageArguments) -> None:  # noqa: ARG001
        research_ph(app_ctx)

    def results_detail_view(args: PageArguments) -> None:  # noqa: ARG001
        results_ph(app_ctx)

    research_detail_view.__annotations__ = {"args": PageArguments, "return": None}
    results_detail_view.__annotations__ = {"args": PageArguments, "return": None}

    routes["/research/{task_id}"] = research_detail_view
    routes["/results/{artifact_id}"] = results_detail_view
    return routes
