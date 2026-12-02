"""Pure Python presenter for /search: keyword matching, evidence vs paper views, and stale guards."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.scientific_text import scientific_filename_text
from aletheia_nexus.workbench.web.drafts import DraftStore

SEARCH_DRAFT_SLOT = "search_query"


def group_hits_by_paper(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate individual page/paragraph hits under their paper/material."""
    buckets: dict[str, dict[str, Any]] = {}
    for hit in hits:
        pid = str(hit.get("paper_id") or hit.get("artifact") or "unknown")
        grp = buckets.setdefault(
            pid,
            {
                "paper_id": pid,
                "title": scientific_filename_text(hit.get("title") or hit.get("paper_title") or pid),
                "role": hit.get("role") or "ARTICLE",
                "hits": [],
            },
        )
        grp["hits"].append(hit)
    return list(buckets.values())


class SearchPresenter:
    """Handles keyword corpus search, scope resolution, draft persistence, and evidence export."""

    def __init__(self, ctx, drafts: DraftStore | None = None):
        self.ctx = ctx
        self.drafts = drafts

    def load_draft(self) -> dict[str, Any]:
        if self.drafts is None:
            return {}
        loaded = self.drafts.load(SEARCH_DRAFT_SLOT)
        return dict((loaded or {}).get("data") or {})

    def save_draft(self, state: dict[str, Any]) -> dict[str, Any] | None:
        if self.drafts is None:
            return None
        return self.drafts.save(SEARCH_DRAFT_SLOT, dict(state))

    def resolve_scope_ids(
        self,
        scope: str,
        *,
        handoff_ids: list[str] | None = None,
        basket_ids: list[str] | None = None,
        collection_name: str | None = None,
        folder: str | None = None,
        tags: tuple[str, ...] | list[str] = (),
    ) -> list[str] | None:
        if scope == "handoff" and handoff_ids:
            return list(dict.fromkeys(handoff_ids))
        if scope == "basket":
            return list(dict.fromkeys(basket_ids or self.ctx.library.selection()))
        if scope == "collection" and collection_name:
            rows = self.ctx.library.scan(collection=collection_name)["items"]
            return [r["id"] for r in rows]
        if folder or tags:
            rows = self.ctx.library.scan(folder=folder or None, tags=tuple(tags))["items"]
            return [r["id"] for r in rows]
        return None

    def run_search(
        self,
        query: str,
        *,
        ids: list[str] | None = None,
        include_si: bool = True,
        mode: str = "and",
        exact: bool = False,
        role: str | None = None,
        section_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clean = (query or "").strip()
        if not clean:
            raise ValueError("请输入要检索的关键词或短语。")
        report = self.ctx.research.search(
            clean,
            ids=ids,
            include_si=bool(include_si),
            mode=mode if mode in {"and", "or"} else "and",
            exact=bool(exact),
            role=role or None,
            section_type=section_type or None,
            limit=int(limit),
            offset=int(offset),
        )
        return {
            **report,
            "paper_groups": group_hits_by_paper(report.get("hits") or []),
        }

    def is_response_current(
        self,
        *,
        expected_root: str,
        expected_token: int,
        current_token: int,
    ) -> bool:
        return str(self.ctx.library.root) == expected_root and expected_token == current_token

    def export_hits_pack(self, hits: list[dict[str, Any]], *, context_pages: int = 1) -> dict[str, Any]:
        if not hits:
            raise ValueError("当前没有可导出的检索命中证据。")
        return self.ctx.research.export_evidence(hits, context_pages=int(context_pages))

    def collection_names(self) -> list[str]:
        return sorted(self.ctx.library.collections().keys(), key=str.casefold)
