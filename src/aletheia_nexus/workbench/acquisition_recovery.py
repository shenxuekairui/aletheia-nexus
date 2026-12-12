"""Reviewed retry scopes, bound to current acquisition evidence, without network."""

from __future__ import annotations

import json
import zipfile
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.services.supplements import _SUFFIXES, _validate_attachment

from .acquisition import _options, get_acquisition_defaults, normalize_request
from .settings import atomic_json

CHECKPOINT_SCHEMA = "aletheia-nexus/access-batch-checkpoint/v1"


def _valid_saved_si_item(item: dict, root: Path) -> bool:
    if not isinstance(item, dict) or item.get("status") not in {"SAVED", "REUSED"}:
        return False
    raw_path = item.get("path")
    if not isinstance(raw_path, str):
        return False
    path = Path(raw_path)
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return False
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return False
        if path.is_relative_to(root):
            cur = root
            for part in path.relative_to(root).parts[:-1]:
                cur = cur / part
                if cur.is_symlink() or (
                    hasattr(cur, "is_junction") and cur.is_junction()
                ):
                    return False
        elif path.parent.is_symlink() or (
            hasattr(path.parent, "is_junction") and path.parent.is_junction()
        ):
            return False
        if not path.is_file():
            return False
        if sha256_file(path) != item.get("sha256"):
            return False
        suffix = path.suffix.lower()
        if suffix not in _SUFFIXES:
            return False
        _validate_attachment(path, suffix)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return False
    return True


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
    if job.get("kind") not in {"acquisition", "acquire"}:
        raise ValueError("此入口只重试论文获取任务。")
    if job.get("status") not in {
        "COMPLETED",
        "PARTIAL",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    }:
        raise ValueError(
            "原获取任务尚未结束，请先等待完成或在安全边界取消，避免重复调度。"
        )
    parameters = job.get("parameters") or {}
    root = service.root.resolve()
    library_root = (
        service.library.root.resolve()
        if getattr(service, "library", None) is not None
        else root
    )
    if parameters.get("library") and Path(parameters["library"]).resolve() != root:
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
            payload = json.loads(raw)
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
    for item in [*job.get("records", []), *result.get("items", [])]:
        if isinstance(item.get("request"), dict):
            delivered[normalize_request(item["request"]).key] = item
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
        item = delivered.get(request.key, {})
        record = records.get(request.batch_key, {})
        if not isinstance(record, dict):
            raise ValueError("检查点包含无效逐篇记录，请先核对原任务。")
        source = current_source(request, record)
        main_status = item.get("main_status") or item.get("status") or "NOT_ATTEMPTED"
        si_status = item.get("si_status") or "NOT_ATTEMPTED"
        if source:
            supplements_data = item.get("supplements") or {}
            discovery_status = (
                (supplements_data.get("inventory") or {}).get("discovery") or {}
            ).get("status")
            checked_zero_si = (
                si_status == "SI_NOT_FOUND"
                and discovery_status == "CHECKED"
                and not supplements_data.get("truncated")
            )
            complete_si = not options["include_si"] or (
                si_status == "COMPLETED" and not supplements_data.get("truncated")
            )
            if complete_si and options["include_si"]:
                saved = supplements_data.get("items") or []
                complete_si = bool(saved) and all(
                    _valid_saved_si_item(a, root) for a in saved
                )
            if complete_si:
                category = "COMPLETE"
                can_retry = False
                selected = False
                reason = "正文来源与检查点当前有效，完整完成项不重复调度。"
            elif checked_zero_si:
                category = "COMPLETE"
                can_retry = force_recheck_si
                selected = False
                reason = (
                    "正文来源有效且已完成 SI 路线检查（未发现 SI）；已启用手动强制重查。"
                    if force_recheck_si
                    else "正文来源有效且已完成 SI 路线检查（未发现 SI），默认不重复调度。"
                )
            else:
                category = "SI_INCOMPLETE"
                can_retry = True
                selected = True
                reason = "复用已验证正文，仅继续发现或获取未完整取得的 SI；已有附件仍由原服务检查后复用。"
            folder = source.pdf_path.parent.relative_to(root).as_posix()
            main_status = "VERIFIED"
        elif main_status == "VERIFIED":
            category, can_retry = "NEEDS_REVIEW", False
            selected = False
            reason = "旧记录称正文成功，但当前缺少唯一、有效的检查点与来源绑定；请先检查文件和原任务，避免重复下载。"
            folder = request.folder or ""
        else:
            category = (
                "NOT_STARTED"
                if main_status in {"NOT_ATTEMPTED", "DEFERRED", "SKIPPED", "CANCELLED"}
                else "MAIN_FAILED"
            )
            can_retry = True
            selected = True
            folder = request.folder or ""
            reason = (
                "此前尚未完成获取，将按保留的逐篇参数开始。"
                if category == "NOT_STARTED"
                else "正文未通过当前来源核验，将重新尝试原获取路线；不会把旧状态当作成功。"
            )
        rows.append(
            {
                "id": request.batch_key,
                "request": asdict(request),
                "title": request.title or request.doi or request.cnki_id,
                "category": category,
                "main_status": main_status,
                "main_verified": source is not None,
                "si_status": si_status if options["include_si"] else "NOT_REQUESTED",
                "folder": "" if folder == "." else folder,
                "tags": list(request.tags),
                "pdf": str(source.pdf_path) if source else None,
                "can_retry": can_retry,
                "selected": selected,
                "reason": reason,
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
