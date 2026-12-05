"""Semantic design tokens and theme CSS loader (AN v10 Clerestory Gallery)."""

from __future__ import annotations

from pathlib import Path

PALETTE_TOKENS = {
    "primary": "#16529E",
    "secondary": "#465770",
    "accent": "#0B7E8C",
    "positive": "#0F6E4A",
    "warning": "#B85614",
    "negative": "#A61F24",
    "info": "#0B7E8C",
}

ROW_HEIGHTS = {
    "compact": 32,
    "standard": 36,
    "relaxed": 44,
}

ROW_HEIGHT_LABELS = {
    "compact": "超紧凑（32px）",
    "standard": "标准紧凑（36px）",
    "relaxed": "舒展（44px）",
}

_THEME_CSS_PATH = Path(__file__).with_name("assets") / "theme.css"


def load_theme_css() -> str:
    """Return the packaged semantic CSS stylesheet."""
    return _THEME_CSS_PATH.read_text(encoding="utf-8")


def apply_theme(*, density: str = "standard") -> None:
    """Inject semantic CSS tokens and Quasar brand palette once per page client."""
    from nicegui import ui

    row_px = ROW_HEIGHTS.get(density, ROW_HEIGHTS["standard"])
    ui.add_css(load_theme_css() + f"\n:root {{ --an-row-height: {row_px}px; }}\n")
    ui.colors(
        primary=PALETTE_TOKENS["primary"],
        secondary=PALETTE_TOKENS["secondary"],
        accent=PALETTE_TOKENS["accent"],
        positive=PALETTE_TOKENS["positive"],
        warning=PALETTE_TOKENS["warning"],
        negative=PALETTE_TOKENS["negative"],
        info=PALETTE_TOKENS["info"],
    )
