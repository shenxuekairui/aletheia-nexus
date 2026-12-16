"""Pure Python presenter for /search: keyword matching, evidence vs paper views, and stale guards."""

from __future__ import annotations

from typing import Any

from aletheia_nexus.workbench.scientific_text import scientific_filename_text
from aletheia_nexus.workbench.web.drafts import DraftStore

SEARCH_DRAFT_SLOT = "search_query"


def hit_display_title(hit: dict[str, Any]) -> str:
    """Resolve human-readable bilingual paper title instead of raw paper_id."""
    doc = hit.get("document") if isinstance(hit.get("document"), dict) else {}
    src = hit.get("source") if isinstance(hit.get("source"), dict) else {}
    raw = (
        hit.get("title_zh")
        or doc.get("title_zh")
        or src.get("title_zh")
        or hit.get("title")
        or doc.get("title_original")
        or doc.get("title")
        or src.get("title")
        or hit.get("paper_title")
        or hit.get("paper_id")
        or "未命名文献"
    )
    return scientific_filename_text(str(raw))


def group_hits_by_paper(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate individual page/paragraph hits under their paper/material."""
    buckets: dict[str, dict[str, Any]] = {}
    for hit in hits:
        pid = str(hit.get("paper_id") or hit.get("artifact") or "unknown")
        grp = buckets.setdefault(
            pid,
            {
                "paper_id": pid,
                "title": hit_display_title(hit),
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
        if scope == "handoff":
            if not handoff_ids:
                raise ValueError("文献库交接已失效，请重新选择论文。")
            ids = list(dict.fromkeys(handoff_ids))
        elif scope == "basket":
            ids = list(
                dict.fromkeys(
                    self.ctx.library.selection() if basket_ids is None else basket_ids
                )
            )
        elif scope == "collection":
            if not collection_name:
                raise ValueError("请先选择固定集合，或明确切换到全库范围。")
            collections = self.ctx.library.collections()
            if collection_name not in collections:
                raise ValueError("固定集合已删除或更名，请刷新后重新选择。")
            ids = list(dict.fromkeys(collections[collection_name]))
        elif scope != "all":
            raise ValueError("检索范围已失效，请重新选择。")
        else:
            ids = None
        if ids is not None:
            if ids and {r["id"] for r in self.ctx.library.get_many(ids)} != set(ids):
                raise ValueError("所选范围包含失效文献，请重新选择。")
            return ids
        if folder or tags:
            rows = self.ctx.library.scan(folder=folder or None, tags=tuple(tags))[
                "items"
            ]
            return [r["id"] for r in rows]
        return None

    def scoped_search(
        self,
        params: dict[str, Any],
        *,
        offset: int = 0,
        snapshot: str | None = None,
        export_mode: str = "page",
        selected: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Resolve the live library scope again before paging or using a result."""
        scope = params["scope"]
        collection = params["collection"] if scope == "collection" else None
        ids = self.resolve_scope_ids(
            scope, handoff_ids=params["handoff_ids"], collection_name=collection
        )
        if params["role"] == "SUPPLEMENT" and not params["include_si"]:
            raise ValueError("仅检索 SI 时请勾选“含 SI”，或更改来源。")
        if export_mode not in {"page", "selected", "all"}:
            raise ValueError("请选择有效的操作范围。")
        selection = None
        if export_mode == "all":
            selection = "all"
        elif export_mode == "selected":
            if not selected:
                raise ValueError("请先勾选需要的证据。")
            selection = selected
        report = self.run_search(
            params["query"],
            ids=ids,
            include_si=params["include_si"],
            mode=params["mode"],
            exact=params["exact"],
            role=params["role"],
            section_type=params["section_type"],
            offset=offset if selection is None else 0,
            expected_snapshot=snapshot,
            selection=selection,
        )
        report["scope"] = {
            "kind": scope,
            "collection": collection,
            "paper_ids": ids,
            "include_si": params["include_si"],
        }
        report["export_mode"] = export_mode
        return report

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
        expected_snapshot: str | None = None,
        selection: str | tuple[str, ...] | None = None,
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
            expected_snapshot=expected_snapshot,
            selection=selection,
        )
        hits = list(report.get("hits") or [])
        self._enrich_hits_from_library(hits)
        return {
            **report,
            "hits": hits,
            "paper_groups": group_hits_by_paper(hits),
        }

    def _enrich_hits_from_library(self, hits: list[dict[str, Any]]) -> None:
        """Attach library bilingual titles, role, DOI, and resolved page onto raw search hits."""
        scan_fn = getattr(getattr(self.ctx, "library", None), "scan", None)
        by_id: dict[str, dict[str, Any]] = {}
        by_sha: dict[str, dict[str, Any]] = {}
        by_doi: dict[str, dict[str, Any]] = {}
        if callable(scan_fn):
            for item in (scan_fn() or {}).get("items") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("id"):
                    by_id[str(item["id"])] = item
                if item.get("pdf_sha256"):
                    by_sha[str(item["pdf_sha256"])] = item
                if item.get("doi"):
                    by_doi[str(item["doi"]).casefold()] = item

        for hit in hits:
            src = hit.get("source") if isinstance(hit.get("source"), dict) else {}
            role = str(src.get("document_role") or hit.get("role") or "ARTICLE")
            hit["role"] = role
            if "page" not in hit:
                pages = hit.get("pages") or []
                hit["page"] = int(pages[0]) if pages else 1

            parent_sha = str((src.get("parent") or {}).get("pdf_sha256") or "")
            doi_key = str(src.get("doi") or hit.get("doi") or "").casefold()
            row = (
                by_id.get(str(hit.get("paper_id") or ""))
                or by_sha.get(str(src.get("pdf_sha256") or ""))
                or (by_sha.get(parent_sha) if parent_sha else None)
                or (by_doi.get(doi_key) if doi_key else None)
                or {}
            )
            if not hit.get("doi") and (src.get("doi") or row.get("doi")):
                hit["doi"] = src.get("doi") or row.get("doi")
            zh = str(row.get("title_zh") or hit.get("title_zh") or "").strip()
            orig = str(
                row.get("title_original")
                or row.get("title")
                or src.get("title")
                or hit.get("title")
                or ""
            ).strip()
            suffix = "（SI 附件）" if role == "SUPPLEMENT" else ""
            if zh:
                hit["title_zh"] = (
                    f"{zh}{suffix}" if suffix and not zh.endswith(suffix) else zh
                )
            if orig and not hit.get("title"):
                hit["title"] = (
                    f"{orig}{suffix}" if suffix and not orig.endswith(suffix) else orig
                )

    def is_response_current(
        self,
        *,
        expected_root: str,
        expected_token: int,
        current_token: int,
    ) -> bool:
        return (
            str(self.ctx.library.root) == expected_root
            and expected_token == current_token
        )

    def export_hits_pack(
        self,
        hits: list[dict[str, Any]],
        *,
        context_pages: int = 1,
        search_report: dict | None = None,
    ) -> dict[str, Any]:
        if not hits:
            raise ValueError("当前没有可导出的检索命中证据。")
        if not isinstance(hits, list) or any(not isinstance(h, dict) for h in hits):
            raise ValueError("检索命中列表格式无效，请刷新检索结果后重试。")
        if search_report is not None:
            return self.ctx.research.export_evidence(
                hits, context_pages=int(context_pages), search_report=search_report
            )
        return self.ctx.research.export_evidence(hits, context_pages=int(context_pages))

    def collection_names(self) -> list[str]:
        return sorted(self.ctx.library.collections().keys(), key=str.casefold)
