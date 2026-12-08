"""Pure Python presenter for manual-protected title translation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text or "")


def is_manually_protected(row: dict[str, Any]) -> bool:
    trans = row.get("translation") or {}
    return bool(
        row.get("title_zh")
        and (trans.get("confirmed") or trans.get("source") == "manual")
    )


def title_translation_scope(
    rows: list[dict[str, Any]], *, mode: str = "missing"
) -> dict[str, Any]:
    """Select eligible IDs while strictly protecting manual/confirmed translations."""
    eligible: list[str] = []
    protected: list[str] = []
    skipped_existing: list[str] = []
    for row in rows:
        pid = str(row["id"])
        if is_manually_protected(row):
            protected.append(pid)
            continue
        orig = str(row.get("title_original") or row.get("title") or "")
        if _has_cjk(orig):
            skipped_existing.append(pid)
            continue
        if mode == "missing" and str(row.get("title_zh") or "").strip():
            skipped_existing.append(pid)
            continue
        eligible.append(pid)
    return {
        "eligible_ids": eligible,
        "protected_ids": protected,
        "skipped_existing_ids": skipped_existing,
    }


def _est_count(value: Any) -> int:
    if isinstance(value, (list, tuple, set)):
        return len(value)
    return int(value or 0)


class TranslationPresenter:
    """Manages offline single-paper title edits and consent-gated batch translations."""

    def __init__(self, ctx):
        self.ctx = ctx

    def save_single_manual(
        self, paper_id: str, title_zh: str, *, confirmed: bool = True
    ) -> dict[str, Any]:
        return self.ctx.translation.edit(paper_id, title_zh, confirmed=bool(confirmed))

    def estimate_batch(
        self,
        ids: list[str],
        *,
        mode: str = "missing",
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rows = [self.ctx.library.get(pid) for pid in dict.fromkeys(ids)]
        rows = [r for r in rows if r]
        scope = title_translation_scope(rows, mode=mode)
        opts = deepcopy(options or self.ctx.settings.get("translation") or {})
        est = (
            self.ctx.translation.estimate(scope["eligible_ids"], opts)
            if scope["eligible_ids"]
            else {
                "total": 0,
                "confirmed": 0,
                "cached": 0,
                "pending": 0,
                "estimated_cost": 0.0,
            }
        )
        return {**scope, "estimate": est, "options": opts}

    def submit_batch(
        self,
        ids: list[str],
        *,
        mode: str = "missing",
        consent: bool = False,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        analysis = self.estimate_batch(ids, mode=mode, options=options)
        target_ids = analysis["eligible_ids"]
        if not target_ids:
            raise ValueError("所选论文均已有人工确认或缓存中文标题，无需发起翻译。")
        opts = analysis["options"]
        est = analysis["estimate"]
        needs_remote = _est_count(est.get("pending")) > 0
        if needs_remote and not consent:
            raise ValueError(
                "存在未缓存英文标题待调用模型翻译，请先明确勾选授权并确认费用上限。"
            )

        snapshot_ids = list(dict.fromkeys(ids))

        def worker(_job_ctx):
            fresh_rows = [self.ctx.library.get(pid) for pid in snapshot_ids]
            fresh_rows = [r for r in fresh_rows if r]
            recomputed = title_translation_scope(fresh_rows, mode=mode)["eligible_ids"]
            if not recomputed:
                return {
                    "status": "COMPLETED",
                    "translated": 0,
                    "skipped_manual": len(fresh_rows),
                }
            return self.ctx.translation.translate(
                recomputed,
                opts,
                consent=bool(consent),
                context=_job_ctx,
            )

        return self.ctx.jobs.submit(
            "translation",
            f"批量补全中文标题（{len(target_ids)} 篇）",
            [{"id": pid} for pid in target_ids],
            worker,
            parameters={"ids": target_ids, "mode": mode, "options": opts},
        )
