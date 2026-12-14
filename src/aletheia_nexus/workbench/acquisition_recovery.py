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
from aletheia_nexus.services.supplement_evidence import verify_bound_supplements

from .acquisition import _options, get_acquisition_defaults, normalize_request
from .settings import atomic_json

CHECKPOINT_SCHEMA = "aletheia-nexus/access-batch-checkpoint/v1"
VALID_RECOVERY_SCOPES = frozenset({"si_only", "main_failed", "all", "selected_subset"})


def validate_recovery_scope(recovery_scope: str | None) -> str | None:
    """Validate optional recovery_scope against the canonical scope taxonomy."""
    if recovery_scope is None:
        return None
    if not isinstance(recovery_scope, str) or not recovery_scope.strip():
        raise ValueError(
            "恢复范围（recovery_scope）必须为 None 或以下之一：si_only、main_failed、all、selected_subset。"
        )
    normalized = recovery_scope.strip()
    if normalized not in VALID_RECOVERY_SCOPES:
        raise ValueError(
            f"不支持的恢复范围（recovery_scope）：{recovery_scope!r}；仅支持：{', '.join(sorted(VALID_RECOVERY_SCOPES))}。"
        )
    return normalized


def _is_symlink_or_junction(path: Path) -> bool:
    return bool(
        path.is_symlink()
        or (hasattr(path, "is_junction") and path.is_junction())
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
                raise ValueError(f"绑定路径（{label}）不能使用符号链接或目录联接：{walk}")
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
    for field in ("pdf_path", "sidecar_path", "pdf_sha256", "sidecar_sha256", "library_root"):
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
    library_root = (
        Path(library.root).resolve() if library is not None else service_root
    )
    bound_library_root = Path(binding["library_root"]).resolve()
    if bound_library_root != library_root:
        raise ValueError("正文绑定信息中的文库根目录与当前文库不一致。")

    containment_roots = (
        (library_root, service_root) if library_root != service_root else (library_root,)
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

    if check_checkpoint:
        state_dir = Path(service.state_dir).resolve()
        batch_key = binding.get("batch_key") or (
            request.batch_key if request is not None else None
        )

        def _verify_checkpoint(raw_ckpt: str | Path, *, expected_sha256: str | None) -> None:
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
                    raise ValueError("绑定的检查点来源记录（sidecar）SHA-256 校验值不匹配。")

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
                    if bound_ckpt_resolved.exists() or _is_symlink_or_junction(bound_ckpt_path):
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
    if binding.get("title") and (checked.title or "").strip() != str(binding.get("title") or "").strip():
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
        if bound_article_id is not None and lib_row.get("article_id") != bound_article_id:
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
    supplements_data: dict[str, Any], resolved_inventory_path: str | None
) -> dict[str, Any]:
    inv = supplements_data.get("inventory")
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
    entries = [e for e in (inv.get("entries") or []) if isinstance(e, dict)]
    saved_count = sum(1 for e in entries if (e.get("delivery") or {}).get("status") == "SAVED")
    reused_count = sum(1 for e in entries if (e.get("delivery") or {}).get("status") == "REUSED")
    limit_entries = [
        e
        for e in entries
        if (e.get("delivery") or {}).get("status") == "NOT_ATTEMPTED"
        and (e.get("delivery") or {}).get("reason") == "FILE_LIMIT"
    ]
    return {
        "saved_count": saved_count,
        "reused_count": reused_count,
        "file_limit_count": len(limit_entries),
        "file_limit_labels": [str(e.get("label") or e.get("id") or "") for e in limit_entries[:5]],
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
    if job.get("kind") not in {"acquisition", "acquire"}:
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
    top_level_engine_opts = {
        k: parameters[k] for k in default_keys if k in parameters
    }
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
        if source is not None and job_bindings:
            bound = job_bindings.get(request.batch_key) or job_bindings.get(request.key)
            if isinstance(bound, dict):
                if (
                    (bound.get("pdf_sha256") and source.pdf_sha256 != bound.get("pdf_sha256"))
                    or (bound.get("sidecar_sha256") and source.sidecar_sha256 != bound.get("sidecar_sha256"))
                    or (bound.get("article_id") and source.article_id != bound.get("article_id"))
                ):
                    source = None
        main_status = item.get("main_status") or item.get("status") or "NOT_ATTEMPTED"
        si_status = item.get("si_status") or "NOT_ATTEMPTED"
        reason_code = ""
        evidence_issue = None
        resolved_inventory_path = None
        limit_metrics: dict[str, Any] = {
            "saved_count": 0,
            "reused_count": 0,
            "file_limit_count": 0,
            "file_limit_labels": [],
        }
        if source:
            raw_supplements = item.get("supplements")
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
                    if main_status in {"NOT_ATTEMPTED", "DEFERRED", "SKIPPED", "CANCELLED"}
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
                "si_status": si_status if options["include_si"] else "NOT_REQUESTED",
                "folder": "" if folder == "." else folder,
                "tags": list(request.tags),
                "pdf": str(source.pdf_path) if source else None,
                "can_retry": can_retry,
                "selected": selected,
                "reason": reason,
                "reason_code": reason_code,
                "evidence_issue": evidence_issue,
                "resolved_inventory_path": resolved_inventory_path,
                **limit_metrics,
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
