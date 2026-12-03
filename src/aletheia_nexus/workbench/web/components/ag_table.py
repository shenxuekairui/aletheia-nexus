"""AG Grid wrapper with Deep-Sea Blue theme, density support, and safe cell readback."""

from __future__ import annotations

from aletheia_nexus.workbench.labels import GRID_LOCALE

SELECTION_COLUMN = "__selection__"


async def read_edited_grid(grid):
    """Commit any active inline cell edit before reading AG Grid client rows."""
    await grid.run_grid_method("stopEditing")
    return await grid.get_client_data()


def metadata_column_state(state: list[dict], valid_fields: set[str]) -> list[dict]:
    """Saved layouts cannot hide or reorder the locked selection control."""
    return [dict(col) for col in state if col.get("colId") in valid_fields]


def status_pill_cell_renderer() -> str:
    """XSS-safe AG Grid cellRenderer JS using createElement + textContent."""
    return """(params) => {
        if (!params.value || typeof params.value !== 'object') return params.value ?? '';
        const span = document.createElement('span');
        const tone = String(params.value.tone || 'neutral').replace(/[^a-z-]/g, '');
        span.className = 'an-status-chip tone-' + tone;
        span.textContent = String(params.value.text || '');
        if (params.value.tooltip) span.title = String(params.value.tooltip);
        return span;
    }"""


def title_cell_renderer() -> str:
    """XSS-safe AG Grid bilingual title hierarchy renderer (zh headline + muted subtitle + count pill)."""
    return """(params) => {
        const raw = String(params.value ?? '');
        if (!raw) return '';
        const lines = raw.split('\\n').map(s => s.trim()).filter(Boolean);
        const wrap = document.createElement('div');
        wrap.className = 'an-title-cell';
        const metaLines = [];
        const textLines = [];
        for (const line of lines) {
            if (line.startsWith('〔') && line.endsWith('〕')) {
                metaLines.push(line.slice(1, -1));
            } else {
                textLines.push(line);
            }
        }
        if (textLines.length > 0) {
            const primary = document.createElement('div');
            primary.className = 'an-title-cell-zh';
            primary.textContent = textLines[0];
            wrap.appendChild(primary);
        }
        for (const sub of textLines.slice(1)) {
            const secondary = document.createElement('div');
            secondary.className = 'an-title-cell-en';
            secondary.textContent = sub;
            wrap.appendChild(secondary);
        }
        for (const meta of metaLines) {
            const badge = document.createElement('span');
            badge.className = 'an-title-cell-meta';
            badge.textContent = meta;
            wrap.appendChild(badge);
        }
        return wrap;
    }"""


def create_ag_table(
    options: dict,
    *,
    theme: str = "quartz",
    classes: str = "an-ag-grid an-library-grid",
):
    """Instantiate a themed NiceGUI AG Grid with Chinese locale defaults."""
    from nicegui import ui

    merged = {
        "localeText": GRID_LOCALE,
        "animateRows": False,
        **options,
    }
    return ui.aggrid(merged, theme=theme).classes(classes)
