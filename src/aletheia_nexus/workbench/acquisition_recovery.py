"""Reviewed retry scopes, bound to current acquisition evidence, without network."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from aletheia_nexus.content.gate import ParserInput, sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.services.supplement_evidence import (
    validate_inventory_payload,
    verify_bound_supplements,
    verify_standalone_supplements,
)

from .acquisition import _options, get_acquisition_defaults, normalize_request
from .settings import atomic_json

CHECKPOINT_SCHEMA = "aletheia-nexus/access-batch-checkpoint/v1"
VALID_RECOVERY_SCOPES = frozenset(
    {"si_only", "main_failed", "all", "selected_subset", "inventory_repair"}
)


def validate_recovery_scope(recovery_scope: str | None) -> str | None:
    """Validate optional recovery_scope against the canonical scope taxonomy."""
    if recovery_scope is None:
        return None
    if not isinstance(recovery_scope, str) or not recovery_scope.strip():
        raise ValueError(
            "恢复范围（recovery_scope）必须为 None 或以下之一：si_only、main_failed、all、selected_subset、inventory_repair。"
        )
    normalized = recovery_scope.strip()
    if normalized not in VALID_RECOVERY_SCOPES:
        raise ValueError(
            f"不支持的恢复范围（recovery_scope）：{recovery_scope!r}；仅支持：{', '.join(sorted(VALID_RECOVERY_SCOPES))}。"
        )
    return normalized


def _is_symlink_or_junction(path: Path) -> bool:
    return bool(
        path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    )


def _ensure_regular_contained_path(
    raw_path: Path,
    *,
    roots: tuple[Path, ...],
    label: str,
) -> Path:
    if not raw_path.is_absolute():
        raise ValueError(f"绑定路径（{label}）必须为绝对路径。")
    root_norm_keys = {os.path.normcase(str(r)) for r in roots}
    cur = raw_path
    while True:
        if _is_symlink_or_junction(cur):
            raise ValueError(f"绑定路径（{label}）不能经过符号链接或目录联接：{cur}")
        if os.path.normcase(str(cur)) in root_norm_keys:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    resolved = raw_path.resolve()
    for root in roots:
        if not resolved.is_relative_to(root):
            raise ValueError(f"绑定路径（{label}）超出允许的根目录范围：{resolved}")
        walk = root
        for part in resolved.relative_to(root).parts:
            walk = walk / part
            if _is_symlink_or_junction(walk):
                raise ValueError(
                    f"绑定路径（{label}）不能使用符号链接或目录联接：{walk}"
                )
    if not raw_path.is_file() or not resolved.is_file():
        raise ValueError(f"绑定文件（{label}）在原绑定位置已缺失：{resolved}")
    return resolved


def validate_bound_main_source(
    binding: dict | None,
    service,
    *,
    request=None,
    check_checkpoint: bool = True,
    checkpoint_path: str | Path | None = None,
) -> ParserInput:
    """Re-verify a bound main PDF, sidecar, SHA-256, identity, checkpoint, and library index."""
    if not isinstance(binding, dict) or not binding:
        raise ValueError("缺少正文绑定信息（main_binding），需要重新核对。")
    for field in (
        "pdf_path",
        "sidecar_path",
        "pdf_sha256",
        "sidecar_sha256",
        "library_root",
    ):
        value = binding.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"正文绑定信息缺少必填字段：{field}。")
    if "article_id" not in binding:
        raise ValueError("正文绑定信息缺少必填字段：article_id。")
    bound_article_id = binding.get("article_id")
    if bound_article_id is not None and (
        not isinstance(bound_article_id, str) or not bound_article_id.strip()
    ):
        raise ValueError("正文绑定信息中的 article_id 必须是非空字符串或 None。")
    if binding.get("doi") is not None and bound_article_id is None:
        raise ValueError("带有 DOI 的正文绑定信息必须包含非空的 article_id。")

    service_root = Path(service.root).resolve()
    library = getattr(service, "library", None)
    library_root = Path(library.root).resolve() if library is not None else service_root
    bound_library_root = Path(binding["library_root"]).resolve()
    if bound_library_root != library_root:
        raise ValueError("正文绑定信息中的文库根目录与当前文库不一致。")

    containment_roots = (
        (library_root, service_root)
        if library_root != service_root
        else (library_root,)
    )
    resolved_pdf = _ensure_regular_contained_path(
        Path(binding["pdf_path"]),
        roots=containment_roots,
        label="bound main pdf",
    )
    resolved_sidecar = _ensure_regular_contained_path(
        Path(binding["sidecar_path"]),
        roots=containment_roots,
        label="bound main sidecar",
    )

    if binding.get("binding_mode") == "library_paper_id":
        raw_pid = binding.get("paper_id")
        if not isinstance(raw_pid, str) or not raw_pid.strip():
            raise ValueError("库内论文 SI 恢复绑定缺少有效的 paper_id。")
        if library is None or not hasattr(library, "get"):
            raise ValueError("当前服务缺少文库实例，无法核验库内论文绑定。")
        lib_entry = library.get(raw_pid)
        if not isinstance(lib_entry, dict) or not isinstance(
            lib_entry.get("pdf_path"), str
        ):
            raise ValueError("绑定的库内论文在当前文库中已不存在。")
        if Path(lib_entry["pdf_path"]).resolve() != resolved_pdf:
            raise ValueError("绑定的库内论文路径与当前文库记录不一致。")
        if lib_entry.get("pdf_sha256") != binding["pdf_sha256"]:
            raise ValueError("绑定的库内论文 PDF SHA-256 与文库记录不一致。")
        if (
            bound_article_id is not None
            and lib_entry.get("article_id") != bound_article_id
        ):
            raise ValueError("绑定的库内论文标识（article_id）与文库记录不一致。")

    if check_checkpoint:
        state_dir = Path(service.state_dir).resolve()
        batch_key = binding.get("batch_key") or (
            request.batch_key if request is not None else None
        )

        def _verify_checkpoint(
            raw_ckpt: str | Path, *, expected_sha256: str | None
        ) -> None:
            ckpt_resolved = _ensure_regular_contained_path(
                Path(raw_ckpt),
                roots=(state_dir,),
                label="bound checkpoint",
            )
            raw_bytes = ckpt_resolved.read_bytes()
            actual_sha = sha256(raw_bytes).hexdigest()
            if expected_sha256 is not None and actual_sha != expected_sha256:
                raise ValueError("绑定的检查点文件在预览后发生哈希变化。")
            try:
                payload = json.loads(raw_bytes)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError("绑定的检查点文件不是有效的 JSON 格式。") from exc
            if (
                not isinstance(payload, dict)
                or payload.get("schema") != CHECKPOINT_SCHEMA
                or not isinstance(payload.get("records"), dict)
            ):
                raise ValueError("绑定的检查点格式或记录结构无效。")
            if batch_key:
                rec = payload["records"].get(batch_key)
                if not isinstance(rec, dict) or rec.get("status") != "VERIFIED":
                    raise ValueError("绑定的检查点逐篇记录不是已核验（VERIFIED）状态。")
                rec_path = rec.get("verified_path")
                if not isinstance(rec_path, str):
                    raise ValueError("绑定的检查点正文路径与当前绑定位置不一致。")
                rec_raw_path = Path(rec_path)
                rec_resolved = rec_raw_path.resolve()
                if rec_resolved != resolved_pdf:
                    ckpt_verified_path = binding.get("checkpoint_verified_path")
                    if (
                        not isinstance(ckpt_verified_path, str)
                        or not ckpt_verified_path.strip()
                        or Path(ckpt_verified_path).resolve() != rec_resolved
                        or not rec_resolved.is_relative_to(library_root)
                        or rec_raw_path.exists()
                        or _is_symlink_or_junction(rec_raw_path)
                        or rec_resolved.exists()
                    ):
                        raise ValueError("绑定的检查点正文路径与当前绑定位置不一致。")
                if rec.get("sha256") != binding["pdf_sha256"]:
                    raise ValueError("绑定的检查点正文 SHA-256 校验值不匹配。")
                if rec.get("sidecar_sha256") != binding["sidecar_sha256"]:
                    raise ValueError(
                        "绑定的检查点来源记录（sidecar）SHA-256 校验值不匹配。"
                    )

        bound_ckpt = binding.get("checkpoint_path")
        if checkpoint_path is not None:
            exec_ckpt_path = Path(checkpoint_path)
            exec_ckpt_resolved = exec_ckpt_path.resolve()
            if exec_ckpt_resolved.exists() or _is_symlink_or_junction(exec_ckpt_path):
                _verify_checkpoint(exec_ckpt_path, expected_sha256=None)
            if bound_ckpt:
                bound_ckpt_path = Path(bound_ckpt)
                bound_ckpt_resolved = bound_ckpt_path.resolve()
                if not bound_ckpt_resolved.is_relative_to(state_dir):
                    raise ValueError("绑定的检查点不在当前获取工作区目录内。")
                if bound_ckpt_resolved != exec_ckpt_resolved:
                    if bound_ckpt_resolved.exists() or _is_symlink_or_junction(
                        bound_ckpt_path
                    ):
                        _verify_checkpoint(
                            bound_ckpt_path,
                            expected_sha256=binding.get("checkpoint_sha256"),
                        )
                    elif not exec_ckpt_resolved.exists():
                        raise ValueError("绑定的检查点文件已缺失。")
                elif not exec_ckpt_resolved.exists():
                    raise ValueError("绑定的检查点文件已缺失。")
            elif not exec_ckpt_resolved.exists():
                raise ValueError("执行检查点文件已缺失。")
        elif bound_ckpt:
            _verify_checkpoint(
                bound_ckpt,
                expected_sha256=binding.get("checkpoint_sha256"),
            )

    expected_doi = binding.get("doi") or (request.doi if request is not None else None)
    checked = validate_parser_input(
        resolved_pdf,
        requested_doi=expected_doi,
        sidecar_path=resolved_sidecar,
    )
    if checked.document_role != "ARTICLE":
        raise ValueError("绑定的文件角色不是正文（ARTICLE）。")
    if checked.identity_basis != "acquisition_verified":
        raise ValueError("绑定的正文未经过获取核验（acquisition_verified）。")
    if checked.pdf_sha256 != binding["pdf_sha256"]:
        raise ValueError("绑定的正文 PDF SHA-256 哈希已发生变化。")
    if checked.sidecar_sha256 != binding["sidecar_sha256"]:
        raise ValueError("绑定的正文来源记录（sidecar）SHA-256 哈希已发生变化。")
    if bound_article_id is not None:
        if checked.article_id != bound_article_id:
            raise ValueError("绑定的正文论文标识（article_id）不匹配。")
    elif checked.article_id is not None:
        raise ValueError("绑定的正文论文标识（article_id）不匹配。")
    if binding.get("doi") and _doi_key(checked.doi) != _doi_key(binding.get("doi")):
        raise ValueError("绑定的正文 DOI 与来源记录不一致。")
    if request is not None and getattr(request, "doi", None):
        if _doi_key(checked.doi) != _doi_key(request.doi):
            raise ValueError("绑定的正文 DOI 与当前请求 DOI 不一致。")
    if (
        binding.get("title")
        and (checked.title or "").strip() != str(binding.get("title") or "").strip()
    ):
        raise ValueError("绑定的正文标题与来源记录不一致。")

    if library is not None and hasattr(library, "scan"):
        lib_items = (library.scan() or {}).get("items") or []
        matching_rows = [
            item
            for item in lib_items
            if isinstance(item, dict)
            and isinstance(item.get("pdf_path"), str)
            and Path(item["pdf_path"]).resolve() == resolved_pdf
        ]
        if len(matching_rows) != 1:
            raise ValueError("绑定的正文 PDF 未能在当前文库原路径唯一匹配。")
        lib_row = matching_rows[0]
        if lib_row.get("pdf_sha256") != binding["pdf_sha256"]:
            raise ValueError("文库索引记录的 PDF SHA-256 与绑定不一致。")
        if (
            isinstance(lib_row.get("sidecar_path"), str)
            and Path(lib_row["sidecar_path"]).resolve() != resolved_sidecar
        ):
            raise ValueError("文库索引记录的来源文件路径与绑定不一致。")
        if (
            bound_article_id is not None
            and lib_row.get("article_id") != bound_article_id
        ):
            raise ValueError("文库索引记录的论文标识（article_id）与绑定不一致。")

    return checked


def _doi_key(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    return normalize_doi(value)


def _resolve_lineage_root_id(job: dict, *, job_lookup=None) -> str | None:
    if not isinstance(job, dict):
        return None
    cur: dict | None = job
    visited: set[str] = set()
    last_id: str | None = None
    while isinstance(cur, dict):
        cur_id = cur.get("id")
        if isinstance(cur_id, str) and cur_id:
            if cur_id in visited:
                break
            visited.add(cur_id)
            last_id = cur_id
        parent_id = cur.get("resume_of")
        if not isinstance(parent_id, str) or not parent_id:
            break
        if parent_id in visited:
            break
        if job_lookup is not None:
            try:
                parent = job_lookup(parent_id)
            except (KeyError, LookupError, ValueError):
                parent = None
            if isinstance(parent, dict):
                cur = parent
                continue
        params = cur.get("parameters")
        if (
            isinstance(params, dict)
            and isinstance(params.get("lineage_root_id"), str)
            and params["lineage_root_id"]
        ):
            return params["lineage_root_id"]
        return parent_id
    return last_id


def _extract_si_limit_metrics(
    supplements_data: dict[str, Any],
    resolved_inventory_path: str | None,
    *,
    prior_inv: dict[str, Any] | None = None,
) -> dict[str, Any]:
    inv = (
        supplements_data.get("inventory")
        if isinstance(supplements_data, dict)
        else None
    )
    if not isinstance(inv, dict) and isinstance(prior_inv, dict):
        inv = prior_inv
    if not isinstance(inv, dict) and resolved_inventory_path:
        p = Path(resolved_inventory_path)
        if p.is_file() and not _is_symlink_or_junction(p):
            try:
                loaded = json.loads(p.read_text("utf-8"))
                if isinstance(loaded, dict):
                    inv = loaded
            except (OSError, UnicodeError, json.JSONDecodeError):
                inv = None
    if not isinstance(inv, dict):
        return {
            "saved_count": 0,
            "reused_count": 0,
            "file_limit_count": 0,
            "file_limit_labels": [],
        }
    raw_entries = inv.get("entries")
    entries = [
        e
        for e in (raw_entries if isinstance(raw_entries, list) else ())
        if isinstance(e, dict)
    ]
    saved_count = sum(
        1
        for e in entries
        if isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") == "SAVED"
    )
    reused_count = sum(
        1
        for e in entries
        if isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") == "REUSED"
    )
    limit_entries = [
        e
        for e in entries
        if isinstance(e.get("delivery"), dict)
        and e["delivery"].get("status") == "NOT_ATTEMPTED"
        and e["delivery"].get("reason") == "FILE_LIMIT"
    ]
    return {
        "saved_count": saved_count,
        "reused_count": reused_count,
        "file_limit_count": len(limit_entries),
        "file_limit_labels": [
            str(e.get("label") or e.get("id") or "") for e in limit_entries[:5]
        ],
    }


def _normalize_standalone_title(doi: str, title: Any) -> str | None:
    from aletheia_nexus.services.standalone_supplements import (
        normalize_requested_si_title,
    )

    return normalize_requested_si_title(title, doi) if isinstance(title, str) else None


def _standalone_si_recovery_preview(
    job: dict,
    service,
    *,
    force_recheck_si: bool = False,
    job_lookup=None,
) -> dict[str, Any]:
    import math

    parameters = job.get("parameters")
    parameters = parameters if isinstance(parameters, dict) else {}
    root = service.root.resolve()
    library = getattr(service, "library", None)
    library_root = library.root.resolve() if library is not None else root
    raw_lib_param = parameters.get("library")
    if raw_lib_param is not None and raw_lib_param != "":
        if isinstance(raw_lib_param, bool) or not isinstance(
            raw_lib_param, (str, Path)
        ):
            raise ValueError("原获取任务包含无效的文库路径参数，无法恢复。")
        if Path(raw_lib_param).resolve() not in {library_root, root}:
            raise ValueError("原获取任务属于另一文库，请切回原文库后重试。")

    warnings: list[str] = []
    raw_nested_opts = parameters.get("options")
    nested_opts: dict[str, Any] = (
        raw_nested_opts if isinstance(raw_nested_opts, dict) else {}
    )
    raw_opts = {**parameters, **nested_opts}

    raw_max_files = raw_opts.get("max_files", raw_opts.get("max_si_files", 20))
    if type(raw_max_files) is not int or not 1 <= raw_max_files <= 100:
        warnings.append(
            f"历史任务单篇 SI 数量上限参数无效（{raw_max_files!r}），预览已安全规范化为 20。"
        )
        max_files = 20
    else:
        max_files = raw_max_files

    raw_max_bytes = raw_opts.get(
        "max_bytes", raw_opts.get("si_max_bytes", 100 * 1024 * 1024)
    )
    if type(raw_max_bytes) is not int or not 1 <= raw_max_bytes <= 2048 * 1024 * 1024:
        warnings.append(
            f"历史任务单文件大小上限参数无效（{raw_max_bytes!r}），预览已安全规范化为 100 MiB。"
        )
        max_bytes = 100 * 1024 * 1024
    else:
        max_bytes = raw_max_bytes

    raw_timeout = raw_opts.get("timeout", 30.0)
    if (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, (int, float))
        or not math.isfinite(raw_timeout)
        or raw_timeout <= 0
    ):
        warnings.append(
            f"历史任务请求超时参数无效（{raw_timeout!r}），预览已安全规范化为 30 秒。"
        )
        timeout = 30.0
    else:
        timeout = float(raw_timeout)

    raw_it = raw_opts.get("interaction_timeout", 0)
    if raw_it is not None and (
        isinstance(raw_it, bool)
        or not isinstance(raw_it, (int, float))
        or not math.isfinite(raw_it)
        or raw_it < 0
    ):
        warnings.append(
            f"历史任务人工验证等待时限参数无效（{raw_it!r}），预览已安全规范化为 0。"
        )
        interaction_timeout = 0.0
    else:
        interaction_timeout = float(raw_it or 0)

    raw_pr = raw_opts.get("include_peer_review", False)
    if type(raw_pr) is not bool:
        warnings.append("历史任务 include_peer_review 类型无效，已安全规范化为关闭。")
        include_peer_review = False
    else:
        include_peer_review = raw_pr

    raw_auto = raw_opts.get("auto_resume_interaction", False)
    if type(raw_auto) is not bool:
        warnings.append(
            "历史任务 auto_resume_interaction 类型无效，已安全规范化为关闭。"
        )
        auto_resume_interaction = False
    else:
        auto_resume_interaction = raw_auto

    raw_allow_fake_ip = raw_opts.get("allow_fake_ip", False)
    allow_fake_ip = raw_allow_fake_ip if type(raw_allow_fake_ip) is bool else False

    browser_profile = raw_opts.get("browser_profile")
    if not isinstance(browser_profile, str) or not browser_profile.strip():
        raw_bs = raw_opts.get("browser_session")
        browser_profile = (
            raw_bs.strip() if isinstance(raw_bs, str) and raw_bs.strip() else None
        )
    else:
        browser_profile = browser_profile.strip()
    raw_be = raw_opts.get("browser_enabled")
    browser_enabled = raw_be if type(raw_be) is bool else False
    raw_po = raw_opts.get("public_only")
    public_only = raw_po if type(raw_po) is bool else False
    if public_only or not browser_enabled:
        browser_profile = None

    options: dict[str, Any] = {
        "max_files": max_files,
        "max_si_files": max_files,
        "max_bytes": max_bytes,
        "si_max_bytes": max_bytes,
        "timeout": timeout,
        "include_peer_review": include_peer_review,
        "interaction_timeout": interaction_timeout,
        "auto_resume_interaction": auto_resume_interaction,
        "public_only": public_only,
        "browser_enabled": browser_enabled,
        "browser_profile": browser_profile,
        "browser_session": browser_profile,
        "allow_fake_ip": allow_fake_ip,
    }

    # Check library-paper reacquire tasks (`paper_ids` without `requests`)
    raw_requests = parameters.get("requests")
    raw_paper_ids = parameters.get("paper_ids")
    if (
        (raw_requests is None or (isinstance(raw_requests, list) and not raw_requests))
        and isinstance(raw_paper_ids, list)
        and raw_paper_ids
        and library is not None
    ):
        # Bound paper re-acquisition task
        bound_rows: list[dict[str, Any]] = []
        raw_bound_res = job.get("result")
        bound_result_obj: dict[str, Any] = (
            raw_bound_res if isinstance(raw_bound_res, dict) else {}
        )
        raw_bound_recs = job.get("records")
        raw_bound_items = bound_result_obj.get("items")
        by_pid: dict[str, dict[str, Any]] = {}
        for item in [
            *(raw_bound_recs if isinstance(raw_bound_recs, list) else ()),
            *(raw_bound_items if isinstance(raw_bound_items, list) else ()),
        ]:
            if not isinstance(item, dict):
                continue
            raw_nested = item.get("result")
            nested: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
            merged = {**item, **nested}
            pid = merged.get("paper_id") or merged.get("item_id")
            if isinstance(pid, str) and pid:
                by_pid[pid] = merged
        seen_pids: set[str] = set()
        for raw_pid in raw_paper_ids:
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                warnings.append(
                    "历史任务包含无效或空白的论文标识（paper_id），已安全隔离跳过。"
                )
                continue
            pid = raw_pid.strip()
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            item = by_pid.get(pid, {})
            try:
                paper_row = library.get(pid)
                if not isinstance(paper_row, dict):
                    raise ValueError("paper_not_found")
                source = validate_parser_input(
                    paper_row["pdf_path"], sidecar_path=paper_row.get("sidecar_path")
                )
                rel_folder = str(
                    source.pdf_path.parent.relative_to(library_root).as_posix()
                )
                norm_folder = "" if rel_folder == "." else rel_folder
                req_dict = {
                    "doi": source.doi,
                    "title": source.title,
                    "folder": None if rel_folder == "." else rel_folder,
                }
                req_norm = normalize_request(req_dict)
                if (
                    source.document_role != "ARTICLE"
                    or source.identity_basis != "acquisition_verified"
                ):
                    bound_rows.append(
                        {
                            "id": pid,
                            "paper_id": pid,
                            "request": asdict(req_norm),
                            "title": source.title or source.doi or pid,
                            "category": "NEEDS_REVIEW",
                            "main_status": "NEEDS_REVIEW",
                            "main_verified": False,
                            "main_binding": None,
                            "si_status": "NEEDS_REVIEW",
                            "folder": norm_folder,
                            "tags": [],
                            "pdf": str(source.pdf_path),
                            "can_retry": False,
                            "selected": False,
                            "reason": "该库内论文仅为本地声明导入，未经过来源核验（acquisition_verified），不能作为绑定正文执行仅补取 SI，请人工核对。",
                            "reason_code": "main_unverified_local_document",
                            "evidence_issue": "MAIN_UNVERIFIED_LOCAL_DOCUMENT",
                            "resolved_inventory_path": None,
                            "resolved_items": [],
                            "conflict_count": 0,
                            "saved_count": 0,
                            "reused_count": 0,
                            "file_limit_count": 0,
                            "file_limit_labels": [],
                        }
                    )
                    continue
                supp_data = dict(item) if isinstance(item, dict) else {}
                si_check = verify_bound_supplements(
                    source,
                    supp_data,
                    library=library,
                    root=library_root,
                    include_si=True,
                    force_recheck_si=force_recheck_si,
                )
                limit_metrics = _extract_si_limit_metrics(
                    supp_data, si_check.get("resolved_inventory_path")
                )
                si_snapshot = {
                    "si_status": str(si_check["si_status"]),
                    "category": str(si_check["category"]),
                    "evidence_issue": si_check.get("evidence_issue"),
                    "resolved_inventory_path": si_check.get("resolved_inventory_path"),
                    "supplements_status": supp_data.get("status")
                    or supp_data.get("si_status")
                    or str(si_check["si_status"]),
                    "items": [
                        {
                            "path": ri.get("resolved_path")
                            or ri.get("historical_path"),
                            "sha256": ri.get("sha256"),
                            "role": ri.get("role"),
                            "source_record": ri.get("source_record"),
                            "valid": ri.get("valid"),
                        }
                        for ri in (si_check.get("resolved_items") or ())
                        if isinstance(ri, dict)
                    ],
                }
                bound_rows.append(
                    {
                        "id": pid,
                        "paper_id": pid,
                        "request": asdict(req_norm),
                        "title": source.title or source.doi or pid,
                        "category": str(si_check["category"]),
                        "main_status": "VERIFIED",
                        "main_verified": True,
                        "main_binding": {
                            "binding_mode": "library_paper_id",
                            "paper_id": pid,
                            "batch_key": req_norm.batch_key,
                            "request_key": req_norm.key,
                            "pdf_path": str(source.pdf_path.resolve()),
                            "sidecar_path": str(source.sidecar_path.resolve()),
                            "pdf_sha256": source.pdf_sha256,
                            "sidecar_sha256": source.sidecar_sha256,
                            "doi": source.doi,
                            "title": source.title,
                            "article_id": source.article_id,
                            "library_root": str(library_root),
                            "checkpoint_path": None,
                            "si_evidence_snapshot": si_snapshot,
                        },
                        "si_status": str(si_check["si_status"]),
                        "si_task_status": si_check.get("task_status"),
                        "folder": norm_folder,
                        "tags": [],
                        "pdf": str(source.pdf_path),
                        "can_retry": bool(si_check["can_retry"]),
                        "selected": bool(si_check["selected"]),
                        "reason": str(si_check["reason"]),
                        "reason_code": str(si_check.get("reason_code") or ""),
                        "evidence_issue": si_check.get("evidence_issue"),
                        "resolved_inventory_path": si_check.get(
                            "resolved_inventory_path"
                        ),
                        "resolved_items": list(si_check.get("resolved_items") or ()),
                        "conflict_count": sum(
                            1
                            for ri in (si_check.get("resolved_items") or ())
                            if isinstance(ri, dict)
                            and (
                                ri.get("conflict")
                                or ri.get("file_issue") == "FILE_CONFLICT"
                                or ri.get("receipt_issue") is not None
                            )
                        ),
                        **limit_metrics,
                    }
                )
            except Exception:
                bound_rows.append(
                    {
                        "id": pid,
                        "paper_id": pid,
                        "request": {"doi": None, "title": pid},
                        "title": pid,
                        "category": "NEEDS_REVIEW",
                        "main_status": "NEEDS_REVIEW",
                        "main_verified": False,
                        "main_binding": None,
                        "si_status": "NEEDS_REVIEW",
                        "folder": "",
                        "tags": [],
                        "pdf": None,
                        "can_retry": False,
                        "selected": False,
                        "reason": "该论文的文库或 SI 证据损坏，已隔离为待人工核对。",
                        "reason_code": "paper_evidence_corrupt",
                        "evidence_issue": "PAPER_EVIDENCE_CORRUPT",
                        "resolved_inventory_path": None,
                        "resolved_items": [],
                        "conflict_count": 0,
                        "saved_count": 0,
                        "reused_count": 0,
                        "file_limit_count": 0,
                        "file_limit_labels": [],
                    }
                )
        raw_po = raw_opts.get("public_only")
        bound_public_only = (
            raw_po
            if browser_enabled and type(raw_po) is bool
            else (not browser_enabled)
        )
        bound_options: dict[str, Any] = {
            "include_si": True,
            "max_si_files": max_files,
            "si_max_bytes": max_bytes,
            "timeout": timeout,
            "interaction_timeout": 180.0
            if interaction_timeout is None
            else float(interaction_timeout),
            "auto_resume_interaction": auto_resume_interaction,
            "browser_enabled": browser_enabled,
            "public_only": bound_public_only,
            "allow_fake_ip": allow_fake_ip,
        }
        if browser_profile is not None:
            bound_options["browser"] = {"profile_name": browser_profile}
        return {
            "rows": bound_rows,
            "options": bound_options,
            "checkpoint": None,
            "checkpoint_sha256": None,
            "checkpoint_source": None,
            "source_job_id": job.get("id"),
            "lineage_root_id": _resolve_lineage_root_id(job, job_lookup=job_lookup),
            "warnings": warnings,
            "library": str(library_root),
        }

    if not isinstance(raw_requests, list) or not raw_requests:
        fallback_items = job.get("items")
        if isinstance(fallback_items, list) and fallback_items:
            raw_requests = fallback_items
        else:
            raw_requests = []
            raw_fallback_recs = job.get("records")
            for rec in raw_fallback_recs if isinstance(raw_fallback_recs, list) else ():
                if isinstance(rec, dict) and (rec.get("doi") or rec.get("item_id")):
                    raw_requests.append(
                        {
                            "doi": rec.get("doi") or rec.get("item_id"),
                            "title": rec.get("title"),
                        }
                    )
    if not raw_requests:
        raise ValueError(
            "此独立 SI 任务没有可恢复的原始 DOI 请求列表，请从获取页新建任务。"
        )

    raw_res_obj = job.get("result")
    result_obj: dict[str, Any] = raw_res_obj if isinstance(raw_res_obj, dict) else {}
    raw_items_stream: list[Any] = []
    raw_job_recs = job.get("records")
    for rec in raw_job_recs if isinstance(raw_job_recs, list) else ():
        if isinstance(rec, dict):
            raw_rec_nested = rec.get("result")
            rec_nested: dict[str, Any] = (
                raw_rec_nested if isinstance(raw_rec_nested, dict) else {}
            )
            merged = {**rec, **rec_nested}
            if not merged.get("doi") and isinstance(rec.get("item_id"), str):
                merged["doi"] = rec["item_id"]
            raw_items_stream.append(merged)
    res_items_list = result_obj.get("items")
    if isinstance(res_items_list, list):
        raw_items_stream.extend(res_items_list)

    by_doi_data: dict[str, dict[str, Any]] = {}
    prior_inventories: dict[str, dict[str, Any]] = {}
    for entry in raw_items_stream:
        if not isinstance(entry, dict):
            continue
        raw_d = entry.get("doi") or (
            entry.get("request", {}).get("doi")
            if isinstance(entry.get("request"), dict)
            else None
        )
        if not isinstance(raw_d, str) or not raw_d.strip():
            continue
        try:
            dkey = normalize_doi(raw_d)
        except (TypeError, ValueError):
            continue
        by_doi_data[dkey] = entry
        cand_inv = entry.get("inventory")
        if cand_inv is not None:
            valid_inv, _ = validate_inventory_payload(cand_inv, expected_doi=dkey)
            if valid_inv is not None:
                prior_inventories[dkey] = valid_inv

    rows: list[dict[str, Any]] = []
    seen_dois: set[str] = set()
    for idx, raw_req in enumerate(raw_requests):
        raw_doi = (
            raw_req.get("doi")
            if isinstance(raw_req, dict)
            else (raw_req if isinstance(raw_req, str) else None)
        )
        raw_title = raw_req.get("title") if isinstance(raw_req, dict) else None
        try:
            if not isinstance(raw_doi, str) or not raw_doi.strip():
                raise ValueError("missing_doi")
            norm_doi = normalize_doi(raw_doi)
        except (TypeError, ValueError):
            row_id = f"invalid_doi_{idx}"
            rows.append(
                {
                    "id": row_id,
                    "request": {"doi": raw_doi, "title": raw_title},
                    "doi": raw_doi,
                    "title": str(raw_title or raw_doi or f"无效条目 {idx + 1}"),
                    "category": "NEEDS_REVIEW",
                    "main_status": "NOT_REQUESTED",
                    "main_verified": False,
                    "main_binding": None,
                    "association_status": "DOI_ONLY",
                    "si_status": "NEEDS_REVIEW",
                    "can_retry": False,
                    "selected": False,
                    "reason": "历史任务中的 DOI 格式无效，已隔离为待人工核对（不影响同批其他正常条目）。",
                    "reason_code": "si_invalid_doi",
                    "evidence_issue": "INVALID_DOI",
                    "evidence_status": "NEEDS_REVIEW",
                    "resolved_inventory_path": None,
                    "resolved_items": [],
                    "conflict_count": 0,
                    "verified_local_count": 0,
                    "saved_count": 0,
                    "reused_count": 0,
                    "inventory_exists": False,
                    "inventory_rebuilt_needed": False,
                    "local_repair_only": False,
                    "remaining_count": 0,
                    "file_limit_count": 0,
                    "file_limit_labels": [],
                    "needs_network": False,
                    "needs_manual_review": True,
                }
            )
            continue

        if norm_doi in seen_dois:
            continue
        seen_dois.add(norm_doi)
        clean_title = _normalize_standalone_title(norm_doi, raw_title)
        if isinstance(raw_title, str) and raw_title.strip() and not clean_title:
            warnings.append(
                f"已清空历史独立 SI 请求 {norm_doi} 中由 DOI 生成的伪标题。"
            )
        req_model = normalize_request({"doi": norm_doi, "title": clean_title})
        doi_supp_data = by_doi_data.get(norm_doi)
        prior_inv = prior_inventories.get(norm_doi)
        # A legacy empty failure can predate a successful acquisition in the
        # same library. Let live DOI, receipts and inventory decide this case.
        if (
            isinstance(doi_supp_data, dict)
            and doi_supp_data.get("status") == "FAILED"
            and not any(
                doi_supp_data.get(key)
                for key in (
                    "items",
                    "inventory",
                    "inventory_path",
                    "truncated",
                    "errors",
                    "evidence_issue",
                )
            )
            and doi_supp_data.get("inventory_persisted") is not False
            and not prior_inv
        ):
            doi_supp_data = {**doi_supp_data, "status": None}

        try:
            ev = verify_standalone_supplements(
                norm_doi,
                library=library,
                supplements_data=doi_supp_data,
                prior_inventory=prior_inv,
                include_peer_review=include_peer_review,
                force_recheck_si=force_recheck_si,
            )
            limit_metrics = _extract_si_limit_metrics(
                doi_supp_data or {},
                ev.get("resolved_inventory_path"),
                prior_inv=prior_inv,
            )
            inv_obj = prior_inv
            if ev.get("resolved_inventory_path"):
                try:
                    loaded_inv = json.loads(
                        Path(ev["resolved_inventory_path"]).read_text(encoding="utf-8")
                    )
                    validated_disk_inv, _ = validate_inventory_payload(
                        loaded_inv, expected_doi=norm_doi
                    )
                    if validated_disk_inv is not None:
                        inv_obj = validated_disk_inv
                except (OSError, UnicodeError, json.JSONDecodeError):
                    pass

            # SAVED/REUSED records can outlive the files. The live check already
            # deduplicates receipts and excludes conflicts requiring review.
            remaining_count = sum(
                1
                for item in ev.get("resolved_items") or ()
                if isinstance(item, dict)
                and item.get("can_retry")
                and item.get("file_issue") in {"MISSING_FILE", "CORRUPT_FILE"}
            )
            if isinstance(inv_obj, dict) and isinstance(inv_obj.get("entries"), list):
                remaining_count += sum(
                    1
                    for e in inv_obj["entries"]
                    if isinstance(e, dict)
                    and isinstance(e.get("delivery"), dict)
                    and e["delivery"].get("status")
                    not in {"SAVED", "REUSED", "REFERENCE_ONLY", "EXCLUDED"}
                )
            elif (
                not remaining_count
                and ev["category"] == "SI_INCOMPLETE"
                and ev.get("verified_local_count", 0) == 0
            ):
                remaining_count = 1

            verified_local = int(ev.get("verified_local_count") or 0)
            saved_count = (
                int(doi_supp_data["saved_count"])
                if isinstance(doi_supp_data, dict)
                and type(doi_supp_data.get("saved_count")) is int
                else int(limit_metrics["saved_count"])
            )
            reused_count = (
                int(ev["reused_count"])
                if type(ev.get("reused_count")) is int
                else verified_local
            )
            conflict_count = (
                int(ev["conflict_count"])
                if type(ev.get("conflict_count")) is int
                else sum(
                    1
                    for ri in (ev.get("resolved_items") or ())
                    if isinstance(ri, dict)
                    and (
                        ri.get("conflict")
                        or ri.get("file_issue") == "FILE_CONFLICT"
                        or ri.get("receipt_issue") is not None
                    )
                )
            )
            inv_rebuilt_needed = bool(
                ev.get("inventory_reconstructible")
                or (
                    verified_local > 0
                    and ev.get("evidence_issue")
                    in {
                        "PERSISTENCE_INCOMPLETE",
                        "MISSING_INVENTORY",
                        "INVALID_INVENTORY",
                        "INCOMPLETE_INVENTORY",
                        "PENDING_COMMIT",
                    }
                )
            )
            reason = str(ev["reason"])
            if (
                ev["category"] == "SI_INCOMPLETE"
                and limit_metrics["file_limit_count"] > 0
                and "FILE_LIMIT" not in reason
            ):
                reason += (
                    f" 另有 {limit_metrics['file_limit_count']} 项候选因数量上限（FILE_LIMIT）未尝试，"
                    "可调高“每篇最多获取 SI 数量”后补齐。"
                )

            rows.append(
                {
                    "id": req_model.batch_key,
                    "request": {"doi": norm_doi, "title": clean_title},
                    "doi": norm_doi,
                    "title": clean_title or norm_doi,
                    "category": str(ev["category"]),
                    "main_status": "NOT_REQUESTED",
                    "main_verified": False,
                    "main_binding": None,
                    "association_status": "DOI_ONLY",
                    "si_status": str(ev["si_status"]),
                    "si_task_status": ev.get("task_status"),
                    "folder": "",
                    "tags": [],
                    "pdf": None,
                    "can_retry": bool(ev["can_retry"]),
                    "selected": bool(ev["selected"]),
                    "reason": reason,
                    "reason_code": str(ev.get("reason_code") or ""),
                    "evidence_issue": ev.get("evidence_issue"),
                    "evidence_status": ev.get("evidence_status"),
                    **{
                        key: value
                        for key, value in ev.items()
                        if key
                        in {"delivery_status", "discovery_status", "discovery_reasons"}
                    },
                    "resolved_inventory_path": ev.get("resolved_inventory_path"),
                    "resolved_items": ev.get("resolved_items") or [],
                    "conflict_count": conflict_count,
                    "verified_local_count": verified_local,
                    "saved_count": saved_count,
                    "reused_count": reused_count,
                    "inventory_exists": bool(ev.get("inventory_exists")),
                    "inventory_rebuilt_needed": inv_rebuilt_needed,
                    "local_repair_only": bool(ev.get("local_repair_only")),
                    "remaining_count": remaining_count,
                    "file_limit_count": limit_metrics["file_limit_count"],
                    "file_limit_labels": limit_metrics["file_limit_labels"],
                    "needs_network": bool(ev.get("needs_network")),
                    "needs_manual_review": bool(ev.get("needs_manual_review")),
                }
            )
        except Exception:
            rows.append(
                {
                    "id": req_model.batch_key,
                    "request": {"doi": norm_doi, "title": clean_title},
                    "doi": norm_doi,
                    "title": clean_title or norm_doi,
                    "category": "NEEDS_REVIEW",
                    "main_status": "NOT_REQUESTED",
                    "main_verified": False,
                    "main_binding": None,
                    "association_status": "DOI_ONLY",
                    "si_status": "NEEDS_REVIEW",
                    "folder": "",
                    "tags": [],
                    "pdf": None,
                    "can_retry": False,
                    "selected": False,
                    "reason": "该独立 SI 条目的本地回执或清单证据损坏，已隔离为待人工核对（不影响同批其他正常条目）。",
                    "reason_code": "paper_evidence_corrupt",
                    "evidence_issue": "PAPER_EVIDENCE_CORRUPT",
                    "evidence_status": "NEEDS_REVIEW",
                    "resolved_inventory_path": None,
                    "resolved_items": [],
                    "conflict_count": 0,
                    "verified_local_count": 0,
                    "saved_count": 0,
                    "reused_count": 0,
                    "inventory_exists": False,
                    "inventory_rebuilt_needed": False,
                    "local_repair_only": False,
                    "remaining_count": 0,
                    "file_limit_count": 0,
                    "file_limit_labels": [],
                    "needs_network": False,
                    "needs_manual_review": True,
                }
            )

    return {
        "kind": "si_acquisition",
        "recovery_scope": "standalone_si",
        "recovery_mode": "standalone_si",
        "association_status": "DOI_ONLY",
        "main_status": "NOT_REQUESTED",
        "rows": rows,
        "options": options,
        "prior_inventories": prior_inventories,
        "checkpoint": None,
        "checkpoint_sha256": None,
        "checkpoint_source": None,
        "source_job_id": job.get("id"),
        "lineage_root_id": _resolve_lineage_root_id(job, job_lookup=job_lookup),
        "warnings": warnings,
        "library": str(library_root),
    }


def recovery_preview(
    job,
    service,
    *,
    force_recheck_si: bool = False,
    job_lookup=None,
):
    """Read current bytes, never trust a previous VERIFIED display by itself."""
    if type(force_recheck_si) is not bool:
        raise ValueError("force_recheck_si must be boolean")
    if job.get("kind") not in {"acquisition", "acquire", "si_acquisition"}:
        raise ValueError("此入口只重试论文获取任务。")
    if job.get("status") not in {
        "COMPLETED",
        "PARTIAL",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
        "PERSISTENCE_INCOMPLETE",
        "NEEDS_REVIEW",
    }:
        raise ValueError(
            "原获取任务尚未结束，请先等待完成或在安全边界取消，避免重复调度。"
        )
    if job.get("kind") == "si_acquisition":
        return _standalone_si_recovery_preview(
            job,
            service,
            force_recheck_si=force_recheck_si,
            job_lookup=job_lookup,
        )
    parameters = job.get("parameters") or {}
    job_scope = validate_recovery_scope(
        parameters.get("recovery_scope") or job.get("recovery_scope")
    )
    raw_bindings = parameters.get("main_bindings")
    job_bindings = raw_bindings if isinstance(raw_bindings, dict) else {}
    root = service.root.resolve()
    library_root = (
        service.library.root.resolve()
        if getattr(service, "library", None) is not None
        else root
    )
    raw_acq_lib = parameters.get("library")
    if raw_acq_lib is not None and raw_acq_lib != "":
        if isinstance(raw_acq_lib, bool) or not isinstance(raw_acq_lib, (str, Path)):
            raise ValueError("原获取任务包含无效的文库路径参数，无法恢复。")
        if Path(raw_acq_lib).resolve() != root:
            raise ValueError("原获取任务属于另一文库，请切回原文库后重试。")
    requests = [normalize_request(r) for r in parameters.get("requests", [])]
    if not requests:
        raise ValueError("此任务没有可恢复的原始获取参数，请从获取页新建任务。")
    if len({r.key for r in requests}) != len(requests):
        raise ValueError(
            "历史批次包含重复论文身份，请先在获取页核对并只保留一份保存安排。"
        )
    default_keys = get_acquisition_defaults().keys()
    top_level_engine_opts = {k: parameters[k] for k in default_keys if k in parameters}
    nested_opts = parameters.get("options") or {}
    if not isinstance(nested_opts, dict):
        raise ValueError("acquisition options must be an object")
    merged_opts = {**top_level_engine_opts, **nested_opts}
    if isinstance(top_level_engine_opts.get("browser"), dict) and isinstance(
        nested_opts.get("browser"), dict
    ):
        merged_opts["browser"] = {
            **top_level_engine_opts["browser"],
            **nested_opts["browser"],
        }
    options = _options(merged_opts)
    result = job.get("result") or {}
    raw_checkpoint = (
        result.get("checkpoint")
        or job.get("checkpoint")
        or parameters.get("checkpoint")
    )
    checkpoint, checkpoint_hash, records, warnings = None, None, {}, []
    if raw_checkpoint:
        path = Path(raw_checkpoint).resolve()
        if not path.is_relative_to(service.state_dir.resolve()):
            raise ValueError("检查点不在当前工作区的获取目录内，不能用于恢复。")
        if path.is_file():
            raw = path.read_bytes()
            before = sha256(raw).hexdigest()
            try:
                payload = json.loads(raw)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    "获取检查点格式无效或读取期间发生变化，请先核对原任务。"
                ) from exc
            if (
                not isinstance(payload, dict)
                or payload.get("schema") != CHECKPOINT_SCHEMA
                or not isinstance(payload.get("records"), dict)
                or sha256_file(path) != before
            ):
                raise ValueError(
                    "获取检查点格式无效或读取期间发生变化，请先核对原任务。"
                )
            checkpoint, checkpoint_hash, records = str(path), before, payload["records"]
        else:
            warnings.append("原检查点已缺失；旧成功标记不能代替当前来源与可复用依据。")
    else:
        warnings.append(
            "历史任务未记录检查点；不会仅凭旧成功状态重新下载已存在的正文。"
        )
    delivered = {}
    rec_list = job.get("records")
    res_items = result.get("items")
    raw_stream: list[Any] = [
        *(rec_list if isinstance(rec_list, list) else ()),
        *(res_items if isinstance(res_items, list) else ()),
    ]
    for item in raw_stream:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("request"), dict):
            try:
                delivered[normalize_request(item["request"]).key] = item
            except (TypeError, ValueError):
                continue
    catalog = None

    def _safe_within_root(raw_path: Path) -> Path | None:
        if raw_path.is_symlink() or (
            hasattr(raw_path, "is_junction") and raw_path.is_junction()
        ):
            return None
        try:
            resolved = raw_path.resolve()
            sidecar_raw = acquisition_sidecar_path(resolved)
            if sidecar_raw.is_symlink() or (
                hasattr(sidecar_raw, "is_junction") and sidecar_raw.is_junction()
            ):
                return None
            sidecar_resolved = sidecar_raw.resolve()
        except OSError:
            return None
        if (
            not resolved.is_relative_to(root)
            or not resolved.is_relative_to(library_root)
            or not sidecar_resolved.is_relative_to(root)
            or not sidecar_resolved.is_relative_to(library_root)
        ):
            return None
        try:
            cur = library_root
            for part in resolved.relative_to(library_root).parts[:-1]:
                cur = cur / part
                if cur.is_symlink() or (
                    hasattr(cur, "is_junction") and cur.is_junction()
                ):
                    return None
        except ValueError:
            return None
        return resolved

    def current_source(request, record):
        nonlocal catalog
        old = record.get("verified_path")
        if record.get("status") != "VERIFIED" or not isinstance(old, str):
            return None
        original = _safe_within_root(Path(old))
        if original is None:
            return None
        candidates = [original]
        if not original.is_file() and getattr(service, "library", None) is not None:
            if catalog is None:
                catalog = service.library.scan()["items"]
            candidates = []
            for row in catalog:
                if row.get("pdf_sha256") != record.get("sha256"):
                    continue
                raw_candidate = row.get("pdf_path")
                if not isinstance(raw_candidate, str):
                    continue
                safe_cand = _safe_within_root(Path(raw_candidate))
                if safe_cand is not None:
                    candidates.append(safe_cand)
        expected_doi = _doi_key(request.doi)
        matched = []
        for path in candidates:
            try:
                checked = validate_parser_input(path, requested_doi=request.doi)
                if (
                    checked.pdf_path.resolve().is_relative_to(library_root)
                    and checked.sidecar_path.resolve().is_relative_to(library_root)
                    and checked.document_role == "ARTICLE"
                    and checked.identity_basis == "acquisition_verified"
                    and isinstance(record.get("sha256"), str)
                    and checked.pdf_sha256 == record.get("sha256")
                    and isinstance(record.get("sidecar_sha256"), str)
                    and checked.sidecar_sha256 == record.get("sidecar_sha256")
                    and (not expected_doi or _doi_key(checked.doi) == expected_doi)
                ):
                    matched.append(checked)
            except (OSError, ValueError):
                continue
        return matched[0] if len(matched) == 1 else None

    rows = []
    for request in requests:
        try:
            raw_item = delivered.get(request.key, {})
            item = raw_item if isinstance(raw_item, dict) else {}
            record = records.get(request.batch_key, {})
            if not isinstance(record, dict):
                raise ValueError("检查点包含无效逐篇记录，请先核对原任务。")
            source = current_source(request, record)
            if source is not None and job_bindings:
                bound = job_bindings.get(request.batch_key) or job_bindings.get(
                    request.key
                )
                if isinstance(bound, dict):
                    if (
                        (
                            bound.get("pdf_sha256")
                            and source.pdf_sha256 != bound.get("pdf_sha256")
                        )
                        or (
                            bound.get("sidecar_sha256")
                            and source.sidecar_sha256 != bound.get("sidecar_sha256")
                        )
                        or (
                            bound.get("article_id")
                            and source.article_id != bound.get("article_id")
                        )
                    ):
                        source = None
            main_status = (
                item.get("main_status") or item.get("status") or "NOT_ATTEMPTED"
            )
            si_status = item.get("si_status") or "NOT_ATTEMPTED"
            reason_code = ""
            evidence_issue = None
            resolved_inventory_path = None
            si_check: dict[str, Any] | None = None
            supplements_data: dict[str, Any] = {}
            limit_metrics: dict[str, Any] = {
                "saved_count": 0,
                "reused_count": 0,
                "file_limit_count": 0,
                "file_limit_labels": [],
            }
            if source:
                raw_supplements = item.get("supplements")
                if raw_supplements is not None and not isinstance(
                    raw_supplements, dict
                ):
                    raise ValueError("corrupt_supplements_payload")
                supplements_data = (
                    dict(raw_supplements) if isinstance(raw_supplements, dict) else {}
                )
                if "status" not in supplements_data and si_status:
                    supplements_data["status"] = si_status
                si_check = verify_bound_supplements(
                    source,
                    supplements_data,
                    library=getattr(service, "library", None),
                    root=root,
                    include_si=bool(options["include_si"]),
                    force_recheck_si=force_recheck_si,
                )
                category = str(si_check["category"])
                si_status = str(si_check["si_status"])
                can_retry = bool(si_check["can_retry"])
                selected = bool(si_check["selected"])
                reason = str(si_check["reason"])
                reason_code = str(si_check.get("reason_code") or "")
                evidence_issue = si_check.get("evidence_issue")
                resolved_inventory_path = si_check.get("resolved_inventory_path")
                limit_metrics = _extract_si_limit_metrics(
                    supplements_data, resolved_inventory_path
                )
                if (
                    category == "SI_INCOMPLETE"
                    and limit_metrics["file_limit_count"] > 0
                    and "FILE_LIMIT" not in reason
                ):
                    reason += (
                        f" 另有 {limit_metrics['file_limit_count']} 项候选因数量上限（FILE_LIMIT）未尝试，"
                        "可调高“每篇最多获取 SI 数量”后补齐。"
                    )
                folder = source.pdf_path.parent.relative_to(root).as_posix()
                main_status = "VERIFIED"
            else:
                is_protected_main = (
                    main_status in {"VERIFIED", "NEEDS_REVIEW"}
                    or item.get("status") == "NEEDS_REVIEW"
                    or bool(item.get("needs_review"))
                    or job_scope == "si_only"
                    or request.batch_key in job_bindings
                    or request.key in job_bindings
                )
                if is_protected_main:
                    category = "NEEDS_REVIEW"
                    main_status = "NEEDS_REVIEW"
                    can_retry = False
                    selected = False
                    reason_code = "main_evidence_needs_review"
                    reason = (
                        "正文来源、文件哈希、旁车或检查点依据已变化或缺失，需要重新核对；"
                        "已禁止自动重新下载正文（若确需重下正文，请使用独立的“强制重新获取”入口）。"
                    )
                    folder = request.folder or ""
                else:
                    category = (
                        "NOT_STARTED"
                        if main_status
                        in {"NOT_ATTEMPTED", "DEFERRED", "SKIPPED", "CANCELLED"}
                        else "MAIN_FAILED"
                    )
                    can_retry = True
                    selected = True
                    reason_code = category.lower()
                    folder = request.folder or ""
                    reason = (
                        "此前尚未完成获取，将按保留的逐篇参数开始。"
                        if category == "NOT_STARTED"
                        else "正文未通过当前来源核验，将重新尝试原获取路线；不会把旧状态当作成功。"
                    )
            si_snapshot = (
                {
                    "si_status": si_status,
                    "category": category,
                    "evidence_issue": evidence_issue,
                    **{
                        key: value
                        for key, value in (si_check or {}).items()
                        if key
                        in {"delivery_status", "discovery_status", "discovery_reasons"}
                    },
                    "resolved_inventory_path": resolved_inventory_path,
                    "supplements_status": supplements_data.get("status"),
                    "items": [
                        {
                            "path": ri.get("resolved_path")
                            or ri.get("historical_path"),
                            "sha256": ri.get("sha256"),
                            "role": ri.get("role"),
                            "source_record": ri.get("source_record"),
                            "valid": ri.get("valid"),
                        }
                        for ri in ((si_check or {}).get("resolved_items") or ())
                        if isinstance(ri, dict)
                    ],
                }
                if source is not None and si_check is not None
                else None
            )
            main_binding = (
                {
                    "batch_key": request.batch_key,
                    "request_key": request.key,
                    "pdf_path": str(source.pdf_path.resolve()),
                    "sidecar_path": str(source.sidecar_path.resolve()),
                    "pdf_sha256": source.pdf_sha256,
                    "sidecar_sha256": source.sidecar_sha256,
                    "doi": source.doi,
                    "title": source.title,
                    "article_id": source.article_id,
                    "library_root": str(library_root),
                    "checkpoint_path": checkpoint,
                    "checkpoint_sha256": checkpoint_hash,
                    "checkpoint_verified_path": record.get("verified_path"),
                    **(
                        {"si_evidence_snapshot": si_snapshot}
                        if si_snapshot is not None
                        else {}
                    ),
                }
                if source is not None
                else None
            )
            rows.append(
                {
                    "id": request.batch_key,
                    "request": asdict(request),
                    "title": request.title or request.doi or request.cnki_id,
                    "category": category,
                    "main_status": main_status,
                    "main_verified": source is not None,
                    "main_binding": main_binding,
                    "si_status": si_status
                    if options["include_si"]
                    else "NOT_REQUESTED",
                    "si_task_status": (si_check or {}).get("task_status")
                    if options["include_si"]
                    else None,
                    "folder": "" if folder == "." else folder,
                    "tags": list(request.tags),
                    "pdf": str(source.pdf_path) if source else None,
                    "can_retry": can_retry,
                    "selected": selected,
                    "reason": reason,
                    "reason_code": reason_code,
                    "evidence_issue": evidence_issue,
                    "resolved_inventory_path": resolved_inventory_path,
                    "resolved_items": list(
                        (si_check or {}).get("resolved_items") or ()
                    ),
                    "conflict_count": sum(
                        1
                        for ri in ((si_check or {}).get("resolved_items") or ())
                        if isinstance(ri, dict)
                        and (
                            ri.get("conflict")
                            or ri.get("file_issue") == "FILE_CONFLICT"
                            or ri.get("receipt_issue") is not None
                        )
                    ),
                    **limit_metrics,
                }
            )
        except Exception:
            rows.append(
                {
                    "id": request.batch_key,
                    "request": asdict(request),
                    "title": request.title or request.doi or request.cnki_id,
                    "category": "NEEDS_REVIEW",
                    "main_status": "NEEDS_REVIEW",
                    "main_verified": False,
                    "main_binding": None,
                    "si_status": "NEEDS_REVIEW"
                    if options["include_si"]
                    else "NOT_REQUESTED",
                    "folder": request.folder or "",
                    "tags": list(request.tags),
                    "pdf": None,
                    "can_retry": False,
                    "selected": False,
                    "reason": "该论文的恢复记录、检查点条目或 SI 证据损坏，已隔离为待人工核对（不影响同批其他正常论文）。",
                    "reason_code": "paper_evidence_corrupt",
                    "evidence_issue": "PAPER_EVIDENCE_CORRUPT",
                    "resolved_inventory_path": None,
                    "resolved_items": [],
                    "conflict_count": 0,
                    "saved_count": 0,
                    "reused_count": 0,
                    "file_limit_count": 0,
                    "file_limit_labels": [],
                }
            )
    return {
        "rows": rows,
        "options": options,
        "checkpoint": checkpoint,
        "checkpoint_sha256": checkpoint_hash,
        "checkpoint_source": str(raw_checkpoint) if raw_checkpoint else None,
        "source_job_id": job.get("id"),
        "lineage_root_id": _resolve_lineage_root_id(job, job_lookup=job_lookup),
        "warnings": warnings,
        "library": str(root),
    }


def recovery_requests(preview, selected_ids):
    """Validate the exact chosen scope; never silently include the full batch."""
    ids = list(selected_ids)
    rows = {row["id"]: row for row in preview["rows"]}
    if not ids or len(set(ids)) != len(ids) or set(ids) - rows.keys():
        raise ValueError("请明确选择至少一篇可重试论文，不能使用重复或已失效的范围。")
    if any(not rows[key]["can_retry"] for key in ids):
        raise ValueError("所选项包含已完整完成或需先核对来源的论文，请只选择可重试项。")
    chosen = set(ids)
    return [deepcopy(row["request"]) for row in preview["rows"] if row["id"] in chosen]


def recovery_checkpoint(preview, service, *, checkpoint_path=None):
    """Use a new checkpoint per retry; preserve the original receipt bytes."""
    if preview.get("recovery_mode") == "standalone_si":
        return None
    state_dir = service.state_dir.resolve()
    if checkpoint_path is not None:
        target = Path(checkpoint_path).resolve()
        if not target.is_relative_to(state_dir):
            raise ValueError("恢复检查点目标路径必须在获取工作区内。")
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        target = state_dir / (uuid4().hex + ".retry.checkpoint.json")
    source = preview.get("checkpoint")
    if source:
        path = Path(source).resolve()
        if not path.is_relative_to(service.state_dir.resolve()):
            raise ValueError("恢复检查点不在当前工作区内。")
        raw = path.read_bytes()
        before = sha256(raw).hexdigest()
        payload = json.loads(raw)
        if (
            before != preview["checkpoint_sha256"]
            or sha256_file(path) != before
            or not isinstance(payload, dict)
            or payload.get("schema") != CHECKPOINT_SCHEMA
            or not isinstance(payload.get("records"), dict)
        ):
            raise ValueError("检查点在预览后发生变化，请重新打开重试预览。")
    else:
        payload = {"schema": CHECKPOINT_SCHEMA, "records": {}}
    atomic_json(target, payload)
    return str(target)
