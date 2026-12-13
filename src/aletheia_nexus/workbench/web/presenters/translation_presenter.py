"""Pure Python presenter for manual-protected title translation."""

from __future__ import annotations

import inspect
from copy import deepcopy
from threading import RLock
from typing import Any

from aletheia_nexus.core.consent import (
    ConsentError,
    consume_consent_grant,
    issue_consent_grant,
    translation_fingerprint,
)
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.title_rules import (
    classify_title_translation_state,
    is_manual_translation,
)
from aletheia_nexus.workbench.translation import translation_options


def is_manually_protected(row: dict[str, Any]) -> bool:
    return is_manual_translation(row)


def title_translation_scope(
    rows: list[dict[str, Any]],
    *,
    mode: str = "missing",
    retranslate_machine: bool = False,
    override_manual: bool = False,
) -> dict[str, Any]:
    """Select eligible IDs using shared title_rules with strict opt-in override switches."""
    if type(retranslate_machine) is not bool:
        raise ValueError("retranslate_machine must be a boolean")
    if type(override_manual) is not bool:
        raise ValueError("override_manual must be a boolean")
    retranslate_flag = bool(retranslate_machine or mode == "all")

    eligible: list[str] = []
    protected: list[str] = []
    skipped_existing: list[str] = []
    needs_translation: list[str] = []
    has_machine: list[str] = []
    machine_retranslate: list[str] = []
    manual_override: list[str] = []
    skipped_chinese: list[str] = []
    skipped_missing: list[str] = []

    for row in rows:
        pid = str(row["id"])
        state = classify_title_translation_state(row)
        if state == "MISSING_ORIGINAL":
            skipped_missing.append(pid)
            continue
        if state == "CHINESE_ORIGINAL":
            skipped_chinese.append(pid)
            skipped_existing.append(pid)
            continue
        if state == "MANUAL_PROTECTED":
            if override_manual:
                eligible.append(pid)
                manual_override.append(pid)
            else:
                protected.append(pid)
            continue
        if state == "NEEDS_CHINESE_TITLE":
            eligible.append(pid)
            needs_translation.append(pid)
            continue
        # HAS_MACHINE_TITLE
        if retranslate_flag:
            eligible.append(pid)
            machine_retranslate.append(pid)
        else:
            has_machine.append(pid)
            skipped_existing.append(pid)

    return {
        "eligible_ids": eligible,
        "protected_ids": protected,
        "skipped_existing_ids": skipped_existing,
        "needs_translation_ids": needs_translation,
        "has_machine_ids": has_machine,
        "machine_retranslate_ids": machine_retranslate,
        "manual_override_ids": manual_override,
        "skipped_chinese_ids": skipped_chinese,
        "skipped_missing_ids": skipped_missing,
    }


def _est_count(value: Any) -> int:
    if isinstance(value, (list, tuple, set)):
        return len(value)
    return int(value or 0)


def _snapshot_map(rows: list[dict[str, Any]]) -> dict[str, tuple[str, str | None]]:
    snapshots: dict[str, tuple[str, str | None]] = {}
    for row in rows:
        trans = (
            row.get("translation") if isinstance(row.get("translation"), dict) else {}
        )
        snapshots[str(row["id"])] = (
            str(row.get("title_zh") or ""),
            trans.get("updated_at"),
        )
    return snapshots


class TranslationPresenter:
    """Manages offline single-paper title edits and consent-gated batch translations."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._submit_lock = RLock()

    def issue_batch_consent_grant(
        self,
        ids: list[str],
        *,
        mode: str = "missing",
        force: bool = False,
        override_manual: bool = False,
        options: dict[str, Any] | None = None,
    ) -> str:
        """Mint a single-use batch translation grant bound to target IDs and options."""
        analysis = self.estimate_batch(
            ids,
            mode=mode,
            force=force,
            override_manual=override_manual,
            options=options,
        )
        target_ids = list(analysis["eligible_ids"])
        if not target_ids:
            raise ValueError("当前策略下无可翻译的文献；无需签发翻译授权。")
        fp = translation_fingerprint(
            target_ids,
            mode=mode,
            force=force,
            override_manual=override_manual,
            options=analysis["options"],
        )
        return issue_consent_grant("title_translation", fp)

    def save_single_manual(
        self, paper_id: str, title_zh: str, *, confirmed: bool = True
    ) -> dict[str, Any]:
        clean = (title_zh or "").strip()
        if not clean:
            return self.ctx.translation.clear(paper_id)
        return self.ctx.translation.edit(paper_id, clean, confirmed=bool(confirmed))

    def estimate_batch(
        self,
        ids: list[str],
        *,
        mode: str = "missing",
        force: bool = False,
        override_manual: bool = False,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if type(force) is not bool:
            raise ValueError("force must be a boolean")
        if type(override_manual) is not bool:
            raise ValueError("override_manual must be a boolean")
        unique_ids = list(dict.fromkeys(ids))
        if not unique_ids:
            rows = []
        else:
            get_many = getattr(self.ctx.library, "get_many", None)
            if callable(get_many):
                rows = [
                    row
                    for row in get_many(unique_ids)
                    if isinstance(row, dict) and row.get("id")
                ]
            else:
                scan_fn = getattr(self.ctx.library, "scan", None)
                if callable(scan_fn):
                    by_id = {
                        row["id"]: row
                        for row in ((scan_fn() or {}).get("items") or [])
                        if isinstance(row, dict) and row.get("id")
                    }
                    rows = [by_id[pid] for pid in unique_ids if pid in by_id]
                else:
                    rows = [self.ctx.library.get(pid) for pid in unique_ids]
                    rows = [r for r in rows if r]
        retranslate_flag = bool(force or mode == "all")
        scope = title_translation_scope(
            rows,
            mode=mode,
            retranslate_machine=retranslate_flag,
            override_manual=override_manual,
        )
        raw_opts = deepcopy(
            options
            if options is not None
            else (self.ctx.settings.get("translation") or {})
        )
        opts = translation_options(raw_opts)
        if scope["eligible_ids"]:
            est = self.ctx.translation.estimate(
                scope["eligible_ids"],
                opts,
                force=force,
                override_manual=override_manual,
            )
        else:
            est = {
                "total": 0,
                "confirmed": [],
                "cached": [],
                "pending": [],
                "planned_calls": 0,
                "max_calls": opts["max_calls"],
                "max_cost": opts["max_cost"],
                "currency": opts["model"].get("currency", "CNY"),
                "options": opts,
                "force": force,
                "override_manual": override_manual,
            }
        return {
            **scope,
            "estimate": est,
            "options": opts,
            "force": force,
            "override_manual": override_manual,
            "snapshots": _snapshot_map(rows),
        }

    def submit_batch(
        self,
        ids: list[str],
        *,
        mode: str = "missing",
        consent: bool = False,
        force: bool = False,
        override_manual: bool = False,
        options: dict[str, Any] | None = None,
        consent_grant: str | None = None,
    ) -> dict[str, Any]:
        if type(consent) is not bool:
            raise ValueError("consent must be a boolean")
        if type(force) is not bool:
            raise ValueError("force must be a boolean")
        if type(override_manual) is not bool:
            raise ValueError("override_manual must be a boolean")
        with self._submit_lock:
            analysis = self.estimate_batch(
                ids,
                mode=mode,
                force=force,
                override_manual=override_manual,
                options=options,
            )
            target_ids = list(analysis["eligible_ids"])
            if not target_ids:
                raise ValueError(
                    "当前策略下无可翻译的文献；如需重译已有机器译名或覆盖人工译名，请手动勾选相应开关后重新估算。"
                )
            opts = analysis["options"]
            est = analysis["estimate"]
            needs_remote = _est_count(est.get("pending")) > 0
            if needs_remote and not consent:
                raise ValueError(
                    "存在未缓存英文标题待调用模型翻译，请先明确勾选授权并确认费用上限。"
                )

            frozen_target_ids = list(target_ids)
            frozen_snapshots = {
                pid: analysis["snapshots"][pid]
                for pid in frozen_target_ids
                if pid in analysis["snapshots"]
            }
            fp = translation_fingerprint(
                frozen_target_ids,
                mode=mode,
                force=force,
                override_manual=override_manual,
                options=opts,
            )
            active = [
                j
                for j in self.ctx.jobs.list()
                if j.get("kind") == "translation"
                and j.get("status") not in TERMINAL
                and (j.get("parameters") or {}).get("translation_fingerprint") == fp
            ]
            if active:
                raise ValueError("相同范围的标题翻译任务正在执行中，已拦截重复提交。")
            if consent_grant is not None:
                try:
                    consume_consent_grant(
                        consent_grant,
                        action_kind="title_translation",
                        fingerprint=fp,
                    )
                except ConsentError:
                    raise ValueError(
                        "本次翻译授权已使用、过期或范围已变更，请重新核对估算并勾选授权。"
                    ) from None
            worker_grant = (
                issue_consent_grant("title_translation", fp) if needs_remote else None
            )

            def worker(_job_ctx):
                # Preserve the full submission-time target list so every queued paper
                # emits an explicit per-item audit row (e.g. CONCURRENT_MANUAL_EDIT,
                # PRESERVED_MANUAL, SKIPPED, or selected_paper_unavailable) while
                # strictly never expanding scope beyond frozen_target_ids.
                kwargs: dict[str, Any] = {
                    "consent": bool(consent),
                    "context": _job_ctx,
                    "force": force,
                    "override_manual": override_manual,
                    "expected_snapshots": frozen_snapshots,
                }
                if worker_grant is not None:
                    sig = inspect.signature(self.ctx.translation.translate).parameters
                    if "consent_grant" in sig:
                        kwargs["consent_grant"] = worker_grant
                    if "grant_mode" in sig:
                        kwargs["grant_mode"] = mode
                return self.ctx.translation.translate(
                    frozen_target_ids,
                    opts,
                    **kwargs,
                )

            return self.ctx.jobs.submit(
                "translation",
                f"批量补全中文标题（{len(frozen_target_ids)} 篇）",
                [{"id": pid} for pid in frozen_target_ids],
                worker,
                parameters={
                    "ids": frozen_target_ids,
                    "mode": mode,
                    "force": force,
                    "override_manual": override_manual,
                    "options": opts,
                    "translation_fingerprint": fp,
                },
            )
