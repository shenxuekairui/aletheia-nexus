"""Four-stage acquisition and postprocess progress bar component."""

from __future__ import annotations

from typing import Any


def compute_task_stages(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive 4 explicit stages (正文 / SI / 翻译命名 / 解析) from a job snapshot."""
    status = job.get("status", "QUEUED")
    kind = job.get("kind", "")
    phase = job.get("task_phase") or ""
    stage_text = str(job.get("stage") or "")
    total = max(int(job.get("total") or 1), 1)
    idx = min(int(job.get("current_index") or 0), total)
    base_pct = 100 if status == "COMPLETED" else int((idx / total) * 100)

    if kind == "si_acquisition":
        return [
            {"name": "正文", "pct": 0, "state": "未请求", "tone": "neutral"},
            {"name": "SI", "pct": base_pct or (35 if status == "RUNNING" else 0), "state": stage_text or status, "tone": "primary"},
            {"name": "翻译命名", "pct": 0, "state": "保留原名", "tone": "neutral"},
            {"name": "解析", "pct": 0, "state": "独立池", "tone": "neutral"},
        ]

    if status == "COMPLETED":
        return [
            {"name": "正文", "pct": 100, "state": "已完成", "tone": "primary"},
            {"name": "SI", "pct": 100, "state": "已完成", "tone": "primary"},
            {"name": "翻译命名", "pct": 100, "state": "已就绪", "tone": "secondary"},
            {"name": "解析", "pct": 100, "state": "已处理", "tone": "secondary"},
        ]

    if phase == "postprocess":
        is_parse = "解析" in stage_text
        return [
            {"name": "正文", "pct": 100, "state": "已核验", "tone": "primary"},
            {"name": "SI", "pct": 100, "state": "已核对", "tone": "primary"},
            {
                "name": "翻译命名",
                "pct": 100 if is_parse else 65,
                "state": "已完成" if is_parse else "命名整理中",
                "tone": "secondary",
            },
            {
                "name": "解析",
                "pct": 55 if is_parse else 10,
                "state": "解析正文与 SI" if is_parse else "待解析",
                "tone": "secondary",
            },
        ]

    warn_tone = "warn" if status == "INTERACTION_REQUIRED" else "primary"
    primary_state = "待完成验证" if status == "INTERACTION_REQUIRED" else (stage_text or status)
    return [
        {"name": "正文", "pct": max(base_pct, 25 if status == "RUNNING" else 10), "state": primary_state, "tone": warn_tone},
        {"name": "SI", "pct": max(base_pct - 15, 0), "state": "同步跟进", "tone": "primary"},
        {"name": "翻译命名", "pct": 0, "state": "入库后逐篇", "tone": "secondary"},
        {"name": "解析", "pct": 0, "state": "入库后逐篇", "tone": "secondary"},
    ]


def _stage_dot_class(stage: dict[str, Any]) -> str:
    pct = int(stage.get("pct") or 0)
    tone = stage.get("tone")
    if tone == "warn":
        return "an-stage-dot is-warn"
    if pct >= 100:
        return "an-stage-dot is-done"
    if pct > 0:
        return "an-stage-dot is-active"
    return "an-stage-dot"


def render_stages(stages: list[dict[str, Any]], *, compact: bool = False) -> None:
    """Render precomputed 4-stage segmented progress cells with full-width visible fills."""
    from nicegui import ui

    track_cls = "an-stage-track is-compact w-full" if compact else "an-stage-track w-full"
    with ui.element("div").classes(track_cls):
        for step_num, stage in enumerate(stages, start=1):
            pct = max(0, min(100, int(stage.get("pct") or 0)))
            with ui.element("div").classes("an-stage-cell"):
                with ui.row().classes("w-full items-center gap-1.5 flex-nowrap"):
                    ui.label(f"{step_num:02d}").classes("an-stage-step-num shrink-0")
                    ui.element("span").classes(_stage_dot_class(stage))
                    ui.label(stage["name"]).classes("text-xs font-semibold shrink-0 whitespace-nowrap")
                ui.label(stage["state"]).classes("an-muted text-[11px] truncate w-full leading-tight").tooltip(
                    str(stage["state"])
                )
                bar_cls = "an-stage-bar"
                if stage.get("tone") == "secondary":
                    bar_cls += " is-secondary"
                elif stage.get("tone") == "warn":
                    bar_cls += " is-warn"
                with ui.element("div").classes(bar_cls):
                    ui.element("span").style(f"width: {pct}%")


def render_stage_progress(job: dict[str, Any], *, compact: bool = False) -> None:
    """Render the 4-stage segmented progress row inside a container."""
    render_stages(compute_task_stages(job), compact=compact)
