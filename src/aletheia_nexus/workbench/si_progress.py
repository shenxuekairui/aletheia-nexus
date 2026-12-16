"""Shared progress labels for library repairs and pre-existing SI job snapshots."""

from __future__ import annotations

from typing import Any

BOUND_SI_STAGE = "库内关联 SI 核对 / 补取"


def sanitize_bound_si_text(text: str) -> str:
    return (
        text.replace("独立 SI 获取", BOUND_SI_STAGE)
        .replace("独立 SI", "库内关联 SI")
        .replace("正文保持未请求（NOT_REQUESTED）", "未重下已验证正文")
        .replace("正文未请求（NOT_REQUESTED）", "未重下已验证正文")
        .replace("正文保持未请求", "未重下已验证正文")
        .replace("正文未请求", "未重下已验证正文")
    )


def is_bound_paper_ids_si_job(job: dict[str, Any]) -> bool:
    """Return True for bound-library paper_ids si_acquisition jobs (distinct from standalone DOI_ONLY)."""
    if not isinstance(job, dict) or str(job.get("kind") or "") != "si_acquisition":
        return False
    params = job.get("parameters")
    params_dict = params if isinstance(params, dict) else {}
    raw_reqs = params_dict.get("requests")
    if isinstance(raw_reqs, (list, tuple)) and bool(raw_reqs):
        return False
    raw_pids = params_dict.get("paper_ids")
    if isinstance(raw_pids, (list, tuple)) and bool(raw_pids):
        return True
    if str(params_dict.get("binding_mode") or "") == "library_paper_id":
        return True
    result = job.get("result")
    result_dict = result if isinstance(result, dict) else {}
    if str(result_dict.get("binding_mode") or "") == "library_paper_id":
        return True
    items_stream: list[Any] = []
    if isinstance(result_dict.get("items"), list):
        items_stream.extend(result_dict["items"])
    if isinstance(job.get("records"), list):
        items_stream.extend(job["records"])
    if any(
        isinstance(it, dict)
        and (
            isinstance(it.get("pdf_path"), str)
            or isinstance(it.get("pdf"), str)
            or isinstance(it.get("new_path"), str)
            or (isinstance(it.get("paper_id"), str) and bool(it["paper_id"].strip()))
            or (
                isinstance(it.get("item_id"), str)
                and it["item_id"].startswith("paper_")
            )
        )
        for it in items_stream
    ):
        return True
    top_items = job.get("items")
    if isinstance(top_items, list) and any(
        isinstance(it, dict)
        and (
            (isinstance(it.get("paper_id"), str) and bool(it["paper_id"].strip()))
            or (isinstance(it.get("id"), str) and it["id"].startswith("paper_"))
        )
        for it in top_items
    ):
        return True
    return False
