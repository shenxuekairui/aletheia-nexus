"""Clerestory telemetry stat card with top hairline accent, tabular numeral, and mini ring."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

_TONE_RING_COLOR = {
    "acquisition": "var(--an-primary)",
    "supplement": "var(--an-accent-violet)",
    "parse": "var(--an-accent-teal)",
    "human": "var(--an-accent-amber)",
    "source": "var(--an-dim-source-fg)",
}


def stat_card(
    label: str,
    value: str | int,
    *,
    subtitle: str = "",
    icon: str | None = None,  # noqa: ARG001 - kept for API compatibility
    tone: str = "acquisition",
    index: str = "",
    ratio: tuple[int, int] | None = None,
    on_click: Callable[[], Any] | None = None,
):
    """Render an elevated porcelain KPI card with top spectral edge & optional coverage ring."""
    from nicegui import ui

    is_interactive = on_click is not None
    tag = "button" if is_interactive else "div"
    cls = f"an-stat-card tone-{tone}" + (" is-clickable" if is_interactive else "")

    card = ui.element(tag).classes(cls)
    if is_interactive:
        card.props("type=button")
        card.on("click", on_click)

    ring_color = _TONE_RING_COLOR.get(tone, "var(--an-primary)")
    den = int(ratio[1]) if ratio is not None else 0
    num = int(ratio[0]) if ratio is not None else 0
    pct = max(0, min(100, round((num / den) * 100))) if den > 0 else 0

    with card:
        with ui.element("div").classes("an-stat-top"):
            with ui.row().classes("items-center gap-1.5"):
                if index:
                    ui.label(index).classes("an-stat-index")
                ui.label(label).classes("an-stat-label")
            if is_interactive:
                ui.icon("north_east", size="13px").classes("an-stat-arrow").props(
                    "aria-hidden=true"
                )

        with ui.element("div").classes("an-stat-main"):
            with ui.element("div").classes("an-stat-value-row"):
                ui.label(str(value)).classes("an-stat-value")
                if ratio is not None and den > 0:
                    ui.label(f"/ {den}").classes("an-stat-denom")
            if ratio is not None and den > 0:
                circ = 75.398
                offset = circ * (1.0 - pct / 100.0)
                ui.html(
                    f'<svg width="34" height="34" viewBox="0 0 32 32" role="img" aria-label="解析覆盖 {pct}%">'
                    '<circle cx="16" cy="16" r="12" fill="none" stroke="var(--an-border-subtle)" stroke-width="2.8"/>'
                    f'<circle cx="16" cy="16" r="12" fill="none" stroke="{ring_color}" stroke-width="2.8" '
                    f'stroke-linecap="round" stroke-dasharray="{circ:.3f}" stroke-dashoffset="{offset:.2f}" '
                    'transform="rotate(-90 16 16)"/>'
                    f'<text x="16" y="16.5" text-anchor="middle" dominant-baseline="central" '
                    f'font-size="8" font-weight="700" font-family="var(--an-font-mono)" fill="var(--an-text-primary)">{pct}%</text>'
                    "</svg>",
                    sanitize=False,
                ).classes("shrink-0")

        if subtitle:
            ui.label(subtitle).classes("an-stat-meta truncate")
    return card
