"""Pure Python presenter for /research: snapshots, strategies, planning, and consent gates."""

from __future__ import annotations

import inspect
from copy import deepcopy
from threading import RLock
from typing import Any

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.consent import (
    ConsentError,
    canonical_digest,
    compute_scope_digest,
    consume_consent_grant,
    issue_consent_grant,
    research_execute_fingerprint,
    research_plan_fingerprint,
    strip_consent_fields,
)
from aletheia_nexus.processing.materials import (
    TABULAR_EVIDENCE_PREFIX,
    verify_task_material_boundary,
)
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.research_defaults import research_defaults
from aletheia_nexus.workbench.web.drafts import (
    DraftStore,
)
from aletheia_nexus.workbench.web.drafts import (
    strip_sensitive_draft_fields as _strip_draft_fields,
)

RESEARCH_DRAFT_SLOT = "research_task_draft"
VALID_EXTRACTION_STRATEGIES = {"source_first", "direct"}
RESEARCH_MODE_OPTIONS = {
    "local": "本地整理原文材料（零费用）",
    "parsed": "AI 深度文本分析（调用外部模型）",
    "hybrid": "AI 图文混合分析（解析文本 + 关键原页图）",
}


def strip_sensitive_draft_fields(value: Any) -> Any:
    """Recursively strip all consents, one-time grants, and credentials."""
    return strip_consent_fields(_strip_draft_fields(value))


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


def _task_has_tabular_si_notes(task: dict[str, Any]) -> bool:
    if task.get("table_notices"):
        return True
    for doc in task.get("documents") or []:
        if not isinstance(doc, dict):
            continue
        if doc.get("tabular_sources") or doc.get("table_notices"):
            return True
        if any(
            isinstance(note, str)
            and (
                note.startswith(TABULAR_EVIDENCE_PREFIX)
                or note.startswith("Native XLSX coordinate evidence")
            )
            for note in (doc.get("notes") or [])
        ):
            return True
    return False


class ResearchPresenter:
    """Manages immutable plan drafts, confirmed scope digests, consent stripping, and duplicate submit checks."""

    def __init__(self, ctx, drafts: DraftStore | None = None):
        self.ctx = ctx
        self.drafts = drafts
        self.last_table_notices: list[dict[str, Any]] = []
        self.scope_epoch: int = 0
        self.confirmed_scope: dict[str, Any] | None = None
        self._submit_lock = RLock()

    def default_settings(self) -> dict[str, Any]:
        return research_defaults(self.ctx.settings.get("research"))

    def clear_table_notices(self) -> None:
        self.last_table_notices = []

    def bump_scope_epoch(self, *, clear_notices: bool = True) -> int:
        """Increment scope epoch, invalidate confirmed scope, and optionally clear table notices."""
        self.scope_epoch += 1
        self.confirmed_scope = None
        if clear_notices:
            self.last_table_notices = []
        return self.scope_epoch

    def infer_task_include_si(self, task: dict[str, Any] | None) -> bool | None:
        """Infer whether a task includes SI materials; returns True if SI found, else None."""
        if not isinstance(task, dict):
            return None
        if _task_has_tabular_si_notes(task):
            return True
        docs = task.get("documents") or []
        if not isinstance(docs, list) or not docs:
            return None
        mode = normalize_research_mode(task.get("mode"))
        research_svc = getattr(self.ctx, "research", None)
        app = getattr(research_svc, "app", None)
        check_doc = getattr(app, "check_document", None)
        if callable(check_doc):
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                try:
                    source = check_doc(doc, mode)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                    continue
                if source.identity.get("document_role") == "SUPPLEMENT":
                    return True
        return None

    def _resolve_basket_pairs(self, basket_ids: list[str]) -> list[tuple[str, str]]:
        unique_ids = list(dict.fromkeys(str(pid) for pid in basket_ids if pid))
        if not unique_ids:
            raise ValueError("请先在选材篮或文献库选定至少一篇论文。")
        pairs: list[tuple[str, str]] = []
        app = getattr(getattr(self.ctx, "research", None), "app", None)
        for pid in unique_ids:
            paper = self.ctx.library.get(pid)
            if not isinstance(paper, dict):
                raise ValueError(
                    "选材篮中的文献已缺失或不再有效，请刷新文库后重新生成计划。"
                )
            pdf_path = paper.get("pdf_path")
            sidecar_path = paper.get("sidecar_path")
            if not pdf_path or not sidecar_path:
                raise ValueError("选中文献缺少来源记录，请重新核对选材范围。")
            try:
                resolved_pdf = app.path(pdf_path) if app is not None else pdf_path
                resolved_sidecar = (
                    app.path(sidecar_path) if app is not None else sidecar_path
                )
                pdf_sha = (
                    str(paper.get("pdf_sha256") or "") or sha256_file(resolved_pdf)
                ).casefold()
                sidecar_sha = sha256_file(resolved_sidecar).casefold()
            except (OSError, ValueError, RuntimeError) as exc:
                raise ValueError(f"选材来源校验失败：{exc}") from None
            pairs.append((pdf_sha, sidecar_sha))
        return pairs

    def _source_digests_from_checked(
        self, checked: dict[str, Any]
    ) -> list[dict[str, Any]]:
        helper = getattr(self.ctx.research, "_source_digests_for_checked", None)
        if callable(helper):
            return list(helper(checked))
        task_docs = checked["task"].get("documents") or []
        checked_docs = checked.get("documents") or []
        digests_out: list[dict[str, Any]] = []
        for task_doc, checked_doc in zip(task_docs, checked_docs):
            tabular_notes = [
                n
                for n in (task_doc.get("notes") or [])
                if isinstance(n, str) and n.startswith(TABULAR_EVIDENCE_PREFIX)
            ]
            digests_out.append(
                {
                    "id": checked_doc["id"],
                    "document_role": checked_doc.get("document_role"),
                    "pdf_sha256": checked_doc.get("pdf_sha256"),
                    "acquisition_sidecar_sha256": checked_doc.get(
                        "acquisition_sidecar_sha256"
                    ),
                    "parsed_artifact_id": checked_doc.get("parsed_artifact_id"),
                    "pages": list(task_doc.get("pages") or []),
                    "image_pages": list(task_doc.get("image_pages") or []),
                    "tabular_notes_sha256": canonical_digest(tabular_notes),
                }
            )
        return digests_out

    def _validate_plan_checked(self, task: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.ctx.research.validate_plan(task)
        except ProcessingError as exc:
            raise ValueError(
                f"研究计划材料校验失败（{exc.code}），可能包含篡改、跨论文或失效来源，已拒绝。"
            ) from exc

    def build_scope_snapshot(
        self,
        task: dict[str, Any],
        *,
        basket_ids: list[str],
        include_si: bool,
        scope_epoch: int | None = None,
        scope_unconfirmed: bool = False,
    ) -> dict[str, Any]:
        """Validate task against confirmed controls & server-side manifest and return canonical scope metadata."""
        checked = self._validate_plan_checked(task)
        checked_task = checked["task"]
        mode = normalize_research_mode(checked_task.get("mode"))
        unique_ids = list(dict.fromkeys(str(pid) for pid in basket_ids if pid))
        if not unique_ids:
            raise ValueError("请先在选材篮或文献库选定至少一篇论文。")
        validate_manifest = getattr(
            self.ctx.research, "validate_task_against_manifest", None
        )
        authorized_materials: list[dict[str, Any]] | None = None
        if callable(validate_manifest):
            try:
                manifest = validate_manifest(
                    checked,
                    basket_ids=unique_ids,
                    include_si=bool(include_si),
                )
            except ProcessingError as exc:
                raise ValueError(
                    f"研究计划材料归属校验失败（{exc.code}），请重新生成研究计划。"
                ) from exc
            authorized_materials = list(manifest.get("authorized_materials") or [])
        else:
            expected_pairs = set(self._resolve_basket_pairs(unique_ids))
            article_pairs = {
                (
                    str(d.get("pdf_sha256") or "").casefold(),
                    str(d.get("acquisition_sidecar_sha256") or "").casefold(),
                )
                for d in checked["documents"]
                if d.get("document_role") == "ARTICLE"
            }
            if article_pairs != expected_pairs:
                raise ValueError(
                    "研究计划中的论文范围与当前选材篮不一致，请重新生成研究计划。"
                )
        try:
            sources = [
                self.ctx.research.app.check_document(d, checked_task["mode"])
                for d in checked_task["documents"]
            ]
            verify_task_material_boundary(
                checked_task,
                sources,
                include_si=bool(include_si),
                expected_mode=checked_task["mode"],
            )
        except Exception as exc:
            raise ValueError(
                "研究计划中的 SI 范围或运行方式与当前选项不一致，请重新生成研究计划。"
            ) from exc

        epoch = self.scope_epoch if scope_epoch is None else int(scope_epoch)
        source_digests = self._source_digests_from_checked(checked)
        meta: dict[str, Any] = {
            "scope_epoch": epoch,
            "basket_ids": unique_ids,
            "include_si": bool(include_si),
            "mode": mode,
            "objective": str(checked_task.get("objective") or ""),
            "query": str(checked_task.get("query") or ""),
            "rules": list(checked_task.get("rules") or []),
            "context_pages": int(checked_task.get("context_pages", 1)),
            "extraction_strategy": default_strategy_for_task(
                checked_task, is_new=False
            ),
            "model": deepcopy(checked_task.get("model") or {}),
            "budget": deepcopy(checked_task.get("budget") or {}),
            "source_digests": source_digests,
            "task_digest": checked["task_fingerprint"],
            "scope_unconfirmed": bool(scope_unconfirmed),
        }
        if authorized_materials is not None:
            meta["authorized_materials"] = authorized_materials
        meta["scope_digest"] = compute_scope_digest(meta)
        return meta

    def verify_scope_alignment(
        self,
        task: dict[str, Any],
        *,
        basket_ids: list[str] | None = None,
        include_si: bool | None = None,
        mode: str | None = None,
        objective: str | None = None,
        query: str | None = None,
        rules: list[str] | None = None,
        context_pages: int | None = None,
        extraction_strategy: str | None = None,
        model: dict[str, Any] | None = None,
        budget: dict[str, Any] | None = None,
        expected_scope_epoch: int | None = None,
        expected_scope_digest: str | None = None,
        scope_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Verify frozen task aligns with confirmed scope metadata and live controls."""
        checked = self._validate_plan_checked(task)
        checked_task = checked["task"]
        snapshot = (
            scope_snapshot if scope_snapshot is not None else self.confirmed_scope
        )
        if (
            self.scope_epoch > 0
            and snapshot is None
            and expected_scope_epoch is None
            and expected_scope_digest is None
            and basket_ids is None
            and include_si is None
            and mode is None
        ):
            raise ValueError("研究范围或参数已变更，请重新生成研究计划后再执行。")
        if snapshot is not None:
            if snapshot.get("scope_unconfirmed"):
                raise ValueError("研究范围尚未经用户重新确认，请重新生成研究计划。")
            if expected_scope_epoch is not None and int(expected_scope_epoch) != int(
                snapshot.get("scope_epoch", -1)
            ):
                raise ValueError("研究范围版本已过期，请重新生成并核对计划。")
            if (
                expected_scope_digest is not None
                and expected_scope_digest != snapshot.get("scope_digest")
            ):
                raise ValueError("研究范围摘要不匹配，请重新生成并核对计划。")
            if (
                snapshot.get("task_digest") is not None
                and snapshot.get("task_digest") != checked["task_fingerprint"]
            ):
                raise ValueError(
                    "研究任务内容与已确认计划不一致，请重新校验或重建计划。"
                )

        eff_ids = (
            list(dict.fromkeys(str(pid) for pid in basket_ids if pid))
            if basket_ids is not None
            else (
                list(snapshot["basket_ids"])
                if isinstance(snapshot, dict) and "basket_ids" in snapshot
                else None
            )
        )
        eff_si = (
            bool(include_si)
            if include_si is not None
            else (
                bool(snapshot["include_si"])
                if isinstance(snapshot, dict) and "include_si" in snapshot
                else None
            )
        )
        eff_mode = (
            normalize_research_mode(mode)
            if mode is not None
            else (
                normalize_research_mode(snapshot.get("mode"))
                if isinstance(snapshot, dict) and "mode" in snapshot
                else None
            )
        )
        if eff_mode is not None and eff_mode != normalize_research_mode(
            checked_task.get("mode")
        ):
            raise ValueError("研究计划中的运行方式与当前选择不一致，请重新生成计划。")
        if objective is not None and str(objective) != str(
            checked_task.get("objective") or ""
        ):
            raise ValueError("研究目标已修改，请重新生成研究计划。")
        if (
            query is not None
            and str(query).strip() != str(checked_task.get("query") or "").strip()
        ):
            raise ValueError("聚焦关键词已修改，请重新生成或保存研究计划。")
        if rules is not None and [str(r) for r in rules] != [
            str(r) for r in (checked_task.get("rules") or [])
        ]:
            raise ValueError("研究规则已修改，请重新生成或保存研究计划。")
        if context_pages is not None and int(context_pages) != int(
            checked_task.get("context_pages", 1)
        ):
            raise ValueError("上下文扩展页数已修改，请重新生成或保存研究计划。")
        if extraction_strategy is not None and validate_strategy(
            extraction_strategy
        ) != default_strategy_for_task(checked_task, is_new=False):
            raise ValueError("提取策略已修改，请重新生成或保存研究计划。")
        if model is not None and model != (checked_task.get("model") or {}):
            raise ValueError("模型配置已修改，请重新生成研究计划。")
        if budget is not None and budget != (checked_task.get("budget") or {}):
            raise ValueError("预算上限已修改，请重新生成研究计划。")

        if eff_si is False:
            sources = [
                self.ctx.research.app.check_document(d, checked_task["mode"])
                for d in checked_task["documents"]
            ]
            try:
                verify_task_material_boundary(
                    checked_task,
                    sources,
                    include_si=False,
                    expected_mode=checked_task["mode"],
                )
            except Exception as exc:
                raise ValueError(
                    "当前未勾选纳入补充材料 (SI)，但研究计划中仍包含 SI 内容；请重新生成计划。"
                ) from exc

        if eff_ids is not None and eff_si is not None:
            rebuilt_snapshot = self.build_scope_snapshot(
                checked_task,
                basket_ids=eff_ids,
                include_si=eff_si,
                scope_epoch=(
                    int(snapshot["scope_epoch"])
                    if isinstance(snapshot, dict) and "scope_epoch" in snapshot
                    else self.scope_epoch
                ),
                scope_unconfirmed=False,
            )
            if (
                expected_scope_digest is not None
                and rebuilt_snapshot["scope_digest"] != expected_scope_digest
            ):
                raise ValueError("研究范围摘要校验失败，请重新生成研究计划。")
            if (
                isinstance(snapshot, dict)
                and snapshot.get("scope_digest")
                and rebuilt_snapshot["scope_digest"] != snapshot["scope_digest"]
            ):
                raise ValueError("研究范围与已确认快照不一致，请重新生成研究计划。")
            return rebuilt_snapshot
        if eff_ids is not None:
            resolved_si = (
                eff_si
                if eff_si is not None
                else bool(self.infer_task_include_si(checked_task))
            )
            self.build_scope_snapshot(
                checked_task,
                basket_ids=eff_ids,
                include_si=resolved_si,
                scope_epoch=self.scope_epoch,
                scope_unconfirmed=False,
            )
        else:
            verify_materials = getattr(self.ctx.research, "verify_task_materials", None)
            if callable(verify_materials):
                try:
                    verify_materials(checked, include_si=eff_si)
                except ProcessingError as exc:
                    raise ValueError(
                        f"研究计划材料校验失败（{exc.code}），请重新生成研究计划。"
                    ) from exc
        return deepcopy(snapshot) if isinstance(snapshot, dict) else None

    def _draft_scope_consistent(
        self,
        data: dict[str, Any],
        *,
        known_doc_ids: set[str] | None = None,
    ) -> bool:
        task = data.get("task")
        if not isinstance(task, dict):
            return False
        if data.get("scope_unconfirmed") or data.get("task_stale"):
            return False
        if "include_si" not in data or type(data.get("include_si")) is not bool:
            return False
        doc_ids = data.get("document_ids") or data.get("basket_ids")
        if not isinstance(doc_ids, list) or not doc_ids:
            return False
        if known_doc_ids is not None and any(
            pid not in known_doc_ids for pid in doc_ids
        ):
            return False
        try:
            checked = self.ctx.research.validate_plan(task)
        except Exception:
            return False
        checked_task = checked["task"]
        if normalize_research_mode(data.get("mode")) != normalize_research_mode(
            checked_task.get("mode")
        ):
            return False
        if "goal" in data and str(data.get("goal") or "") != str(
            checked_task.get("objective") or ""
        ):
            return False
        if (
            "query" in data
            and str(data.get("query") or "").strip()
            != str(checked_task.get("query") or "").strip()
        ):
            return False
        if "context_pages" in data and int(data.get("context_pages") or 1) != int(
            checked_task.get("context_pages", 1)
        ):
            return False
        if "rules_text" in data:
            draft_rules = [
                line.strip()
                for line in str(data.get("rules_text") or "").splitlines()
                if line.strip()
            ]
            if draft_rules != [str(r) for r in (checked_task.get("rules") or [])]:
                return False
        try:
            snapshot = self.build_scope_snapshot(
                checked_task,
                basket_ids=list(doc_ids),
                include_si=bool(data["include_si"]),
                scope_epoch=int(data.get("scope_epoch") or 0),
                scope_unconfirmed=False,
            )
        except ValueError:
            return False
        if (
            data.get("scope_digest")
            and data.get("scope_digest") != snapshot["scope_digest"]
        ):
            return False
        if (
            data.get("task_digest")
            and data.get("task_digest") != snapshot["task_digest"]
        ):
            return False
        return True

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

        if isinstance(data.get("task"), dict):
            if "include_si" not in data:
                inferred_si = self.infer_task_include_si(data["task"])
                if inferred_si is True:
                    data["include_si"] = True
                else:
                    data["include_si"] = False
                    data["scope_unconfirmed"] = True
            if self._draft_scope_consistent(data, known_doc_ids=known_doc_ids):
                self.scope_epoch += 1
                self.confirmed_scope = self.build_scope_snapshot(
                    data["task"],
                    basket_ids=list(
                        data.get("document_ids") or data.get("basket_ids") or []
                    ),
                    include_si=bool(data["include_si"]),
                    scope_epoch=self.scope_epoch,
                    scope_unconfirmed=False,
                )
                data["scope_epoch"] = self.scope_epoch
                data["scope_digest"] = self.confirmed_scope["scope_digest"]
                data["task_digest"] = self.confirmed_scope["task_digest"]
                data["scope_unconfirmed"] = False
                data["task_stale"] = False
            else:
                data["scope_unconfirmed"] = True
                data["task_stale"] = True
                self.scope_epoch += 1
                self.confirmed_scope = None
        return data

    def save_draft(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self.drafts is None:
            return None
        sanitized = strip_sensitive_draft_fields(deepcopy(payload))
        if isinstance(sanitized.get("task"), dict):
            if sanitized["task"].get("mode") == "deepseek":
                sanitized["task"]["mode"] = "parsed"
                sanitized["task"]["allow_remote"] = True
            if self._draft_scope_consistent(sanitized):
                snapshot = self.build_scope_snapshot(
                    sanitized["task"],
                    basket_ids=list(
                        sanitized.get("document_ids")
                        or sanitized.get("basket_ids")
                        or []
                    ),
                    include_si=bool(sanitized["include_si"]),
                    scope_epoch=int(sanitized.get("scope_epoch") or self.scope_epoch),
                    scope_unconfirmed=False,
                )
                sanitized["scope_epoch"] = snapshot["scope_epoch"]
                sanitized["scope_digest"] = snapshot["scope_digest"]
                sanitized["task_digest"] = snapshot["task_digest"]
                sanitized["source_digests"] = snapshot["source_digests"]
                sanitized["scope_unconfirmed"] = False
                sanitized["task_stale"] = False
            else:
                sanitized["scope_unconfirmed"] = True
                sanitized["task_stale"] = True
        return self.drafts.save(RESEARCH_DRAFT_SLOT, sanitized)

    def prepare_cloned_draft(
        self,
        task: dict[str, Any],
        *,
        basket_ids: list[str],
        include_si: bool | None = None,
        source_envelope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a clean, consent-free draft from /results clone or supplement flows."""
        task_copy = strip_sensitive_draft_fields(deepcopy(task))
        if task_copy.get("mode") == "deepseek":
            task_copy["mode"] = "parsed"
            task_copy["allow_remote"] = True
        mapped_mode = normalize_research_mode(task_copy.get("mode"))
        env_include_si = (
            source_envelope.get("include_si")
            if isinstance(source_envelope, dict)
            else None
        )
        unconfirmed = False
        if type(include_si) is bool:
            resolved_si = include_si
        elif type(env_include_si) is bool:
            resolved_si = env_include_si
        else:
            inferred = self.infer_task_include_si(task_copy)
            if inferred is True:
                resolved_si = True
            else:
                resolved_si = False
                unconfirmed = True
        rules_list = [str(r) for r in (task_copy.get("rules") or [])]
        draft: dict[str, Any] = {
            "task": task_copy,
            "goal": str(task_copy.get("objective") or ""),
            "mode": mapped_mode,
            "include_si": resolved_si,
            "extraction_strategy": default_strategy_for_task(task_copy, is_new=False),
            "context_pages": int(task_copy.get("context_pages", 1)),
            "query": str(task_copy.get("query") or ""),
            "rules_text": "\n".join(rules_list),
            "document_ids": list(dict.fromkeys(str(pid) for pid in basket_ids if pid)),
            "scope_unconfirmed": unconfirmed,
        }
        if not unconfirmed:
            try:
                snap = self.build_scope_snapshot(
                    task_copy,
                    basket_ids=draft["document_ids"],
                    include_si=resolved_si,
                    scope_epoch=self.scope_epoch,
                    scope_unconfirmed=False,
                )
                draft["scope_epoch"] = snap["scope_epoch"]
                draft["scope_digest"] = snap["scope_digest"]
                draft["task_digest"] = snap["task_digest"]
                draft["source_digests"] = snap["source_digests"]
            except ValueError:
                draft["scope_unconfirmed"] = True
                draft["task_stale"] = True
        return draft

    def prepare_materials(
        self,
        ids: list[str],
        *,
        include_si: bool = False,
    ) -> dict[str, Any]:
        if not ids:
            raise ValueError("请先在选材篮或文献库选定至少一篇论文。")
        self.last_table_notices = []
        prepared = self.ctx.research.prepare(ids, include_si=bool(include_si))
        self.last_table_notices = (
            list(prepared.get("table_notices") or []) if include_si else []
        )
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
        self.last_table_notices = []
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
        if not include_si:
            self.last_table_notices = []
        elif "table_notices" in configured:
            self.last_table_notices = list(configured.get("table_notices") or [])
        else:
            self.last_table_notices = list(
                getattr(self.ctx.research, "last_table_notices", []) or []
            )
        built_task = configured["task"]
        self.scope_epoch += 1
        self.confirmed_scope = self.build_scope_snapshot(
            built_task,
            basket_ids=ids,
            include_si=bool(include_si),
            scope_epoch=self.scope_epoch,
            scope_unconfirmed=False,
        )
        return built_task

    def issue_plan_consent_grant(
        self,
        goal: str,
        ids: list[str],
        *,
        include_si: bool = False,
        planning_max_cost: float = 0.5,
        max_cost: float = 2.0,
        max_calls: int = 10,
    ) -> str:
        defaults = self.default_settings()
        fp = research_plan_fingerprint(
            goal,
            ids,
            include_si=bool(include_si),
            planning_max_cost=float(planning_max_cost),
            max_cost=float(max_cost),
            max_calls=int(max_calls),
            model=defaults["model"],
            budget=defaults["budget"],
        )
        return issue_consent_grant("research_plan", fp)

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
        consent_grant: str | None = None,
        expected_scope_epoch: int | None = None,
    ) -> dict[str, Any]:
        if not planning_consent:
            raise ValueError(
                "远程自然语言规划需先勾选“明确授权发送元数据以生成研究方案”。"
            )
        if not ids:
            raise ValueError("请先在选材篮或文献库选定至少一篇论文。")
        with self._submit_lock:
            if (
                expected_scope_epoch is not None
                and int(expected_scope_epoch) != self.scope_epoch
            ):
                raise ValueError("研究范围在提交规划前已变更，请重新核对后再提交。")
            defaults = self.default_settings()
            plan_fp = research_plan_fingerprint(
                goal,
                ids,
                include_si=bool(include_si),
                planning_max_cost=float(planning_max_cost),
                max_cost=float(max_cost),
                max_calls=int(max_calls),
                model=defaults["model"],
                budget=defaults["budget"],
            )
            active = [
                j
                for j in self.ctx.jobs.list()
                if j.get("kind") == "research_plan"
                and j.get("status") not in TERMINAL
                and (j.get("parameters") or {}).get("plan_fingerprint") == plan_fp
            ]
            if active:
                raise ValueError("相同范围的远程规划任务正在执行中，已拦截重复提交。")
            if consent_grant is not None:
                try:
                    consume_consent_grant(
                        consent_grant,
                        action_kind="research_plan",
                        fingerprint=plan_fp,
                    )
                except ConsentError:
                    raise ValueError(
                        "本次远程规划授权已使用、过期或范围已变更，请重新勾选授权。"
                    ) from None
            worker_grant = issue_consent_grant("research_plan", plan_fp)
            submitted_epoch = self.scope_epoch
            frozen_ids = list(dict.fromkeys(str(pid) for pid in ids))

            def worker(_ctx):
                kwargs: dict[str, Any] = {
                    "include_si": bool(include_si),
                    "consent": True,
                    "model": defaults["model"],
                    "max_cost": float(max_cost),
                    "max_calls": int(max_calls),
                    "planning_max_cost": float(planning_max_cost),
                    "budget": defaults["budget"],
                    "context": _ctx,
                }
                sig = inspect.signature(self.ctx.research.plan).parameters
                if "consent_grant" in sig:
                    kwargs["consent_grant"] = worker_grant
                return self.ctx.research.plan(goal, frozen_ids, **kwargs)

            return self.ctx.jobs.submit(
                "research_plan",
                "远程自然语言研究规划",
                [{"id": pid} for pid in frozen_ids],
                worker,
                parameters={
                    "goal": goal,
                    "ids": frozen_ids,
                    "include_si": bool(include_si),
                    "scope_epoch": submitted_epoch,
                    "plan_fingerprint": plan_fp,
                },
            )

    def load_planned_task(
        self,
        job: dict[str, Any],
        *,
        basket_ids: list[str],
        include_si: bool,
        expected_scope_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Validate and adopt an async research_plan job result only if its scope is still current."""
        params = job.get("parameters") or {}
        if (
            expected_scope_epoch is not None
            and "scope_epoch" in params
            and int(params["scope_epoch"]) != int(expected_scope_epoch)
        ):
            raise ValueError("该规划任务生成于旧的研究范围版本，已失效，请重新规划。")
        if (
            "scope_epoch" in params
            and int(params["scope_epoch"]) != self.scope_epoch
            and expected_scope_epoch is None
        ):
            raise ValueError("研究范围在规划期间已变更，请重新生成研究计划。")
        if "include_si" in params and bool(params["include_si"]) != bool(include_si):
            raise ValueError("补充材料 (SI) 选项与该规划任务不一致，请重新生成计划。")
        norm_basket = list(dict.fromkeys(str(pid) for pid in basket_ids if pid))
        if "ids" in params and list(params["ids"]) != norm_basket:
            raise ValueError("选材篮文献与该规划任务不一致，请重新生成计划。")
        envelope = job.get("result")
        if not isinstance(envelope, dict) or not isinstance(envelope.get("task"), dict):
            raise ValueError("该规划任务尚未返回有效的研究计划。")
        task = deepcopy(envelope["task"])
        self.scope_epoch += 1
        self.confirmed_scope = self.build_scope_snapshot(
            task,
            basket_ids=norm_basket,
            include_si=bool(include_si),
            scope_epoch=self.scope_epoch,
            scope_unconfirmed=False,
        )
        if include_si:
            self.capture_table_notices_from_envelope(envelope)
        else:
            self.last_table_notices = []
        return task

    def apply_plan_edits(
        self,
        task: dict[str, Any],
        *,
        extraction_strategy: str,
        context_pages: int,
        query: str = "",
        rules: list[str] | None = None,
        basket_ids: list[str] | None = None,
        include_si: bool | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        strat = validate_strategy(extraction_strategy)
        task_copy = deepcopy(task)
        if mode is not None:
            expected_mode = normalize_research_mode(mode)
            task_mode = normalize_research_mode(task_copy.get("mode"))
            if expected_mode != task_mode:
                raise ValueError(
                    "计划 JSON 中的运行方式与当前界面选择不一致，请重新生成计划或同步方式。"
                )
            task_copy["mode"] = task_mode
            task_copy["allow_remote"] = task_mode != "local"
        eff_si = (
            bool(include_si)
            if include_si is not None
            else (
                bool(self.confirmed_scope["include_si"])
                if isinstance(self.confirmed_scope, dict)
                and "include_si" in self.confirmed_scope
                else bool(self.infer_task_include_si(task_copy))
            )
        )
        eff_ids = (
            list(dict.fromkeys(str(pid) for pid in basket_ids if pid))
            if basket_ids is not None
            else (
                list(self.confirmed_scope["basket_ids"])
                if isinstance(self.confirmed_scope, dict)
                and "basket_ids" in self.confirmed_scope
                else None
            )
        )
        # Validate materials against authoritative server-side manifest BEFORE saving any plan artifact.
        pre_checked = self._validate_plan_checked(task_copy)
        if eff_ids:
            validate_manifest = getattr(
                self.ctx.research, "validate_task_against_manifest", None
            )
            if callable(validate_manifest):
                try:
                    validate_manifest(
                        pre_checked,
                        basket_ids=eff_ids,
                        include_si=eff_si,
                    )
                except ProcessingError as exc:
                    raise ValueError(
                        f"编辑后的计划 JSON 包含未授权或篡改的材料（{exc.code}），已拒绝。"
                    ) from exc
        else:
            verify_materials = getattr(self.ctx.research, "verify_task_materials", None)
            if callable(verify_materials):
                try:
                    verify_materials(pre_checked, include_si=eff_si)
                except ProcessingError as exc:
                    raise ValueError(
                        f"编辑后的计划 JSON 材料校验失败（{exc.code}），已拒绝。"
                    ) from exc

        if rules is not None:
            task_copy["rules"] = []
        try:
            configured = self.ctx.research.configure_plan(
                task_copy,
                {
                    "extraction_strategy": strat,
                    "context_pages": int(context_pages),
                    "query": query or "",
                    **({"rules": list(rules)} if rules is not None else {}),
                },
                previous=None,
            )
        except ProcessingError as exc:
            raise ValueError(
                f"编辑后的计划 JSON 校验失败（{exc.code}），已拒绝。"
            ) from exc
        updated_task = configured["task"]
        updated_checked = self._validate_plan_checked(updated_task)
        if include_si is False:
            sources = [
                self.ctx.research.app.check_document(d, updated_task["mode"])
                for d in updated_task["documents"]
            ]
            try:
                verify_task_material_boundary(
                    updated_task,
                    sources,
                    include_si=False,
                    expected_mode=updated_task["mode"],
                )
            except Exception as exc:
                raise ValueError(
                    "编辑后的计划 JSON 仍包含 SI 文献或表格 SI 内容，与当前未勾选 SI 的范围冲突。"
                ) from exc
        new_epoch = self.scope_epoch + 1
        new_snapshot: dict[str, Any] | None = None
        if eff_ids:
            new_snapshot = self.build_scope_snapshot(
                updated_task,
                basket_ids=eff_ids,
                include_si=eff_si,
                scope_epoch=new_epoch,
                scope_unconfirmed=False,
            )
        else:
            verify_materials = getattr(self.ctx.research, "verify_task_materials", None)
            if callable(verify_materials):
                try:
                    verify_materials(updated_checked, include_si=eff_si)
                except ProcessingError as exc:
                    raise ValueError(
                        f"编辑后的计划 JSON 材料校验失败（{exc.code}），已拒绝。"
                    ) from exc
        self.scope_epoch = new_epoch
        if new_snapshot is not None:
            self.confirmed_scope = new_snapshot
        if not eff_si:
            self.last_table_notices = []
        elif "table_notices" in configured:
            self.last_table_notices = list(configured.get("table_notices") or [])
        else:
            self.last_table_notices = list(
                getattr(self.ctx.research, "last_table_notices", []) or []
            )
        return updated_task

    def issue_execute_consent_grant(
        self,
        task: dict[str, Any],
        *,
        scope_snapshot: dict[str, Any] | None = None,
    ) -> str:
        """Mint a single-use execution consent grant bound to frozen task and scope."""
        checked = self.ctx.research.validate_plan(task)
        checked_task = checked["task"]
        snapshot = (
            scope_snapshot if scope_snapshot is not None else self.confirmed_scope
        )
        fp = research_execute_fingerprint(
            checked["task_fingerprint"],
            scope_digest=(
                snapshot.get("scope_digest") if isinstance(snapshot, dict) else None
            ),
            model=checked_task.get("model"),
            budget=checked_task.get("budget"),
        )
        return issue_consent_grant("research_execute", fp)

    def issue_extra_pages_consent_grant(
        self,
        task: dict[str, Any],
        *,
        scope_snapshot: dict[str, Any] | None = None,
    ) -> str:
        """Mint a single-use extra-pages consent grant bound to frozen task and scope."""
        checked = self.ctx.research.validate_plan(task)
        checked_task = checked["task"]
        snapshot = (
            scope_snapshot if scope_snapshot is not None else self.confirmed_scope
        )
        fp = research_execute_fingerprint(
            checked["task_fingerprint"],
            scope_digest=(
                snapshot.get("scope_digest") if isinstance(snapshot, dict) else None
            ),
            model=checked_task.get("model"),
            budget=checked_task.get("budget"),
        )
        return issue_consent_grant("extra_pages", fp)

    def submit_execute(
        self,
        task: dict[str, Any],
        *,
        content_consent: bool = False,
        extra_pages_consent: bool = False,
        consent_grant: str | None = None,
        extra_pages_grant: str | None = None,
        scope_snapshot: dict[str, Any] | None = None,
        expected_scope_epoch: int | None = None,
        expected_scope_digest: str | None = None,
        basket_ids: list[str] | None = None,
        include_si: bool | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        with self._submit_lock:
            verified_scope = self.verify_scope_alignment(
                task,
                basket_ids=basket_ids,
                include_si=include_si,
                mode=mode,
                expected_scope_epoch=expected_scope_epoch,
                expected_scope_digest=expected_scope_digest,
                scope_snapshot=scope_snapshot,
            )
            checked_envelope = self.ctx.research.validate_plan(task)
            checked = checked_envelope["task"]
            task_mode = checked.get("mode") or "local"
            if task_mode != "local" and not content_consent:
                raise ValueError(
                    "执行外部模型研究任务前，请明确勾选发送已选材料内容的外发授权。"
                )
            needs_extra = task_requires_extra_pages_consent(checked)
            if needs_extra and not extra_pages_consent:
                raise ValueError(
                    "当前预算允许额外补充页推理（max_supplement_rounds > 0），请勾选额外页授权。"
                )

            plan_hash = checked_envelope["task_fingerprint"]
            exec_fp = research_execute_fingerprint(
                plan_hash,
                scope_digest=(
                    verified_scope.get("scope_digest")
                    if isinstance(verified_scope, dict)
                    else None
                ),
                model=checked.get("model"),
                budget=checked.get("budget"),
            )
            active = [
                j
                for j in self.ctx.jobs.list()
                if j.get("kind") == "research"
                and j.get("status") not in TERMINAL
                and (j.get("parameters") or {}).get("task_digest") == plan_hash
            ]
            if active:
                raise ValueError("相同计划的研究任务正在执行中，已拦截重复提交。")

            if task_mode != "local" and consent_grant is not None:
                try:
                    consume_consent_grant(
                        consent_grant,
                        action_kind="research_execute",
                        fingerprint=exec_fp,
                    )
                except ConsentError:
                    raise ValueError(
                        "本次内容外发授权已使用、过期或研究范围已变更，请重新核对并勾选授权。"
                    ) from None
            if task_mode != "local" and needs_extra and extra_pages_grant is not None:
                try:
                    consume_consent_grant(
                        extra_pages_grant,
                        action_kind="extra_pages",
                        fingerprint=exec_fp,
                    )
                except ConsentError:
                    raise ValueError(
                        "本次额外页授权已使用、过期或研究范围已变更，请重新核对并勾选授权。"
                    ) from None

            worker_grant = (
                issue_consent_grant("research_execute", exec_fp)
                if task_mode != "local"
                else None
            )
            worker_extra_grant = (
                issue_consent_grant("extra_pages", exec_fp)
                if task_mode != "local" and needs_extra
                else None
            )

            def worker(_ctx):
                kwargs: dict[str, Any] = {
                    "consent": bool(content_consent),
                    "allow_extra_pages": bool(extra_pages_consent),
                    "context": _ctx,
                }
                sig = inspect.signature(self.ctx.research.execute).parameters
                has_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.values()
                )
                if worker_grant is not None and ("consent_grant" in sig or has_var_kw):
                    kwargs["consent_grant"] = worker_grant
                if worker_extra_grant is not None and (
                    "extra_pages_grant" in sig or has_var_kw
                ):
                    kwargs["extra_pages_grant"] = worker_extra_grant
                if verified_scope is not None and (
                    "scope_binding" in sig or has_var_kw
                ):
                    kwargs["scope_binding"] = verified_scope
                return self.ctx.research.execute(checked, **kwargs)

            params: dict[str, Any] = {
                "task_digest": plan_hash,
                "mode": task_mode,
                "task_id": checked.get("id"),
            }
            if isinstance(verified_scope, dict):
                params["scope_epoch"] = verified_scope.get("scope_epoch")
                params["scope_digest"] = verified_scope.get("scope_digest")
            return self.ctx.jobs.submit(
                "research",
                f"科研任务 · {str(checked.get('objective') or '')[:30]}",
                checked.get("documents") or [],
                worker,
                parameters=params,
            )
