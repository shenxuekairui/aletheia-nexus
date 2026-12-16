"""Shared acquisition workflow preferences, postprocessing, and local import workers."""

from __future__ import annotations

import inspect
import json
import math
import os
import stat
import threading
from copy import deepcopy
from dataclasses import fields
from pathlib import Path
from typing import Any

from aletheia_nexus.core.task_control import import_failure_code


def acquisition_workflow_preferences(value=None, *, translation_defaults=None):
    """Persist a workflow choice, never the permission granted for one request."""
    from aletheia_nexus.core.organization import normalize_folder

    from .library import LibraryService
    from .translation import translation_options

    value = {} if value is None else deepcopy(value)
    if not isinstance(value, dict) or value.keys() - {
        "template",
        "folder",
        "tags",
        "collection",
        "auto_parse",
        "title_translation",
    }:
        raise ValueError("获取工作流偏好包含不支持的设置。")
    template = value.get("template", "{title_original}")
    LibraryService._check_template(template)
    folder = normalize_folder(value.get("folder") or None) or ""
    tags = value.get("tags", [])
    if not isinstance(tags, (list, tuple)) or any(
        not isinstance(t, str)
        or not t.strip()
        or len(t) > 80
        or any(ord(c) < 32 for c in t)
        for t in tags
    ):
        raise ValueError("标签必须是非空文本列表，每个标签最多80个字符。")
    collection = value.get("collection", "")
    if not isinstance(collection, str) or len(collection) > 120:
        raise ValueError("固定研究集合名称必须是最多120个字符的文本。")
    automatic = value.get("auto_parse", False)
    translated = value.get("title_translation", {})
    if translated is None:
        translated = {}
    if not isinstance(translated, dict) or translated.keys() - {
        "enabled",
        "options",
        "consent",
    }:
        raise ValueError("标题翻译偏好包含不支持的设置。")
    enabled = translated.get("enabled", False)
    if type(automatic) is not bool or type(enabled) is not bool:
        raise ValueError("自动解析和自动标题翻译偏好必须为开启或关闭。")
    return {
        "template": template,
        "folder": folder,
        "tags": list(dict.fromkeys(t.strip() for t in tags)),
        "collection": collection.strip(),
        "auto_parse": automatic,
        "title_translation": {
            "enabled": enabled,
            "options": translation_options(
                translated.get("options", translation_defaults)
            ),
        },
    }


def acquisition_recipe(parameters, workflow=None, *, translation_defaults=None):
    from .acquisition import _options

    return {
        "parameters": _options(parameters),
        "workflow": acquisition_workflow_preferences(
            workflow, translation_defaults=translation_defaults
        ),
    }


def read_acquisition_preset(
    value, *, workflow_defaults=None, translation_defaults=None
):
    """Read new recipes and the previous flat engine-only preset format."""
    if not isinstance(value, dict):
        raise ValueError("获取预设必须是一组命名参数。")
    if "parameters" in value or "workflow" in value:
        if value.keys() - {"parameters", "workflow"}:
            raise ValueError("获取预设包含不支持的设置。")
        return acquisition_recipe(
            value.get("parameters", {}),
            value.get("workflow", workflow_defaults),
            translation_defaults=translation_defaults,
        )
    return acquisition_recipe(
        value, workflow_defaults, translation_defaults=translation_defaults
    )


def acquisition_postprocess_snapshot(workflow, parser_defaults, parser_overrides=None):
    """Freeze local parsing scope at submission; keep it outside engine options."""
    result = deepcopy(workflow)
    if result.get("auto_parse"):
        if not isinstance(parser_defaults, dict) or (
            parser_overrides is not None and not isinstance(parser_overrides, dict)
        ):
            raise ValueError("自动解析设置必须是一组命名参数。")
        result["parse_options"] = deepcopy(
            {**parser_defaults, **(parser_overrides or {})}
        )
    return result


def translate_missing_english(ctx, ids, configuration, context):
    from .title_rules import needs_chinese_title

    if not configuration.get("enabled"):
        if isinstance(configuration, dict):
            configuration.pop("consent", None)
            configuration.pop("consent_grant", None)
        return {"status": "NOT_REQUESTED", "calls": []}
    consent_granted = bool(
        configuration.pop("consent", False)
        if isinstance(configuration, dict)
        else False
    )
    consent_grant = (
        configuration.pop("consent_grant", None)
        if isinstance(configuration, dict)
        else None
    )
    wanted = set(ids)
    pending = [
        r["id"]
        for r in ctx.library.scan()["items"]
        if r["id"] in wanted and needs_chinese_title(r)
    ]
    if not pending:
        return {"status": "COMPLETED", "items": [], "calls": [], "pending": 0}
    context.checkpoint()
    context.progress(
        0, len(pending), stage="仅翻译缺失英文标题", billing_uncertain=True
    )
    from .jobs import TaskCancelled

    try:
        translate_kwargs = {}
        if (
            consent_grant is not None
            and "consent_grant"
            in inspect.signature(ctx.translation.translate).parameters
        ):
            translate_kwargs["consent_grant"] = consent_grant
        report = ctx.translation.translate(
            pending,
            configuration.get("options"),
            consent=consent_granted,
            context=context,
            **translate_kwargs,
        )
    except TaskCancelled:
        raise
    except Exception as exc:
        code = getattr(exc, "code", type(exc).__name__)
        uncertain = code != "missing_api_key"
        context.record("title_translation", "FAILED", code=code)
        context.progress(
            0,
            len(pending),
            stage="标题翻译失败，已入库文献保留",
            billing_uncertain=uncertain,
        )
        return {
            "status": "FAILED",
            "code": code,
            "billing_uncertain": uncertain,
            "calls": None if uncertain else [],
        }
    context.progress(
        len(pending),
        len(pending),
        stage="标题翻译完成",
        billing_uncertain=report.get("billing_uncertain", False),
    )
    return report


class _AcquisitionProgressContext:
    """Keep paper counters separate from per-paper translation/parse counters."""

    def __init__(self, context, total):
        self.context = context
        self.index, self.total = 0, total
        self.phase, self.postprocess_stage = "", ""

    def __getattr__(self, name):
        return getattr(self.context, name)

    def progress(self, index=None, total=None, item=None, stage=None, **details):
        # These are the acquisition service's explicit batch boundary events.
        batch = details.get("task_phase") == "acquisition" or stage in {
            "acquisition_prepared",
            "acquisition",
        }
        if batch:
            if index is not None:
                self.index = index
            if total is not None:
                self.total = total
            self.phase, self.postprocess_stage = "acquisition", ""
            details.update(
                task_phase="acquisition",
                postprocess_stage="",
                postprocess_progress=None,
            )
        else:
            self.phase = details.get("task_phase", self.phase)
            if "postprocess_stage" in details:
                self.postprocess_stage = details["postprocess_stage"]
                details["postprocess_progress"] = None
            if self.phase == "postprocess" and (index is not None or total is not None):
                details["postprocess_progress"] = {
                    "stage": self.postprocess_stage,
                    "index": index or 0,
                    "total": total,
                }
        self.context.progress(self.index, self.total, item=item, stage=stage, **details)


class _PostprocessContext:
    def __init__(self, context):
        self.context = context

    def __getattr__(self, name):
        return getattr(self.context, name)

    def should_skip(self, *_args):
        # A skip queued during acquisition belongs to the next paper,
        # not to a title request or parsing file in this one.
        return False


def acquisition_worker(
    ctx,
    requests,
    options,
    postprocess,
    *,
    checkpoint_path=None,
    refresh=False,
    recovery_scope: str | None = None,
    main_bindings: dict[str, dict] | None = None,
    checkpoint_source: str | Path | None = None,
    checkpoint_source_sha256: str | None = None,
):
    """One application path for initial acquisition and reviewed recovery."""
    from .acquisition import _accepts_kwarg
    from .acquisition_recovery import validate_recovery_scope

    if type(refresh) is not bool:
        raise ValueError("refresh must be boolean")
    from .defaults import ui_acquisition_defaults, validate_browser_profile_policy

    recovery_scope = validate_recovery_scope(recovery_scope)
    if recovery_scope == "inventory_repair":
        raise ValueError(
            "仅重建本地 SI 清单（inventory_repair）仅适用于独立 SI 任务，不能用于绑定正文获取任务。"
        )
    if main_bindings is not None and not isinstance(main_bindings, dict):
        raise ValueError("正文绑定信息（main_bindings）必须是映射字典。")
    if recovery_scope == "si_only":
        if isinstance(options, dict) and not bool(options.get("include_si", True)):
            raise ValueError(
                "仅补取 SI（si_only）必须启用补充材料获取（include_si=True）；当前参数已关闭 SI，已拒绝空操作提交。"
            )
        if refresh:
            raise ValueError(
                "仅补取 SI（si_only）不能与强制刷新（refresh=True）同时使用。"
            )
    if recovery_scope in {"all", "selected_subset"} and main_bindings:
        if isinstance(options, dict) and not bool(options.get("include_si", True)):
            raise ValueError(
                "所选恢复条目包含仅缺 SI 论文，但当前未启用同步获取 SI；请开启 SI 或仅选择正文失败项。"
            )
    requests, options, postprocess = (
        deepcopy(requests),
        deepcopy(options),
        deepcopy(postprocess),
    )
    if not isinstance(options, dict):
        raise ValueError("acquisition options must be an object")

    raw_public_only = options.get("public_only", True)
    raw_browser_enabled = options.get("browser_enabled", False)
    if type(raw_public_only) is not bool:
        raise ValueError("public_only must be boolean")
    if type(raw_browser_enabled) is not bool:
        raise ValueError("browser_enabled must be boolean")
    browser_allowed = bool(raw_browser_enabled and not raw_public_only)
    if browser_allowed:
        raw_browser_opt = options.get("browser")
        raw_browser: dict[str, Any] = (
            raw_browser_opt if isinstance(raw_browser_opt, dict) else {}
        )
        if "profile_name" in raw_browser or "profile_root" in raw_browser:
            target_profile = (
                raw_browser.get("profile_name")
                if "profile_name" in raw_browser
                else ui_acquisition_defaults()["browser"]["profile_name"]
            )
            validate_browser_profile_policy(
                target_profile, profile_root=raw_browser.get("profile_root")
            )
    else:
        options["public_only"] = True
        options["browser_enabled"] = False
        if isinstance(options.get("browser"), dict):
            sanitized_browser = dict(options["browser"])
            sanitized_browser.pop("profile_name", None)
            sanitized_browser.pop("profile_root", None)
            sanitized_browser.pop("cdp_endpoint", None)
            sanitized_browser.pop("executable_path", None)
            options["browser"] = sanitized_browser

    raw_trans_cfg = (
        postprocess.get("title_translation") if isinstance(postprocess, dict) else None
    )
    initial_translation_consent = False
    initial_consent_grant = None
    if isinstance(raw_trans_cfg, dict):
        initial_consent_grant = raw_trans_cfg.pop("consent_grant", None)
        raw_trans_cfg.pop("consent_token", None)
        raw_trans_cfg.pop("consent_nonce", None)
        if "consent" in raw_trans_cfg:
            raw_consent_val = raw_trans_cfg.pop("consent")
            if type(raw_consent_val) is not bool:
                raise ValueError("title_translation.consent must be boolean")
            initial_translation_consent = bool(
                raw_trans_cfg.get("enabled") and raw_consent_val
            )
    consent_lock = threading.Lock()
    consent_consumed = False
    frozen_bindings = deepcopy(main_bindings) if main_bindings is not None else None

    def worker(context):
        from .acquisition import normalize_request
        from .jobs import TaskCancelled
        from .messages import error_record
        from .title_rules import needs_chinese_title

        nonlocal consent_consumed
        with consent_lock:
            if consent_consumed:
                run_translation_consent = False
                run_consent_grant = None
            else:
                consent_consumed = True
                run_translation_consent = initial_translation_consent
                run_consent_grant = initial_consent_grant

        if context is not None:
            context = _AcquisitionProgressContext(context, len(requests))
        reports: dict[str, list[dict]] = {
            "translation": [],
            "organization": [],
            "parsing": [],
        }
        budget, budget_path = None, None
        warnings = []
        partial = False

        def record(row):
            if hasattr(context, "record"):
                context.record(
                    row.get("id", row.get("paper_id", "acquired")),
                    row["status"],
                    **{k: v for k, v in row.items() if k not in {"id", "status"}},
                )

        def update_paths(row, paper_id, *, current=None):
            from aletheia_nexus.content.gate import sha256_file

            if current is None:
                current = ctx.library.get(paper_id)
            if not current:
                return
            row.update(
                pdf=current["pdf_path"],
                sidecar=current["sidecar_path"],
                folder=str(Path(current["pdf_path"]).parent),
            )
            if "pdf_path" in row:
                row["pdf_path"] = current["pdf_path"]
            attachments = {
                (a["sha256"], a["role"]): a for a in current.get("attachments", [])
            }
            supplements = row.get("supplements")
            if isinstance(supplements, dict):
                for attachment in supplements.get("items", []):
                    attached = attachments.get(
                        (attachment.get("sha256"), attachment.get("role"))
                    )
                    if not attached:
                        continue
                    attachment.setdefault(
                        "original_retrieval_path", attachment.get("path")
                    )
                    attachment["path"] = attached["path"]
                    attachment["current_path"] = attached["path"]
                    # A rename publishes a copy of the receipt alongside the
                    # new SI file. Keep the acquisition path as history, but
                    # expose the current record to callers and disk checks.
                    prior = attachment.get("source_record")
                    relocated = attached.get("source")
                    if (
                        isinstance(prior, str)
                        and prior
                        and isinstance(relocated, str)
                        and relocated != prior
                    ):
                        try:
                            old_record = ctx.library.path(prior, existing=True)
                            new_record = ctx.library.path(relocated, existing=True)
                            if sha256_file(old_record) == sha256_file(new_record):
                                attachment.setdefault("original_source_record", prior)
                                attachment["source_record"] = str(new_record)
                        except (OSError, ValueError):
                            # Preserve conflicting evidence for the post-rename audit.
                            continue
                new_pdf_path = Path(current["pdf_path"])
                new_si_dir = new_pdf_path.parent / "SI"
                if current.get("attachments") or new_si_dir.is_dir():
                    supplements["si_directory"] = str(new_si_dir)
                old_inv_raw = supplements.get("inventory_path")
                if isinstance(old_inv_raw, str) and old_inv_raw.strip():
                    old_inv = Path(old_inv_raw)
                    new_inv = (
                        new_si_dir / "json" / f"{new_pdf_path.stem}.si-inventory.json"
                    )
                    supplements.setdefault("original_inventory_path", old_inv_raw)
                    if new_inv.is_file():
                        supplements["inventory_path"] = str(new_inv)
                        supplements["current_inventory_path"] = str(new_inv)
                    elif old_inv.is_file():
                        supplements["current_inventory_path"] = str(old_inv)
                inv_dict = supplements.get("inventory")
                if isinstance(inv_dict, dict) and isinstance(
                    inv_dict.get("entries"), list
                ):
                    for inv_entry in inv_dict["entries"]:
                        if not isinstance(inv_entry, dict):
                            continue
                        delivery = inv_entry.get("delivery")
                        if not isinstance(delivery, dict):
                            continue
                        attached = attachments.get(
                            (delivery.get("sha256"), inv_entry.get("role"))
                        )
                        if attached:
                            delivery.setdefault("original_path", delivery.get("path"))
                            delivery["current_path"] = attached["path"]

        def process_item(row, *, item_context=None):
            nonlocal budget, budget_path, partial
            active_context = item_context or context
            active_post_context = (
                _PostprocessContext(active_context)
                if active_context is not None
                else None
            )
            if row.get("status") != "VERIFIED":
                return row
            target_pdf = row.get("pdf_path", row.get("pdf"))
            finder = getattr(ctx.library, "find_by_pdf_path", None)
            if callable(finder) and target_pdf:
                paper = finder(target_pdf)
            else:
                paper = next(
                    (
                        p
                        for p in ctx.library.scan()["items"]
                        if p["pdf_path"] == target_pdf
                    ),
                    None,
                )
            row["postprocess"] = details = {"status": "RUNNING"}
            # A later paid/local failure cannot hide the delivered main.
            record(row)
            if paper is None:
                partial = True
                details.update(
                    status="FAILED",
                    message="正文已保存，但文库尚未能定位其稳定身份；请刷新文库核对。",
                )
                return row
            paper_id = paper["id"]
            row["paper_id"] = paper_id
            if hasattr(active_context, "checkpoint"):
                active_context.checkpoint()
            active_context.progress(
                stage="逐篇整理已入库论文",
                task_phase="postprocess",
                item=row,
                postprocess_stage="",
            )

            def step(name, operation):
                nonlocal partial
                active_context.progress(postprocess_stage=name)
                try:
                    result = operation()
                except TaskCancelled:
                    record(row)
                    raise
                except Exception as exc:
                    result = {"status": "FAILED", "error": error_record(exc)}
                details[name] = result
                if name in reports:
                    reports[name].append(result)
                if result.get("status") not in {"COMPLETED", "NOT_REQUESTED"}:
                    partial = True
                return result

            def translate():
                nonlocal budget, budget_path
                configuration = postprocess.get("title_translation", {})
                if not configuration.get("enabled"):
                    return {"status": "NOT_REQUESTED", "calls": []}
                if not needs_chinese_title(paper):
                    return {"status": "COMPLETED", "items": [], "calls": []}
                if budget is None:
                    budget_kwargs = {}
                    if (
                        run_consent_grant is not None
                        and "consent_grant"
                        in inspect.signature(ctx.translation.create_budget).parameters
                    ):
                        budget_kwargs["consent_grant"] = run_consent_grant
                    budget, budget_path = ctx.translation.create_budget(
                        configuration.get("options"),
                        context=active_post_context,
                        **budget_kwargs,
                    )
                return ctx.translation.translate(
                    [paper_id],
                    configuration.get("options"),
                    consent=run_translation_consent,
                    context=active_post_context,
                    budget=budget,
                )

            step("translation", translate)
            template = postprocess.get("template")
            preserve = {
                str(entry).strip()
                for entry in postprocess.get("preserve_existing_names_for", ())
                if entry is not None and str(entry).strip()
            }
            request = row.get("request") or {}
            preserve_candidates = set()
            if request:
                req_model = normalize_request(request)
                preserve_candidates.add(req_model.key)
                preserve_candidates.add(req_model.batch_key)
                if req_model.doi:
                    preserve_candidates.add(req_model.doi)
                    preserve_candidates.add(req_model.doi.casefold())
            if row.get("id"):
                preserve_candidates.add(str(row["id"]).strip())
            if paper.get("doi"):
                preserve_candidates.add(str(paper["doi"]).strip())
                preserve_candidates.add(str(paper["doi"]).strip().casefold())
            for raw_path in (
                row.get("pdf_path"),
                row.get("pdf"),
                paper.get("pdf_path"),
            ):
                if raw_path:
                    preserve_candidates.add(str(raw_path))
                    try:
                        preserve_candidates.add(str(Path(raw_path).resolve()))
                    except OSError:
                        pass
            if paper_id:
                preserve_candidates.add(str(paper_id))
            skip_rename_for_si_only = recovery_scope == "si_only" or bool(
                frozen_bindings and (preserve_candidates & set(frozen_bindings.keys()))
            )
            pre_rename_basis: str | None = (
                paper.get("identity_basis")
                if isinstance(paper, dict)
                and isinstance(paper.get("identity_basis"), str)
                and paper.get("identity_basis")
                else None
            )
            if (
                pre_rename_basis is None
                and isinstance(row.get("pdf"), str)
                and row.get("pdf")
            ):
                try:
                    from aletheia_nexus.content.gate import (
                        validate_parser_input as _pre_validate_parser_input,
                    )

                    pre_checked = _pre_validate_parser_input(
                        row["pdf"], sidecar_path=row.get("sidecar")
                    )
                    if (
                        isinstance(pre_checked.identity_basis, str)
                        and pre_checked.identity_basis
                    ):
                        pre_rename_basis = pre_checked.identity_basis
                except (OSError, ValueError):
                    pre_rename_basis = None
            current_paper = paper
            if (
                not skip_rename_for_si_only
                and template
                and not request.get("filename")
                and not (preserve & preserve_candidates)
            ):

                def rename():
                    active_context.checkpoint()
                    active_context.progress(stage="自动命名当前正文与关联SI")
                    preview = ctx.library.preview_rename(
                        [paper_id], template, missing_translation="fallback"
                    )
                    result = ctx.library.execute_rename(preview)
                    if preview["skipped"] and result.get("status") == "COMPLETED":
                        result = {**result, "status": "PARTIAL"}
                    return result

                org_result = step("organization", rename)
                new_pdf = next(
                    (
                        item.get("new_path")
                        for item in org_result.get("preview", {}).get("items", [])
                        if item.get("id") == paper_id and item.get("status") == "READY"
                    ),
                    None,
                )
                if callable(finder) and new_pdf:
                    current_paper = finder(new_pdf) or ctx.library.get(paper_id)
                elif callable(finder) and (target_pdf or paper.get("pdf_path")):
                    current_paper = finder(
                        target_pdf or paper.get("pdf_path")
                    ) or ctx.library.get(paper_id)
                else:
                    current_paper = ctx.library.get(paper_id)
            update_paths(row, paper_id, current=current_paper)
            org_details = details.get("organization")
            if (
                isinstance(org_details, dict)
                and org_details.get("status") in {"COMPLETED", "PARTIAL"}
                and (
                    getattr(ctx.library, "root", None) is not None
                    or isinstance(org_details.get("moves"), list)
                )
            ):
                from aletheia_nexus.content.gate import validate_parser_input
                from aletheia_nexus.services.supplement_evidence import (
                    clear_delivery_summary,
                    verified_delivery_fields,
                    verify_bound_supplements,
                )

                expected_basis = pre_rename_basis or "acquisition_verified"
                post_rename_source = None
                post_rename_ok = True
                try:
                    post_rename_source = validate_parser_input(
                        row["pdf"], sidecar_path=row.get("sidecar")
                    )
                    if (
                        post_rename_source.document_role != "ARTICLE"
                        or post_rename_source.identity_basis != expected_basis
                    ):
                        post_rename_ok = False
                    elif (
                        isinstance(row.get("pdf_sha256"), str)
                        and row["pdf_sha256"]
                        and post_rename_source.pdf_sha256 != row["pdf_sha256"]
                    ):
                        post_rename_ok = False
                    else:
                        lib_cur = ctx.library.get(paper_id)
                        if not isinstance(lib_cur, dict) or (
                            Path(lib_cur["pdf_path"]).resolve()
                            != post_rename_source.pdf_path.resolve()
                            or lib_cur.get("pdf_sha256")
                            != post_rename_source.pdf_sha256
                        ):
                            post_rename_ok = False
                except (OSError, ValueError):
                    post_rename_ok = False
                if not post_rename_ok or post_rename_source is None:
                    partial = True
                    row["status"] = "NEEDS_REVIEW"
                    row["main_status"] = "NEEDS_REVIEW"
                    row["needs_review"] = True
                    row["reason_code"] = "post_rename_evidence_mismatch"
                    row["reason"] = (
                        "自动更名或移动后，正文 PDF、来源记录或文库索引核验不一致，需要人工核对。"
                    )
                    details["organization"] = {
                        **details["organization"],
                        "status": "FAILED",
                    }
                    post_rename_source = None

                if (
                    post_rename_source is not None
                    and options.get("include_si")
                    and isinstance(row.get("supplements"), dict)
                ):
                    supp_after = row["supplements"]
                    has_si_after = (
                        "inventory_path" in supp_after
                        or "inventory_persisted" in supp_after
                        or any(
                            isinstance(it, dict)
                            and isinstance(it.get("source_record"), str)
                            and bool(it.get("source_record"))
                            for it in (supp_after.get("items") or ())
                        )
                    )
                    if has_si_after:
                        post_si_ev = verify_bound_supplements(
                            post_rename_source,
                            supp_after,
                            library=ctx.library,
                            root=getattr(ctx.library, "root", None)
                            or post_rename_source.pdf_path.parent,
                            include_si=True,
                        )
                        clear_delivery_summary(supp_after)
                        supp_after.update(
                            verified_delivery_fields(post_si_ev, supp_after)
                        )
                        if post_si_ev["category"] != "COMPLETE" and (
                            row.get("si_status") in {"COMPLETED", "SI_NOT_FOUND"}
                            or post_si_ev["category"] == "NEEDS_REVIEW"
                        ):
                            partial = True
                            if post_si_ev["category"] == "NEEDS_REVIEW":
                                row["status"] = "NEEDS_REVIEW"
                                row["main_status"] = "VERIFIED"
                                row["si_status"] = "NEEDS_REVIEW"
                                row["needs_review"] = True
                                if post_si_ev.get("evidence_issue") is not None:
                                    row["evidence_issue"] = post_si_ev.get(
                                        "evidence_issue"
                                    )
                                row["reason_code"] = (
                                    post_si_ev.get("reason_code")
                                    or "si_evidence_needs_review"
                                )
                                row["reason"] = (
                                    post_si_ev.get("reason")
                                    or "更名移动后 SI 证据或清单不一致，请人工核对。"
                                )
                                supp_after["status"] = "NEEDS_REVIEW"
                                supp_after["needs_review"] = True
                                supp_after["resolved_items"] = (
                                    post_si_ev.get("resolved_items") or []
                                )
                                details["organization"] = {
                                    **details["organization"],
                                    "status": "FAILED",
                                    "post_rename_verification": post_si_ev,
                                }
                            else:
                                new_si = str(post_si_ev.get("si_status") or "")
                                if new_si in {"COMPLETED", "SI_NOT_FOUND", ""}:
                                    new_si = (
                                        "PARTIAL"
                                        if row.get("si_status") == "COMPLETED"
                                        else "FAILED"
                                    )
                                row["si_status"] = new_si
                                row["needs_review"] = True
                                if post_si_ev.get("evidence_issue") is not None:
                                    row["evidence_issue"] = post_si_ev.get(
                                        "evidence_issue"
                                    )
                                supp_after["status"] = new_si
                                supp_after["needs_review"] = True
                                supp_after["resolved_items"] = (
                                    post_si_ev.get("resolved_items") or []
                                )
                                details["organization"] = {
                                    **details["organization"],
                                    "status": "PARTIAL",
                                    "post_rename_verification": post_si_ev,
                                }
            record(row)  # Persist new locators before parsing or cancellation.
            collection = postprocess.get("collection")
            if collection:

                def collect():
                    old = ctx.library.collections().get(collection, [])
                    ctx.library.save_collection(
                        collection, list(dict.fromkeys([*old, paper_id]))
                    )
                    return {"status": "COMPLETED"}

                step("collection", collect)
            if postprocess.get("auto_parse"):

                def parse():
                    active_context.checkpoint()
                    parse_options = deepcopy(postprocess.get("parse_options"))
                    if parse_options is None:
                        warning = "历史任务未记录解析配置；本次仅使用内置解析默认，不读取运行中的全局设置。"
                        if warning not in warnings:
                            warnings.append(warning)
                    return ctx.research.parse(
                        [paper_id],
                        options=parse_options,
                        context=active_post_context,
                        include_si=options["include_si"],
                    )

                step("parsing", parse)
            details["status"] = (
                "PARTIAL"
                if any(
                    isinstance(v, dict)
                    and v.get("status") not in {"COMPLETED", "NOT_REQUESTED"}
                    for v in details.values()
                )
                else "COMPLETED"
            )
            return row

        def on_item(value, *, context=None):
            nonlocal partial
            row = deepcopy(value)
            try:
                return process_item(row, item_context=context)
            except TaskCancelled:
                record(row)
                raise
            except Exception as exc:
                partial = True
                row["postprocess"] = {
                    "status": "FAILED",
                    "error": error_record(exc),
                }
                record(row)
                return row

        run_kwargs: dict[str, object] = {}
        if recovery_scope is not None or _accepts_kwarg(
            ctx.acquisition.run, "recovery_scope"
        ):
            run_kwargs["recovery_scope"] = recovery_scope
        if frozen_bindings is not None or _accepts_kwarg(
            ctx.acquisition.run, "main_bindings"
        ):
            run_kwargs["main_bindings"] = frozen_bindings
        if checkpoint_source is not None and _accepts_kwarg(
            ctx.acquisition.run, "checkpoint_source"
        ):
            run_kwargs["checkpoint_source"] = checkpoint_source
        if checkpoint_source_sha256 is not None and _accepts_kwarg(
            ctx.acquisition.run, "checkpoint_source_sha256"
        ):
            run_kwargs["checkpoint_source_sha256"] = checkpoint_source_sha256
        report = ctx.acquisition.run(
            requests,
            options,
            context=context,
            checkpoint_path=checkpoint_path,
            on_item=on_item,
            refresh=refresh,
            **run_kwargs,
        )
        for name, values in reports.items():
            if not values:
                if name == "translation":
                    report[name] = {"status": "NOT_REQUESTED", "calls": []}
                continue
            if len(values) == 1:
                report[name] = values[0]
            else:
                report[name] = {
                    "status": "COMPLETED"
                    if all(
                        v.get("status") in {"COMPLETED", "NOT_REQUESTED"}
                        for v in values
                    )
                    else "PARTIAL",
                    "items": [item for v in values for item in v.get("items", [])],
                    "runs": values,
                }
        if budget is not None:
            from aletheia_nexus.processing.provider import accounted_cost

            report["translation"].update(
                calls=deepcopy(budget.calls),
                accounted_cost=sum(accounted_cost(c) or 0 for c in budget.calls),
                billing_uncertain=any(
                    c.get("estimated_cost") is None for c in budget.calls
                ),
                budget_receipt=str(budget_path),
            )
        if warnings:
            report.setdefault("warnings", []).extend(warnings)
        if partial and report.get("status") == "COMPLETED":
            report["status"] = "PARTIAL"
        report.setdefault("browser_allowed", browser_allowed)
        if not browser_allowed:
            report.setdefault("browser_profile", None)
        else:
            raw_browser_out_val = options.get("browser")
            raw_browser_out: dict[str, Any] = (
                raw_browser_out_val if isinstance(raw_browser_out_val, dict) else {}
            )
            report.setdefault(
                "browser_profile",
                raw_browser_out.get("profile_name")
                or ui_acquisition_defaults()["browser"]["profile_name"],
            )
        if report.get("needs_review"):
            review_stage = "需要重新核对；未自动重新下载正文"
            report.setdefault("stage", review_stage)
            if context is not None and hasattr(context, "progress"):
                context.progress(
                    len(requests),
                    len(requests),
                    stage=review_stage,
                )
        elif report.get("persistence_incomplete"):
            persist_stage = (
                "已保存 SI 附件，但批次清单持久化未完成；恢复权限后可重建清单"
            )
            report.setdefault("stage", persist_stage)
            if context is not None and hasattr(context, "progress"):
                context.progress(
                    len(requests),
                    len(requests),
                    stage=persist_stage,
                )
        return report

    return worker


class _ImportPostprocessContext:
    """A 'skip next file' request must never become a paid title-batch skip."""

    def __init__(self, context):
        self.context = context

    def __getattr__(self, name):
        return getattr(self.context, name)

    def should_skip(self, *_):
        if self.context.should_skip():
            self.context.progress(
                import_skip_notice="导入文件阶段已结束，跳过文件请求未影响后续标题处理或已登记文件。"
            )
        return False


def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return True
    return bool(
        getattr(path.lstat(), "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _cleanup_staged_uploads(ctx, paths) -> None:
    workspace = getattr(ctx, "workspace", None)
    if workspace is None:
        storage = getattr(ctx, "storage", None)
        workspace = getattr(getattr(storage, "paths", None), "workspace", None)
    if not workspace:
        return
    ws_path = Path(workspace)
    uploads_dir = ws_path / "uploads"
    try:
        for part in (uploads_dir, ws_path):
            if _is_reparse_point(part):
                return
        if not uploads_dir.is_dir():
            return
        uploads_root = uploads_dir.resolve(strict=True)
        ws_root = ws_path.resolve(strict=True)
    except OSError:
        return
    if not uploads_root.is_relative_to(ws_root) or not uploads_root.is_dir():
        return

    for incoming in paths:
        candidate = Path(incoming)
        unsafe = False
        for part in (candidate, *candidate.parents):
            try:
                if _is_reparse_point(part):
                    unsafe = True
                    break
            except FileNotFoundError:
                if part.is_symlink():
                    unsafe = True
                    break
            except OSError:
                unsafe = True
                break
            if part == uploads_dir or part == uploads_root:
                break
        if unsafe:
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if (
            resolved == uploads_root
            or not resolved.is_relative_to(uploads_root)
            or resolved.parent == uploads_root
            or not resolved.parent.is_relative_to(uploads_root)
        ):
            continue
        try:
            if resolved.is_file():
                resolved.unlink(missing_ok=True)
        except OSError:
            pass
        parent = resolved.parent
        while parent != uploads_root and parent.is_relative_to(uploads_root):
            try:
                if _is_reparse_point(parent):
                    break
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def import_papers_worker(
    ctx, paths, *, title=None, folder="", tags=(), translation=None
):
    paths, tags, translation = (
        tuple(paths),
        tuple(tags),
        deepcopy(translation or {}),
    )

    def worker(context):
        rows: list[dict] = []
        try:
            for index, incoming in enumerate(paths):
                context.checkpoint()
                context.progress(
                    index,
                    len(paths),
                    item=str(incoming),
                    stage="导入文件",
                    import_phase="files",
                )
                if context.should_skip(str(incoming)):
                    rows.append(
                        {
                            "path": str(incoming),
                            "status": "SKIPPED",
                            "reason": "按用户请求在文件边界跳过，原始文件未改变。",
                        }
                    )
                    context.record(
                        str(incoming), "SKIPPED", reason="按用户请求跳过下一份文件"
                    )
                    continue
                try:
                    row = ctx.library.import_pdf(
                        incoming, title=title or None, folder=folder, tags=tags
                    )
                    rows.append(
                        {"path": str(incoming), "status": "REGISTERED", "paper": row}
                    )
                    context.record(str(incoming), "REGISTERED", path=row["pdf_path"])
                except Exception as exc:
                    failure = {"error": str(exc)[:500]}
                    if code := import_failure_code(exc):
                        failure["error_code"] = code
                    rows.append({"path": str(incoming), "status": "FAILED", **failure})
                    context.record(str(incoming), "FAILED", **failure)
            unused_skip = context.should_skip()
            context.progress(
                len(paths),
                len(paths),
                stage="导入后处理",
                import_phase="postprocess",
                import_skip_notice="已无待导入文件，跳过请求未撤销已登记文件。"
                if unused_skip
                else None,
            )
            imported = [
                row["paper"]["id"] for row in rows if row["status"] == "REGISTERED"
            ]
            translated = translate_missing_english(
                ctx, imported, translation, _ImportPostprocessContext(context)
            )
            if rows and all(row["status"] == "FAILED" for row in rows):
                status = "FAILED"
            elif len(imported) == len(rows) and translated["status"] in {
                "COMPLETED",
                "NOT_REQUESTED",
            }:
                status = "COMPLETED"
            else:
                status = "PARTIAL"
            return {"items": rows, "translation": translated, "status": status}
        finally:
            _cleanup_staged_uploads(ctx, paths)

    return worker


def import_attachment_worker(ctx, parent_id, path, *, role="SUPPLEMENT", title=None):
    def worker(context):
        context.checkpoint()
        context.progress(0, 1, item=str(path), stage="导入文件", import_phase="files")
        if context.should_skip(str(path)):
            context.record(str(path), "SKIPPED", reason="按用户请求跳过下一份文件")
            return {
                "status": "PARTIAL",
                "items": [
                    {
                        "path": str(path),
                        "status": "SKIPPED",
                        "document_role": role,
                        "paper_id": parent_id,
                    }
                ],
            }
        attachment = ctx.library.import_attachment(
            parent_id, path, role=role, title=title
        )
        context.record(
            str(path), "REGISTERED", path=attachment["path"], paper_id=parent_id
        )
        unused_skip = context.should_skip()
        context.progress(
            1,
            1,
            stage="附件登记完成",
            import_phase="postprocess",
            import_skip_notice="已无待导入文件，跳过请求未撤销已登记附件。"
            if unused_skip
            else None,
        )
        return {
            "status": "COMPLETED",
            "items": [
                {
                    "path": attachment["path"],
                    "original_path": str(path),
                    "status": "REGISTERED",
                    "document_role": role,
                    "paper_id": parent_id,
                    "attachment": attachment,
                }
            ],
        }

    return worker


class AcquisitionPostprocessor:
    """Service-layer wrapper for incremental acquisition postprocessing."""

    def __init__(self, ctx):
        self.ctx = ctx

    def translate_missing_english(self, ids, configuration, context):
        return translate_missing_english(self.ctx, ids, configuration, context)

    def worker(
        self,
        requests,
        options,
        postprocess,
        *,
        checkpoint_path=None,
        refresh=False,
        recovery_scope: str | None = None,
        main_bindings: dict[str, dict] | None = None,
        checkpoint_source: str | Path | None = None,
        checkpoint_source_sha256: str | None = None,
    ):
        return acquisition_worker(
            self.ctx,
            requests,
            options,
            postprocess,
            checkpoint_path=checkpoint_path,
            refresh=refresh,
            recovery_scope=recovery_scope,
            main_bindings=main_bindings,
            checkpoint_source=checkpoint_source,
            checkpoint_source_sha256=checkpoint_source_sha256,
        )


def reacquire_supplements_for_papers(
    ctx,
    paper_ids,
    *,
    include_peer_review: bool = False,
    browser_profile: str | None = None,
    public_only: bool | None = None,
    browser_enabled: bool | None = None,
    max_files: int = 20,
    max_bytes: int = 100 * 1024 * 1024,
    timeout: float | None = None,
    interaction_timeout: float = 0,
    auto_resume_interaction: bool = True,
    allow_fake_ip: bool | None = None,
    context=None,
) -> dict:
    """Re-acquire SI for already-imported library papers into their shared SI/ folder."""
    from contextlib import AbstractContextManager, nullcontext

    from aletheia_nexus.acquire.access.browser import (
        BrowserSession,
        browser_profile_dir,
    )
    from aletheia_nexus.acquire.access.browser import (
        _validate_config as _validate_browser_config,
    )
    from aletheia_nexus.acquire.access.models import BrowserAccessConfig
    from aletheia_nexus.content.gate import validate_parser_input

    from . import supplements
    from .acquisition import _call_checkpoint, _PumpBoundContext
    from .defaults import ui_acquisition_defaults, validate_browser_profile_policy
    from .jobs import TaskCancelled
    from .si_progress import BOUND_SI_STAGE

    if type(include_peer_review) is not bool:
        raise ValueError("include_peer_review must be boolean")
    if public_only is not None and type(public_only) is not bool:
        raise ValueError("public_only must be boolean")
    if browser_enabled is not None and type(browser_enabled) is not bool:
        raise ValueError("browser_enabled must be boolean")
    if type(auto_resume_interaction) is not bool:
        raise ValueError("auto_resume_interaction must be boolean")
    if allow_fake_ip is not None and type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")
    if type(max_files) is not int or not 1 <= max_files <= 100:
        raise ValueError("SI file limit must be 1..100")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError(
            "补充材料（SI）获取超时时间（timeout）必须为大于零的有限数值。"
        )
    if (
        isinstance(interaction_timeout, bool)
        or not isinstance(interaction_timeout, (int, float))
        or not math.isfinite(interaction_timeout)
        or interaction_timeout < 0
    ):
        raise ValueError("SI interaction timeout must be non-negative or None")
    if browser_profile is not None:
        if not isinstance(browser_profile, str) or not browser_profile.strip():
            raise ValueError("浏览器会话名称必须为非空字符串或 None。")
        browser_profile_dir(BrowserAccessConfig(profile_name=browser_profile.strip()))
    if isinstance(paper_ids, (str, bytes)) or not isinstance(
        paper_ids, (list, tuple, set)
    ):
        raise ValueError("论文编号列表必须为非空字符串序列。")
    raw_ids = list(paper_ids)
    if not raw_ids or any(
        not isinstance(pid, str) or not pid.strip() for pid in raw_ids
    ):
        raise ValueError("select at least one paper")
    prepared = list(dict.fromkeys(pid.strip() for pid in raw_ids))

    settings_store = getattr(ctx, "settings", None)
    has_settings = settings_store is not None and hasattr(settings_store, "get")
    settings_acq = (
        settings_store.get("acquisition")
        if settings_store is not None and hasattr(settings_store, "get")
        else None
    )
    if settings_acq is None:
        acq_obj = getattr(ctx, "acquisition", None)
        acq_defaults = getattr(acq_obj, "defaults", None)
        if isinstance(acq_defaults, dict):
            settings_acq = acq_defaults

    eff_public_only = (
        public_only
        if public_only is not None
        else (
            bool(settings_acq.get("public_only", False))
            if isinstance(settings_acq, dict)
            else (True if has_settings else False)
        )
    )
    eff_browser_enabled = (
        browser_enabled
        if browser_enabled is not None
        else (
            bool(settings_acq.get("browser_enabled", False))
            if isinstance(settings_acq, dict)
            else (browser_profile is not None and not has_settings)
        )
    )
    use_browser = bool(eff_browser_enabled and not eff_public_only)

    browser_config = None
    session_cm: AbstractContextManager[Any]
    if use_browser:
        valid_fields = {f.name for f in fields(BrowserAccessConfig)}
        defaults_browser: dict = dict(ui_acquisition_defaults()["browser"])
        raw_browser_val = (
            settings_acq.get("browser") if isinstance(settings_acq, dict) else None
        )
        raw_browser: dict = raw_browser_val if isinstance(raw_browser_val, dict) else {}
        browser_opts = {
            k: v
            for k, v in {**defaults_browser, **raw_browser}.items()
            if k in valid_fields
        }
        if browser_profile is not None:
            browser_opts["profile_name"] = browser_profile.strip()
        browser_opts["interaction_timeout"] = (
            float(interaction_timeout) if interaction_timeout else 180.0
        )
        browser_config = BrowserAccessConfig(**browser_opts)
        _validate_browser_config(browser_config)
        validate_browser_profile_policy(browser_config)
        session_cm = BrowserSession(browser_config)
    else:
        session_cm = nullcontext(None)

    effective_allow_fake_ip = (
        allow_fake_ip
        if allow_fake_ip is not None
        else (
            bool(settings_acq.get("allow_fake_ip", False))
            if isinstance(settings_acq, dict)
            else False
        )
    )
    effective_timeout = (
        float(timeout)
        if timeout is not None
        else (
            float(settings_acq["timeout"])
            if isinstance(settings_acq, dict)
            and settings_acq.get("timeout") is not None
            else 30.0
        )
    )
    total = len(prepared)
    items = []
    with session_cm as session:
        session_pump = (
            getattr(session, "pump_events", None) if session is not None else None
        )
        pumped_context = (
            _PumpBoundContext(context, session_pump)
            if context is not None and callable(session_pump)
            else context
        )
        if context is not None:
            _call_checkpoint(context, session_pump)
            context.progress(0, total, stage=BOUND_SI_STAGE)
        for index, paper_id in enumerate(prepared, 1):
            if context is not None:
                _call_checkpoint(context, session_pump)
            paper = ctx.library.get(paper_id)
            if paper is None:
                if context is not None:
                    context.progress(
                        index - 1,
                        total,
                        stage=BOUND_SI_STAGE,
                        current={"paper_id": paper_id},
                    )
                row = {
                    "paper_id": paper_id,
                    "status": "FAILED",
                    "reason": "paper_not_found",
                    "error": "paper_not_found",
                    "items": [],
                    "main_status_unchanged": True,
                }
                if context is not None:
                    context.record(paper_id, "FAILED", result=row)
                    context.progress(index, total, stage=BOUND_SI_STAGE, item=row)
                items.append(row)
                continue

            try:
                main = validate_parser_input(
                    paper["pdf_path"], sidecar_path=paper.get("sidecar_path")
                )
            except TaskCancelled:
                raise
            except Exception as exc:
                if context is not None:
                    context.progress(
                        index - 1,
                        total,
                        stage=BOUND_SI_STAGE,
                        current={
                            "paper_id": paper_id,
                            "doi": paper.get("doi"),
                            "title": paper.get("title"),
                        },
                    )
                row = {
                    "paper_id": paper_id,
                    "doi": paper.get("doi"),
                    "title": paper.get("title"),
                    "status": "FAILED",
                    "reason": str(exc)
                    if isinstance(exc, ValueError)
                    else type(exc).__name__,
                    "error": type(exc).__name__,
                    "items": [],
                    "main_status_unchanged": True,
                }
                if context is not None:
                    context.record(
                        paper_id,
                        "FAILED",
                        result=row,
                        doi=paper.get("doi"),
                        title=paper.get("title"),
                    )
                    context.progress(index, total, stage=BOUND_SI_STAGE, item=row)
                items.append(row)
                continue

            paper_title = main.title or paper.get("title")
            if not main.doi:
                if context is not None:
                    context.progress(
                        index - 1,
                        total,
                        stage=BOUND_SI_STAGE,
                        current={
                            "paper_id": paper_id,
                            "doi": None,
                            "title": paper_title,
                        },
                    )
                row = {
                    "paper_id": paper_id,
                    "doi": None,
                    "title": paper_title,
                    "pdf_path": str(main.pdf_path),
                    "status": "SKIPPED",
                    "reason": "missing_doi",
                    "items": [],
                    "main_status_unchanged": True,
                }
                if context is not None:
                    context.record(
                        paper_id,
                        "SKIPPED",
                        result=row,
                        doi=None,
                        title=paper_title,
                    )
                    context.progress(index, total, stage=BOUND_SI_STAGE, item=row)
                items.append(row)
                continue

            if context is not None:
                context.progress(
                    index - 1,
                    total,
                    stage=BOUND_SI_STAGE,
                    current={
                        "paper_id": paper_id,
                        "doi": main.doi,
                        "title": paper_title,
                    },
                )
                if hasattr(context, "should_skip") and context.should_skip(paper_id):
                    row = {
                        "paper_id": paper_id,
                        "doi": main.doi,
                        "title": paper_title,
                        "pdf_path": str(main.pdf_path),
                        "status": "SKIPPED",
                        "reason": "user_skipped_before_dispatch",
                        "items": [],
                        "main_status_unchanged": True,
                    }
                    context.record(
                        paper_id,
                        "SKIPPED",
                        result=row,
                        doi=main.doi,
                        title=paper_title,
                    )
                    context.progress(index, total, stage=BOUND_SI_STAGE, item=row)
                    items.append(row)
                    continue

            try:
                si = supplements.acquire_supplements(
                    main.pdf_path,
                    library=ctx.library,
                    include_peer_review=include_peer_review,
                    browser_session=session,
                    max_files=max_files,
                    max_bytes=max_bytes,
                    timeout=effective_timeout,
                    context=pumped_context,
                    auto_resume_interaction=auto_resume_interaction,
                    interaction_timeout=interaction_timeout,
                    **({"allow_fake_ip": True} if effective_allow_fake_ip else {}),
                )
            except TaskCancelled as exc:
                if context is not None:
                    persisted_flag = getattr(exc, "inventory_persisted", None)
                    persistence_error = getattr(exc, "si_persistence_error", None)
                    exc_inventory = getattr(exc, "inventory", None)
                    if persisted_flag is False or persistence_error is not None:
                        err_entry = (
                            dict(persistence_error)
                            if isinstance(persistence_error, dict)
                            else {
                                "status": "SI_INVENTORY_WRITE_FAILED",
                                "error": "OSError",
                            }
                        )
                        context.record(
                            paper_id,
                            "CANCELLED",
                            doi=main.doi,
                            title=paper_title,
                            pdf_path=str(main.pdf_path),
                            inventory_path=None,
                            inventory_persisted=False,
                            inventory_error=err_entry,
                            inventory=exc_inventory
                            if isinstance(exc_inventory, dict)
                            else None,
                            errors=[err_entry],
                            diagnostics=[dict(err_entry)],
                            main_status_unchanged=True,
                        )
                    else:
                        inv_path = (
                            main.pdf_path.parent
                            / "SI"
                            / "json"
                            / f"{main.pdf_path.stem}.si-inventory.json"
                        )
                        inv_data = None
                        if inv_path.is_file() and not (
                            inv_path.is_symlink()
                            or (
                                hasattr(inv_path, "is_junction")
                                and inv_path.is_junction()
                            )
                        ):
                            try:
                                inv_data = json.loads(inv_path.read_text("utf-8"))
                            except (OSError, UnicodeError, json.JSONDecodeError):
                                inv_data = None
                        if inv_data is None and isinstance(exc_inventory, dict):
                            inv_data = exc_inventory
                        context.record(
                            paper_id,
                            "CANCELLED",
                            doi=main.doi,
                            title=paper_title,
                            pdf_path=str(main.pdf_path),
                            inventory_path=str(inv_path)
                            if inv_data is not None and inv_path.is_file()
                            else None,
                            inventory_persisted=inv_data is not None
                            and inv_path.is_file(),
                            inventory=inv_data,
                            main_status_unchanged=True,
                        )
                raise
            except Exception as exc:
                si = {
                    "status": "FAILED",
                    "items": [],
                    "errors": [{"status": "FAILED", "error": type(exc).__name__}],
                    "main_status_unchanged": True,
                }

            row = {
                **si,
                "paper_id": paper_id,
                "doi": main.doi,
                "title": paper_title,
                "pdf_path": str(main.pdf_path),
                "main_status_unchanged": True,
                "browser_used": use_browser,
                "browser_profile": browser_config.profile_name
                if use_browser and browser_config is not None
                else None,
            }
            if context is not None:
                context.record(
                    paper_id,
                    si["status"],
                    result=si,
                    doi=main.doi,
                    title=paper_title,
                )
                context.progress(index, total, stage=BOUND_SI_STAGE, item=row)
            items.append(row)

    from aletheia_nexus.services.supplement_evidence import (
        clear_delivery_summary,
        verified_delivery_fields,
        verify_bound_supplements,
        with_delivery_summary,
    )

    for row in items:
        clear_delivery_summary(row)
        orig_row_status = row.get("status")
        if orig_row_status not in {
            "COMPLETED",
            "SI_NOT_FOUND",
            "PARTIAL",
            "PERSISTENCE_INCOMPLETE",
        }:
            continue
        raw_pid = row.get("paper_id")
        if not isinstance(raw_pid, str) or not raw_pid:
            continue
        paper_cur = ctx.library.get(raw_pid)
        if not isinstance(paper_cur, dict):
            row["status"] = "NEEDS_REVIEW"
            row["needs_review"] = True
            row["reason"] = "批次结束核验发现关联正文在文库中缺失，需要人工核对。"
            if context is not None:
                context.record(
                    raw_pid,
                    row["status"],
                    result=row,
                    doi=row.get("doi"),
                    title=row.get("title"),
                )
            continue
        main_valid_cur = True
        main_cur = None
        try:
            main_cur = validate_parser_input(
                paper_cur["pdf_path"],
                requested_doi=row.get("doi"),
                sidecar_path=paper_cur.get("sidecar_path"),
            )
            if main_cur.document_role != "ARTICLE":
                main_valid_cur = False
            elif (
                isinstance(paper_cur.get("pdf_sha256"), str)
                and paper_cur["pdf_sha256"]
                and main_cur.pdf_sha256 != paper_cur["pdf_sha256"]
            ):
                main_valid_cur = False
            elif (
                isinstance(paper_cur.get("identity_basis"), str)
                and paper_cur["identity_basis"]
                and main_cur.identity_basis != paper_cur["identity_basis"]
            ):
                main_valid_cur = False
        except (OSError, ValueError):
            main_valid_cur = False
        if not main_valid_cur or main_cur is None:
            row["status"] = "NEEDS_REVIEW"
            row["needs_review"] = True
            row["reason"] = "批次结束核验发现关联正文或来源记录发生变化，需要人工核对。"
            if context is not None:
                context.record(
                    raw_pid,
                    row["status"],
                    result=row,
                    doi=row.get("doi"),
                    title=row.get("title"),
                )
            continue
        has_si_ev = (
            "inventory_path" in row
            or "inventory_persisted" in row
            or any(
                isinstance(it, dict)
                and isinstance(it.get("source_record"), str)
                and bool(it.get("source_record"))
                for it in (row.get("items") or ())
            )
        )
        if has_si_ev:
            ev_cur = verify_bound_supplements(
                main_cur,
                row,
                library=ctx.library,
                root=getattr(ctx.library, "root", None) or main_cur.pdf_path.parent,
                include_si=True,
            )
            row.update(verified_delivery_fields(ev_cur, row))
            ev_issue_cur = ev_cur.get("evidence_issue")
            disk_degraded_cur = ev_issue_cur in {
                "MISSING_FILE",
                "CORRUPT_FILE",
                "FILE_CONFLICT",
                "MISSING_RECEIPT",
                "INVALID_RECEIPT",
                "PARENT_MISMATCH",
                "MISSING_INVENTORY",
                "INVALID_INVENTORY",
                "INVENTORY_MISMATCH",
                "UNPROVEN_COMMIT_ARTIFACT",
                "LIBRARY_CONFLICT",
                "LIBRARY_MISSING_ATTACHMENT",
            }
            if ev_cur["category"] != "COMPLETE" and (
                ev_cur["category"] == "NEEDS_REVIEW"
                or orig_row_status in {"COMPLETED", "SI_NOT_FOUND"}
                or disk_degraded_cur
            ):
                resolved_cur = ev_cur.get("resolved_items") or []
                inv_by_sr = {}
                inv_by_path = {}
                for ri in resolved_cur:
                    if not isinstance(ri, dict) or ri.get("valid") is not False:
                        continue
                    if isinstance(ri.get("source_record"), str) and ri["source_record"]:
                        inv_by_sr[
                            os.path.normcase(str(Path(ri["source_record"]).resolve()))
                        ] = ri
                    for pkey in ("resolved_path", "historical_path", "path"):
                        pval = ri.get(pkey)
                        if isinstance(pval, str) and pval:
                            inv_by_path[os.path.normcase(str(Path(pval).resolve()))] = (
                                ri
                            )
                if isinstance(row.get("items"), list):
                    for idx_att, att in enumerate(row["items"]):
                        if not isinstance(att, dict) or att.get("status") not in {
                            "SAVED",
                            "REUSED",
                        }:
                            continue
                        matched_ri = None
                        if (
                            isinstance(att.get("source_record"), str)
                            and att["source_record"]
                        ):
                            matched_ri = inv_by_sr.get(
                                os.path.normcase(
                                    str(Path(att["source_record"]).resolve())
                                )
                            )
                        if (
                            matched_ri is None
                            and isinstance(att.get("path"), str)
                            and att["path"]
                        ):
                            matched_ri = inv_by_path.get(
                                os.path.normcase(str(Path(att["path"]).resolve()))
                            )
                        if matched_ri is not None:
                            r_iss = matched_ri.get("receipt_issue")
                            f_iss = matched_ri.get("file_issue")
                            if r_iss is not None or f_iss == "FILE_CONFLICT":
                                row["items"][idx_att] = {
                                    **att,
                                    "status": "NEEDS_REVIEW",
                                    "reason": r_iss or f_iss,
                                    "needs_review": True,
                                }
                            else:
                                row["items"][idx_att] = {
                                    **att,
                                    "status": "FAILED",
                                    "error": f_iss or "EVIDENCE_INVALID",
                                }
                if ev_cur["category"] == "NEEDS_REVIEW":
                    row["status"] = "NEEDS_REVIEW"
                    row["needs_review"] = True
                    if ev_issue_cur is not None:
                        row["evidence_issue"] = ev_issue_cur
                    row["reason_code"] = (
                        ev_cur.get("reason_code") or "si_evidence_needs_review"
                    )
                    row["reason"] = (
                        ev_cur.get("reason")
                        or "批次结束核验发现 SI 证据冲突或回执缺失，请人工核对。"
                    )
                    row["resolved_items"] = resolved_cur
                else:
                    new_st = str(ev_cur.get("si_status") or "")
                    if new_st in {"COMPLETED", "SI_NOT_FOUND", ""}:
                        new_st = (
                            "PARTIAL" if orig_row_status == "COMPLETED" else "FAILED"
                        )
                    row["status"] = new_st
                    row["needs_review"] = True
                    if ev_issue_cur is not None:
                        row["evidence_issue"] = ev_issue_cur
                    row["resolved_items"] = resolved_cur
                if context is not None:
                    context.record(
                        raw_pid,
                        row["status"],
                        result=row,
                        doi=row.get("doi"),
                        title=row.get("title"),
                    )

    statuses = [item["status"] for item in items]
    any_saved = any(
        entry.get("status") in {"SAVED", "REUSED"}
        for item in items
        for entry in item.get("items", [])
    )
    persistence_incomplete_items = [
        item
        for item in items
        if item.get("status") == "PERSISTENCE_INCOMPLETE"
        or item.get("inventory_persisted") is False
    ]
    if all(s == "SI_NOT_FOUND" for s in statuses):
        overall = "SI_NOT_FOUND"
    elif all(s == "SKIPPED" for s in statuses):
        overall = "SKIPPED"
    elif (
        all(s in {"COMPLETED", "SI_NOT_FOUND"} for s in statuses)
        and not persistence_incomplete_items
    ):
        overall = "COMPLETED"
    elif any_saved or any(
        s in {"COMPLETED", "PARTIAL", "PERSISTENCE_INCOMPLETE"} for s in statuses
    ):
        overall = "PARTIAL"
    elif any(s == "INTERACTION_REQUIRED" for s in statuses):
        overall = "INTERACTION_REQUIRED"
    elif all(s in {"SKIPPED_TOO_LARGE", "SKIPPED"} for s in statuses):
        overall = (
            "SKIPPED_TOO_LARGE"
            if any(s == "SKIPPED_TOO_LARGE" for s in statuses)
            else "SKIPPED"
        )
    elif items and all(s == "NEEDS_REVIEW" for s in statuses):
        overall = "NEEDS_REVIEW"
    else:
        overall = "FAILED"
    warnings: list[str] = []
    if persistence_incomplete_items:
        saved_count = sum(
            1
            for item in persistence_incomplete_items
            for entry in item.get("items", [])
            if isinstance(entry, dict) and entry.get("status") in {"SAVED", "REUSED"}
        )
        err_types = [
            str((item.get("inventory_error") or {}).get("error"))
            for item in persistence_incomplete_items
            if isinstance(item.get("inventory_error"), dict)
            and (item.get("inventory_error") or {}).get("error")
        ]
        err_desc = "、".join(dict.fromkeys(err_types)) or "SI_INVENTORY_WRITE_FAILED"
        warnings.append(
            f"已保存 {saved_count} 份 SI 附件与单件回执，但 {len(persistence_incomplete_items)} 篇论文的批次清单持久化未完成（{err_desc}）；恢复写入权限后可从恢复入口重建清单，无需重复下载。"
        )
    return with_delivery_summary(
        {
            "status": overall,
            "items": items,
            "total": total,
            "persistence_incomplete": bool(persistence_incomplete_items),
            "needs_review": any(
                item.get("status") == "NEEDS_REVIEW" or bool(item.get("needs_review"))
                for item in items
            ),
            "warnings": warnings,
            "main_status_unchanged": True,
            "browser_used": use_browser,
            "browser_profile": browser_config.profile_name
            if use_browser and browser_config is not None
            else None,
        }
    )
