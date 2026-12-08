"""Pure Python presenter for library collections, filters, tag groups, and tag ops."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


class OrganizationPresenter:
    """Optimistic-concurrency safe controller for mutable library organization."""

    def __init__(self, ctx):
        self.ctx = ctx

    def snapshot(self) -> dict[str, Any]:
        items = self.ctx.library.scan()["items"]
        tags = sorted(
            {t for row in items for t in row.get("tags", [])}, key=str.casefold
        )
        return {
            "items": items,
            "all_tags": tags,
            "collections": self.ctx.library.collections(),
            "filters": self.ctx.library.filters(),
            "tag_groups": self.ctx.library.tag_groups(),
        }

    def save_collection(
        self,
        name: str,
        ids: list[str],
        *,
        baseline: list[str] | None = None,
        confirm_changes: bool = False,
    ) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("请输入固定研究集合名称。")
        current = self.ctx.library.collections().get(clean)
        if baseline is not None and list(current or []) != list(baseline):
            raise ValueError("研究集合在编辑期间已被其他操作修改，请刷新后再保存。")
        before_set = set(baseline if baseline is not None else (current or []))
        after_set = set(ids)
        added = sorted(after_set - before_set)
        removed = sorted(before_set - after_set)
        if current is not None and (added or removed) and not confirm_changes:
            raise ValueError("请先核对成员增减明细并勾选确认修改研究集合。")
        saved = self.ctx.library.save_collection(clean, list(dict.fromkeys(ids)))
        return {"name": clean, "ids": saved, "added": added, "removed": removed}

    def save_filter(self, name: str, rules: dict[str, Any]) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("请输入保存筛选名称。")
        return self.ctx.library.save_filter(clean, deepcopy(rules))

    def save_tag_group(self, name: str, tags: list[str]) -> list[str]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("请输入标签分组名称。")
        return self.ctx.library.save_tag_group(clean, list(dict.fromkeys(tags)))

    def rename_named(self, section: str, old: str, new: str) -> dict[str, Any]:
        return self.ctx.library.rename_named(section, old, new)

    def delete_named(self, section: str, name: str) -> None:
        self.ctx.library.delete_named(section, name)

    def rename_tag(self, old: str, new: str) -> dict[str, Any]:
        return self.ctx.library.rename_tag(old, new)

    def delete_tag(self, tag: str) -> dict[str, Any]:
        return self.ctx.library.delete_tag(tag)
