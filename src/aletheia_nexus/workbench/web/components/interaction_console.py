"""Shared INTERACTION_REQUIRED human continuation console for /acquire and /tasks."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    allowed_job_controls,
)

from .action_guard import action_guard
from .status_chip import status_chip


def _extract_site(info: dict[str, Any]) -> str:
    explicit = info.get("site") or info.get("host") or info.get("publisher")
    if explicit:
        return str(explicit)
    raw_source = info.get("source")
    if isinstance(raw_source, dict):
        raw_source = (
            raw_source.get("site") or raw_source.get("host") or raw_source.get("url")
        )
    if raw_source:
        text = str(raw_source).strip()
        if text:
            host = urlsplit(text).hostname
            return host or text
    return "机构/出版商站点"


def _extract_auto_resume(info: dict[str, Any], job: dict[str, Any]) -> bool:
    if "auto_resume" in info:
        return bool(info["auto_resume"])
    if "auto_monitoring" in info:
        return bool(info["auto_monitoring"])
    if "auto_resume_interaction" in info:
        return bool(info["auto_resume_interaction"])
    if "auto_resume_interaction" in job:
        return bool(job["auto_resume_interaction"])
    params = job.get("parameters")
    if isinstance(params, dict) and "auto_resume_interaction" in params:
        return bool(params["auto_resume_interaction"])
    return False


def interaction_console_state(job: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized UI state when a job is waiting for human verification or boundary resume."""
    if not job or job.get("status") != "INTERACTION_REQUIRED":
        return None
    interaction = job.get("interaction")
    info = (
        dict(interaction)
        if isinstance(interaction, dict)
        else {"message": str(interaction or "")}
    )
    paper_dict = info.get("paper") if isinstance(info.get("paper"), dict) else {}
    stage = str(info.get("stage") or job.get("task_phase") or job.get("stage") or "")
    kind = str(
        info.get("kind")
        or info.get("challenge_type")
        or info.get("challenge")
        or "INTERACTION_REQUIRED"
    )
    is_paper_boundary = stage == "paper_boundary" or kind == "paper_boundary"
    recheck_at = job.get("interaction_recheck_requested_at")
    current_item = job.get("current_item")
    if isinstance(current_item, dict):
        current_item_label = str(
            current_item.get("doi")
            or current_item.get("title")
            or (current_item.get("request") or {}).get("doi")
            or (current_item.get("request") or {}).get("title")
            or ""
        )
    else:
        current_item_label = str(current_item or "")

    doi = str(
        info.get("doi")
        or paper_dict.get("doi")
        or paper_dict.get("title")
        or paper_dict.get("cnki_id")
        or current_item_label
        or "—"
    )
    title = str(
        info.get("title")
        or paper_dict.get("title")
        or paper_dict.get("doi")
        or info.get("doi")
        or current_item_label
        or "—"
    )
    auto_resume = _extract_auto_resume(info, job)
    controls = allowed_job_controls(job)
    return {
        "job_id": str(job.get("id") or ""),
        "site": _extract_site(info),
        "doi": doi,
        "title": title,
        "stage": stage,
        "browser_session": str(
            info.get("browser_session") or info.get("session") or "AN 默认浏览器会话"
        ),
        "challenge_code": kind,
        "message": str(
            info.get("message")
            or info.get("instructions")
            or "请在已打开的本地受控浏览器中完成机构登录或人机验证，然后点击下方继续检查。"
        ),
        "auto_resume": auto_resume,
        "monitoring_label": "自动监测" if auto_resume else "手动触发检查",
        "recheck_requested": bool(recheck_at),
        "is_paper_boundary": is_paper_boundary,
        "continue_label": "继续后续论文" if is_paper_boundary else "立即重新检查",
        "skip_enabled": bool(controls["skip"]),
        "pause_enabled": bool(controls["pause"]),
    }


def render_interaction_console(
    ctx,
    job: dict[str, Any],
    *,
    controls: dict[str, bool] | None = None,
    on_control: Callable[[str], Any] | None = None,
) -> None:
    """Render prominent manual-verification continuation console inside a task card."""
    from nicegui import ui

    state = interaction_console_state(job)
    if state is None:
        return
    effective_controls = controls if controls is not None else allowed_job_controls(job)
    pause_enabled = bool(effective_controls.get("pause"))

    def invoke(action: str):
        latest = ctx.jobs.get(state["job_id"])
        if latest.get("status") != "INTERACTION_REQUIRED":
            raise ValueError(
                "当前任务状态已变化，无需继续人工验证操作，已同步最新状态。"
            )
        if action == "skip" and not state["skip_enabled"]:
            raise ValueError(
                "当前处于多篇边界确认阶段，请使用“继续后续论文”或取消任务。"
            )
        if action == "pause" and not allowed_job_controls(latest).get("pause"):
            raise ValueError(
                f"当前任务状态（{latest.get('status')}）不支持暂停操作，已保持安全不变。"
            )
        ctx.jobs.control(state["job_id"], action)
        if on_control is not None:
            on_control(action)

    with ui.card().classes("an-console-card w-full p-4 gap-3"):
        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("pan_tool", color="warning", size="18px")
                ui.label("人工验证与续取控制台").classes("font-bold text-sm")
                status_chip("human", state["challenge_code"])
            ui.label(
                "自动监测已开启" if state["auto_resume"] else "手动触发检查"
            ).classes("an-status-chip tone-neutral")

        with ui.row().classes("w-full gap-2 flex-wrap text-xs"):
            ui.label(f"目标站点：{state['site']}").classes("an-meta-pill")
            ui.label(f"当前条目：{state['doi']}").classes("an-meta-pill tabular-nums")
            if (
                state["title"]
                and state["title"] != "—"
                and state["title"] != state["doi"]
            ):
                ui.label(f"当前论文：{state['title']}").classes("an-meta-pill")
            ui.label(f"浏览器会话：{state['browser_session']}").classes("an-meta-pill")

        ui.label(state["message"]).classes("text-xs font-medium leading-relaxed")
        if state["recheck_requested"]:
            ui.label("已发送重新检查请求，正在核对最新页面与文件状态…").classes(
                "text-xs an-muted"
            )

        with ui.row().classes("w-full items-center gap-2 flex-wrap pt-1"):
            ui.button(
                state["continue_label"],
                icon="play_arrow",
                on_click=action_guard(lambda: invoke("continue")),
            ).props("color=primary dense")
            skip_btn = ui.button(
                "跳过当前论文",
                icon="skip_next",
                on_click=action_guard(lambda: invoke("skip")),
            ).props("outline dense")
            if not state["skip_enabled"]:
                skip_btn.disable()
            if pause_enabled:
                ui.button(
                    "暂停",
                    icon="pause",
                    on_click=action_guard(lambda: invoke("pause")),
                ).props("outline dense")
            ui.button(
                "安全取消任务",
                icon="cancel",
                on_click=action_guard(lambda: invoke("cancel")),
            ).props("flat dense color=negative")
