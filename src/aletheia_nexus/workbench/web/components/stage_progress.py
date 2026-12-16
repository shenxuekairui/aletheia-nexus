"""Four-stage acquisition and postprocess progress bar component."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.si_progress import (
    is_bound_paper_ids_si_job,
    sanitize_bound_si_text,
)
from aletheia_nexus.workbench.task_view import is_existing_import
from aletheia_nexus.workbench.web.status_registry import job_status_summary

_TERMINAL_WARN_STATES = {
    "PARTIAL": "部分完成",
    "FAILED": "失败",
    "CANCELLED": "已取消",
    "INTERRUPTED": "已中断",
    "NEEDS_REVIEW": "需要重新核对",
    "PERSISTENCE_INCOMPLETE": "已交付但持久化未完成",
}

_CONTROL_STAGE_STATES = {
    "QUEUED": ("排队中", "neutral"),
    "PAUSE_REQUESTED": ("等待暂停", "warn"),
    "PAUSED": ("已暂停", "warn"),
    "CANCEL_REQUESTED": ("等待取消", "warn"),
}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _single_stage_state(
    status: str,
    base_pct: int,
    stage_text: str,
    *,
    done_label: str = "已完成",
    tone: str = "primary",
) -> tuple[int, str, str]:
    if status == "COMPLETED":
        return 100, done_label, tone
    if status in _TERMINAL_WARN_STATES:
        return base_pct, _TERMINAL_WARN_STATES[status], "warn"
    if status == "INTERACTION_REQUIRED":
        return max(base_pct, 25), "待完成验证", "warn"
    if status in _CONTROL_STAGE_STATES:
        ctrl_label, ctrl_tone = _CONTROL_STAGE_STATES[status]
        return (0 if status == "QUEUED" else base_pct), ctrl_label, ctrl_tone
    active_pct = max(base_pct, 25 if status == "RUNNING" else 0)
    return active_pct, stage_text or status, tone


def _any_postprocess_status(items: list[dict[str, Any]], key: str) -> set[str]:
    statuses: set[str] = set()
    for it in items:
        pp = _dict(it.get("postprocess"))
        node = _dict(pp.get(key))
        st = str(node.get("status") or "").strip()
        if st:
            statuses.add(st)
    return statuses


def compute_task_stages(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive 4 explicit stages (正文 / SI / 翻译命名 / 解析) from a job snapshot."""
    status = str(job.get("status") or "QUEUED")
    kind = str(job.get("kind") or "")
    phase = str(job.get("task_phase") or "")
    stage_text = str(job.get("stage") or "")
    params = _dict(job.get("parameters"))
    workflow = _dict(params.get("workflow"))
    result = _dict(job.get("result"))
    raw_items = result.get("items") or []
    items = [it for it in raw_items if isinstance(it, dict)]

    total = max(int(job.get("total") or len(items) or 1), 1)
    idx = min(int(job.get("current_index") or 0), total)
    base_pct = 100 if status == "COMPLETED" else int((idx / total) * 100)

    if kind == "si_acquisition":
        bound = is_bound_paper_ids_si_job(job)
        if bound:
            # Older receipts used the standalone label even for library repairs.
            stage_text = sanitize_bound_si_text(stage_text)
        has_persistence_incomplete = (
            status == "PERSISTENCE_INCOMPLETE"
            or bool(result.get("persistence_incomplete"))
            or any(
                it.get("status") == "PERSISTENCE_INCOMPLETE"
                or it.get("inventory_persisted") is False
                or (
                    (_dict(_dict(it.get("inventory")).get("delivery")).get("persisted"))
                    is False
                )
                for it in items
            )
        )
        if has_persistence_incomplete:
            si_pct, si_state, si_tone = (
                max(base_pct, 80),
                "已交付但持久化未完成",
                "warn",
            )
        else:
            si_pct, si_state, si_tone = _single_stage_state(
                status,
                base_pct or (35 if status == "RUNNING" else 0),
                stage_text,
                done_label="已完成",
                tone="primary",
            )
        return [
            {
                "name": "正文",
                "pct": 0,
                "state": "不重下正文" if bound else "未请求",
                "tone": "neutral",
            },
            {"name": "SI", "pct": si_pct, "state": si_state, "tone": si_tone},
            {"name": "翻译命名", "pct": 0, "state": "保留原名", "tone": "neutral"},
            {
                "name": "解析",
                "pct": 0,
                "state": "未请求" if bound else "独立池",
                "tone": "neutral",
            },
        ]

    if kind == "parse":
        parse_pct, parse_state, parse_tone = _single_stage_state(
            status, base_pct, stage_text, done_label="已解析", tone="secondary"
        )
        return [
            {"name": "正文", "pct": 0, "state": "文库已有", "tone": "neutral"},
            {
                "name": "SI",
                "pct": 0,
                "state": "按需随文解析" if params.get("include_si") else "未请求",
                "tone": "neutral",
            },
            {"name": "翻译命名", "pct": 0, "state": "未请求", "tone": "neutral"},
            {
                "name": "解析",
                "pct": parse_pct,
                "state": parse_state,
                "tone": parse_tone,
            },
        ]

    if kind in {
        "rename",
        "organization_rename",
        "organize",
        "rollback",
        "translate",
        "translation",
    }:
        done_name = (
            "已翻译"
            if kind in {"translate", "translation"}
            else ("已回滚" if kind == "rollback" else "已命名")
        )
        name_pct, name_state, name_tone = _single_stage_state(
            status, base_pct, stage_text, done_label=done_name, tone="secondary"
        )
        return [
            {"name": "正文", "pct": 0, "state": "未请求", "tone": "neutral"},
            {"name": "SI", "pct": 0, "state": "未请求", "tone": "neutral"},
            {
                "name": "翻译命名",
                "pct": name_pct,
                "state": name_state,
                "tone": name_tone,
            },
            {"name": "解析", "pct": 0, "state": "未请求", "tone": "neutral"},
        ]

    if kind in {"research", "research_plan", "input_normalization"}:
        res_pct, res_state, res_tone = _single_stage_state(
            status,
            base_pct,
            stage_text,
            done_label=job_status_summary(job)[0].label,
            tone="secondary",
        )
        return [
            {"name": "正文", "pct": 0, "state": "未请求", "tone": "neutral"},
            {"name": "SI", "pct": 0, "state": "未请求", "tone": "neutral"},
            {"name": "翻译命名", "pct": 0, "state": "未请求", "tone": "neutral"},
            {"name": "解析", "pct": res_pct, "state": res_state, "tone": res_tone},
        ]

    if kind == "import":
        already_present = bool(items) and all(map(is_existing_import, items))
        imp_pct, imp_state, imp_tone = _single_stage_state(
            status,
            base_pct,
            stage_text,
            done_label="文库已有" if already_present else "已导入",
            tone="primary",
        )
        trans_res = _dict(result.get("translation"))
        parse_res = _dict(result.get("parsing"))
        trans_st = str(trans_res.get("status") or "")
        parse_st = str(parse_res.get("status") or "")
        if trans_st and trans_st != "NOT_REQUESTED":
            t_pct, t_state, t_tone = _single_stage_state(
                trans_st,
                60 if trans_st in _TERMINAL_WARN_STATES else 100,
                "",
                done_label="已翻译",
                tone="secondary",
            )
        else:
            t_pct, t_state, t_tone = 0, "未请求", "neutral"
        if parse_st and parse_st != "NOT_REQUESTED":
            p_pct, p_state, p_tone = _single_stage_state(
                parse_st,
                60 if parse_st in _TERMINAL_WARN_STATES else 100,
                "",
                done_label="已解析",
                tone="secondary",
            )
        else:
            p_pct, p_state, p_tone = 0, "未请求", "neutral"
        return [
            {"name": "正文", "pct": imp_pct, "state": imp_state, "tone": imp_tone},
            {"name": "SI", "pct": 0, "state": "未请求", "tone": "neutral"},
            {"name": "翻译命名", "pct": t_pct, "state": t_state, "tone": t_tone},
            {"name": "解析", "pct": p_pct, "state": p_state, "tone": p_tone},
        ]

    # Acquisition jobs (or fallback)
    if isinstance(params.get("include_si"), bool):
        si_requested = bool(params["include_si"])
    elif items:
        si_requested = any(
            (it.get("si_status") not in {None, "", "NOT_REQUESTED"})
            or (isinstance(it.get("supplements"), dict) and bool(it["supplements"]))
            for it in items
        )
    else:
        si_requested = False

    trans_cfg = _dict(workflow.get("title_translation"))
    trans_res = _dict(result.get("translation"))
    org_res = _dict(result.get("organization"))
    parse_res = _dict(result.get("parsing"))

    item_trans_sts = _any_postprocess_status(items, "translation")
    item_org_sts = _any_postprocess_status(items, "organization")
    item_parse_sts = _any_postprocess_status(items, "parsing")

    trans_requested = (
        bool(trans_cfg.get("enabled"))
        or (str(trans_res.get("status") or "") not in {"", "NOT_REQUESTED"})
        or any(s != "NOT_REQUESTED" for s in item_trans_sts)
    )
    template = str(workflow.get("template") or "").strip()
    custom_template = bool(template and template != "{title_original}")
    org_failed = (str(org_res.get("status") or "") in {"PARTIAL", "FAILED"}) or any(
        s in {"PARTIAL", "FAILED"} for s in item_org_sts
    )
    org_done = (str(org_res.get("status") or "") == "COMPLETED") or (
        bool(item_org_sts)
        and all(s in {"COMPLETED", "NOT_REQUESTED"} for s in item_org_sts)
        and "COMPLETED" in item_org_sts
    )
    naming_requested = trans_requested or custom_template or org_failed

    parse_requested = (
        bool(workflow.get("auto_parse"))
        or (str(parse_res.get("status") or "") not in {"", "NOT_REQUESTED"})
        or any(s != "NOT_REQUESTED" for s in item_parse_sts)
    )

    is_terminal = status == "COMPLETED" or status in _TERMINAL_WARN_STATES
    is_control_hold = status in _CONTROL_STAGE_STATES
    is_postprocess = (
        (not is_terminal) and (not is_control_hold) and phase == "postprocess"
    )
    parsing_active = (
        job.get("postprocess_stage") == "parsing"
        or stage_text == "parse"
        or "解析" in stage_text
    )
    done_main_si = min(idx + 1, total)
    main_si_pct = int((done_main_si / total) * 100)

    # 1. 正文 stage
    has_main_needs_review = (
        status == "NEEDS_REVIEW"
        or bool(result.get("needs_review"))
        or any(
            (it.get("main_status") or it.get("status")) == "NEEDS_REVIEW"
            for it in items
        )
    )
    if has_main_needs_review:
        verified_count = sum(
            1
            for it in items
            if (it.get("main_status") or it.get("status")) == "VERIFIED"
        )
        pct_val = int((verified_count / len(items)) * 100) if items else base_pct
        all_needs_review = bool(items) and all(
            (it.get("main_status") or it.get("status")) == "NEEDS_REVIEW"
            for it in items
        )
        main_stage = {
            "name": "正文",
            "pct": pct_val,
            "state": "需要重新核对"
            if (all_needs_review or not items)
            else "部分需重新核对",
            "tone": "warn",
        }
    elif status == "COMPLETED":
        main_stage = {"name": "正文", "pct": 100, "state": "已完成", "tone": "primary"}
    elif status == "PARTIAL":
        if items and all(
            (it.get("main_status") or it.get("status")) == "VERIFIED" for it in items
        ):
            main_stage = {
                "name": "正文",
                "pct": 100,
                "state": "已核验",
                "tone": "primary",
            }
        else:
            verified_count = sum(
                1
                for it in items
                if (it.get("main_status") or it.get("status")) == "VERIFIED"
            )
            pct_val = int((verified_count / len(items)) * 100) if items else base_pct
            main_stage = {
                "name": "正文",
                "pct": pct_val,
                "state": "部分完成",
                "tone": "warn",
            }
    elif status in _TERMINAL_WARN_STATES:
        if items and all(
            (it.get("main_status") or it.get("status")) == "VERIFIED" for it in items
        ):
            main_stage = {
                "name": "正文",
                "pct": 100,
                "state": "已核验",
                "tone": "primary",
            }
        else:
            main_stage = {
                "name": "正文",
                "pct": base_pct,
                "state": _TERMINAL_WARN_STATES[status],
                "tone": "warn",
            }
    elif status in _CONTROL_STAGE_STATES:
        ctrl_label, ctrl_tone = _CONTROL_STAGE_STATES[status]
        main_stage = {
            "name": "正文",
            "pct": 0 if status == "QUEUED" else base_pct,
            "state": ctrl_label,
            "tone": ctrl_tone,
        }
    elif is_postprocess:
        main_stage = {
            "name": "正文",
            "pct": main_si_pct,
            "state": f"已核验 {done_main_si}/{total}" if total > 1 else "已核验",
            "tone": "primary",
        }
    elif status == "INTERACTION_REQUIRED":
        main_stage = {
            "name": "正文",
            "pct": max(base_pct, 25),
            "state": "待完成验证",
            "tone": "warn",
        }
    else:
        main_stage = {
            "name": "正文",
            "pct": max(base_pct, 25 if status == "RUNNING" else 10),
            "state": stage_text or status,
            "tone": "primary",
        }

    # 2. SI stage
    has_si_persistence_incomplete = (
        status == "PERSISTENCE_INCOMPLETE"
        or bool(result.get("persistence_incomplete"))
        or any(
            it.get("si_status") == "PERSISTENCE_INCOMPLETE"
            or _dict(it.get("supplements")).get("inventory_persisted") is False
            for it in items
        )
    )
    if not si_requested:
        si_stage = {"name": "SI", "pct": 0, "state": "未请求", "tone": "neutral"}
    elif is_terminal:
        si_statuses = [
            str(it.get("si_status") or "") for it in items if it.get("si_status")
        ]
        if has_si_persistence_incomplete:
            si_stage = {
                "name": "SI",
                "pct": 80,
                "state": "已交付但持久化未完成",
                "tone": "warn",
            }
        elif any(
            s
            in {
                "FAILED",
                "PARTIAL",
                "SKIPPED_TOO_LARGE",
                "INTERACTION_REQUIRED",
                "NEEDS_REVIEW",
            }
            for s in si_statuses
        ):
            has_partial = any(
                s in {"PARTIAL", "SKIPPED_TOO_LARGE"} for s in si_statuses
            )
            all_review = bool(si_statuses) and all(
                s == "NEEDS_REVIEW" for s in si_statuses
            )
            si_stage = {
                "name": "SI",
                "pct": 60,
                "state": (
                    "需要重新核对"
                    if all_review
                    else "部分完成"
                    if has_partial
                    else "存在未完成项"
                ),
                "tone": "warn",
            }
        elif si_statuses and all(s == "SI_NOT_FOUND" for s in si_statuses):
            si_stage = {
                "name": "SI",
                "pct": 100,
                "state": "未发现 SI",
                "tone": "neutral",
            }
        elif si_statuses and all(s == "NOT_ATTEMPTED" for s in si_statuses):
            si_stage = {"name": "SI", "pct": 0, "state": "未尝试", "tone": "neutral"}
        elif status == "COMPLETED":
            si_stage = {"name": "SI", "pct": 100, "state": "已完成", "tone": "primary"}
        elif status == "CANCELLED":
            si_stage = {
                "name": "SI",
                "pct": base_pct,
                "state": "已取消",
                "tone": "warn",
            }
        else:
            si_stage = {
                "name": "SI",
                "pct": base_pct,
                "state": "未完成",
                "tone": "warn",
            }
    elif status in _CONTROL_STAGE_STATES:
        ctrl_label, ctrl_tone = _CONTROL_STAGE_STATES[status]
        si_stage = {
            "name": "SI",
            "pct": 0 if status == "QUEUED" else base_pct,
            "state": ctrl_label,
            "tone": ctrl_tone,
        }
    elif is_postprocess:
        si_stage = {
            "name": "SI",
            "pct": main_si_pct,
            "state": f"已核对 {done_main_si}/{total}" if total > 1 else "已核对",
            "tone": "primary",
        }
    else:
        si_pct = base_pct if (total > 1 and idx > 0) else max(base_pct - 15, 0)
        si_stage = {"name": "SI", "pct": si_pct, "state": "同步跟进", "tone": "primary"}

    # 3. 翻译命名 stage
    if not naming_requested:
        naming_stage = {
            "name": "翻译命名",
            "pct": 0,
            "state": "保留原名" if template == "{title_original}" else "未请求",
            "tone": "neutral",
        }
    else:
        naming_warn = (
            (str(trans_res.get("status") or "") in {"PARTIAL", "FAILED"})
            or org_failed
            or any(s in {"PARTIAL", "FAILED"} for s in item_trans_sts)
        )
        naming_completed = is_terminal and (
            status == "COMPLETED"
            or (
                str(trans_res.get("status") or "") == "COMPLETED"
                and not custom_template
            )
            or (org_done and not trans_requested)
            or (
                bool(item_trans_sts)
                and all(s in {"COMPLETED", "NOT_REQUESTED"} for s in item_trans_sts)
                and "COMPLETED" in item_trans_sts
                and (not custom_template or org_done)
            )
        )
        if naming_warn:
            naming_stage = {
                "name": "翻译命名",
                "pct": 60,
                "state": "部分失败",
                "tone": "warn",
            }
        elif naming_completed:
            naming_stage = {
                "name": "翻译命名",
                "pct": 100,
                "state": "已翻译命名" if trans_requested else "已按模板命名",
                "tone": "secondary",
            }
        elif status in _TERMINAL_WARN_STATES:
            naming_stage = {
                "name": "翻译命名",
                "pct": 0,
                "state": "未执行",
                "tone": "neutral",
            }
        elif status in _CONTROL_STAGE_STATES:
            ctrl_label, ctrl_tone = _CONTROL_STAGE_STATES[status]
            naming_stage = {
                "name": "翻译命名",
                "pct": 0
                if status == "QUEUED"
                else (base_pct if phase == "postprocess" else 0),
                "state": ctrl_label,
                "tone": ctrl_tone,
            }
        elif is_postprocess:
            is_parse = parsing_active
            naming_pct = int(((idx + (1.0 if is_parse else 0.65)) / total) * 100)
            if total > 1:
                naming_state = (
                    f"已处理 {done_main_si}/{total}"
                    if is_parse
                    else (
                        f"翻译命名 {done_main_si}/{total}"
                        if trans_requested
                        else f"命名整理 {done_main_si}/{total}"
                    )
                )
            else:
                naming_state = (
                    "已完成"
                    if is_parse
                    else ("翻译命名中" if trans_requested else "命名整理中")
                )
            naming_stage = {
                "name": "翻译命名",
                "pct": naming_pct,
                "state": naming_state,
                "tone": "secondary",
            }
        elif total > 1 and idx > 0:
            naming_stage = {
                "name": "翻译命名",
                "pct": base_pct,
                "state": f"已处理 {idx}/{total} 篇",
                "tone": "secondary",
            }
        else:
            naming_stage = {
                "name": "翻译命名",
                "pct": 0,
                "state": "入库后逐篇",
                "tone": "secondary",
            }

    # 4. 解析 stage
    if not parse_requested:
        parse_stage = {"name": "解析", "pct": 0, "state": "未请求", "tone": "neutral"}
    else:
        parse_st = str(parse_res.get("status") or "")
        parse_failed = parse_st == "FAILED" or "FAILED" in item_parse_sts
        parse_partial = parse_st == "PARTIAL" or "PARTIAL" in item_parse_sts
        parse_completed = is_terminal and (
            parse_st == "COMPLETED"
            or status == "COMPLETED"
            or (
                bool(item_parse_sts)
                and all(s in {"COMPLETED", "NOT_REQUESTED"} for s in item_parse_sts)
                and "COMPLETED" in item_parse_sts
            )
        )
        if parse_partial:
            parse_stage = {
                "name": "解析",
                "pct": 60,
                "state": "部分完成",
                "tone": "warn",
            }
        elif parse_failed:
            parse_stage = {
                "name": "解析",
                "pct": 60,
                "state": "解析失败",
                "tone": "warn",
            }
        elif parse_completed:
            parse_stage = {
                "name": "解析",
                "pct": 100,
                "state": "已解析",
                "tone": "secondary",
            }
        elif status in _TERMINAL_WARN_STATES:
            parse_stage = {
                "name": "解析",
                "pct": 0,
                "state": "未执行",
                "tone": "neutral",
            }
        elif status in _CONTROL_STAGE_STATES:
            ctrl_label, ctrl_tone = _CONTROL_STAGE_STATES[status]
            parse_stage = {
                "name": "解析",
                "pct": 0
                if status == "QUEUED"
                else (base_pct if phase == "postprocess" else 0),
                "state": ctrl_label,
                "tone": ctrl_tone,
            }
        elif is_postprocess:
            is_parse = parsing_active
            parse_pct = int(((idx + (0.55 if is_parse else 0.1)) / total) * 100)
            if total > 1:
                parse_state = (
                    f"解析第 {done_main_si}/{total} 篇"
                    if is_parse
                    else f"待解析 {done_main_si}/{total}"
                )
            else:
                parse_state = (
                    ("解析正文与 SI" if si_requested else "解析正文")
                    if is_parse
                    else "待解析"
                )
            parse_stage = {
                "name": "解析",
                "pct": parse_pct,
                "state": parse_state,
                "tone": "secondary",
            }
        elif total > 1 and idx > 0:
            parse_stage = {
                "name": "解析",
                "pct": base_pct,
                "state": f"已解析 {idx}/{total} 篇",
                "tone": "secondary",
            }
        else:
            parse_stage = {
                "name": "解析",
                "pct": 0,
                "state": "入库后逐篇",
                "tone": "secondary",
            }

    return [main_stage, si_stage, naming_stage, parse_stage]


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

    track_cls = (
        "an-stage-track is-compact w-full" if compact else "an-stage-track w-full"
    )
    with ui.element("div").classes(track_cls):
        for stage in stages:
            pct = max(0, min(100, int(stage.get("pct") or 0)))
            with ui.element("div").classes("an-stage-cell"):
                with ui.row().classes("w-full items-center gap-1.5 flex-nowrap"):
                    ui.element("span").classes(_stage_dot_class(stage))
                    ui.label(stage["name"]).classes(
                        "text-xs font-semibold shrink-0 whitespace-nowrap"
                    )
                ui.label(stage["state"]).classes(
                    "an-muted text-[11px] truncate w-full leading-tight"
                ).tooltip(str(stage["state"]))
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
