"""Six-dimension status chip component backed by StatusRegistry."""

from __future__ import annotations

from aletheia_nexus.workbench.web.status_registry import (
    Dimension,
    StatusSpec,
    status_spec,
)


def status_chip(
    dimension: Dimension,
    code: str | None,
    *,
    show_dimension: bool = True,
    custom_label: str | None = None,
):
    """Render a dimension-scoped status badge with raw-code boundary tooltip."""
    from nicegui import ui

    spec: StatusSpec = status_spec(dimension, code)
    text = (
        f"{spec.dimension_label} · {custom_label}"
        if custom_label and show_dimension
        else custom_label
        if custom_label
        else spec.badge_text
        if show_dimension
        else spec.label
    )
    with (
        ui.element("span")
        .classes(f"an-status-chip tone-{spec.tone}")
        .tooltip(f"[{spec.dimension}:{spec.code}] {spec.explanation}")
    ) as chip:
        ui.icon(spec.icon, size="14px").props("aria-hidden=true")
        ui.label(text)
    return chip
