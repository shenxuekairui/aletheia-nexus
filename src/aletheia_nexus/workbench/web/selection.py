"""Cross-route persistent SelectionBasket synced with LibraryService and DraftStore."""

from __future__ import annotations

from collections.abc import Callable

from aletheia_nexus.workbench.catalog_groups import catalog_groups

from .drafts import DraftStore, prune_document_ids

BASKET_SLOT = "selection_basket"


class SelectionBasket:
    """Maintains selected paper IDs across routes, refreshes, and restarts."""

    def __init__(self, ctx, draft_store: DraftStore):
        self.ctx = ctx
        self.drafts = draft_store
        self._listeners: list[Callable[[], None]] = []
        self._reconcile_on_init()

    def _reconcile_on_init(self) -> None:
        known = {row["id"] for row in self.ctx.library.scan()["items"]}
        library_ids = prune_document_ids(self.ctx.library.selection(), known)
        saved = self.drafts.load(BASKET_SLOT, existing_doc_ids=known)
        if saved is None:
            self.drafts.save(BASKET_SLOT, {"ids": library_ids})
            return
        saved_ids = prune_document_ids(saved["data"].get("ids") or [], known)
        if library_ids:
            if library_ids != saved_ids:
                self.drafts.save(BASKET_SLOT, {"ids": library_ids})
        elif saved_ids:
            self.ctx.library.set_selection(saved_ids, mode="replace")

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return unsubscribe

    def _notify(self) -> None:
        for callback in list(self._listeners):
            callback()

    def ids(self) -> list[str]:
        return list(self.ctx.library.selection())

    def set_ids(self, ids: list[str], *, mode: str = "replace") -> list[str]:
        updated = self.ctx.library.set_selection(ids, mode=mode)
        self.drafts.save(BASKET_SLOT, {"ids": list(updated)})
        self._notify()
        return updated

    def clear(self) -> list[str]:
        return self.set_ids([], mode="replace")

    def summary(self) -> dict:
        selected_ids = self.ids()
        if not selected_ids:
            return {
                "paper_count": 0,
                "source_count": 0,
                "ids": [],
                "groups": [],
            }
        get_many = getattr(self.ctx.library, "get_many", None)
        if callable(get_many):
            rows = [
                row
                for row in get_many(selected_ids)
                if isinstance(row, dict) and row.get("id")
            ]
        else:
            by_id = {
                row["id"]: row
                for row in ((self.ctx.library.scan() or {}).get("items") or [])
                if isinstance(row, dict) and row.get("id")
            }
            rows = [by_id[item_id] for item_id in selected_ids if item_id in by_id]
        groups = catalog_groups(rows)
        return {
            "paper_count": len(groups),
            "source_count": len(rows),
            "ids": [row["id"] for row in rows],
            "groups": groups,
        }
