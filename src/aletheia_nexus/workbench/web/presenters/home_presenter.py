"""Pure Python presenter for the / home dashboard."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.catalog_groups import catalog_groups
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.scientific_text import scientific_filename_text
from aletheia_nexus.workbench.web.components.stage_progress import compute_task_stages
from aletheia_nexus.workbench.web.presenters.library_presenter import (
    _safe_jobs_list,
    reconcile_paper_si_status,
)
from aletheia_nexus.workbench.web.status_registry import (
    job_status_dimension,
    status_spec,
)


def format_result_summary(result: dict[str, Any]) -> str:
    parts = []
    if result.get("comparison"):
        parts.append(f"跨论文比较 · {result.get('paper_count', 0)} 篇")
    records = int(result.get("records") or 0)
    claims = int(result.get("claims") or 0)
    if records:
        parts.append(f"{records} 条记录")
    if claims:
        parts.append(f"{claims} 项主张")
    if not records and not claims:
        parts.append("尚无数据或主张")
    parts.append(f"{result.get('revisions', 0)} 次修订")
    return " · ".join(parts)


def summarize_tasks_for_home(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    active = [j for j in jobs if j.get("status") not in TERMINAL]
    active_sorted = sorted(
        active,
        key=lambda j: (
            0
            if j.get("status") == "INTERACTION_REQUIRED"
            else 1
            if j.get("status") == "RUNNING"
            else 2
        ),
    )
    interaction = [
        j for j in active_sorted if j.get("status") == "INTERACTION_REQUIRED"
    ]
    shown = (active_sorted if active_sorted else jobs)[:4]
    cards = []
    for job in shown:
        spec = status_spec(
            job_status_dimension(job.get("kind"), job.get("status")),
            job.get("status"),
        )
        cards.append(
            {
                "id": job.get("id"),
                "label": job.get("label") or job.get("kind") or "未命名任务",
                "kind": job.get("kind"),
                "status": job.get("status"),
                "status_spec": spec,
                "stage_text": "任务已结束，历史已保存"
                if job.get("status") in TERMINAL
                else (job.get("stage") or spec.label),
                "is_terminal": job.get("status") in TERMINAL,
                "stages": compute_task_stages(job),
            }
        )
    return {
        "active_count": len(active),
        "interaction_count": len(interaction),
        "cards": cards,
    }


def _paper_source_code(row: dict[str, Any]) -> str:
    integrity = row.get("integrity")
    if integrity == "missing":
        return "missing"
    if integrity == "hash_mismatch":
        return "hash_mismatch"
    if integrity == "verified":
        if row.get("identity_basis") == "acquisition_verified":
            return "VERIFIED"
        return row.get("identity_basis") or "local_declared"
    return "UNKNOWN"


class HomePresenter:
    """Computes Home dashboard metrics, onboarding state, and recent work lists."""

    def __init__(self, ctx):
        self.ctx = ctx

    def snapshot(self) -> dict[str, Any]:
        papers = self.ctx.library.scan()["items"]
        jobs = _safe_jobs_list(self.ctx)
        results = self.ctx.research.results()
        selection_ids = set(self.ctx.library.selection())

        groups = catalog_groups(papers)
        selected_groups = (
            catalog_groups([p for p in papers if p["id"] in selection_ids])
            if selection_ids
            else []
        )
        si_total = sum(int(row.get("si_count") or 0) for row in papers)
        parsed_count = sum(
            1
            for grp in groups
            if any(
                v.get("parse_status") in {"PARSED", "PARTIAL"}
                for v in grp.get("variants", [grp])
            )
        )
        tasks_summary = summarize_tasks_for_home(jobs)

        recent_papers = []
        for grp in reversed(groups[-6:]):
            title_zh = scientific_filename_text(grp.get("title_zh") or "")
            title_orig = scientific_filename_text(
                grp.get("title_original") or grp.get("title") or ""
            )
            title = title_zh or title_orig or "未命名文献"
            meta_parts = [
                part
                for part in (
                    scientific_filename_text(str(grp.get("journal") or "")),
                    str(grp.get("year") or ""),
                    grp.get("folder") or "文库根目录",
                )
                if part
            ]
            si_reconciled = reconcile_paper_si_status(grp, jobs=jobs)
            recent_papers.append(
                {
                    "id": grp["id"],
                    "title": title,
                    "subtitle": " · ".join(meta_parts),
                    "source_spec": status_spec("source", _paper_source_code(grp)),
                    "si_spec": si_reconciled["spec"],
                    "si_label": si_reconciled["badge"]["text"],
                    "si_completeness_notice": si_reconciled["completeness_notice"],
                    "parse_spec": status_spec(
                        "parse", grp.get("parse_status") or "UNPARSED"
                    ),
                }
            )

        recent_results = [
            {
                "id": item.get("run") or item.get("path"),
                "path": item.get("path"),
                "title": (item.get("title") or item.get("objective") or "研究结果")[
                    :72
                ],
                "summary": format_result_summary(item),
            }
            for item in results[:3]
        ]

        return {
            "is_empty": len(papers) == 0,
            "stats": {
                "papers": len(groups),
                "sources": len(papers),
                "supplements": si_total,
                "parsed": parsed_count,
                "results": len(results),
                "active_jobs": tasks_summary["active_count"],
                "interaction_jobs": tasks_summary["interaction_count"],
                "selected_papers": len(selected_groups),
                "selected_sources": sum(len(g["member_ids"]) for g in selected_groups),
            },
            "recent_papers": recent_papers,
            "recent_results": recent_results,
            "tasks": tasks_summary,
        }
