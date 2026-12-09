"""Action error boundary and expert JSON diagnostics."""

from __future__ import annotations

import inspect
import json


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


def json_view(value, *, label: str = "详情"):
    from nicegui import ui

    title = label if label.startswith("专家") else "专家 · " + label
    with ui.expansion(title, icon="data_object").classes("w-full"):
        ui.code(json_text(value), language="json").classes(
            "w-full max-h-96 overflow-auto"
        )


def action_guard(callback):
    """Convert errors at a UI action boundary into visible, actionable messages."""
    from nicegui import helpers, ui

    client = ui.context.client
    wants_arg = helpers.expects_arguments(callback)

    async def _invoke(*args):
        try:
            with client.layout:
                result = callback(*args)
                if inspect.isawaitable(result):
                    return await result
                return result
        except Exception as exc:
            from aletheia_nexus.workbench.messages import error_record

            if client.is_deleted:
                raise
            record = error_record(exc)
            with client.layout:
                ui.notify(
                    record["message"],
                    type="negative",
                    timeout=12000,
                    multi_line=True,
                    close_button="关闭",
                )
                if not record["known"]:
                    with (
                        ui.dialog() as diagnostic,
                        ui.card().classes(
                            "an-modal-card w-[760px] max-w-[95vw] p-5 gap-3"
                        ),
                    ):
                        ui.label("操作未完成").classes("text-lg font-bold")
                        ui.label(record["message"]).classes(
                            "whitespace-pre-wrap text-sm"
                        )
                        with ui.expansion(
                            "原始诊断（专家）", icon="data_object"
                        ).classes("an-advanced-panel w-full"):
                            ui.code(
                                json.dumps(
                                    {
                                        "诊断代码": record["code"],
                                        "原始原因": record["raw"],
                                    },
                                    ensure_ascii=False,
                                    indent=2,
                                )
                            ).classes("w-full max-h-96 overflow-auto")
                        with ui.row().classes("w-full justify-end"):
                            ui.button("关闭", on_click=diagnostic.close).props("flat")
                    diagnostic.open()

    if wants_arg:

        async def run_with_event(event):
            return await _invoke(event)

        return run_with_event

    async def run_no_args():
        return await _invoke()

    return run_no_args
