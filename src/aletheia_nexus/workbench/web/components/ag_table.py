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
