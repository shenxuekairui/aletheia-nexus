"""Disambiguation modal when multiple catalog records share the same PDF bytes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any

from .action_guard import action_guard


def expand_catalog_source_rows(
    ctx, selected_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Expand merged catalog rows into their individual server-held source records."""
    library = getattr(ctx, "library", None)
    get_paper = getattr(library, "get", None)
    expanded: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in selected_rows:
        if not isinstance(row, dict):
            continue
        raw_members = row.get("member_ids")
        if isinstance(raw_members, (list, tuple)) and raw_members:
            for member_id in raw_members:
                pid = str(member_id or "").strip()
                if not pid or pid in seen:
                    continue
                record = get_paper(pid) if callable(get_paper) else None
                if isinstance(record, dict):
                    seen.add(pid)
                    expanded.append(record)
                elif pid == str(row.get("id") or "").strip():
                    seen.add(pid)
                    expanded.append(row)
        else:
            pid = str(row.get("id") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            expanded.append(row)
    return expanded


def group_rows_by_source(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group catalog rows by identical resolved PDF path / SHA-256 fingerprint."""
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        key = str(row.get("pdf_sha256") or row.get("pdf_path") or row["id"])
        buckets[key].append(row)
    return list(buckets.values())


def submit_catalog_sources(
    ctx,
    selected_rows: list[dict[str, Any]],
    on_confirmed: Callable[[list[str]], Any],
    *,
    action_label: str = "继续提交",
) -> None:
    """Resolve one catalog source per PDF when duplicates exist, checking ContextLease."""
    from nicegui import ui

    if not selected_rows:
        raise ValueError("请先选定至少一篇已登记文献。")

    initial_root = str(ctx.library.root)
    expanded_rows = expand_catalog_source_rows(ctx, selected_rows)
    if not expanded_rows:
        raise ValueError("请先选定至少一篇已登记文献。")
    groups = group_rows_by_source(expanded_rows)
    ambiguous = [grp for grp in groups if len(grp) > 1]
    if not ambiguous:
        if str(ctx.library.root) != initial_root:
            raise ValueError("文库已切换；请刷新当前页面后重试。")
        result = on_confirmed([grp[0]["id"] for grp in groups])
        if hasattr(result, "__await__"):
            import asyncio

            asyncio.ensure_future(result)
        return

    choices: dict[int, str] = {idx: grp[0]["id"] for idx, grp in enumerate(ambiguous)}
    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[680px] max-w-[95vw] p-5 gap-3"),
    ):
        ui.label("同一 PDF 存在多条目录记录").classes("text-lg font-bold")
        ui.label(
            "以下 PDF 在不同分类或来源记录下均有登记；请选择本次操作要采信的那一条来源（不会改动原文件）："
        ).classes("an-muted text-xs")

        for idx, grp in enumerate(ambiguous):
            with ui.element("div").classes(
                "an-inset-panel w-full flex flex-col gap-1.5"
            ):
                ui.label(grp[0].get("title") or grp[0]["id"]).classes(
                    "font-semibold text-xs"
                )
                options = {
                    row["id"]: (
                        f"{row.get('folder') or '文库根目录'} · DOI: {row.get('doi') or '无'} · "
                        f"来源: {row.get('identity_basis') or '本地'}"
                        + (
                            f" · 关联 SI: {len(row.get('attachments') or [])} 份"
                            if row.get("attachments")
                            else " · 无关联 SI"
                        )
                    )
                    for row in grp
                }
                ui.radio(
                    options,
                    value=choices[idx],
                    on_change=lambda e, i=idx: choices.__setitem__(i, e.value),
                ).props("dense")

        async def confirm():
            if str(ctx.library.root) != initial_root:
                raise ValueError("文库已切换；请刷新当前页面后重新选择。")
            resolved: list[str] = []
            amb_idx = 0
            for grp in groups:
                if len(grp) == 1:
                    resolved.append(grp[0]["id"])
                else:
                    resolved.append(choices[amb_idx])
                    amb_idx += 1
            dialog.close()
            res = on_confirmed(resolved)
            if hasattr(res, "__await__"):
                await res

        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button(
                action_label,
                icon="check",
                on_click=action_guard(confirm),
            ).props("color=primary")

    dialog.open()
