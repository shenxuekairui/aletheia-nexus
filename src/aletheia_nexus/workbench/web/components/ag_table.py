"""AG Grid wrapper with Atelier Monograph theme, density support, and safe cell readback."""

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
    """XSS-safe AG Grid cellRenderer JS using Tufte dot-and-ink structure."""
    return r"""(params) => {
        if (!params.value || typeof params.value !== 'object') return params.value ?? '';
        const span = document.createElement('span');
        const tone = String(params.value.tone || 'neutral').replace(/[^a-z-]/g, '');
        span.className = 'an-status-chip tone-' + tone;
        const dot = document.createElement('span');
        dot.className = 'an-status-dot';
        dot.setAttribute('aria-hidden', 'true');
        span.appendChild(dot);
        const label = document.createElement('span');
        const rawText = String(params.value.text || '');
        label.textContent = rawText.replace(/^(正文|SI|解析)\s*·\s*/, '');
        span.appendChild(label);
        const full = [rawText, params.value.tooltip].filter(Boolean).join(' · ');
        span.title = full;
        span.setAttribute('aria-label', full);
        if (params.eGridCell) params.eGridCell.setAttribute('aria-label', full);
        if (params.setTooltip) params.setTooltip(full);
        return span;
    }"""


def title_cell_renderer() -> str:
    """XSS-safe AG Grid bilingual title hierarchy renderer (serif headline + muted subtitle)."""
    return """(params) => {
        const raw = String(params.value ?? '');
        if (!raw) return '';
        const lines = raw.split('\\n').map(s => s.trim()).filter(Boolean);
        const wrap = document.createElement('div');
        wrap.className = 'an-title-cell';
        const row = params.data || {};
        const year = String(row.year || '—');
        const details = ['source_badge', 'si_badge', 'parse_badge']
            .map(key => row[key]?.text).filter(Boolean);
        const summary = [year === '—' ? '年份未记录' : year, raw, ...details].join(' · ');
        wrap.title = summary;
        if (params.eGridCell) params.eGridCell.setAttribute('aria-label', summary);
        if (params.setTooltip) params.setTooltip(summary);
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
            const stamp = document.createElement('span');
            stamp.className = 'an-title-year';
            stamp.textContent = year;
            primary.append(stamp, document.createTextNode(textLines[0]));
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
