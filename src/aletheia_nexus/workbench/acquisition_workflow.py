"""Shared acquisition workflow preferences, postprocessing, and local import workers."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path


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
    from aletheia_nexus.acquire.metadata.titles import contains_cjk

    if not configuration.get("enabled"):
        return {"status": "NOT_REQUESTED", "calls": []}
    wanted = set(ids)
    pending = [
        r["id"]
        for r in ctx.library.scan()["items"]
        if r["id"] in wanted
        and not r.get("title_zh")
        and not contains_cjk(r.get("title_original") or r["title"])
    ]
    if not pending:
        return {"status": "COMPLETED", "items": [], "calls": [], "pending": 0}
    context.checkpoint()
    context.progress(
        0, len(pending), stage="仅翻译缺失英文标题", billing_uncertain=True
    )
    from .jobs import TaskCancelled

    try:
        report = ctx.translation.translate(
            pending,
            configuration.get("options"),
            consent=bool(configuration.get("consent")),
            context=context,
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
    ctx, requests, options, postprocess, *, checkpoint_path=None, refresh=False
):
    """One application path for initial acquisition and reviewed recovery."""
    if type(refresh) is not bool:
        raise ValueError("refresh must be boolean")
    requests, options, postprocess = (
        deepcopy(requests),
        deepcopy(options),
        deepcopy(postprocess),
    )

    def worker(context):
        from aletheia_nexus.acquire.metadata.titles import contains_cjk

        from .acquisition import normalize_request
        from .jobs import TaskCancelled
        from .messages import error_record

        if context is not None:
            context = _AcquisitionProgressContext(context, len(requests))
        reports = {"translation": [], "organization": [], "parsing": []}
        budget, budget_path = None, None
        warnings = []
        partial = False

        post_context = _PostprocessContext(context) if context is not None else None

        def record(row):
            if hasattr(context, "record"):
                context.record(
                    row.get("id", row.get("paper_id", "acquired")),
                    row["status"],
                    **{k: v for k, v in row.items() if k not in {"id", "status"}},
                )

        def update_paths(row, paper_id):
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
            supplements = row.get("supplements") or {}
            for attachment in supplements.get("items", []):
                attached = attachments.get(
                    (attachment.get("sha256"), attachment.get("role"))
                )
                if attached:
                    attachment.setdefault(
                        "original_retrieval_path", attachment.get("path")
                    )
                    attachment["path"] = attached["path"]
            if current.get("attachments"):
                supplements["si_directory"] = str(
                    Path(current["pdf_path"]).parent / "SI"
                )

        def process_item(row):
            nonlocal budget, budget_path, partial
            if row.get("status") != "VERIFIED":
                return row
            paper = next(
                (
                    p
                    for p in ctx.library.scan()["items"]
                    if p["pdf_path"] == row.get("pdf_path", row.get("pdf"))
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
            if hasattr(context, "checkpoint"):
                context.checkpoint()
            context.progress(
                stage="逐篇整理已入库论文",
                task_phase="postprocess",
                item=row,
                postprocess_stage="",
            )

            def step(name, operation):
                nonlocal partial
                context.progress(postprocess_stage=name)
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
                if paper.get("title_zh") or contains_cjk(
                    paper.get("title_original") or paper["title"]
                ):
                    return {"status": "COMPLETED", "items": [], "calls": []}
                if budget is None:
                    budget, budget_path = ctx.translation.create_budget(
                        configuration.get("options"), context=post_context
                    )
                return ctx.translation.translate(
                    [paper_id],
                    configuration.get("options"),
                    consent=bool(configuration.get("consent")),
                    context=post_context,
                    budget=budget,
                )

            step("translation", translate)
            template = postprocess.get("template")
            preserve = set(postprocess.get("preserve_existing_names_for", []))
            request = row.get("request") or {}
            if (
                template
                and not request.get("filename")
                and (not preserve or normalize_request(request).key not in preserve)
            ):

                def rename():
                    context.checkpoint()
                    context.progress(stage="自动命名当前正文与关联SI")
                    preview = ctx.library.preview_rename(
                        [paper_id], template, missing_translation="fallback"
                    )
                    result = ctx.library.execute_rename(preview)
                    if preview["skipped"] and result.get("status") == "COMPLETED":
                        result = {**result, "status": "PARTIAL"}
                    return result

                step("organization", rename)
            update_paths(row, paper_id)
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
                    context.checkpoint()
                    parse_options = deepcopy(postprocess.get("parse_options"))
                    if parse_options is None:
                        warning = "历史任务未记录解析配置；本次仅使用内置解析默认，不读取运行中的全局设置。"
                        if warning not in warnings:
                            warnings.append(warning)
                    return ctx.research.parse(
                        [paper_id],
                        options=parse_options,
                        context=post_context,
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

        def on_item(value):
            nonlocal partial
            row = deepcopy(value)
            try:
                return process_item(row)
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

        report = ctx.acquisition.run(
            requests,
            options,
            context=context,
            checkpoint_path=checkpoint_path,
            on_item=on_item,
            refresh=refresh,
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


def import_papers_worker(
    ctx, paths, *, title=None, folder="", tags=(), translation=None
):
    paths, tags, translation = (
        tuple(paths),
        tuple(tags),
        deepcopy(translation or {}),
    )

    def worker(context):
        rows = []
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
                rows.append(
                    {
                        "path": str(incoming),
                        "status": "FAILED",
                        "error": str(exc)[:500],
                    }
                )
                context.record(str(incoming), "FAILED", error=str(exc)[:500])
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
        imported = [row["paper"]["id"] for row in rows if row["status"] == "REGISTERED"]
        translated = translate_missing_english(
            ctx, imported, translation, _ImportPostprocessContext(context)
        )
        return {
            "items": rows,
            "translation": translated,
            "status": "COMPLETED"
            if all(row["status"] == "REGISTERED" for row in rows)
            and translated["status"] in {"COMPLETED", "NOT_REQUESTED"}
            else "PARTIAL",
        }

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
        self, requests, options, postprocess, *, checkpoint_path=None, refresh=False
    ):
        return acquisition_worker(
            self.ctx,
            requests,
            options,
            postprocess,
            checkpoint_path=checkpoint_path,
            refresh=refresh,
        )
