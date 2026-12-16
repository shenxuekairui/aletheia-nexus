"""Pure Python presenter for /acquire: paper intake, disambiguation, placement, SI, and retry."""

from __future__ import annotations

import hashlib
import math
import os
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import fields
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from aletheia_nexus.acquire.access.browser import (
    _validate_config as _validate_browser_config,
)
from aletheia_nexus.acquire.access.browser import browser_profile_dir
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.core.consent import (
    ConsentError,
    canonical_digest,
    consume_consent_grant,
    issue_consent_grant,
    strip_consent_fields,
)
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.services.standalone_supplements import (
    StandaloneSupplementService,
    normalize_requested_si_title,
)
from aletheia_nexus.services.supplement_evidence import (
    verify_bound_supplements,
    verify_standalone_supplements,
)
from aletheia_nexus.workbench.acquisition import normalize_request
from aletheia_nexus.workbench.acquisition_batch import apply_assignment, build_requests
from aletheia_nexus.workbench.acquisition_recovery import (
    _resolve_lineage_root_id,
    recovery_checkpoint,
    recovery_preview,
    recovery_requests,
    validate_bound_main_source,
    validate_recovery_scope,
)
from aletheia_nexus.workbench.acquisition_workflow import (
    acquisition_postprocess_snapshot,
    acquisition_recipe,
    acquisition_worker,
    acquisition_workflow_preferences,
    import_papers_worker,
    read_acquisition_preset,
)
from aletheia_nexus.workbench.defaults import (
    browser_access_allowed,
    ui_acquisition_defaults,
    validate_browser_profile_policy,
    validate_custom_browser_executable,
)
from aletheia_nexus.workbench.file_delivery import (
    is_reparse_point,
    resolve_library_folder,
    scan_library_folders,
    split_tags,
)
from aletheia_nexus.workbench.input_normalization import InputNormalizationService
from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.scientific_text import scientific_filename_text
from aletheia_nexus.workbench.translation import (
    TranslationService,
    translation_options,
)
from aletheia_nexus.workbench.web.drafts import strip_sensitive_draft_fields
from aletheia_nexus.workbench.web.status_registry import status_spec

LARGE_TEXT_BYTES = 6000
LARGE_TEXT_LINES = 35


def text_fingerprint(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def acquire_translation_fingerprint(
    options: dict[str, Any] | None,
    *,
    items: list[dict[str, Any]] | None = None,
    text: str | None = None,
) -> str:
    """Bind auto-translation consent to exact translation options, cost, model, and input."""
    checked = translation_options(options)
    payload: dict[str, Any] = {
        "action": "acquire_title_translation_submit",
        "target_language": checked.get("target_language"),
        "batch_size": checked.get("batch_size"),
        "max_calls": checked.get("max_calls"),
        "max_cost": checked.get("max_cost"),
        "max_output_tokens": checked.get("max_output_tokens"),
        "model": checked.get("model") or {},
    }
    if text is not None:
        payload["text_sha256"] = hashlib.sha256(
            str(text).encode("utf-8", errors="surrogatepass")
        ).hexdigest()
    elif items is not None:
        payload["items"] = [
            {
                "doi": str(r.get("doi") or "").strip(),
                "title": str(r.get("title") or "").strip(),
            }
            for r in items
        ]
    return canonical_digest(payload)


def _strip_restricted_browser_fields(params: dict[str, Any]) -> None:
    """Remove saved browser session/profile fields when browser access is restricted."""
    if isinstance(params.get("browser"), dict):
        sanitized = dict(params["browser"])
        sanitized.pop("profile_name", None)
        sanitized.pop("profile_root", None)
        sanitized.pop("cdp_endpoint", None)
        sanitized.pop("executable_path", None)
        params["browser"] = sanitized
    params.pop("browser_profile", None)


def _validate_allowed_browser_params(params: dict[str, Any]) -> None:
    """Validate custom executable and browser profile policy when browser is permitted."""
    raw_browser = params.get("browser")
    if isinstance(raw_browser, dict):
        raw_exe = raw_browser.get("executable_path")
        if raw_exe:
            params["browser"] = {
                **raw_browser,
                "executable_path": validate_custom_browser_executable(raw_exe),
            }
            raw_browser = params["browser"]
        if "profile_name" in raw_browser or "profile_root" in raw_browser:
            target_profile = (
                raw_browser.get("profile_name")
                if "profile_name" in raw_browser
                else ui_acquisition_defaults()["browser"]["profile_name"]
            )
            validate_browser_profile_policy(
                target_profile,
                profile_root=raw_browser.get("profile_root"),
            )


def is_large_normalization_input(text: str) -> bool:
    raw = text or ""
    return (
        len(raw.encode("utf-8")) > LARGE_TEXT_BYTES
        or len(raw.splitlines()) > LARGE_TEXT_LINES
    )


def cleanup_staged_uploads(workspace: str | Path, paths: list[str | Path]) -> int:
    """Safely remove staged upload files under <workspace>/uploads/<uuid>/ and empty uuid dirs."""
    ws_lex = Path(os.path.abspath(workspace))
    uploads_lex = ws_lex / "uploads"
    if is_reparse_point(ws_lex) or is_reparse_point(uploads_lex):
        return 0
    ws_root = ws_lex.resolve()
    uploads_root = (ws_root / "uploads").resolve()
    removed = 0
    candidate_dirs: set[Path] = set()
    for raw in paths:
        if not raw:
            continue
        p = Path(raw)
        lex = Path(os.path.abspath(p))
        matched_lex_root = None
        if lex != uploads_root and lex.is_relative_to(uploads_root):
            matched_lex_root = uploads_root
        elif lex != uploads_lex and lex.is_relative_to(uploads_lex):
            matched_lex_root = uploads_lex
        if matched_lex_root is None:
            continue
        try:
            if any(
                is_reparse_point(part)
                for part in (lex, *lex.parents)
                if part == matched_lex_root or part.is_relative_to(matched_lex_root)
            ):
                continue
            if ".." in p.parts and any(
                is_reparse_point(part)
                for part in (p, *p.parents)
                if part == matched_lex_root or part.is_relative_to(matched_lex_root)
            ):
                continue
            resolved = lex.resolve()
        except OSError:
            continue
        if resolved == uploads_root or not resolved.is_relative_to(uploads_root):
            continue
        if resolved.is_file():
            resolved.unlink(missing_ok=True)
            removed += 1
        parent = resolved.parent
        if parent != uploads_root and parent.is_relative_to(uploads_root):
            candidate_dirs.add(parent)
    for d in sorted(candidate_dirs, key=lambda item: len(item.parts), reverse=True):
        try:
            if (
                d.is_dir()
                and not is_reparse_point(d)
                and d.resolve().is_relative_to(uploads_root)
                and not any(d.iterdir())
            ):
                d.rmdir()
        except OSError:
            continue
    return removed


def _normalize_standalone_request(raw_doi: str, raw_title: Any) -> dict[str, Any]:
    norm_doi = normalize_doi(raw_doi)
    clean_title: str | None = None
    if isinstance(raw_title, str) and raw_title.strip():
        stripped = raw_title.strip()
        if stripped.casefold() != norm_doi.casefold():
            try:
                if normalize_doi(stripped) != norm_doi:
                    clean_title = stripped
            except (TypeError, ValueError):
                clean_title = stripped
    return {"doi": norm_doi, "title": clean_title}


def _build_standalone_browser_config(
    *,
    browser_enabled: bool,
    browser_profile: str | None,
    interaction_timeout: float,
    auto_resume_interaction: bool,
    allow_fake_ip: bool = False,
    default_browser: dict[str, Any] | None = None,
) -> tuple[BrowserAccessConfig | None, str | None]:
    if not browser_enabled:
        return None, (
            browser_profile.strip()
            if isinstance(browser_profile, str) and browser_profile.strip()
            else None
        )
    defaults = ui_acquisition_defaults()["browser"]
    raw_browser = default_browser if isinstance(default_browser, dict) else {}
    valid_fields = {f.name for f in fields(BrowserAccessConfig)}
    browser_opts = {
        k: v for k, v in {**defaults, **raw_browser}.items() if k in valid_fields
    }
    if browser_profile is not None:
        browser_opts["profile_name"] = browser_profile.strip()
    browser_opts.update(
        wait_for_interaction=bool(auto_resume_interaction and interaction_timeout == 0),
        interaction_timeout=float(interaction_timeout)
        if interaction_timeout
        else 180.0,
        allow_fake_ip=allow_fake_ip,
    )
    if browser_opts.get("profile_root") is not None:
        browser_opts["profile_root"] = Path(browser_opts["profile_root"])
    if browser_opts.get("executable_path"):
        browser_opts["executable_path"] = validate_custom_browser_executable(
            browser_opts["executable_path"]
        )
    cfg = BrowserAccessConfig(**browser_opts)
    validate_browser_profile_policy(cfg)
    _validate_browser_config(cfg)
    effective_profile = cfg.profile_name
    return cfg, effective_profile


def _normalize_bound_preview_options(raw_opts: Any) -> dict[str, Any]:
    """Map standalone SI option keys in preview['options'] to bound acquisition defaults."""
    if not isinstance(raw_opts, dict):
        return {}
    opts = deepcopy(raw_opts)
    if "max_files" in opts:
        val = opts.pop("max_files")
        opts.setdefault("max_si_files", val)
    if "max_bytes" in opts:
        val = opts.pop("max_bytes")
        opts.setdefault("si_max_bytes", val)
    if "browser_profile" in opts:
        prof = opts.pop("browser_profile")
        if prof is not None:
            browser_cfg = opts.get("browser")
            if not isinstance(browser_cfg, dict):
                browser_cfg = {}
                opts["browser"] = browser_cfg
            if isinstance(prof, str):
                if prof.strip():
                    browser_cfg.setdefault("profile_name", prof.strip())
            else:
                browser_cfg.setdefault("profile_name", prof)
    if "browser_session" in opts:
        bs = opts.pop("browser_session")
        if isinstance(bs, str) and bs.strip():
            browser_cfg = opts.get("browser")
            if not isinstance(browser_cfg, dict):
                browser_cfg = {}
                opts["browser"] = browser_cfg
            browser_cfg.setdefault("profile_name", bs.strip())
    opts.pop("include_peer_review", None)
    opts.pop("local_repair_only", None)
    return opts


def decorate_preview_rows(
    library, rows: list[dict[str, Any]], *, default_folder: str = ""
) -> list[dict[str, Any]]:
    """Attach safe metadata-only directory readiness labels without reading any PDF bytes."""
    folder_report = scan_library_folders(library)
    existing_folders = {item["relative"] for item in folder_report.get("items") or []}
    decorated = []
    for row in rows:
        item = deepcopy(row)
        mode = item.get("folder_mode") or "inherit"
        eff_folder = (
            ""
            if mode == "root"
            else (item.get("folder") or "")
            if mode == "custom"
            else (default_folder or "")
        )
        folder_state = (
            "已有目录（根目录）"
            if not eff_folder
            else ("已有目录" if eff_folder in existing_folders else "下载时新建")
        )
        if eff_folder:
            try:
                resolve_library_folder(library, eff_folder, must_exist=False)
            except Exception:
                folder_state = "目录设置无效"
        doi = str(item.get("doi") or "").strip()
        title = str(item.get("title") or "").strip()
        needs_doi = bool(
            not doi
            and title
            and item.get("resolve_status") not in {"RESOLVED", "CNKI_TITLE"}
        )
        item["effective_folder"] = eff_folder
        item["folder_status"] = folder_state
        item["needs_title_resolution"] = needs_doi
        item["display_title"] = scientific_filename_text(
            title or doi or item.get("id") or ""
        )
        decorated.append(item)
    return decorated


class AcquirePresenter:
    """Orchestrates /acquire workflows cleanly outside UI callbacks."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._submit_lock = RLock()

    def issue_translation_consent_grant(
        self,
        requests_or_rows: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
        text: str | None = None,
    ) -> str:
        """Mint a single-use consent grant bound to auto-translation options and input."""
        trans_defaults = self.ctx.settings.get("translation") or {}
        effective_opts = options if options is not None else trans_defaults
        return issue_consent_grant(
            "acquire_title_translation_submit",
            acquire_translation_fingerprint(
                effective_opts,
                items=requests_or_rows if text is None else None,
                text=text,
            ),
        )

    def default_parameters(self) -> dict[str, Any]:
        defaults = ui_acquisition_defaults()
        saved = self.ctx.settings.get("acquisition") or {}
        merged = {**defaults, **saved}
        merged.pop("consent", None)
        return merged

    def default_workflow(self) -> dict[str, Any]:
        trans_defaults = self.ctx.settings.get("translation") or {}
        saved = self.ctx.settings.get("workflow") or {}
        wf = acquisition_workflow_preferences(
            saved, translation_defaults=trans_defaults
        )
        if isinstance(wf.get("title_translation"), dict):
            wf["title_translation"]["consent"] = False
        return wf

    def build_preview(
        self, text: str, *, fmt: str | None = None, default_folder: str = ""
    ) -> dict[str, Any]:
        raw = text or ""
        if not raw.strip():
            return {
                "items": [],
                "errors": [],
                "warnings": [],
                "conflicts": [],
                "ready": False,
                "rows": [],
                "request_map": {},
            }
        report = self.ctx.acquisition.preview_inputs(raw, format=fmt)
        rows = []
        req_map = {}
        for item in report["items"]:
            req = item.get("request") if isinstance(item.get("request"), dict) else item
            doi_val = str(req.get("doi") or "").strip()
            title_val = str(req.get("title") or "").strip()
            folder_val = str(req.get("folder") or "").strip()
            tags_val = list(req.get("tags") or ())
            row = {
                "id": item["id"],
                "line": item.get("line"),
                "enabled": not item.get("duplicate") and not item.get("conflict"),
                "doi": doi_val,
                "title": title_val,
                "folder": folder_val,
                "folder_mode": (item.get("assignment") or {}).get("folder_mode")
                or ("custom" if folder_val else "inherit"),
                "tags": tags_val,
                "tags_mode": (item.get("assignment") or {}).get("tags_mode")
                or ("custom" if tags_val else "inherit"),
                "filename": str(req.get("filename") or ""),
                "resolve_status": "RESOLVED" if doi_val else "PENDING",
                "duplicate": bool(item.get("duplicate")),
                "conflict": bool(item.get("conflict")),
            }
            rows.append(row)
            req_map[item["id"]] = deepcopy(req)
        decorated = decorate_preview_rows(
            self.ctx.library, rows, default_folder=default_folder
        )
        return {**report, "rows": decorated, "request_map": req_map}

    def resolve_title_candidates(self, row: dict[str, Any]) -> dict[str, Any]:
        req = {
            "title": row.get("title") or "",
            "doi": row.get("doi") or None,
        }
        snapshot_pair = (str(row.get("doi") or ""), str(row.get("title") or ""))
        result = self.ctx.acquisition.resolve_title(req)
        return {
            "row_id": row["id"],
            "snapshot": snapshot_pair,
            "result": result,
        }

    def apply_placement(
        self,
        rows: list[dict[str, Any]],
        selected_ids: list[str],
        *,
        folder_action: str = "keep",
        folder: str = "",
        tag_action: str = "keep",
        tags: Sequence[str] | str = (),
        default_folder: str = "",
        default_tags: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        clean_tags = split_tags(tags) if isinstance(tags, str) else list(tags)
        updated = apply_assignment(
            rows,
            selected_ids,
            folder_action=folder_action,
            folder=folder,
            tag_action=tag_action,
            tags=clean_tags,
            default_folder=default_folder or None,
            default_tags=list(default_tags),
        )
        return decorate_preview_rows(
            self.ctx.library, updated, default_folder=default_folder
        )

    def submit_paper_acquisition(
        self,
        rows: list[dict[str, Any]],
        request_map: dict[str, Any],
        *,
        default_folder: str = "",
        default_tags: Sequence[str] | str = (),
        parameters: dict[str, Any],
        workflow: dict[str, Any],
        preview_dirty: bool = False,
        label: str = "论文获取",
        refresh: bool = False,
        consent_grant: str | None = None,
        consent_text: str | None = None,
    ) -> dict[str, Any]:
        if type(refresh) is not bool:
            raise ValueError("refresh must be boolean")
        if preview_dirty:
            raise ValueError("输入文本已更改，请先点击“解析预览”后再启动获取。")
        unresolved = [
            r
            for r in rows
            if r.get("enabled")
            and not str(r.get("doi") or "").strip()
            and r.get("resolve_status") not in {"RESOLVED", "CNKI_TITLE"}
        ]
        if unresolved:
            raise ValueError(
                "仍有未解析 DOI 的无号标题行，请先选中对应行核对标题候选或取消勾选。"
            )
        tags_list = (
            split_tags(default_tags)
            if isinstance(default_tags, str)
            else list(default_tags)
        )
        requests = build_requests(
            rows,
            request_map,
            default_folder=default_folder or None,
            default_tags=tags_list,
        )
        if not requests:
            raise ValueError("没有已启用的待获取论文条目。")

        trans_defaults = self.ctx.settings.get("translation") or {}
        clean_params = strip_consent_fields(
            {k: deepcopy(v) for k, v in (parameters or {}).items() if k != "refresh"}
        )
        browser_allowed = browser_access_allowed(clean_params)
        if isinstance(clean_params.get("browser"), dict):
            raw_exe = clean_params["browser"].get("executable_path")
            if raw_exe:
                clean_params["browser"] = {
                    **clean_params["browser"],
                    "executable_path": validate_custom_browser_executable(raw_exe),
                }
        if browser_allowed:
            _validate_allowed_browser_params(clean_params)
        else:
            _strip_restricted_browser_fields(clean_params)

        raw_trans = (
            workflow.get("title_translation") if isinstance(workflow, dict) else None
        )
        if (
            isinstance(raw_trans, dict)
            and "consent" in raw_trans
            and type(raw_trans["consent"]) is not bool
        ):
            raise ValueError("title_translation.consent must be boolean")
        explicit_consent = (
            bool(raw_trans.get("consent")) if isinstance(raw_trans, dict) else False
        )
        provided_grant = (
            consent_grant
            if consent_grant is not None
            else (
                raw_trans.get("consent_grant") if isinstance(raw_trans, dict) else None
            )
        )
        clean_workflow = strip_consent_fields(deepcopy(workflow or {}))
        recipe = acquisition_recipe(
            clean_params,
            clean_workflow,
            translation_defaults=trans_defaults,
        )
        parser_defaults = self.ctx.research.parser_options()
        postprocess = strip_consent_fields(
            acquisition_postprocess_snapshot(recipe["workflow"], parser_defaults)
        )
        params = recipe["parameters"]
        if not browser_allowed:
            _strip_restricted_browser_fields(params)

        job_id = uuid4().hex
        ckpt = str(
            (
                Path(self.ctx.acquisition.state_dir).resolve()
                / "checkpoints"
                / f"{job_id}.checkpoint.json"
            )
        )
        submit_params = strip_consent_fields(
            {
                **params,
                "library": str(self.ctx.library.root),
                "requests": requests,
                "workflow": postprocess,
                "checkpoint": ckpt,
                "refresh": refresh,
                "browser_allowed": browser_allowed,
            }
        )
        if not browser_allowed:
            _strip_restricted_browser_fields(submit_params)
            submit_params["browser_profile"] = None
        else:
            submit_params["browser_profile"] = (params.get("browser") or {}).get(
                "profile_name"
            )

        job_label = (
            f"{label}（重新获取，{len(requests)} 篇）"
            if refresh
            else f"{label}（{len(requests)} 篇）"
        )
        with self._submit_lock:
            worker_postprocess = deepcopy(postprocess)
            trans_cfg = worker_postprocess.get("title_translation")
            if (
                isinstance(trans_cfg, dict)
                and trans_cfg.get("enabled")
                and explicit_consent
            ):
                checked_trans_opts = translation_options(trans_cfg.get("options"))
                if provided_grant is not None:
                    try:
                        consume_consent_grant(
                            provided_grant,
                            action_kind="acquire_title_translation_submit",
                            fingerprint=acquire_translation_fingerprint(
                                checked_trans_opts,
                                items=requests if consent_text is None else None,
                                text=consent_text,
                            ),
                        )
                    except ConsentError:
                        raise ValueError(
                            "本次自动翻译授权已使用、过期或输入/费用范围已变更，请重新核对设置并勾选授权。"
                        ) from None
                trans_cfg["consent"] = True
                trans_cfg["consent_grant"] = issue_consent_grant(
                    "acquire_title_translation",
                    TranslationService._budget_configuration(checked_trans_opts),
                )
            elif isinstance(trans_cfg, dict):
                trans_cfg["consent"] = False
                trans_cfg.pop("consent_grant", None)
            return self.ctx.jobs.submit(
                "acquisition",
                job_label,
                requests,
                acquisition_worker(
                    self.ctx,
                    requests,
                    params,
                    worker_postprocess,
                    checkpoint_path=ckpt,
                    refresh=refresh,
                ),
                parameters=submit_params,
                job_id=job_id,
            )

    def submit_refresh_acquisition(self, job_id: str) -> dict[str, Any]:
        """Re-run an acquisition job with refresh=True (ignoring verified main PDF cache)."""
        job = self.ctx.jobs.get(job_id)
        if job.get("kind") not in {"acquisition", "acquire"}:
            raise ValueError("仅论文获取任务支持强制重新获取。")
        raw_params = (
            job.get("parameters") if isinstance(job.get("parameters"), dict) else {}
        )
        requests = deepcopy(raw_params.get("requests") or [])
        if not requests:
            raise ValueError("该任务未记录可重新获取的论文请求列表。")

        allowed_param_keys = set(self.default_parameters().keys()) - {
            "consent",
            "refresh",
        }
        engine_params = strip_consent_fields(
            {k: deepcopy(v) for k, v in raw_params.items() if k in allowed_param_keys}
        )
        cur_acq = self.ctx.settings.get("acquisition") or {}
        if not isinstance(cur_acq, dict):
            cur_acq = {}
        if (
            "public_only" in cur_acq or "browser_enabled" in cur_acq
        ) and not browser_access_allowed(cur_acq):
            if "public_only" in cur_acq:
                engine_params["public_only"] = bool(cur_acq["public_only"])
            if "browser_enabled" in cur_acq:
                engine_params["browser_enabled"] = bool(cur_acq["browser_enabled"])
        browser_allowed = browser_access_allowed(engine_params)
        if not browser_allowed:
            _strip_restricted_browser_fields(engine_params)
        else:
            _validate_allowed_browser_params(engine_params)

        raw_wf = (
            raw_params.get("workflow")
            if isinstance(raw_params.get("workflow"), dict)
            else {}
        )
        allowed_wf_keys = {
            "template",
            "folder",
            "tags",
            "collection",
            "auto_parse",
            "title_translation",
        }
        safe_wf = strip_consent_fields(
            {k: deepcopy(v) for k, v in raw_wf.items() if k in allowed_wf_keys}
            if raw_wf
            else self.default_workflow()
        )
        if isinstance(safe_wf.get("title_translation"), dict):
            safe_wf["title_translation"]["consent"] = False

        trans_defaults = self.ctx.settings.get("translation") or {}
        recipe = acquisition_recipe(
            engine_params, safe_wf, translation_defaults=trans_defaults
        )
        postprocess = strip_consent_fields(
            acquisition_postprocess_snapshot(
                recipe["workflow"], self.ctx.research.parser_options()
            )
        )
        if isinstance(postprocess.get("title_translation"), dict):
            postprocess["title_translation"]["consent"] = False
        params = recipe["parameters"]
        if not browser_allowed:
            _strip_restricted_browser_fields(params)
        new_job_id = uuid4().hex
        ckpt = str(
            (
                Path(self.ctx.acquisition.state_dir).resolve()
                / "checkpoints"
                / f"{new_job_id}.checkpoint.json"
            )
        )
        submit_params = strip_consent_fields(
            {
                **params,
                "library": str(self.ctx.library.root),
                "requests": requests,
                "workflow": postprocess,
                "checkpoint": ckpt,
                "refresh": True,
                "source_job_id": job_id,
                "browser_allowed": browser_allowed,
            }
        )
        if not browser_allowed:
            _strip_restricted_browser_fields(submit_params)
            submit_params["browser_profile"] = None
        else:
            submit_params["browser_profile"] = (params.get("browser") or {}).get(
                "profile_name"
            )
        with self._submit_lock:
            return self.ctx.jobs.submit(
                "acquisition",
                f"重新获取（{len(requests)} 篇）",
                requests,
                acquisition_worker(
                    self.ctx,
                    requests,
                    params,
                    deepcopy(postprocess),
                    checkpoint_path=ckpt,
                    refresh=True,
                ),
                parameters=submit_params,
                job_id=new_job_id,
            )

    def load_preset_for_ui(self, preset_name: str) -> dict[str, Any]:
        raw = self.ctx.settings.load_preset("acquisition", preset_name)
        trans_defaults = self.ctx.settings.get("translation") or {}
        wf_defaults = self.ctx.settings.get("workflow") or {}
        recipe = read_acquisition_preset(
            raw,
            workflow_defaults=wf_defaults,
            translation_defaults=trans_defaults,
        )
        if isinstance(recipe.get("workflow"), dict) and isinstance(
            recipe["workflow"].get("title_translation"), dict
        ):
            recipe["workflow"]["title_translation"]["consent"] = False
        return recipe

    def save_preset_from_ui(
        self,
        name: str,
        *,
        parameters: dict[str, Any],
        workflow: dict[str, Any],
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("请填写预设名称。")
        clean_params = strip_consent_fields(
            strip_sensitive_draft_fields(
                {
                    k: deepcopy(v)
                    for k, v in (parameters or {}).items()
                    if k != "refresh"
                }
            )
        )
        if isinstance(clean_params.get("browser"), dict):
            raw_exe = clean_params["browser"].get("executable_path")
            if raw_exe:
                clean_params["browser"]["executable_path"] = (
                    validate_custom_browser_executable(raw_exe)
                )
            elif "executable_path" in clean_params["browser"]:
                clean_params["browser"]["executable_path"] = None
        clean_wf = strip_consent_fields(
            strip_sensitive_draft_fields(deepcopy(workflow or {}))
        )
        trans_defaults = self.ctx.settings.get("translation") or {}
        recipe = acquisition_recipe(
            clean_params,
            clean_wf,
            translation_defaults=trans_defaults,
        )
        sanitized_recipe = strip_consent_fields(strip_sensitive_draft_fields(recipe))
        self.ctx.settings.save_preset("acquisition", clean_name, sanitized_recipe)
        return sanitized_recipe

    def normalization_service(self) -> InputNormalizationService:
        return self.ctx.input_normalization

    def submit_standalone_si(
        self,
        doi_text: str,
        *,
        max_files: int = 20,
        max_size_mib: int = 100,
        include_peer_review: bool = False,
        browser_session: object | None = None,
        browser_profile: str | None = None,
        public_only: bool | None = None,
        browser_enabled: bool | None = None,
        interaction_timeout: int | float = 0,
        auto_resume_interaction: bool = False,
        allow_fake_ip: bool = False,
    ) -> dict[str, Any]:
        if type(max_files) is not int or not 1 <= max_files <= 100:
            raise ValueError("单篇 SI 数量上限须在 1 到 100 之间。")
        if type(max_size_mib) is not int or not 1 <= max_size_mib <= 2048:
            raise ValueError("单文件大小上限须在 1 到 2048 MiB 之间。")
        if type(include_peer_review) is not bool:
            raise ValueError("include_peer_review 必须为布尔值。")
        if type(auto_resume_interaction) is not bool:
            raise ValueError("auto_resume_interaction 必须为布尔值。")
        if type(allow_fake_ip) is not bool:
            raise ValueError("allow_fake_ip 必须为布尔值。")
        if (
            isinstance(interaction_timeout, bool)
            or not isinstance(interaction_timeout, (int, float))
            or not math.isfinite(interaction_timeout)
            or interaction_timeout < 0
        ):
            raise ValueError("人工验证等待秒数必须为有限非负数值。")
        if public_only is not None and type(public_only) is not bool:
            raise ValueError("public_only 必须为布尔值或 None。")
        if browser_enabled is not None and type(browser_enabled) is not bool:
            raise ValueError("browser_enabled 必须为布尔值或 None。")
        live_session = None
        if browser_session is not None and not isinstance(browser_session, str):
            live_session = browser_session
            browser_session = None
        if browser_enabled is None and (live_session is not None or browser_session):
            acq = self.ctx.settings.get("acquisition") or {}
            browser_enabled = acq.get("browser_enabled", True)
        if (
            browser_profile is not None
            and browser_session is not None
            and browser_profile != browser_session
        ):
            raise ValueError("select either browser_profile or browser_session")
        raw_profile = (
            browser_profile if browser_profile is not None else browser_session
        )
        clean_profile: str | None = None
        if raw_profile is not None:
            if not isinstance(raw_profile, str) or not raw_profile.strip():
                raise ValueError("浏览器会话名称必须为非空字符串或 None。")
            stripped = raw_profile.strip()
            browser_profile_dir(BrowserAccessConfig(profile_name=stripped))
            clean_profile = stripped

        report = self.ctx.acquisition.preview_inputs(doi_text)
        errors = report.get("errors") or []
        if errors:
            parts: list[str] = []
            for err in errors:
                if isinstance(err, dict):
                    line = err.get("line")
                    msg = err.get("message") or err.get("error") or str(err)
                    parts.append(
                        f"第 {line} 行：{msg}" if line is not None else str(msg)
                    )
                else:
                    parts.append(str(err))
            raise ValueError("独立 SI DOI 输入存在格式错误：" + "；".join(parts))

        requests: list[dict[str, Any]] = []
        for it in report.get("items") or []:
            if it.get("duplicate"):
                continue
            req = it.get("request") if isinstance(it.get("request"), dict) else it
            raw_doi = str(req.get("doi") or "").strip()
            if not raw_doi:
                raise ValueError("独立 SI 获取需要每条输入都包含有效的 DOI。")
            requests.append(_normalize_standalone_request(raw_doi, req.get("title")))
        if not requests:
            raise ValueError("独立 SI 获取需要每条输入都包含有效的 DOI。")

        return self._submit_standalone_si_requests(
            requests,
            max_files=max_files,
            max_size_mib=max_size_mib,
            include_peer_review=include_peer_review,
            browser_session=clean_profile,
            live_session=live_session,
            allow_fake_ip=allow_fake_ip,
            public_only=public_only,
            browser_enabled=browser_enabled,
            interaction_timeout=interaction_timeout,
            auto_resume_interaction=auto_resume_interaction,
            label=f"独立 SI 获取（{len(requests)} 篇）",
        )

    def _submit_standalone_si_requests(
        self,
        requests: list[dict[str, Any]],
        *,
        max_files: int = 20,
        max_size_mib: int = 100,
        max_bytes: int | None = None,
        include_peer_review: bool = False,
        browser_session: str | None = None,
        live_session: object | None = None,
        allow_fake_ip: bool = False,
        public_only: bool | None = None,
        browser_enabled: bool | None = None,
        interaction_timeout: int | float = 0,
        auto_resume_interaction: bool = False,
        label: str | None = None,
        resume_of: str | None = None,
        lineage_root_id: str | None = None,
        recovery_scope: str | None = None,
    ) -> dict[str, Any]:
        if not 1 <= int(max_files) <= 100:
            raise ValueError("单篇 SI 数量上限须在 1 到 100 之间。")
        eff_max_bytes = (
            int(max_bytes) if max_bytes is not None else int(max_size_mib) * 1024 * 1024
        )
        if not 1 <= eff_max_bytes <= 2048 * 1024 * 1024:
            raise ValueError("单文件大小上限须在 1 到 2048 MiB 之间。")
        clean_profile: str | None = None
        if browser_session is not None:
            if not isinstance(browser_session, str) or not browser_session.strip():
                raise ValueError("浏览器会话名称必须为非空字符串或 None。")
            stripped = browser_session.strip()
            browser_profile_dir(BrowserAccessConfig(profile_name=stripped))
            clean_profile = stripped

        sanitized_requests: list[dict[str, Any]] = []
        for req in requests:
            doi = str(req.get("doi") or "").strip()
            if not doi:
                raise ValueError("独立 SI 获取需要每条输入都包含有效的 DOI。")
            raw_title = str(req.get("title") or "").strip() or None
            clean_title = normalize_requested_si_title(raw_title, doi)
            sanitized_requests.append({"doi": doi, "title": clean_title})
        if not sanitized_requests:
            raise ValueError("独立 SI 获取需要每条输入都包含有效的 DOI。")

        acq_settings = self.ctx.settings.get("acquisition") or {}
        if not isinstance(acq_settings, dict):
            acq_settings = {}
        eff_public_only = (
            public_only
            if public_only is not None
            else bool(acq_settings.get("public_only", False))
        )
        eff_browser_enabled = (
            browser_enabled
            if browser_enabled is not None
            else bool(acq_settings.get("browser_enabled", False))
        )
        browser_allowed = bool(eff_browser_enabled and not eff_public_only)
        eff_auto_resume = bool(auto_resume_interaction) if browser_allowed else False
        eff_interaction_timeout = interaction_timeout if browser_allowed else 0
        browser_cfg, effective_profile = _build_standalone_browser_config(
            browser_enabled=browser_allowed and live_session is None,
            browser_profile=clean_profile if browser_allowed else None,
            interaction_timeout=eff_interaction_timeout,
            auto_resume_interaction=eff_auto_resume,
            allow_fake_ip=allow_fake_ip,
            default_browser=acq_settings.get("browser"),
        )
        svc = StandaloneSupplementService(self.ctx.library)
        call_options: dict[str, Any] = {
            "max_files": int(max_files),
            "max_bytes": eff_max_bytes,
            "include_peer_review": bool(include_peer_review),
            "public_only": eff_public_only,
            "browser_enabled": eff_browser_enabled,
            "interaction_timeout": eff_interaction_timeout,
            "auto_resume_interaction": eff_auto_resume,
        }
        if allow_fake_ip:
            call_options["allow_fake_ip"] = True
        if browser_allowed and live_session is not None:
            call_options["browser_session"] = live_session
            effective_profile = None
        elif browser_cfg is not None:
            call_options["browser_config"] = browser_cfg
        else:
            call_options["browser_profile"] = effective_profile
            call_options["browser_session"] = effective_profile
        param_options: dict[str, Any] = {
            "library": str(self.ctx.library.root),
            "max_files": int(max_files),
            "max_bytes": eff_max_bytes,
            "include_peer_review": bool(include_peer_review),
            "public_only": eff_public_only,
            "browser_enabled": eff_browser_enabled,
            "browser_profile": effective_profile,
            "browser_session": effective_profile,
            "interaction_timeout": eff_interaction_timeout,
            "auto_resume_interaction": eff_auto_resume,
            "allow_fake_ip": allow_fake_ip,
            "browser_allowed": browser_allowed,
            "browser_handoff_active": browser_allowed,
        }
        if resume_of:
            param_options["source_job_id"] = resume_of
        if lineage_root_id:
            param_options["lineage_root_id"] = lineage_root_id
        if recovery_scope:
            param_options["recovery_scope"] = recovery_scope
        return self.ctx.jobs.submit(
            "si_acquisition",
            label or f"独立 SI 获取（{len(sanitized_requests)} 篇）",
            sanitized_requests,
            lambda _ctx: svc.acquire_many(
                sanitized_requests, context=_ctx, **call_options
            ),
            parameters={"requests": sanitized_requests, **param_options},
            resume_of=resume_of,
        )

    def submit_local_import(
        self,
        paths: list[str | Path],
        *,
        folder: str = "",
        tags: Sequence[str] | str = (),
        title: str | None = None,
    ) -> dict[str, Any]:
        if not paths:
            raise ValueError("请先添加要导入的本地 PDF 文件。")
        tags_list = split_tags(tags) if isinstance(tags, str) else list(tags)
        clean_folder = ""
        if folder.strip():
            clean_folder = resolve_library_folder(
                self.ctx.library, folder, must_exist=False
            )["relative"]
        resolved_paths = [Path(p) for p in paths]
        return self.ctx.jobs.submit(
            "import",
            f"导入本地 PDF（{len(resolved_paths)} 份）",
            [{"path": str(p)} for p in resolved_paths],
            import_papers_worker(
                self.ctx,
                resolved_paths,
                title=title,
                folder=clean_folder,
                tags=tuple(tags_list),
            ),
            parameters={
                "folder": clean_folder,
                "tags": tags_list,
                "count": len(resolved_paths),
            },
        )

    def standalone_si_pool(self) -> dict[str, Any]:
        svc = StandaloneSupplementService(self.ctx.library)
        report = svc.list(pending_only=False)
        if isinstance(report, dict):
            entries = [e for e in (report.get("items") or []) if isinstance(e, dict)]
            raw_pending = report.get("pending")
            pending_count = (
                int(raw_pending)
                if raw_pending is not None
                else sum(
                    1
                    for e in entries
                    if (e.get("association_status") or "DOI_ONLY") != "MAIN_LINKED"
                )
            )
            warnings = list(report.get("warnings") or [])
        else:
            entries = [e for e in (report or []) if isinstance(e, dict)]
            pending_count = sum(
                1
                for e in entries
                if (e.get("association_status") or "DOI_ONLY") != "MAIN_LINKED"
            )
            warnings = []
        return {
            "total": len(entries),
            "pending_count": pending_count,
            "entries": entries,
            "warnings": warnings,
            "status_spec": status_spec("supplement", "DOI_ONLY"),
        }

    def _lookup_job(self, job_id: str) -> dict[str, Any] | None:
        try:
            return self.ctx.jobs.get(job_id)
        except (KeyError, LookupError, ValueError):
            return None

    def retry_preview(
        self, job_id: str, *, force_recheck_si: bool = False
    ) -> dict[str, Any]:
        job = self.ctx.jobs.get(job_id)
        return recovery_preview(
            job,
            self.ctx.acquisition,
            force_recheck_si=force_recheck_si,
            job_lookup=self._lookup_job,
        )

    def _submit_standalone_si_retry(
        self,
        preview: dict[str, Any],
        selected_ids: list[str],
        *,
        parameters: dict[str, Any],
        recovery_scope: str | None = None,
    ) -> dict[str, Any]:
        explicit_scope = (
            validate_recovery_scope(recovery_scope)
            if recovery_scope is not None
            else None
        )
        if explicit_scope == "main_failed":
            raise ValueError("独立 SI 任务不支持“仅重试正文失败（main_failed）”范围。")

        preview_lib = preview.get("library")
        current_lib = str(Path(self.ctx.library.root).resolve())
        if preview_lib and Path(preview_lib).resolve() != Path(current_lib):
            raise ValueError("原获取任务属于另一文库，请切回原文库后重试。")

        reqs = recovery_requests(preview, selected_ids)
        chosen_set = set(selected_ids)
        chosen_rows = [
            r
            for r in (preview.get("rows") or [])
            if isinstance(r, dict) and r.get("id") in chosen_set
        ]
        retryable_rows = [
            r
            for r in (preview.get("rows") or [])
            if isinstance(r, dict) and r.get("can_retry")
        ]

        raw_preview_opts = preview.get("options")
        preview_opts: dict[str, Any] = (
            raw_preview_opts if isinstance(raw_preview_opts, dict) else {}
        )
        param_map: dict[str, Any] = parameters if isinstance(parameters, dict) else {}

        raw_local_repair = param_map.get("local_repair_only")
        if raw_local_repair is not None and type(raw_local_repair) is not bool:
            raise ValueError("local_repair_only 必须为布尔值。")
        local_repair_only = (
            bool(raw_local_repair)
            if raw_local_repair is not None
            else (explicit_scope == "inventory_repair")
        )
        if explicit_scope == "inventory_repair":
            local_repair_only = True

        if explicit_scope is not None:
            effective_scope = explicit_scope
        elif local_repair_only:
            effective_scope = "inventory_repair"
        elif retryable_rows and len(chosen_rows) == len(retryable_rows):
            effective_scope = "all"
        else:
            effective_scope = "selected_subset"

        raw_max_files = param_map.get(
            "max_files",
            param_map.get(
                "max_si_files",
                preview_opts.get("max_files", preview_opts.get("max_si_files", 20)),
            ),
        )
        if type(raw_max_files) is not int or not 1 <= raw_max_files <= 100:
            raise ValueError("单篇 SI 数量上限须在 1 到 100 之间。")
        max_files = raw_max_files

        raw_max_bytes = param_map.get(
            "max_bytes",
            param_map.get(
                "si_max_bytes",
                preview_opts.get(
                    "max_bytes", preview_opts.get("si_max_bytes", 100 * 1024 * 1024)
                ),
            ),
        )
        if (
            type(raw_max_bytes) is not int
            or not 1 <= raw_max_bytes <= 2048 * 1024 * 1024
        ):
            raise ValueError("单文件大小上限须在 1 字节到 2048 MiB 之间。")
        max_bytes = raw_max_bytes

        raw_timeout = param_map.get("timeout", preview_opts.get("timeout", 30.0))
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or not math.isfinite(raw_timeout)
            or raw_timeout <= 0
        ):
            raise ValueError("请求超时时间必须为有限正数。")
        timeout = float(raw_timeout)

        raw_include_pr = param_map.get(
            "include_peer_review", preview_opts.get("include_peer_review", False)
        )
        if type(raw_include_pr) is not bool:
            raise ValueError("include_peer_review 必须为布尔值。")
        include_peer_review = raw_include_pr

        raw_it = param_map.get(
            "interaction_timeout", preview_opts.get("interaction_timeout", 0)
        )
        if raw_it is None:
            interaction_timeout: int | float = 0
        elif (
            isinstance(raw_it, bool)
            or not isinstance(raw_it, (int, float))
            or not math.isfinite(raw_it)
            or raw_it < 0
        ):
            raise ValueError("人工验证等待秒数必须为有限非负数值。")
        else:
            interaction_timeout = (
                int(raw_it) if float(raw_it).is_integer() else float(raw_it)
            )

        raw_auto = param_map.get(
            "auto_resume_interaction",
            preview_opts.get("auto_resume_interaction", False),
        )
        if type(raw_auto) is not bool:
            raise ValueError("auto_resume_interaction 必须为布尔值。")
        auto_resume_interaction = raw_auto

        raw_fake_ip = param_map.get(
            "allow_fake_ip", preview_opts.get("allow_fake_ip", False)
        )
        if type(raw_fake_ip) is not bool:
            raise ValueError("allow_fake_ip 必须为布尔值。")
        allow_fake_ip = raw_fake_ip

        raw_force = param_map.get("force_recheck_si", False)
        if type(raw_force) is not bool:
            raise ValueError("force_recheck_si 必须为布尔值。")
        force_recheck_si = raw_force

        acq = self.ctx.settings.get("acquisition") or {}
        public_only = param_map.get(
            "public_only",
            acq.get("public_only", preview_opts.get("public_only", False)),
        )
        if type(public_only) is not bool:
            raise ValueError("public_only 必须为布尔值。")
        raw_browser_enabled = param_map.get(
            "browser_enabled",
            acq.get("browser_enabled", preview_opts.get("browser_enabled", False)),
        )
        if type(raw_browser_enabled) is not bool:
            raise ValueError("browser_enabled 必须为布尔值。")
        browser_enabled = raw_browser_enabled

        browser_dict = param_map.get("browser")
        raw_profile = param_map.get("browser_profile")
        if not isinstance(raw_profile, str) or not raw_profile.strip():
            if isinstance(browser_dict, dict) and isinstance(
                browser_dict.get("profile_name"), str
            ):
                raw_profile = browser_dict.get("profile_name")
            else:
                raw_profile = preview_opts.get("browser_profile") or preview_opts.get(
                    "browser_session"
                )

        live_browser_session: object | None = None
        raw_bs = param_map.get("browser_session")
        if raw_bs is not None:
            if isinstance(raw_bs, str):
                if raw_bs.strip() and not (
                    isinstance(raw_profile, str) and raw_profile.strip()
                ):
                    raw_profile = raw_bs.strip()
            else:
                live_browser_session = raw_bs
            if (
                "browser_enabled" not in param_map
                and "browser_enabled" not in acq
                and raw_bs
            ):
                browser_enabled = True

        browser_allowed = browser_enabled and not public_only and not local_repair_only
        if not browser_allowed:
            raw_profile = None
            live_browser_session = None
            auto_resume_interaction = False
            interaction_timeout = 0

        if raw_profile is not None and not isinstance(raw_profile, str):
            raise ValueError("browser_profile 必须为字符串或 None。")

        default_browser = self.default_parameters().get("browser")
        browser_cfg: BrowserAccessConfig | None = None
        persisted_profile: str | None = (
            raw_profile.strip()
            if isinstance(raw_profile, str) and raw_profile.strip()
            else None
        )
        if live_browser_session is None and browser_allowed:
            browser_cfg, persisted_profile = _build_standalone_browser_config(
                browser_enabled=browser_enabled,
                browser_profile=persisted_profile,
                interaction_timeout=float(interaction_timeout),
                auto_resume_interaction=auto_resume_interaction,
                allow_fake_ip=allow_fake_ip,
                default_browser=default_browser
                if isinstance(default_browser, dict)
                else None,
            )

        raw_prior_map = preview.get("prior_inventories")
        prior_map = raw_prior_map if isinstance(raw_prior_map, dict) else {}
        normalized_reqs: list[dict[str, Any]] = []
        filtered_priors: dict[str, dict[str, Any]] = {}
        for row, req in zip(chosen_rows, reqs, strict=True):
            raw_d = str(req.get("doi") or row.get("doi") or "").strip()
            if not raw_d:
                raise ValueError("独立 SI 恢复需要有效的 DOI。")
            norm_req = _normalize_standalone_request(raw_d, req.get("title"))
            norm_d = norm_req["doi"]
            prior_inv = prior_map.get(norm_d) or prior_map.get(raw_d)
            if isinstance(prior_inv, dict):
                filtered_priors[norm_d] = deepcopy(prior_inv)

            row_resolved = row.get("resolved_items") or []
            supp_snap = {
                "status": row.get("si_status"),
                "inventory_path": row.get("resolved_inventory_path"),
                "items": [
                    {
                        "status": "SAVED",
                        "path": it.get("resolved_path") or it.get("path"),
                        "sha256": it.get("sha256"),
                        "role": it.get("role"),
                        "source_record": it.get("source_record"),
                    }
                    for it in row_resolved
                    if isinstance(it, dict)
                    and it.get("valid") is not False
                    and (
                        it.get("source_record")
                        or it.get("resolved_path")
                        or it.get("path")
                    )
                ],
            }
            ev_recheck = verify_standalone_supplements(
                norm_d,
                library=self.ctx.library,
                supplements_data=supp_snap,
                prior_inventory=prior_inv if isinstance(prior_inv, dict) else None,
                include_peer_review=include_peer_review,
                force_recheck_si=force_recheck_si,
            )
            if ev_recheck["category"] == "NEEDS_REVIEW":
                raise ValueError(
                    f"独立 SI（{norm_d}）在预览后证据发生变化或存在冲突（{ev_recheck.get('reason') or ev_recheck.get('evidence_issue')}），"
                    "已停止提交；请重新打开恢复预览。"
                )
            if (
                not local_repair_only
                and ev_recheck.get("reason_code") == "si_discovery_incomplete"
                and row.get("reason_code") != "si_discovery_incomplete"
            ):
                raise ValueError(
                    f"独立 SI（{norm_d}）所选附件已恢复并核验。请点击“重新核对磁盘证据”，"
                    "如需继续联网查找其他来源，请重新勾选该项。"
                )
            preview_valid_items = [
                it
                for it in row_resolved
                if isinstance(it, dict) and it.get("valid") is True
            ]
            preview_valid_srs = {
                str(it.get("source_record"))
                for it in preview_valid_items
                if it.get("source_record")
            }
            recheck_items = ev_recheck.get("resolved_items") or []
            recheck_valid_srs = {
                str(it.get("source_record"))
                for it in recheck_items
                if isinstance(it, dict)
                and it.get("valid") is True
                and it.get("source_record")
            }
            recheck_valid_count = sum(
                1
                for it in recheck_items
                if isinstance(it, dict) and it.get("valid") is True
            )
            if (
                preview_valid_srs and not preview_valid_srs <= recheck_valid_srs
            ) or recheck_valid_count < len(preview_valid_items):
                raise ValueError(
                    f"独立 SI（{norm_d}）已保存附件文件在预览后被修改、损坏或缺失，已停止提交；请重新打开恢复预览。"
                )
            normalized_reqs.append(norm_req)

        child_job_id = uuid4().hex
        parent_id = preview.get("source_job_id") or param_map.get("source_job_id")
        parent_id = str(parent_id) if parent_id else None
        parent_job = self._lookup_job(parent_id) if parent_id else None
        lineage_root_id = (
            (
                _resolve_lineage_root_id(parent_job, job_lookup=self._lookup_job)
                if parent_job is not None
                else None
            )
            or preview.get("lineage_root_id")
            or parent_id
            or child_job_id
        )

        submit_params: dict[str, Any] = {
            "library": current_lib,
            "requests": normalized_reqs,
            "max_files": max_files,
            "max_bytes": max_bytes,
            "timeout": timeout,
            "include_peer_review": include_peer_review,
            "interaction_timeout": interaction_timeout,
            "auto_resume_interaction": auto_resume_interaction,
            "browser_enabled": bool(browser_enabled),
            "public_only": public_only,
            "browser_allowed": browser_allowed,
            "browser_handoff_active": browser_allowed,
            "browser_profile": persisted_profile,
            "allow_fake_ip": allow_fake_ip,
            "local_repair_only": local_repair_only,
            "force_recheck_si": force_recheck_si,
            "source_job_id": parent_id,
            "lineage_root_id": lineage_root_id,
            "recovery_scope": effective_scope,
            "prior_inventories": filtered_priors,
        }

        svc = StandaloneSupplementService(self.ctx.library)

        def _run_standalone_recover(_ctx):
            call_kwargs: dict[str, Any] = {
                "context": _ctx,
                "prior_inventories": filtered_priors or None,
                "local_repair_only": local_repair_only,
                "allow_fake_ip": allow_fake_ip,
                "max_files": max_files,
                "max_bytes": max_bytes,
                "timeout": timeout,
                "include_peer_review": include_peer_review,
                "interaction_timeout": interaction_timeout,
                "auto_resume_interaction": auto_resume_interaction,
                "force_recheck_si": force_recheck_si,
            }
            if live_browser_session is not None and not local_repair_only:
                call_kwargs["browser_session"] = live_browser_session
            elif browser_cfg is not None and not local_repair_only:
                call_kwargs["browser_config"] = browser_cfg
            return svc.recover_many(normalized_reqs, **call_kwargs)

        return self.ctx.jobs.submit(
            "si_acquisition",
            f"恢复独立 SI（{len(normalized_reqs)} 篇）",
            normalized_reqs,
            _run_standalone_recover,
            parameters=submit_params,
            resume_of=parent_id,
            job_id=child_job_id,
        )

    def submit_retry(
        self,
        preview: dict[str, Any],
        selected_ids: list[str],
        *,
        parameters: dict[str, Any],
        workflow: dict[str, Any],
        recovery_scope: str | None = None,
    ) -> dict[str, Any]:
        if preview.get("recovery_mode") == "standalone_si":
            return self._submit_standalone_si_retry(
                preview,
                selected_ids,
                parameters=parameters,
                recovery_scope=recovery_scope,
            )

        explicit_scope = (
            validate_recovery_scope(recovery_scope)
            if recovery_scope is not None
            else None
        )
        if explicit_scope == "inventory_repair":
            raise ValueError(
                "仅重建本地 SI 清单（inventory_repair）仅适用于独立 SI 任务，不能用于绑定正文获取任务。"
            )
        reqs = recovery_requests(preview, selected_ids)
        chosen_set = set(selected_ids)
        chosen_rows = [
            r
            for r in (preview.get("rows") or [])
            if isinstance(r, dict) and r.get("id") in chosen_set
        ]
        if explicit_scope is not None:
            effective_scope = explicit_scope
        else:
            retryable_rows = [
                r for r in preview.get("rows") or [] if r.get("can_retry")
            ]
            if chosen_rows and all(
                r.get("category") == "SI_INCOMPLETE"
                or (
                    r.get("category") == "COMPLETE"
                    and bool(r.get("can_retry"))
                    and r.get("main_verified") is True
                )
                for r in chosen_rows
            ):
                effective_scope = "si_only"
            elif chosen_rows and all(
                r.get("category") in {"MAIN_FAILED", "NOT_STARTED"} for r in chosen_rows
            ):
                effective_scope = "main_failed"
            elif retryable_rows and len(chosen_rows) == len(retryable_rows):
                effective_scope = "all"
            else:
                effective_scope = "selected_subset"
        validated_scope = validate_recovery_scope(effective_scope)
        if validated_scope is None:
            raise ValueError(
                "recovery_scope must be None or one of: si_only, main_failed, all, selected_subset"
            )
        effective_scope = validated_scope
        if effective_scope == "inventory_repair":
            raise ValueError(
                "仅重建本地 SI 清单（inventory_repair）仅适用于独立 SI 任务，不能用于绑定正文获取任务。"
            )

        if effective_scope == "si_only":
            for row in chosen_rows:
                cat = row.get("category")
                allowed_complete_recheck = cat == "COMPLETE" and bool(
                    row.get("can_retry")
                )
                if row.get("main_verified") is not True or (
                    cat != "SI_INCOMPLETE" and not allowed_complete_recheck
                ):
                    raise ValueError(
                        "仅补取 SI（si_only）只能选择正文已核验且仅缺 SI（或强制重查 SI）的论文，不能包含正文失败、未开始或需重新核对项。"
                    )
            if isinstance(parameters, dict) and parameters.get("refresh") is True:
                raise ValueError(
                    "si_only recovery cannot be combined with refresh=True"
                )
        elif effective_scope == "main_failed":
            for row in chosen_rows:
                if (
                    row.get("category") not in {"MAIN_FAILED", "NOT_STARTED"}
                    or row.get("main_verified") is not False
                ):
                    raise ValueError(
                        "仅重试失败正文（main_failed）只能选择正文尚未核验成功的论文，不能包含仅缺 SI 或已完成项。"
                    )

        trans_defaults = self.ctx.settings.get("translation") or {}
        safe_wf = strip_consent_fields(deepcopy(workflow or {}))
        if isinstance(safe_wf.get("title_translation"), dict):
            safe_wf["title_translation"]["consent"] = False
        cur_acq = self.ctx.settings.get("acquisition") or {}
        if not isinstance(cur_acq, dict):
            cur_acq = {}
        preview_opts = strip_consent_fields(
            _normalize_bound_preview_options(preview.get("options"))
        )
        preview_opts.pop("browser_profile", None)
        clean_params = strip_consent_fields(
            {
                k: deepcopy(v)
                for k, v in (parameters or {}).items()
                if k
                not in {
                    "refresh",
                    "force_recheck_si",
                    "local_repair_only",
                    "source_job_id",
                    "recovery_scope",
                    "checkpoint_source",
                    "lineage_root_id",
                    "browser_profile",
                    "main_bindings",
                }
            }
        )
        eff_public_only = (
            bool(clean_params["public_only"])
            if "public_only" in clean_params
            else bool(
                cur_acq.get("public_only", False)
                or preview_opts.get("public_only", False)
            )
        )
        eff_browser_enabled = (
            bool(clean_params["browser_enabled"])
            if "browser_enabled" in clean_params
            else bool(
                cur_acq.get("browser_enabled", False)
                and preview_opts.get("browser_enabled", True)
            )
        )
        browser_allowed = bool(eff_browser_enabled and not eff_public_only)
        merged_params = {**preview_opts, **clean_params}
        merged_params["public_only"] = eff_public_only
        merged_params["browser_enabled"] = eff_browser_enabled
        if browser_allowed:
            if "browser" not in clean_params:
                if isinstance(cur_acq.get("browser"), dict):
                    merged_params["browser"] = deepcopy(cur_acq["browser"])
                else:
                    _strip_restricted_browser_fields(merged_params)
            _validate_allowed_browser_params(merged_params)
        else:
            _strip_restricted_browser_fields(merged_params)

        recipe = acquisition_recipe(
            merged_params, safe_wf, translation_defaults=trans_defaults
        )
        effective_include_si = bool(recipe["parameters"].get("include_si", True))
        if effective_scope == "si_only" and not effective_include_si:
            raise ValueError(
                "仅补取 SI（si_only）必须启用补充材料获取（include_si=True）；当前参数已关闭 SI，已拒绝空操作提交。"
            )
        if (
            effective_scope in {"all", "selected_subset"}
            and any(r.get("category") == "SI_INCOMPLETE" for r in chosen_rows)
            and not effective_include_si
        ):
            raise ValueError(
                "所选恢复条目包含仅缺 SI 论文，但当前未启用同步获取 SI；请开启 SI 或仅选择正文失败项。"
            )

        bound_rows = [
            row
            for row in chosen_rows
            if effective_scope == "si_only"
            or row.get("category") == "SI_INCOMPLETE"
            or row.get("main_verified") is True
        ]
        main_bindings: dict[str, dict[str, Any]] = {}
        for row in bound_rows:
            binding = row.get("main_binding")
            if not isinstance(binding, dict) or not binding:
                raise ValueError(
                    "所选正文、来源记录、哈希或保存位置在预览后发生变化，需要重新核对；已停止提交，不会自动重新下载正文。"
                )
            req_model = normalize_request(row["request"])
            try:
                source = validate_bound_main_source(
                    binding,
                    self.ctx.acquisition,
                    request=req_model,
                    check_checkpoint=True,
                )
            except (ValueError, OSError) as exc:
                raise ValueError(
                    "所选正文、来源记录、哈希或保存位置在预览后发生变化，需要重新核对；已停止提交，不会自动重新下载正文。"
                ) from exc
            si_snap = binding.get("si_evidence_snapshot")
            if isinstance(si_snap, dict):
                snap_dict: dict[str, Any] = {
                    "status": si_snap.get("supplements_status")
                    or si_snap.get("si_status"),
                    "items": [
                        {
                            "status": "SAVED",
                            "path": it.get("path"),
                            "sha256": it.get("sha256"),
                            "role": it.get("role"),
                            "source_record": it.get("source_record"),
                        }
                        for it in (si_snap.get("items") or ())
                        if isinstance(it, dict)
                        and it.get("valid") is not False
                        and (it.get("path") or it.get("source_record"))
                    ],
                }
                if si_snap.get("resolved_inventory_path"):
                    snap_dict["inventory_path"] = si_snap["resolved_inventory_path"]
                si_supp_data: dict[str, Any] | None = snap_dict
            else:
                si_supp_data = None
            lib_obj = getattr(self.ctx.acquisition, "library", None) or getattr(
                self.ctx, "library", None
            )
            acq_root = Path(self.ctx.acquisition.root).resolve()
            lib_root = (
                Path(lib_obj.root).resolve()
                if lib_obj is not None and getattr(lib_obj, "root", None) is not None
                else acq_root
            )
            ev_root = (
                lib_root
                if source.pdf_path.resolve().is_relative_to(lib_root)
                else acq_root
            )
            si_ev = verify_bound_supplements(
                source,
                si_supp_data,
                library=lib_obj,
                root=ev_root,
                include_si=effective_include_si,
            )
            if si_ev["category"] == "NEEDS_REVIEW":
                raise ValueError(
                    "所选 SI 附件、来源回执、清单或文库关联在预览后发生变化或存在冲突，需要重新核对；"
                    "请重新打开恢复预览。"
                )
            if isinstance(si_snap, dict):
                snap_valid_items = [
                    it
                    for it in (si_snap.get("items") or ())
                    if isinstance(it, dict) and it.get("valid") is True
                ]
                snap_valid_srs = {
                    str(it.get("source_record"))
                    for it in snap_valid_items
                    if it.get("source_record")
                }
                recheck_items = si_ev.get("resolved_items") or []
                recheck_valid_srs = {
                    str(it.get("source_record"))
                    for it in recheck_items
                    if isinstance(it, dict)
                    and it.get("valid") is True
                    and it.get("source_record")
                }
                recheck_valid_count = sum(
                    1
                    for it in recheck_items
                    if isinstance(it, dict) and it.get("valid") is True
                )
                if (
                    snap_valid_srs and not snap_valid_srs <= recheck_valid_srs
                ) or recheck_valid_count < len(snap_valid_items):
                    raise ValueError(
                        "所选 SI 附件文件在预览后被修改、损坏或缺失，需要重新核对；请重新打开恢复预览。"
                    )
            frozen = deepcopy(binding)
            main_bindings[row["id"]] = frozen
            main_bindings[req_model.batch_key] = deepcopy(frozen)
            main_bindings[req_model.key] = deepcopy(frozen)

        child_job_id = uuid4().hex
        ckpt_target = (
            Path(self.ctx.acquisition.state_dir).resolve()
            / "checkpoints"
            / f"{child_job_id}.checkpoint.json"
        )
        try:
            ckpt = recovery_checkpoint(
                preview, self.ctx.acquisition, checkpoint_path=ckpt_target
            )
        except (ValueError, OSError) as exc:
            if bound_rows:
                raise ValueError(
                    "所选正文、来源记录、哈希或保存位置在预览后发生变化，需要重新核对；已停止提交，不会自动重新下载正文。"
                ) from exc
            raise

        postprocess = strip_consent_fields(
            acquisition_postprocess_snapshot(
                recipe["workflow"], self.ctx.research.parser_options()
            )
        )
        if isinstance(postprocess.get("title_translation"), dict):
            postprocess["title_translation"]["consent"] = False
        params = recipe["parameters"]
        if not browser_allowed:
            _strip_restricted_browser_fields(params)
        preserve_tokens: list[str] = list(
            postprocess.get("preserve_existing_names_for") or ()
        )
        for row in preview.get("rows") or []:
            if not row.get("main_verified"):
                continue
            req_data = row.get("request")
            if isinstance(req_data, dict):
                norm = normalize_request(req_data)
                preserve_tokens.append(norm.key)
                if norm.doi:
                    preserve_tokens.append(norm.doi)
            if row.get("pdf"):
                preserve_tokens.append(str(Path(row["pdf"]).resolve()))
                preserve_tokens.append(str(row["pdf"]))
        if preserve_tokens:
            postprocess["preserve_existing_names_for"] = list(
                dict.fromkeys(preserve_tokens)
            )
        parent_id = preview.get("source_job_id") or (
            parameters.get("source_job_id") if isinstance(parameters, dict) else None
        )
        parent_id = str(parent_id) if parent_id else None
        parent_job = self._lookup_job(parent_id) if parent_id else None
        lineage_root_id = (
            (
                _resolve_lineage_root_id(parent_job, job_lookup=self._lookup_job)
                if parent_job is not None
                else None
            )
            or preview.get("lineage_root_id")
            or parent_id
            or child_job_id
        )
        checkpoint_source = preview.get("checkpoint") or preview.get(
            "checkpoint_source"
        )
        checkpoint_source_sha256 = (
            preview.get("checkpoint_sha256")
            if checkpoint_source and checkpoint_source == preview.get("checkpoint")
            else None
        )
        if not checkpoint_source and parent_job is not None:
            checkpoint_source = (
                (parent_job.get("result") or {}).get("checkpoint")
                or parent_job.get("checkpoint")
                or (parent_job.get("parameters") or {}).get("checkpoint")
            )
            checkpoint_source_sha256 = None
        submit_params: dict[str, Any] = strip_consent_fields(
            {
                **params,
                "library": str(self.ctx.library.root),
                "requests": reqs,
                "workflow": postprocess,
                "checkpoint": str(ckpt),
                "source_job_id": parent_id,
                "recovery_scope": effective_scope,
                "checkpoint_source": checkpoint_source,
                "lineage_root_id": lineage_root_id,
                "browser_allowed": browser_allowed,
            }
        )
        if checkpoint_source_sha256:
            submit_params["checkpoint_source_sha256"] = checkpoint_source_sha256
        if main_bindings:
            submit_params["main_bindings"] = main_bindings
        if not browser_allowed:
            _strip_restricted_browser_fields(submit_params)
            submit_params["browser_profile"] = None
        else:
            submit_params["browser_profile"] = (params.get("browser") or {}).get(
                "profile_name"
            )
        with self._submit_lock:
            return self.ctx.jobs.submit(
                "acquisition",
                f"恢复获取（{len(reqs)} 篇）",
                reqs,
                acquisition_worker(
                    self.ctx,
                    reqs,
                    params,
                    postprocess,
                    checkpoint_path=str(ckpt),
                    recovery_scope=effective_scope,
                    main_bindings=main_bindings or None,
                    checkpoint_source=checkpoint_source,
                    checkpoint_source_sha256=checkpoint_source_sha256,
                ),
                parameters=submit_params,
                resume_of=parent_id,
                job_id=child_job_id,
            )

    def active_or_recent_acquisition_jobs(
        self, jobs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        acq_kinds = {"acquisition", "acquire", "si_acquisition", "import"}
        relevant = [j for j in jobs if j.get("kind") in acq_kinds]
        active = [j for j in relevant if j.get("status") not in TERMINAL]
        return active if active else relevant[:3]
