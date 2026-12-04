"""Compact tabular metric segment component supporting inline pulse strip & navigation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

_TONE_DOT_STYLES = {
    "acquisition": "background: var(--an-primary)",
    "supplement": "background: var(--an-dim-si-fg)",
    "parse": "background: var(--an-dim-parse-fg)",
    "human": "background: var(--an-dim-human-fg)",
    "source": "background: var(--an-dim-source-fg)",
}


def stat_card(
    label: str,
    value: str | int,
    *,
    subtitle: str = "",
    icon: str | None = None,  # noqa: ARG001 - kept for API compatibility
    tone: str = "neutral",
    index: str = "",
    ratio: tuple[int, int] | None = None,
    on_click: Callable[[], Any] | None = None,
):
    """Render a Swiss Editorial telemetry cell with 32px tabular numeral & optional coverage ring."""
    from nicegui import ui

    is_interactive = on_click is not None
    tag = "button" if is_interactive else "div"
    cls = "an-stat-card is-clickable" if is_interactive else "an-stat-card"

    card = ui.element(tag).classes(cls)
    if is_interactive:
        card.props("type=button")
        card.on("click", on_click)

    dot_style = _TONE_DOT_STYLES.get(tone, "")
    den = int(ratio[1]) if ratio is not None else 0
    num = int(ratio[0]) if ratio is not None else 0
    pct = max(0, min(100, round((num / den) * 100))) if den > 0 else 0

    with card:
        with ui.element("div").classes("an-stat-top"):
            with ui.row().classes("items-center gap-1.5"):
                if index:
                    ui.label(index).classes("an-stat-index")
                ui.element("span").classes(f"an-status-dot tone-{tone}").style(dot_style)
                ui.label(label).classes("an-stat-label")
            if is_interactive:
                ui.icon("north_east", size="13px").classes("an-stat-arrow").props("aria-hidden=true")

        with ui.element("div").classes("an-stat-main"):
            with ui.element("div").classes("an-stat-value-row"):
                ui.label(str(value)).classes("an-stat-value")
                if ratio is not None and den > 0:
                    ui.label(f"/ {den}").classes("an-stat-denom")
            if ratio is not None and den > 0:
                circ = 69.115
                offset = circ * (1.0 - pct / 100.0)
                ui.html(
                    f'<svg width="30" height="30" viewBox="0 0 28 28" aria-label="{pct}%">'
                    '<circle cx="14" cy="14" r="11" fill="none" stroke="rgba(15,23,42,0.10)" stroke-width="2.5"/>'
                    f'<circle cx="14" cy="14" r="11" fill="none" stroke="var(--an-dim-parse-fg)" stroke-width="2.5" '
                    f'stroke-linecap="round" stroke-dasharray="{circ:.3f}" stroke-dashoffset="{offset:.2f}" '
                    'transform="rotate(-90 14 14)"/>'
                    f'<text x="14" y="14.5" text-anchor="middle" dominant-baseline="central" '
                    f'font-size="7.5" font-weight="700" fill="var(--an-text-primary)">{pct}%</text>'
                    "</svg>",
                    sanitize=False,
                ).classes("shrink-0")

        if subtitle:
            ui.label(subtitle).classes("an-stat-meta truncate")
        if ratio is not None and den > 0:
            with ui.element("div").classes("an-stat-ratio-bar"):
                ui.element("span").style(f"width: {pct}%")
    return card
