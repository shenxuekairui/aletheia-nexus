"""Readable editing and history of native, immutable scientific revisions."""

from .revisions import revised_field, revision_history_rows

__all__ = ["revised_field", "revision_history_rows", "render_revision_history"]


def render_revision_history(result):
    from nicegui import ui

    from .ui_common import rows_table

    with ui.expansion("版本与修订历史", icon="history").classes("w-full"):
        rows = revision_history_rows(result)
        if not rows:
            ui.label("这是原始科研结果，尚无人工或 AI 修订历史。")
            return
        ui.label(
            "第 1 版为不可变原始结果；每次修订创建下一版。人工确认只适用于该次明确核对的条目。"
        ).classes("an-muted text-sm")
        rows_table(
            rows,
            columns=[
                {
                    "name": key,
                    "label": label,
                    "field": key,
                    "align": "left",
                    "style": "white-space:pre-wrap;min-width:110px;max-width:320px",
                }
                for key, label in (
                    ("version", "版本"),
                    ("author", "修订人"),
                    ("reason", "修改理由"),
                    ("authority", "修订方式"),
                    ("confirmed", "人工确认"),
                    ("at", "时间"),
                    ("target", "修订条目"),
                )
            ],
        )
