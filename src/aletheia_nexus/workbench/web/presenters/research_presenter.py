"""Pure Python presenter for /research: snapshots, strategies, planning, and consent gates."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from aletheia_nexus.processing.contracts import digest
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.research_defaults import research_defaults
from aletheia_nexus.workbench.web.drafts import DraftStore, strip_sensitive_draft_fields

RESEARCH_DRAFT_SLOT = "research_task_draft"
VALID_EXTRACTION_STRATEGIES = {"source_first", "direct"}
RESEARCH_MODE_OPTIONS = {
    "local": "本地规则提取（零费用）",
    "parsed": "AI 深度文本分析（调用外部模型）",
    "hybrid": "AI 图文混合分析（解析文本 + 关键原页图）",
}


def normalize_research_mode(mode: str | None) -> str:
    """Map retired 'deepseek' draft/settings mode to 'parsed' in memory without mutating disk."""
    raw = str(mode or "local").strip()
    if raw == "deepseek":
        return "parsed"
    if raw in RESEARCH_MODE_OPTIONS or raw == "direct":
        return raw
    return "local"


def default_strategy_for_task(
    task: dict[str, Any] | None = None, *, is_new: bool = True
) -> str:
    """Use source_first for new ordinary tasks while preserving direct on legacy tasks."""
    if is_new or task is None:
        return "source_first"
    raw = ((task.get("parameters") or {}).get("extraction_strategy")) or task.get(
        "extraction_strategy"
    )
    if not raw:
        return "direct"
    if str(raw) not in VALID_EXTRACTION_STRATEGIES:
        raise ValueError(f"不受支持或已退役的提取策略：{raw}")
    return str(raw)


def validate_strategy(strategy: str) -> str:
    if str(strategy) not in VALID_EXTRACTION_STRATEGIES:
        raise ValueError("提取策略仅支持 source_first（先读后组装）或 direct（直读）。")
    return str(strategy)


def task_requires_extra_pages_consent(task: dict[str, Any] | None) -> bool:
    if not isinstance(task, dict):
        return False
    budget = task.get("budget") or {}
    return int(budget.get("max_supplement_rounds") or 0) > 0


class ResearchPresenter:
    """Manages immutable plan drafts, strict consent stripping, and duplicate submit checks."""

    def __init__(self, ctx, drafts: DraftStore | None = None):
        self.ctx = ctx
        self.drafts = drafts
        self.last_table_notices: list[dict[str, Any]] = []

    def default_settings(self) -> dict[str, Any]:
        return research_defaults(self.ctx.settings.get("research"))

    def load_draft(self, *, known_doc_ids: set[str] | None = None) -> dict[str, Any]:
        if self.drafts is None:
            return {}
        loaded = self.drafts.load(RESEARCH_DRAFT_SLOT, existing_doc_ids=known_doc_ids)
        data = strip_sensitive_draft_fields(dict((loaded or {}).get("data") or {}))
        if "mode" in data:
            data["mode"] = normalize_research_mode(data.get("mode"))
        if (
            isinstance(data.get("task"), dict)
            and data["task"].get("mode") == "deepseek"
        ):
            task_copy = deepcopy(data["task"])
            task_copy["mode"] = "parsed"
            task_copy["allow_remote"] = True
            data["task"] = task_copy
        return data

    def save_draft(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self.drafts is None:
            return None
        return self.drafts.save(RESEARCH_DRAFT_SLOT, payload)

    def prepare_materials(
        self,
        ids: list[str],
        *,
        include_si: bool = False,
    ) -> dict[str, Any]:
        if not ids:
            raise ValueError("请先在选材篮或文献库选定至少一篇论文。")
        prepared = self.ctx.research.prepare(ids, include_si=bool(include_si))
        self.last_table_notices = list(prepared.get("table_notices") or [])
        return prepared

    def capture_table_notices_from_envelope(
        self, envelope: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        notices = list((envelope or {}).get("table_notices") or [])
        self.last_table_notices = notices
        return notices

    def build_local_plan(
        self,
        goal: str,
        ids: list[str],
        *,
        include_si: bool = False,
        mode: str = "local",
        task_type: str = "extract",
        extraction_strategy: str = "source_first",
        context_pages: int = 1,
        rules: list[str] | None = None,
        query: str = "",
    ) -> dict[str, Any]:
        strat = validate_strategy(extraction_strategy)
        resolved_mode = normalize_research_mode(mode)
        defaults = self.default_settings()
        task = self.ctx.research.local_plan(
            goal,
            ids,
            include_si=bool(include_si),
            model=defaults["model"],
            budget=defaults["budget"],
            mode=resolved_mode,
            task_type=task_type,
        )
        configured = self.ctx.research.configure_plan(
            task,
            {
                "extraction_strategy": strat,
                "context_pages": int(context_pages),
                "query": query or "",
                **({"rules": rules} if rules is not None else {}),
            },
            previous=None,
        )
        if "table_notices" in configured:
            self.last_table_notices = list(configured.get("table_notices") or [])
        else:
            self.last_table_notices = list(
                getattr(self.ctx.research, "last_table_notices", []) or []
            )
        return configured["task"]

    def submit_remote_plan(
        self,
        goal: str,
        ids: list[str],
        *,
        include_si: bool = False,
        planning_consent: bool = False,
        planning_max_cost: float = 0.5,
        max_cost: float = 2.0,
        max_calls: int = 10,
    ) -> dict[str, Any]:
        if not planning_consent:
            raise ValueError(
                "远程自然语言规划需先勾选“明确授权发送元数据以生成研究方案”。"
            )
        defaults = self.default_settings()
        return self.ctx.jobs.submit(
            "research_plan",
            "远程自然语言研究规划",
            [{"id": pid} for pid in ids],
            lambda _ctx: self.ctx.research.plan(
                goal,
                ids,
                include_si=bool(include_si),
                consent=True,
                model=defaults["model"],
                max_cost=float(max_cost),
                max_calls=int(max_calls),
                planning_max_cost=float(planning_max_cost),
                budget=defaults["budget"],
                context=_ctx,
            ),
            parameters={"goal": goal, "ids": list(ids), "include_si": bool(include_si)},
        )

    def apply_plan_edits(
        self,
        task: dict[str, Any],
        *,
        extraction_strategy: str,
        context_pages: int,
        query: str = "",
        rules: list[str] | None = None,
    ) -> dict[str, Any]:
        strat = validate_strategy(extraction_strategy)
        configured = self.ctx.research.configure_plan(
            deepcopy(task),
            {
                "extraction_strategy": strat,
                "context_pages": int(context_pages),
                "query": query or "",
                **({"rules": list(rules)} if rules is not None else {}),
            },
            previous=None,
        )
        if "table_notices" in configured:
            self.last_table_notices = list(configured.get("table_notices") or [])
        else:
            self.last_table_notices = list(
                getattr(self.ctx.research, "last_table_notices", []) or []
            )
        updated_task = configured["task"]
        self.ctx.research.validate_plan(updated_task)
        return updated_task

    def submit_execute(
        self,
        task: dict[str, Any],
        *,
        content_consent: bool = False,
        extra_pages_consent: bool = False,
    ) -> dict[str, Any]:
        checked = self.ctx.research.validate_plan(task)["task"]
        mode = checked.get("mode") or "local"
        if mode != "local" and not content_consent:
            raise ValueError(
                "执行外部模型研究任务前，请明确勾选发送已选材料内容的外发授权。"
            )
        if task_requires_extra_pages_consent(checked) and not extra_pages_consent:
            raise ValueError(
                "当前预算允许额外补充页推理（max_supplement_rounds > 0），请勾选额外页授权。"
            )

        plan_hash = digest(checked)
        active = [
            j
            for j in self.ctx.jobs.list()
            if j.get("status") not in TERMINAL
            and (j.get("parameters") or {}).get("task_digest") == plan_hash
        ]
        if active:
            raise ValueError("相同计划的研究任务正在执行中，已拦截重复提交。")

        return self.ctx.jobs.submit(
            "research",
            f"科研任务 · {str(checked.get('objective') or '')[:30]}",
            checked.get("documents") or [],
            lambda _ctx: self.ctx.research.execute(
                checked,
                consent=bool(content_consent),
                allow_extra_pages=bool(extra_pages_consent),
                context=_ctx,
            ),
            parameters={
                "task_digest": plan_hash,
                "mode": mode,
                "task_id": checked.get("id"),
            },
        )
