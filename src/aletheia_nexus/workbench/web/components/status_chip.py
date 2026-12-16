"""Tufte dot-and-ink status indicator backed by StatusRegistry."""

from __future__ import annotations

from aletheia_nexus.workbench.web.status_registry import (
    Dimension,
    StatusSpec,
    status_spec,
)

_ALERT_TONES = frozenset({"human", "warn", "danger"})


def job_status_chip(job, dimension: Dimension, code: str | None) -> None:
    """Shared status codes do not make a study or a local import a download."""
    status_chip(
        dimension,
        code,
        show_dimension=dimension != "acquisition"
        or job.get("kind") in {"acquisition", "acquire"},
    )


def status_chip(
    dimension: Dimension,
    code: str | None,
    *,
    show_dimension: bool = True,
    custom_label: str | None = None,
):
    """Render a dimension-scoped Tufte dot+ink indicator (wash pill reserved for alerts)."""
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
        if spec.tone in _ALERT_TONES:
            ui.icon(spec.icon, size="13px").props("aria-hidden=true")
        else:
            ui.element("span").classes("an-status-dot").props("aria-hidden=true")
        ui.label(text)
    return chip
