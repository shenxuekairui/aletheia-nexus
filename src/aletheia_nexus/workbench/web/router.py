"""Explicit SPA route table, density zones, and route normalization."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .copy import ROUTE_TITLES
from .pages import (
    render_acquire_page,
    render_guide_page,
    render_home_page,
    render_library_page,
    render_research_page,
    render_results_page,
    render_search_page,
    render_settings_page,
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


def _qp(args) -> dict[str, Any]:
    return dict(args.query_parameters) if args and args.query_parameters else {}


def build_route_table(app_ctx) -> dict[str, Callable[..., Any]]:
    """Build explicit ui.sub_pages route mapping for the full AN workbench."""
    from nicegui import PageArguments

    def render(page: Callable[..., Any], **kwargs: Any) -> None:
        # NiceGUI can notify a path change without rebuilding the current page.
        # Drop its live listeners only when a replacement is actually mounted.
        app_ctx.hub.clear_page_subscribers()
        page(app_ctx, **kwargs)

    def home_view() -> None:
        render(render_home_page)

    def acquire_view(args: PageArguments) -> None:
        render(render_acquire_page, query_params=_qp(args))

    def library_view(args: PageArguments) -> None:
        render(render_library_page, query_params=_qp(args))

    def search_view(args: PageArguments) -> None:
        render(render_search_page, query_params=_qp(args))

    def research_view(args: PageArguments) -> None:
        render(render_research_page, query_params=_qp(args))

    def research_detail_view(args: PageArguments) -> None:
        tid = (args.path_parameters or {}).get("task_id") if args else None
        render(render_research_page, query_params=_qp(args), task_id=tid)

    def results_view(args: PageArguments) -> None:
        render(render_results_page, query_params=_qp(args))

    def results_detail_view(args: PageArguments) -> None:
        aid = (args.path_parameters or {}).get("artifact_id") if args else None
        render(render_results_page, query_params=_qp(args), artifact_id=aid)

    def tasks_view(args: PageArguments) -> None:
        render(render_tasks_page, query_params=_qp(args))

    def settings_view(args: PageArguments) -> None:
        render(render_settings_page, query_params=_qp(args))

    def guide_view() -> None:
        render(render_guide_page)

    # Preserve runtime PageArguments type objects despite `from __future__ import annotations`.
    for handler in (
        acquire_view,
        library_view,
        search_view,
        research_view,
        research_detail_view,
        results_view,
        results_detail_view,
        tasks_view,
        settings_view,
    ):
        handler.__annotations__ = {"args": PageArguments, "return": None}

    return {
        "/": home_view,
        "/acquire": acquire_view,
        "/library": library_view,
        "/search": search_view,
        "/research": research_view,
        "/research/{task_id}": research_detail_view,
        "/results": results_view,
        "/results/{artifact_id}": results_detail_view,
        "/tasks": tasks_view,
        "/settings": settings_view,
        "/guide": guide_view,
    }
