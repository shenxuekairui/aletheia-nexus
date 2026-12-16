"""Local UI acquisition adapter over AN's existing trusted access engine.

The engine owns retrieval, identity verification, retries and checkpoints. This
adapter adds input preview, conservative title resolution and scheduling at paper
boundaries. It never invokes the CLI or converts an unverified PDF to VERIFIED.
"""

from __future__ import annotations

import csv
import hashlib
import inspect
import io
import json
import math
import os
import re
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, fields, replace
from difflib import SequenceMatcher
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from aletheia_nexus.acquire.access.batch import acquire_full_text_batch_maximized
from aletheia_nexus.acquire.access.browser import (
    BrowserSession,
)
from aletheia_nexus.acquire.access.browser import (
    _validate_config as _validate_browser_config,
)
from aletheia_nexus.acquire.access.cache import VerifiedArticleCache
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.acquire.access.service import acquire_full_text_maximized
from aletheia_nexus.acquire.metadata.crossref import CROSSREF_API, parse_crossref_work
from aletheia_nexus.acquire.metadata.exceptions import MetadataParseError
from aletheia_nexus.acquire.metadata.titles import contains_cjk
from aletheia_nexus.acquire.metadata.transport import get_json
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.organization import destination
from aletheia_nexus.core.paper_request import PaperRequest, compact_bibliography
from aletheia_nexus.core.urls import redact_url_for_record
from aletheia_nexus.services.acquisition_input import (
    normalize_request as normalize_request,
)
from aletheia_nexus.services.supplement_evidence import (
    clear_delivery_summary,
    verified_delivery_fields,
    verify_bound_supplements,
)
from aletheia_nexus.services.supplement_interaction import _browser_session_label

from .acquisition_labels import (
    BROWSER_RECOVERY_REASON,
    browser_recovery_exception,
    unverified_main_reason,
)


def _call_checkpoint(context, pump=None):
    fn = context.checkpoint
    if pump is not None:
        try:
            sig = inspect.signature(fn)
            accepts_pump = "pump" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_pump = True
        if accepts_pump:
            return fn(pump=pump)
    return fn()


class _PumpBoundContext:
    """Bind a live BrowserSession.pump_events callback to cooperative checkpoints."""

    def __init__(self, context, pump):
        self.context = context
        self._pump = pump

    def __getattr__(self, name):
        return getattr(self.context, name)

    def checkpoint(self, *, pump=None):
        return _call_checkpoint(self.context, self._pump if pump is None else pump)


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
        return name in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


_PRIVATE_OPTIONS = {
    "doi",
    "output_dir",
    "browser_config",
    "browser_session",
    "elsevier_config",
    "expected_title",
    "local_pdf_path",
    "unpaywall_email",
    "openalex_api_key",
    "metadata_mailto",
}
_ACCESS_DEFAULTS = {
    name: parameter.default
    for name, parameter in inspect.signature(
        acquire_full_text_maximized
    ).parameters.items()
    if name not in _PRIVATE_OPTIONS and parameter.default is not inspect.Parameter.empty
}
_BROWSER_DEFAULTS = {
    f.name: getattr(BrowserAccessConfig(), f.name)
    for f in fields(BrowserAccessConfig)
    if f.name
    not in {
        "interaction_callback",
        "interaction_poll_callback",
        "interaction_timeout",
        "wait_for_interaction",
    }
}
_EXTRA_DEFAULTS = {
    "browser_enabled": False,
    "include_si": True,
    "bulk_interval": 0.0,
    "max_item_attempts": 1,
    "retry_backoff": 1.0,
    "interaction_policy": "pause",
    "auto_resume_interaction": True,
    "interaction_timeout": 180.0,
    "resume": True,
    "max_si_files": 20,
    "si_max_bytes": 100 * 1024 * 1024,
}

_MAIN_REASONS = {
    "VERIFIED": "正文已通过来源、文件内容与论文身份核验。",
    "AUTH_REQUIRED": "来源要求登录或 API 授权。请检查所选会话与合法访问权限后再恢复。",
    "INTERACTION_REQUIRED": "来源仍要求登录或验证；请查看任务中的实际等待方式与后续操作。",
    "ENTITLEMENT_REQUIRED": "来源要求额外的全文访问权限；系统不会自动绕过订阅或机构授权。",
    "ACCESS_DENIED": "来源拒绝当前访问。请核对账号、网络与合法权限，不要连续盲目重试。",
    "NOT_FOUND": "受支持路线均返回未找到（HTTP 404），请核对 DOI 或来源地址是否正确。",
    "BROWSER_UNAVAILABLE": "所选浏览器未能启动或连接，请检查浏览器安装、会话与连接设置。",
    "UNSAFE_URL": "来源地址未通过网络安全检查，已拒绝访问。",
    "EXHAUSTED": "已尝试本次允许的来源，仍未取得已验证正文；请检查逐条来源结果后再调整策略。",
    "ERROR": "获取过程发生错误，已保留来源诊断；请核对原因后重试。",
    "RUNNER_ERROR": "获取引擎未能完成当前论文，已保留错误类型；请检查诊断后重试。",
    "AMBIGUOUS": "论文或文件身份仍有歧义，需要人工核对候选，不能自动选择第一项。",
    "INVALID_DOI": "DOI 无效，请修正输入后重新预览。",
    "DEFERRED": "当前论文尚未调度，等待后续恢复。",
    "SKIPPED": "已按用户决定跳过当前论文，不会自动重新进入此论文。",
    "CANCELLED": "已按用户决定停止当前论文；已完成的文件与来源记录保留。",
}


def _value(value):
    return getattr(value, "value", value)


def _diagnostic_text(value):
    if value is None:
        return None
    from .messages import error_record

    # Redact ALL URL query values, not just familiar token parameter names.
    value = re.sub(
        r"https?://[^\s<>\"']+", lambda m: redact_url_for_record(m[0]) or "", str(value)
    )
    return error_record(value)["raw"][:2000]


def _diagnostic_url(value):
    return _diagnostic_text(redact_url_for_record(value)) if value else None


def _outcome(item) -> dict:
    """Whitelist source diagnostics; never serialize response bodies or headers."""
    from .messages import error_record

    status = _value(item.status)
    result = item.result
    base = getattr(result, "base_result", None)
    details = []

    def append(phase, node, *, candidate=None, source_kind="公共来源", error=None):
        route = _diagnostic_url(getattr(candidate, "url", None))
        source = (
            urlsplit(route).hostname
            if route and route.startswith(("http:", "https:"))
            else None
        )
        code = _diagnostic_text(error or getattr(node, "error", None))
        details.append(
            {
                "phase": phase,
                "status": _value(getattr(node, "status", None)),
                "source": source,
                "source_kind": source_kind,
                "route": route,
                "reason_code": code,
                "message": _diagnostic_text(getattr(node, "message", None) or code),
                "attempts": getattr(node, "attempts", None),
                "elapsed_seconds": getattr(node, "elapsed_seconds", None),
            }
        )

    provider_names = {
        "crossref": "Crossref",
        "openalex": "OpenAlex",
        "unpaywall": "Unpaywall",
        "pmc_cloud": "PMC 官方文献库",
        "cnki": "中国知网",
    }
    for provider in getattr(getattr(base, "discovery", None), "providers", ()):
        append("公共来源发现", provider)
        provider_id = _value(provider.provider)
        details[-1]["source"] = provider_names.get(
            provider_id, _diagnostic_text(provider_id)
        )
        details[-1]["candidate_count"] = len(provider.candidates)
    if base is not None and getattr(base, "metadata_error", None):
        append(
            "书目信息读取", SimpleNamespace(status="FAILED", error=base.metadata_error)
        )
    for route in getattr(base, "route_attempts", ()):
        append("公共来源页面", route.result, candidate=route.candidate)
    for file in getattr(base, "file_attempts", ()):
        append("公共正文文件", file.result, candidate=file.candidate)
    official = getattr(result, "elsevier_attempt", None)
    if official:
        append("官方 API", official, source_kind="已授权官方 API")
        details[-1]["source"] = "Elsevier 官方 API"
    for browser in getattr(result, "browser_attempts", ()):
        append(
            "浏览器来源页面",
            browser,
            candidate=browser.source_candidate,
            source_kind="浏览器来源",
        )
        details[-1]["challenge_kinds"] = [
            _value(c.kind) for c in browser.challenge_history
        ]
        details[-1]["bibliographic_conflicts"] = list(browser.bibliographic_conflicts)
        for file in browser.file_attempts:
            append(
                "浏览器正文文件",
                file.result,
                candidate=file.candidate,
                source_kind="浏览器来源",
                error=file.error,
            )
            details[-1]["method"] = _diagnostic_text(file.method)
    # Recovery can fail before any browser attempts are returned.
    recovery_error = browser_recovery_exception(
        status, getattr(result, "message", None)
    )
    if recovery_error:
        append(
            "浏览器恢复",
            SimpleNamespace(
                status="ERROR",
                error="BROWSER_RECOVERY_ERROR",
                message=recovery_error,
            ),
            source_kind="浏览器来源",
        )
    latest = details[-1] if details else {}
    error = _diagnostic_text(item.error)
    # Earlier routes may have failed before a later verified delivery. Retain
    # every attempt below, but do not promote its retry advice into success.
    code = (
        error
        or next(
            (row["reason_code"] for row in reversed(details) if row["reason_code"]),
            None,
        )
        if status not in {"VERIFIED", "RETRIEVED_UNVERIFIED"}
        else None
    )
    if status == "ACCESS_DENIED" and (
        "ACCESS_RESTRICTED_403" in (getattr(item, "error", None) or "")
        or "ACCESS_RESTRICTED_403" in (getattr(result, "message", None) or "")
        or any(row.get("reason_code") == "ACCESS_RESTRICTED_403" for row in details)
    ):
        code = "ACCESS_RESTRICTED_403"
    base_status = _value(getattr(base, "status", None))
    reason = _MAIN_REASONS.get(status, "当前获取结果需要核对，请查看逐条来源诊断。")
    if status == "RETRIEVED_UNVERIFIED":
        reason = unverified_main_reason(base_status)
    elif base_status == "LIMIT_REACHED" and status != "VERIFIED":
        reason = (
            "本次公共来源路线或文件候选预算已用尽；尚不能判断所有可用来源都已尝试。"
        )
    if recovery_error:
        code = "BROWSER_RECOVERY_ERROR"
        reason = BROWSER_RECOVERY_REASON
    if code:
        translated = error_record({"code": code, "message": code})
        if translated["known"]:
            reason += " " + translated["message"]
    viewer_not_delivered = status not in {"VERIFIED", "RETRIEVED_UNVERIFIED"} and any(
        isinstance(value, str)
        and value.split(":", 1)[0] == "NativePdfViewerPlaceholder"
        for value in [error, *(detail["reason_code"] for detail in details)]
    )
    if viewer_not_delivered:
        reason += (
            " 浏览器返回的是 PDF 阅读器页面，尚未交付可验证的 PDF 文件；"
            "页面打开不代表文件已保存，也不能据此判断正文访问授权。"
            "请保留当前页面，在任务结束后只选这篇论文重试。"
        )
    attempts = item.attempts
    return {
        "main_status": status,
        "phase": "正文核验完成"
        if status == "VERIFIED"
        else "候选 PDF 身份待核对"
        if status == "RETRIEVED_UNVERIFIED"
        else "阅读器已响应，PDF 尚未交付"
        if viewer_not_delivered
        else "获取正文结束",
        "reason": reason,
        "reason_code": code or status,
        "message": _diagnostic_text(
            getattr(result, "message", None)
            or (getattr(base, "message", None) if status != "VERIFIED" else None)
        )
        or reason,
        "base_status": base_status,
        "source": latest.get("source"),
        "source_kind": latest.get("source_kind"),
        "route": latest.get("route"),
        "attempts": attempts,
        "retry_count": max(0, attempts - 1) if isinstance(attempts, int) else None,
        "error": error,
        "diagnostics": details[:200],
        "diagnostics_truncated": len(details) > 200,
    }


def get_acquisition_defaults() -> dict:
    """Actual supported engine parameters; credentials remain environment-only."""
    return {
        **_ACCESS_DEFAULTS,
        **_EXTRA_DEFAULTS,
        "public_only": True,
        "auto_official_api": False,
        "browser": dict(_BROWSER_DEFAULTS),
    }


def _options(value: dict | None) -> dict:
    from .acquisition_labels import PARAMETER_LABELS, PARAMETER_RANGES

    if value is not None and not isinstance(value, dict):
        raise ValueError("acquisition options must be an object")
    supplied = value or {}
    defaults = get_acquisition_defaults()
    if supplied.keys() - defaults.keys():
        raise ValueError(
            "unsupported acquisition options: "
            + ", ".join(sorted(supplied.keys() - defaults.keys()))
        )
    result = {**defaults, **supplied}
    browser = supplied.get("browser", {})
    if not isinstance(browser, dict) or browser.keys() - _BROWSER_DEFAULTS.keys():
        raise ValueError("unsupported browser options")
    result["browser"] = {**_BROWSER_DEFAULTS, **browser}
    if result["interaction_policy"] not in {"wait", "skip", "pause"}:
        raise ValueError("interaction_policy must be wait, skip or pause")
    if result["source_preference"] not in {"auto", "cnki", "exclude_cnki"}:
        raise ValueError("source_preference must be auto, cnki or exclude_cnki")
    for name, default in defaults.items():
        actual = result[name]
        if isinstance(default, bool) and type(actual) is not bool:
            raise ValueError(name + " must be boolean")
        if isinstance(default, (float, int)) and not isinstance(default, bool):
            if (
                isinstance(actual, bool)
                or not isinstance(actual, (int, float))
                or not math.isfinite(actual)
                or actual < 0
            ):
                raise ValueError(name + " must be a finite non-negative number")
            if isinstance(default, int) and type(actual) is not int:
                raise ValueError(name + " must be an integer")
    # These bounds mirror the existing engine/attachment validators. Check
    # before discovery/metadata network work; native batches redact unexpected
    # exceptions to a type name, which would otherwise lose the invalid field.
    for path, rules in PARAMETER_RANGES.items():
        if not any(key in rules for key in ("min", "exclusive_min", "max")):
            continue
        actual = (
            result["browser"][path[8:]] if path.startswith("browser.") else result[path]
        )
        label = PARAMETER_LABELS[path]
        if type(actual) not in (int, float) or not math.isfinite(actual):
            raise ValueError(label + "必须填写有限数值，请核对类型与单位。")
        if rules.get("integer") and type(actual) is not int:
            raise ValueError(label + "必须填写整数。")
        if "min" in rules and actual < rules["min"]:
            raise ValueError(f"{label}不能小于 {rules['min']}。")
        if "exclusive_min" in rules and actual <= rules["exclusive_min"]:
            raise ValueError(f"{label}必须大于 {rules['exclusive_min']}。")
        if "max" in rules and actual > rules["max"]:
            raise ValueError(f"{label}不能大于 {rules['max']}。")
    if not result["browser_enabled"] and not result["public_only"]:
        raise ValueError(
            "disable public_only only after explicitly enabling browser access"
        )
    if result["public_only"] and result["source_preference"] == "cnki":
        raise ValueError(
            "CNKI requires the explicitly enabled institutional browser strategy"
        )
    if result["public_only"] and result["auto_official_api"]:
        raise ValueError(
            "official authenticated APIs require the full access strategy; public_only disables them"
        )
    browser_options = dict(result["browser"])
    browser_options.update(
        interactive=result["interaction_policy"] != "skip"
        and browser_options["interactive"],
        wait_for_interaction=result["interaction_policy"] == "wait"
        and result["auto_resume_interaction"]
        and result["interaction_timeout"] == 0,
        interaction_timeout=result["interaction_timeout"] or 180.0,
    )
    _validate_browser_config(BrowserAccessConfig(**browser_options))
    # browser_profile_dir also accepts path-like values, but opens no files.
    if browser_options["profile_root"] is not None:
        Path(browser_options["profile_root"])
    return result


_GENERIC_RESOLVER_HOSTS = frozenset(
    {
        "doi.org",
        "dx.doi.org",
        "api.crossref.org",
        "api.openalex.org",
        "api.unpaywall.org",
    }
)


def _normalize_domain(host: str | None) -> str | None:
    if not host or not isinstance(host, str):
        return None
    cleaned = host.strip().lower().removeprefix("www.")
    if not cleaned or "." not in cleaned or cleaned in _GENERIC_RESOLVER_HOSTS:
        return None
    return cleaned


def _domains_match(left: str, right: str) -> bool:
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def _item_domains(row: dict, item) -> set[str]:
    hosts: set[str] = set()

    def add_host(raw: str | None) -> None:
        normalized = _normalize_domain(raw)
        if normalized:
            hosts.add(normalized)

    def add_url(raw: str | None) -> None:
        if not raw or not isinstance(raw, str):
            return
        try:
            add_host(urlsplit(raw).hostname)
        except ValueError:
            pass

    add_host(row.get("source"))
    add_url(row.get("route"))
    for detail in row.get("diagnostics") or ():
        if isinstance(detail, dict):
            add_host(detail.get("source"))
            add_url(detail.get("route"))
    result = getattr(item, "result", None)
    if result is not None:
        verified = getattr(result, "verified_result", None)
        if verified is not None:
            retrieved = getattr(verified, "retrieved", None)
            if retrieved is not None:
                add_url(getattr(retrieved, "final_url", None))
            candidate = getattr(verified, "candidate", None)
            if candidate is not None:
                add_url(getattr(candidate, "url", None))
        for attempt in getattr(result, "browser_attempts", ()) or ():
            add_url(getattr(attempt, "final_url", None))
            candidate = getattr(attempt, "source_candidate", None)
            if candidate is not None:
                add_url(getattr(candidate, "url", None))
        base = getattr(result, "base_result", None)
        if base is not None:
            for route in getattr(base, "route_attempts", ()) or ():
                add_url(getattr(route.candidate, "url", None))
                page = getattr(route.result, "page", None)
                if page is not None:
                    add_url(getattr(page, "final_url", None))
            for file_attempt in getattr(base, "file_attempts", ()) or ():
                add_url(getattr(file_attempt.candidate, "url", None))
                retrieved = getattr(file_attempt.result, "retrieved", None)
                if retrieved is not None:
                    add_url(getattr(retrieved, "final_url", None))
    return hosts


def _cancelled_supplements_summary(
    pdf_path: Path, exc: BaseException | None = None
) -> dict:
    persisted_flag = (
        getattr(exc, "inventory_persisted", None) if exc is not None else None
    )
    persistence_error = (
        getattr(exc, "si_persistence_error", None) if exc is not None else None
    )
    exc_inventory = getattr(exc, "inventory", None) if exc is not None else None
    if persisted_flag is False or persistence_error is not None:
        err_entry = (
            dict(persistence_error)
            if isinstance(persistence_error, dict)
            else {"status": "SI_INVENTORY_WRITE_FAILED", "error": "OSError"}
        )
        return {
            "status": "CANCELLED",
            "inventory_path": None,
            "inventory_persisted": False,
            "inventory_error": err_entry,
            "inventory": exc_inventory if isinstance(exc_inventory, dict) else None,
            "errors": [err_entry],
            "diagnostics": [dict(err_entry)],
        }
    inv_path = pdf_path.parent / "SI" / "json" / f"{pdf_path.stem}.si-inventory.json"
    inv_data = None
    if inv_path.is_file() and not (
        inv_path.is_symlink()
        or (hasattr(inv_path, "is_junction") and inv_path.is_junction())
    ):
        try:
            inv_data = json.loads(inv_path.read_text("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            inv_data = None
    if inv_data is None and isinstance(exc_inventory, dict):
        inv_data = exc_inventory
    return {
        "status": "CANCELLED",
        "inventory_path": str(inv_path)
        if inv_data is not None and inv_path.is_file()
        else None,
        "inventory_persisted": inv_data is not None and inv_path.is_file(),
        "inventory_error": None,
        "inventory": inv_data,
    }


class AcquisitionService:
    def __init__(
        self, root: str | Path, state_dir: str | Path | None = None, library=None
    ):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_dir = (
            Path(state_dir).resolve()
            if state_dir
            else self.root / ".an-workbench" / "acquisition"
        )
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.library = library
        if library is not None and hasattr(library, "register_reference_adapter"):
            library.register_reference_adapter(
                self.state_dir, "aletheia-nexus/access-batch-checkpoint/v1"
            )
            library.register_reference_adapter(
                self.state_dir, "aletheia-nexus/acquisition-relocation/v1"
            )

    def _resume_locations(self, checkpoint: Path, prepared: list[PaperRequest]):
        """Rebind missing mutable checkpoint locators, preserving old evidence.

        Only the UI's explicitly registered library locator is consulted. Bytes,
        source-record hash, main role and DOI must all match, and the match must
        be unique. The original checkpoint is retained; a new lineage file holds
        the effective placement and is still revalidated by the core batch.
        """
        if checkpoint.is_symlink() or (
            hasattr(checkpoint, "is_junction") and checkpoint.is_junction()
        ):
            return checkpoint, prepared, []
        if not checkpoint.exists():
            return checkpoint, prepared, []
        try:
            payload = json.loads(checkpoint.read_text("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return checkpoint, prepared, []
        if (
            not isinstance(payload, dict)
            or payload.get("schema") != "aletheia-nexus/access-batch-checkpoint/v1"
        ):
            return checkpoint, prepared, []
        records = payload.get("records")
        if not isinstance(records, dict):
            return checkpoint, prepared, []
        if self.library is None:
            return checkpoint, prepared, []
        rows = None
        relocations, effective = [], []
        for request in prepared:
            record = records.get(request.batch_key, {})
            old = record.get("verified_path")
            if record.get("status") != "VERIFIED" or not isinstance(old, str):
                effective.append(request)
                continue
            original = Path(old).resolve()
            if not original.is_relative_to(self.root):
                raise ValueError("checkpoint source outside library")
            if original.is_file():
                effective.append(request)
                continue
            if rows is None:
                rows = self.library.scan()["items"]
            matches = []
            for row in rows:
                if row.get("pdf_sha256") != record.get("sha256"):
                    continue
                target = Path(row["pdf_path"]).resolve()
                if not target.is_relative_to(self.root):
                    continue
                source_record = acquisition_sidecar_path(target).resolve()
                if not source_record.is_relative_to(self.root):
                    continue
                try:
                    checked = validate_parser_input(target, requested_doi=request.doi)
                    if (
                        checked.document_role == "ARTICLE"
                        and checked.identity_basis == "acquisition_verified"
                        and checked.pdf_sha256 == record.get("sha256")
                        and checked.sidecar_sha256 == record.get("sidecar_sha256")
                    ):
                        matches.append(checked)
                except (OSError, ValueError):
                    continue
            if len(matches) != 1:
                raise ValueError(
                    "checkpoint relocation requires one hash-and-source-verified library match"
                )
            checked = matches[0]
            folder = checked.pdf_path.parent.relative_to(self.root).as_posix()
            relocated = replace(request, folder=folder if folder != "." else None)
            updated = {**record, "verified_path": str(checked.pdf_path)}
            records[relocated.batch_key] = updated
            effective.append(relocated)
            relocations.append(
                {
                    "old_path": old,
                    "new_path": str(checked.pdf_path),
                    "pdf_sha256": checked.pdf_sha256,
                    "source_sha256": checked.sidecar_sha256,
                    "original_batch_key": request.batch_key,
                    "effective_batch_key": relocated.batch_key,
                }
            )
        if not relocations:
            return checkpoint, effective, []
        target = self.state_dir / (uuid4().hex + ".relocated.checkpoint.json")
        payload["relocation_source"] = {
            "path": str(checkpoint),
            "sha256": sha256_file(checkpoint),
            "items": relocations,
        }
        receipt = target.with_name(target.stem + ".relocation.json")
        with receipt.open("x", encoding="utf-8") as handle:
            json.dump(
                {
                    "schema": "aletheia-nexus/acquisition-relocation/v1",
                    "source_checkpoint": str(checkpoint),
                    "source_checkpoint_sha256": sha256_file(checkpoint),
                    "effective_checkpoint": str(target),
                    "items": relocations,
                },
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.write("\n")
        payload["relocation_source"]["receipt"] = str(receipt)
        with target.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        return target, effective, relocations

    def _store_bibliography(self, item, source) -> dict | None:
        """Fill absent mutable bibliography using only this engine response.

        This neither changes the original title/DOI nor makes extra metadata
        requests. Existing researcher edits and acquisition evidence are retained.
        Per-field source receipts identify exactly which values were filled.
        """
        metadata = getattr(getattr(item.result, "base_result", None), "metadata", None)
        if metadata is None or self.library is None:
            return None
        if metadata.doi != source.doi:
            return {"status": "NOT_APPLIED", "reason": "metadata_doi_mismatch"}
        try:
            rows = [
                row
                for row in self.library.scan()["items"]
                if row["pdf_sha256"] == source.pdf_sha256
                and row["article_id"] == source.article_id
            ]
            if len(rows) != 1:
                return {
                    "status": "NOT_APPLIED",
                    "reason": "library_identity_not_unique",
                }
            row = rows[0]
            values = {}
            for name in (
                "authors",
                "year",
                "journal",
                "volume",
                "issue",
                "pages",
                "publisher",
                "published_date",
            ):
                value = getattr(metadata, name, None)
                if value and not (row.get(name) or row.get("metadata", {}).get(name)):
                    values[name] = list(value) if name == "authors" else value
            if not values:
                return {"status": "UNCHANGED", "doi": metadata.doi}
            sources = row.get("metadata", {}).get("metadata_source") or {}
            sources = dict(sources) if isinstance(sources, dict) else {}
            for name in values:
                sources[name] = {
                    "kind": "acquisition_engine_metadata",
                    "doi": metadata.doi,
                    "acquisition_sidecar_sha256": source.sidecar_sha256,
                }
            self.library.update_metadata(row["id"], **values, metadata_source=sources)
            return {
                "status": "UPDATED",
                "paper_id": row["id"],
                "fields": list(values),
                "doi": metadata.doi,
                "network_requests": 0,
            }
        except (OSError, ValueError, KeyError) as exc:
            # Bibliographic enrichment cannot demote an independently verified
            # PDF or prevent its SI attempt; the application exposes this error.
            return {"status": "FAILED", "error": type(exc).__name__}

    def preview_inputs(self, value, format: str | None = None) -> dict:
        """Normalize TXT/CSV/JSON or pasted citations; retain invalid-row diagnostics."""
        from .acquisition_input import (
            build_input_preview,
            is_bracket_group,
            parse_text_input,
            structured_entries,
        )

        parsed_text = None
        if isinstance(value, Path):
            format = format or value.suffix.lower().lstrip(".")
            value = value.read_text("utf-8-sig")
        if isinstance(value, str):
            if format == "json" or (
                format is None and value.lstrip().startswith(("[", "{"))
            ):
                try:
                    structured = json.loads(value)
                except json.JSONDecodeError:
                    first_line = next((s for s in value.splitlines() if s.strip()), "")
                    if format is not None or not is_bracket_group(first_line):
                        raise
                    parsed_text = parse_text_input(value)
                else:
                    value = structured
                    if isinstance(value, dict):
                        value = value.get("papers", [value])
            elif format == "csv":
                value = list(csv.DictReader(io.StringIO(value.lstrip("\ufeff"))))
            else:
                parsed_text = parse_text_input(value)
        if parsed_text is None and not isinstance(value, (list, tuple)):
            raise ValueError("provide pasted lines or a TXT, CSV, JSON paper list")
        parsed = parsed_text or {"entries": structured_entries(value)}
        return build_input_preview(
            parsed["entries"],
            normalizer=normalize_request,
            folder_check=lambda folder: destination(self.root, folder),
            errors=parsed.get("errors", ()),
            warnings=parsed.get("warnings", ()),
        )

    def resolve_title(self, request, *, limit=8, timeout=20.0, fetch=None) -> dict:
        """Search Crossref; only exact, unique, constraint-consistent titles auto-resolve.

        Similarity ranks candidates for human review, never selects the first hit.
        CJK titles retain AN's existing CNKI bibliographic identity route.
        """
        request = normalize_request(request)
        if request.doi:
            return {"status": "RESOLVED", "request": asdict(request), "candidates": []}
        if contains_cjk(request.title):
            return {
                "status": "CNKI_TITLE",
                "request": asdict(request),
                "candidates": [],
                "source": "CNKI",
            }
        if type(limit) is not int or not 1 <= limit <= 30:
            raise ValueError("title candidate limit must be 1..30")
        data = (fetch or get_json)(
            CROSSREF_API + "/works",
            context="Crossref title search",
            params={"query.title": request.title, "rows": limit},
            timeout=timeout,
        )
        works = data.get("message", {}).get("items")
        if not isinstance(works, list):
            raise ValueError("invalid Crossref title search response")
        candidates, seen = [], set()
        wanted = compact_bibliography(request.title)
        for work in works:
            try:
                metadata = parse_crossref_work(work)
            except (TypeError, ValueError, KeyError, MetadataParseError):
                continue
            if metadata.doi in seen or not metadata.title:
                continue
            seen.add(metadata.doi)
            conflicts = []
            if request.year and request.year != metadata.year:
                conflicts.append("year")
            if request.journal and compact_bibliography(
                request.journal
            ) != compact_bibliography(metadata.journal or ""):
                conflicts.append("journal")
            if request.authors and not all(
                any(
                    compact_bibliography(a) == compact_bibliography(b)
                    for b in metadata.authors
                )
                for a in request.authors
            ):
                conflicts.append("authors")
            observed = compact_bibliography(metadata.title)
            candidate = {
                "doi": metadata.doi,
                "title": metadata.title,
                "authors": list(metadata.authors),
                "year": metadata.year,
                "journal": metadata.journal,
                "source": "Crossref",
                "title_exact": wanted == observed,
                "similarity": round(SequenceMatcher(None, wanted, observed).ratio(), 4),
                "conflicts": conflicts,
            }
            candidates.append(candidate)
        candidates.sort(
            key=lambda item: (
                not item["conflicts"],
                item["title_exact"],
                item["similarity"],
            ),
            reverse=True,
        )
        reliable = [c for c in candidates if c["title_exact"] and not c["conflicts"]]
        # Multiple versions/records with identical titles still require a human.
        resolved = None
        if len(reliable) == 1:
            c = reliable[0]
            resolved = asdict(
                replace(
                    request,
                    doi=c["doi"],
                    title=c["title"],
                    authors=tuple(c["authors"]),
                    year=c["year"],
                    journal=c["journal"],
                )
            )
        return {
            "status": "RESOLVED"
            if resolved
            else "AMBIGUOUS"
            if candidates
            else "NOT_FOUND",
            "request": resolved,
            "candidates": candidates,
            "source": "Crossref",
            "pdf_acquired": False,
        }

    def run(
        self,
        requests,
        options=None,
        context=None,
        checkpoint_path=None,
        *,
        on_item=None,
        refresh=False,
        recovery_scope: str | None = None,
        main_bindings: dict[str, dict] | None = None,
        checkpoint_source: str | Path | None = None,
        checkpoint_source_sha256: str | None = None,
    ) -> dict:
        """Run sequentially with safe paper and browser-interaction boundaries.

        Browser waits may monitor completion or require an explicit human decision.
        No thread is killed during a file transfer; cancellation is checked after
        the engine returns, so persisted files and provenance remain consistent.
        """
        from aletheia_nexus.acquire.access import batch as access_batch

        from .acquisition_recovery import (
            CHECKPOINT_SCHEMA,
            _is_symlink_or_junction,
            validate_bound_main_source,
            validate_recovery_scope,
        )

        options = _options(options)
        if type(refresh) is not bool:
            raise ValueError("refresh must be boolean")
        recovery_scope = validate_recovery_scope(recovery_scope)
        if recovery_scope == "inventory_repair":
            raise ValueError(
                "仅重建本地 SI 清单（inventory_repair）仅适用于独立 SI 任务，不能用于绑定正文获取任务。"
            )
        if main_bindings is not None and not isinstance(main_bindings, dict):
            raise ValueError("正文绑定信息（main_bindings）必须是映射字典。")
        if recovery_scope == "si_only":
            if not options["include_si"]:
                raise ValueError(
                    "仅补取 SI（si_only）必须启用补充材料获取（include_si=True）；当前参数已关闭 SI，已拒绝空操作提交。"
                )
            if refresh:
                raise ValueError(
                    "仅补取 SI（si_only）不能与强制刷新（refresh=True）同时使用。"
                )
        if recovery_scope in {"all", "selected_subset"} and main_bindings:
            if not options["include_si"]:
                raise ValueError(
                    "所选恢复条目包含仅缺 SI 论文，但当前未启用同步获取 SI；请开启 SI 或仅选择正文失败项。"
                )
        if on_item is not None and not callable(on_item):
            raise ValueError("逐篇入库处理必须是可调用操作。")
        prepared = list(dict.fromkeys(normalize_request(r) for r in requests))
        if not prepared:
            raise ValueError("select at least one paper")
        for request in prepared:
            destination(self.root, request.folder)
            if (
                options["public_only"]
                and not request.doi
                and contains_cjk(request.title)
            ):
                raise ValueError(
                    "title-only CNKI acquisition requires the explicitly enabled institutional browser strategy"
                )
            if not request.doi and not contains_cjk(request.title):
                raise ValueError(
                    "resolve and confirm English title identity before acquisition"
                )
        checkpoint = (
            Path(checkpoint_path).resolve()
            if checkpoint_path
            else self.state_dir / (uuid4().hex + ".checkpoint.json")
        )
        if not checkpoint.is_relative_to(self.state_dir):
            raise ValueError("checkpoint must be inside acquisition state directory")
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        if refresh or recovery_scope == "si_only":
            relocations = []
        elif main_bindings:
            unbound = [
                r
                for r in prepared
                if r.batch_key not in main_bindings and r.key not in main_bindings
            ]
            if unbound:
                try:
                    checkpoint, relocated_unbound, relocations = self._resume_locations(
                        checkpoint, unbound
                    )
                    reloc_map = dict(zip([r.key for r in unbound], relocated_unbound))
                    prepared = [reloc_map.get(r.key, r) for r in prepared]
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                    relocations = []
            else:
                relocations = []
        else:
            try:
                checkpoint, prepared, relocations = self._resume_locations(
                    checkpoint, prepared
                )
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                relocations = []

        state_dir_resolved = self.state_dir.resolve()
        lib_root_resolved = (
            self.library.root.resolve()
            if getattr(self, "library", None) is not None
            else self.root
        )

        def _inspect_checkpoint_file(
            raw_ckpt: str | Path, *, expected_sha256: str | None = None
        ) -> tuple[dict | None, dict[str, dict] | None, str | None]:
            try:
                ckpt_raw = Path(raw_ckpt)
                ckpt_resolved = ckpt_raw.resolve()
            except OSError:
                return None, None, "checkpoint_invalid_path"
            if not ckpt_resolved.is_relative_to(state_dir_resolved):
                return None, None, "checkpoint_outside_state_dir"
            cur = ckpt_raw
            root_norm = os.path.normcase(str(state_dir_resolved))
            while True:
                if _is_symlink_or_junction(cur):
                    return None, None, "checkpoint_symlink"
                if os.path.normcase(str(cur.resolve())) == root_norm:
                    break
                if cur.parent == cur:
                    break
                cur = cur.parent
            if not ckpt_raw.exists() and not ckpt_resolved.exists():
                return None, None, "MISSING"
            if not ckpt_raw.is_file() or not ckpt_resolved.is_file():
                return None, None, "checkpoint_not_file"
            try:
                raw_bytes = ckpt_resolved.read_bytes()
                if (
                    expected_sha256 is not None
                    and hashlib.sha256(raw_bytes).hexdigest() != expected_sha256
                ):
                    return None, None, "checkpoint_sha256_mismatch"
                payload = json.loads(raw_bytes)
            except (OSError, UnicodeError, json.JSONDecodeError):
                return None, None, "checkpoint_corrupt"
            if (
                not isinstance(payload, dict)
                or payload.get("schema") != CHECKPOINT_SCHEMA
                or not isinstance(payload.get("records"), dict)
            ):
                return None, None, "checkpoint_invalid_schema"
            return payload, payload["records"], None

        def _binding_from_record(
            paper: PaperRequest, rec: dict, ckpt_file: Path, ckpt_sha: str | None = None
        ) -> dict | None:
            verified_path = rec.get("verified_path")
            pdf_sha256 = rec.get("sha256")
            sidecar_sha256 = rec.get("sidecar_sha256")
            if (
                not isinstance(verified_path, str)
                or not isinstance(pdf_sha256, str)
                or not isinstance(sidecar_sha256, str)
            ):
                return None
            rec_pdf = Path(verified_path)
            rec_doi = rec.get("doi") or paper.doi
            rec_article_id = rec.get("article_id")
            if not rec_article_id:
                if rec_doi:
                    from aletheia_nexus.core.identifiers.doi import normalize_doi

                    rec_article_id = "doi:" + normalize_doi(rec_doi)
                elif paper.cnki_id:
                    rec_article_id = paper.cnki_id
            return {
                "batch_key": paper.batch_key,
                "request_key": paper.key,
                "pdf_path": str(rec_pdf),
                "sidecar_path": str(acquisition_sidecar_path(rec_pdf)),
                "pdf_sha256": pdf_sha256,
                "sidecar_sha256": sidecar_sha256,
                "doi": rec_doi,
                "title": rec.get("title"),
                "article_id": rec_article_id,
                "library_root": str(lib_root_resolved),
                "checkpoint_path": str(ckpt_file),
                "checkpoint_sha256": ckpt_sha,
            }

        def _is_valid_historical_verified_record(rec: object) -> bool:
            if not isinstance(rec, dict) or rec.get("status") != "VERIFIED":
                return False
            vpath = rec.get("verified_path")
            psha = rec.get("sha256")
            ssha = rec.get("sidecar_sha256")
            if (
                not isinstance(vpath, str)
                or not isinstance(psha, str)
                or not isinstance(ssha, str)
            ):
                return False
            try:
                pdf_raw = Path(vpath)
                pdf_res = pdf_raw.resolve()
                sidecar_raw = acquisition_sidecar_path(pdf_res)
                sidecar_res = sidecar_raw.resolve()
                if (
                    _is_symlink_or_junction(pdf_raw)
                    or _is_symlink_or_junction(sidecar_raw)
                    or not pdf_res.is_relative_to(self.root)
                    or not sidecar_res.is_relative_to(self.root)
                    or not pdf_res.is_file()
                    or not sidecar_res.is_file()
                ):
                    return False
                checked = validate_parser_input(
                    pdf_res, requested_doi=rec.get("doi"), sidecar_path=sidecar_res
                )
                return (
                    checked.document_role == "ARTICLE"
                    and checked.identity_basis == "acquisition_verified"
                    and checked.pdf_sha256 == psha
                    and checked.sidecar_sha256 == ssha
                )
            except (OSError, ValueError):
                return False

        # Upfront pre-execution resolution & safe atomic checkpoint reconstruction (R2)
        exec_payload, exec_records, exec_err = _inspect_checkpoint_file(checkpoint)
        exec_ckpt_corrupt = exec_err not in (None, "MISSING")
        upfront_blocked: dict[str, dict | None] = {}
        records_to_reconstruct: dict[str, dict] = {}
        validated_parent_records: dict[Path, dict[str, dict]] = {}
        parent_cache: dict[
            tuple[Path, str | None], tuple[dict | None, dict | None, str | None]
        ] = {}

        def _get_parent_checkpoint(
            raw_parent: str | Path, expected_sha: str | None
        ) -> tuple[Path | None, dict | None, str | None]:
            try:
                resolved = Path(raw_parent).resolve()
            except OSError:
                return None, None, "checkpoint_invalid_path"
            cache_key = (resolved, expected_sha)
            if cache_key not in parent_cache:
                parent_cache[cache_key] = _inspect_checkpoint_file(
                    resolved, expected_sha256=expected_sha
                )
            _p_payload, p_records, p_err = parent_cache[cache_key]
            return resolved, p_records, p_err

        for paper in prepared:
            is_bound = recovery_scope == "si_only" or bool(
                main_bindings
                and (paper.batch_key in main_bindings or paper.key in main_bindings)
            )
            if not is_bound:
                continue
            raw_bound = (
                (main_bindings.get(paper.batch_key) or main_bindings.get(paper.key))
                if main_bindings is not None
                else None
            )
            binding = dict(raw_bound) if isinstance(raw_bound, dict) else None
            if exec_ckpt_corrupt:
                upfront_blocked[paper.batch_key] = binding
                continue
            if exec_records is not None and paper.batch_key in exec_records:
                existing_rec = exec_records[paper.batch_key]
                # Non-overwrite invariant: never overwrite existing conflicting/non-VERIFIED records
                if (
                    not isinstance(existing_rec, dict)
                    or existing_rec.get("status") != "VERIFIED"
                ):
                    upfront_blocked[paper.batch_key] = binding
                    continue
                cand_binding = binding or _binding_from_record(
                    paper, existing_rec, checkpoint
                )
                if cand_binding is None:
                    upfront_blocked[paper.batch_key] = binding
                    continue
                try:
                    validate_bound_main_source(
                        cand_binding,
                        self,
                        request=paper,
                        check_checkpoint=True,
                        checkpoint_path=checkpoint,
                    )
                except (ValueError, OSError):
                    upfront_blocked[paper.batch_key] = cand_binding
                continue

            # Library paper_ids SI recovery binding: verified bi-directionally against library without requiring prior batch checkpoint
            if (
                isinstance(binding, dict)
                and binding.get("binding_mode") == "library_paper_id"
                and isinstance(binding.get("paper_id"), str)
                and bool(binding.get("paper_id", "").strip())
                and binding.get("checkpoint_path") is None
                and checkpoint_source is None
                and getattr(self, "library", None) is not None
            ):
                try:
                    source = validate_bound_main_source(
                        binding,
                        self,
                        request=paper,
                        check_checkpoint=False,
                    )
                except (ValueError, OSError):
                    upfront_blocked[paper.batch_key] = binding
                    continue
                records_to_reconstruct[paper.batch_key] = {
                    "status": "VERIFIED",
                    "doi": source.doi or paper.doi,
                    "verified_path": str(source.pdf_path.resolve()),
                    "sha256": source.pdf_sha256,
                    "sidecar_sha256": source.sidecar_sha256,
                }
                continue

            # Execution checkpoint missing or lacks paper.batch_key: try safe parent reconstruction
            raw_parent = checkpoint_source or (
                binding.get("checkpoint_path") if isinstance(binding, dict) else None
            )
            if not raw_parent:
                upfront_blocked[paper.batch_key] = binding
                continue
            try:
                parent_resolved_candidate = Path(raw_parent).resolve()
            except OSError:
                upfront_blocked[paper.batch_key] = binding
                continue
            if parent_resolved_candidate == checkpoint.resolve():
                upfront_blocked[paper.batch_key] = binding
                continue
            expected_shas: list[str] = []
            if (
                checkpoint_source is not None
                and checkpoint_source_sha256
                and Path(checkpoint_source).resolve() == parent_resolved_candidate
            ):
                expected_shas.append(checkpoint_source_sha256)
            if (
                isinstance(binding, dict)
                and binding.get("checkpoint_path")
                and Path(binding["checkpoint_path"]).resolve()
                == parent_resolved_candidate
                and binding.get("checkpoint_sha256")
            ):
                expected_shas.append(str(binding["checkpoint_sha256"]))

            parent_records: dict[str, dict] | None = None
            parent_err: str | None = None
            if expected_shas:
                for exp_sha in expected_shas:
                    _pr, parent_records, parent_err = _get_parent_checkpoint(
                        parent_resolved_candidate, exp_sha
                    )
                    if parent_err is not None:
                        break
            else:
                _pr, parent_records, parent_err = _get_parent_checkpoint(
                    parent_resolved_candidate, None
                )

            if parent_err is not None or parent_records is None:
                upfront_blocked[paper.batch_key] = binding
                continue
            parent_rec = parent_records.get(paper.batch_key)
            if (
                not isinstance(parent_rec, dict)
                or parent_rec.get("status") != "VERIFIED"
            ):
                upfront_blocked[paper.batch_key] = binding
                continue
            cand_binding = binding or _binding_from_record(
                paper,
                parent_rec,
                parent_resolved_candidate,
                expected_shas[0] if expected_shas else None,
            )
            if cand_binding is None:
                upfront_blocked[paper.batch_key] = binding
                continue
            try:
                source = validate_bound_main_source(
                    cand_binding,
                    self,
                    request=paper,
                    check_checkpoint=True,
                    checkpoint_path=parent_resolved_candidate,
                )
            except (ValueError, OSError):
                upfront_blocked[paper.batch_key] = cand_binding
                continue
            records_to_reconstruct[paper.batch_key] = {
                **deepcopy(parent_rec),
                "status": "VERIFIED",
                "doi": source.doi or parent_rec.get("doi") or paper.doi,
                "verified_path": str(source.pdf_path.resolve()),
                "sha256": source.pdf_sha256,
                "sidecar_sha256": source.sidecar_sha256,
            }
            validated_parent_records[parent_resolved_candidate] = parent_records

        if records_to_reconstruct and not exec_ckpt_corrupt:
            prepared_batch_keys = {p.batch_key for p in prepared}
            for parent_records in validated_parent_records.values():
                for hist_key, hist_rec in parent_records.items():
                    if (
                        hist_key in prepared_batch_keys
                        or (exec_records is not None and hist_key in exec_records)
                        or hist_key in records_to_reconstruct
                    ):
                        continue
                    if _is_valid_historical_verified_record(hist_rec):
                        records_to_reconstruct[hist_key] = deepcopy(hist_rec)
            with access_batch._checkpoint_lock(checkpoint):
                disk_existing = (
                    access_batch._load_checkpoint(checkpoint)
                    if checkpoint.exists() and checkpoint.stat().st_size > 0
                    else {}
                )
                to_write = {
                    k: v
                    for k, v in records_to_reconstruct.items()
                    if k not in disk_existing
                }
                if to_write:
                    access_batch._write_checkpoint(checkpoint, to_write)
        verified_cache = VerifiedArticleCache(self.root)
        if context:
            context.progress(
                0,
                len(prepared),
                stage="acquisition_prepared",
                checkpoint=str(checkpoint),
                relocations=relocations,
            )
        items = []
        current = None
        interaction_skipped = False
        interaction_route = None
        interaction_active = False
        automatic_wait = (
            context is not None
            and options["interaction_policy"] == "wait"
            and options["auto_resume_interaction"]
        )

        def interaction(challenge, url):
            from .jobs import TaskCancelled

            nonlocal interaction_skipped, interaction_route, interaction_active
            if context is None or options["interaction_policy"] == "skip":
                return
            interaction_route = _diagnostic_url(url)
            try:
                if automatic_wait:
                    _call_checkpoint(context, session_pump)
                    context.begin_interaction(
                        {
                            "paper": asdict(current) if current is not None else {},
                            "source": interaction_route,
                            "challenge": challenge.kind.value,
                            "stage": "browser_interaction",
                            "browser_session": (
                                _browser_session_label(session)
                                if session is not None
                                else None
                            ),
                            "auto_monitoring": True,
                        }
                    )
                    interaction_active = True
                    return
                decision = context.wait_interaction(
                    {
                        "paper": asdict(current) if current is not None else {},
                        "source": interaction_route,
                        "challenge": challenge.kind.value,
                        "stage": "browser_interaction",
                        "browser_session": (
                            _browser_session_label(session)
                            if session is not None
                            else None
                        ),
                    },
                    timeout=options["interaction_timeout"] or None,
                    pump=session_pump,
                )
                # Cancellation wins even if it arrived with a skip/continue.
                _call_checkpoint(context, session_pump)
            except TaskCancelled as exc:
                raise _CancelAcquisition(exc) from exc
            except Exception as exc:
                # Do not let legacy Exception-as-retry handling restart a page
                # whose human interaction dispatcher has stopped working.
                raise _BrowserWaitFailed(exc) from exc
            if decision == "skip":
                interaction_skipped = True
                # The legacy engine catches all Exception values as retryable.
                # This private signal is caught at THIS adapter boundary instead.
                raise _SkipInteraction("user_skipped_interaction")

        def interaction_poll(event, report, url):
            from .jobs import TaskCancelled

            nonlocal interaction_skipped, interaction_active
            if not automatic_wait or not interaction_active:
                return
            try:
                if event == "resolved":
                    # A completion check may already have committed a verified
                    # file. Record the actual outcome before the next cancel
                    # checkpoint; a late UI action cannot undo that delivery.
                    context.finish_interaction(
                        "auto_detected" if report.kind.value == "NONE" else "not_ready"
                    )
                    interaction_active = False
                    return
                if event == "poll":
                    decision = context.poll_interaction(pump=session_pump)
                    if decision == "skip":
                        interaction_skipped = True
                        raise _SkipInteraction("user_skipped_interaction")
            except TaskCancelled as exc:
                raise _CancelAcquisition(exc) from exc
            except Exception as exc:
                raise _BrowserWaitFailed(exc) from exc

        browser_values = dict(options["browser"])
        browser_values.update(
            interaction_callback=interaction,
            interaction_poll_callback=interaction_poll if automatic_wait else None,
            interactive=options["interaction_policy"] != "skip"
            and browser_values["interactive"],
            wait_for_interaction=automatic_wait and options["interaction_timeout"] == 0,
            interaction_timeout=options["interaction_timeout"] or 180.0,
        )
        use_browser = bool(options["browser_enabled"] and not options["public_only"])
        browser = BrowserAccessConfig(**browser_values) if use_browser else None
        engine_options = {name: options[name] for name in _ACCESS_DEFAULTS}
        deferred_gates: list[tuple[int, PaperRequest, set[str], str]] = []
        deferred_revisits: list[dict[str, Any]] = []
        verified_domains: set[str] = set()
        revisited_keys: set[str] = set()
        session_cm = (
            BrowserSession(browser)
            if use_browser and browser is not None
            else nullcontext(None)
        )
        with session_cm as session:
            session_pump = (
                getattr(session, "pump_events", None) if session is not None else None
            )
            pumped_context = (
                _PumpBoundContext(context, session_pump)
                if context is not None and callable(session_pump)
                else context
            )

            def _resolve_binding_for_item(paper: PaperRequest) -> dict | None:
                if main_bindings is not None:
                    bound = main_bindings.get(paper.batch_key) or main_bindings.get(
                        paper.key
                    )
                    return dict(bound) if isinstance(bound, dict) else None
                if not checkpoint.is_file():
                    return None
                if checkpoint.is_symlink() or (
                    hasattr(checkpoint, "is_junction") and checkpoint.is_junction()
                ):
                    return None
                try:
                    payload = json.loads(checkpoint.read_text("utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    return None
                if (
                    not isinstance(payload, dict)
                    or payload.get("schema") != CHECKPOINT_SCHEMA
                    or not isinstance(payload.get("records"), dict)
                ):
                    return None
                rec = payload["records"].get(paper.batch_key)
                if not isinstance(rec, dict) or rec.get("status") != "VERIFIED":
                    return None
                verified_path = rec.get("verified_path")
                pdf_sha256 = rec.get("sha256")
                sidecar_sha256 = rec.get("sidecar_sha256")
                if (
                    not isinstance(verified_path, str)
                    or not isinstance(pdf_sha256, str)
                    or not isinstance(sidecar_sha256, str)
                ):
                    return None
                rec_pdf = Path(verified_path)
                rec_doi = rec.get("doi") or paper.doi
                rec_article_id = rec.get("article_id")
                if not rec_article_id:
                    if rec_doi:
                        from aletheia_nexus.core.identifiers.doi import normalize_doi

                        rec_article_id = "doi:" + normalize_doi(rec_doi)
                    elif paper.cnki_id:
                        rec_article_id = paper.cnki_id
                lib_root = (
                    self.library.root.resolve()
                    if getattr(self, "library", None) is not None
                    else self.root
                )
                return {
                    "batch_key": paper.batch_key,
                    "request_key": paper.key,
                    "pdf_path": str(rec_pdf),
                    "sidecar_path": str(acquisition_sidecar_path(rec_pdf)),
                    "pdf_sha256": pdf_sha256,
                    "sidecar_sha256": sidecar_sha256,
                    "doi": rec_doi,
                    "title": rec.get("title"),
                    "article_id": rec_article_id,
                    "library_root": str(lib_root),
                    "checkpoint_path": str(checkpoint),
                    "checkpoint_sha256": None,
                }

            def _run_supplements_for_verified_source(
                row: dict,
                source,
                paper_index: int,
                paper: PaperRequest,
                *,
                bound_si_only: bool = False,
            ) -> None:
                from aletheia_nexus.workbench.supplements import acquire_supplements

                try:
                    row.update(si_status="RUNNING", phase="正文已验证，正在获取附件")
                    if context:
                        context.progress(
                            paper_index - 1,
                            len(prepared),
                            item=row,
                            current=asdict(paper),
                            stage="获取 SI 与关联附件",
                        )
                    si = acquire_supplements(
                        source.pdf_path,
                        library=self.library,
                        browser_session=session if use_browser else None,
                        max_files=options["max_si_files"],
                        max_bytes=options["si_max_bytes"],
                        timeout=options["timeout"],
                        context=pumped_context,
                        auto_resume_interaction=automatic_wait,
                        interaction_timeout=options["interaction_timeout"],
                        **({"allow_fake_ip": True} if options["allow_fake_ip"] else {}),
                    )
                    row.update(si_status=si["status"], supplements=si)
                    if si.get("status") == "NEEDS_REVIEW" or si.get("needs_review"):
                        row["status"] = "NEEDS_REVIEW"
                        row["main_status"] = "VERIFIED"
                        row["si_status"] = "NEEDS_REVIEW"
                        row["needs_review"] = True
                        row["reason_code"] = (
                            si.get("reason_code") or "si_evidence_needs_review"
                        )
                        row["reason"] = (
                            si.get("reason")
                            or "SI 证据冲突或回执缺失，请人工核对；已保留已验证正文。"
                        )
                        if si.get("evidence_issue") is not None:
                            row["evidence_issue"] = si.get("evidence_issue")
                        row["phase"] = "SI 证据冲突，需要重新核对"
                        return
                except Exception as exc:
                    # SI is independent: never rewrite successful main state.
                    from .jobs import TaskCancelled

                    if isinstance(exc, TaskCancelled):
                        if context is not None:
                            context.record(
                                paper.key,
                                "VERIFIED",
                                main_status="VERIFIED",
                                si_status="CANCELLED",
                                request=asdict(paper),
                                pdf=str(source.pdf_path),
                                sidecar=str(source.sidecar_path),
                                pdf_sha256=source.pdf_sha256,
                                identity_verified=True,
                                folder=str(source.pdf_path.parent),
                                checkpoint=str(checkpoint),
                                supplements=_cancelled_supplements_summary(
                                    source.pdf_path, exc=exc
                                ),
                            )
                        raise
                    row.update(si_status="FAILED", si_error=type(exc).__name__)
                if (bound_si_only or recovery_scope == "si_only") and row.get(
                    "si_status"
                ) in {"NOT_REQUESTED", "NOT_ATTEMPTED"}:
                    row["status"] = "FAILED"
                    row["reason_code"] = (
                        row.get("reason_code") or "si_only_not_executed"
                    )
                    row["reason"] = (
                        "仅补取 SI 任务未执行实际的 SI 获取，已拒绝标记为完成。"
                    )
                    row["phase"] = "仅补取 SI 未执行"
                    return
                row["phase"] = (
                    "正文与附件获取结束"
                    if row["si_status"] == "COMPLETED"
                    else "正文已验证，未发现 SI"
                    if row["si_status"] == "SI_NOT_FOUND"
                    else "正文已验证，SI 已交付但清单持久化未完成"
                    if row["si_status"] == "PERSISTENCE_INCOMPLETE"
                    else "正文已验证，附件需核对"
                )

            def execute_paper(paper_index: int, paper: PaperRequest):
                nonlocal \
                    current, \
                    interaction_skipped, \
                    interaction_route, \
                    interaction_active
                current = paper
                interaction_skipped = False
                interaction_route = None
                interaction_active = False
                item_started = time.monotonic()
                is_bound_si_only = recovery_scope == "si_only" or bool(
                    main_bindings
                    and (
                        current.batch_key in main_bindings
                        or current.key in main_bindings
                    )
                )
                if is_bound_si_only:
                    if current.batch_key in upfront_blocked:
                        blocked_binding = upfront_blocked[current.batch_key]
                        needs_review_row = {
                            "id": current.key,
                            "request": asdict(current),
                            "status": "NEEDS_REVIEW",
                            "main_status": "NEEDS_REVIEW",
                            "si_status": "NOT_ATTEMPTED",
                            "needs_review": True,
                            "resumed": False,
                            "reused": False,
                            "phase": "需要重新核对",
                            "reason_code": "main_evidence_changed_needs_review",
                            "reason": "所选正文、来源记录、检查点或保存位置依据不可信或已发生变化，需要重新核对；已停止仅补取 SI，未自动重新下载正文。",
                            "pdf": blocked_binding.get("pdf_path")
                            if isinstance(blocked_binding, dict)
                            else None,
                            "sidecar": blocked_binding.get("sidecar_path")
                            if isinstance(blocked_binding, dict)
                            else None,
                            "folder": str(destination(self.root, current.folder)),
                            "checkpoint": str(checkpoint),
                            "attempts": 0,
                        }
                        return needs_review_row, None
                    binding = _resolve_binding_for_item(current)
                    try:
                        if binding is None:
                            raise ValueError(
                                "缺少正文绑定记录或已核验的检查点记录，无法继续仅补取 SI。"
                            )
                        is_lib_paper_binding = (
                            isinstance(binding, dict)
                            and binding.get("binding_mode") == "library_paper_id"
                            and isinstance(binding.get("paper_id"), str)
                            and bool(binding.get("paper_id", "").strip())
                            and binding.get("checkpoint_path") is None
                            and checkpoint_source is None
                            and getattr(self, "library", None) is not None
                        )
                        source = validate_bound_main_source(
                            binding,
                            self,
                            request=current,
                            check_checkpoint=not is_lib_paper_binding,
                            checkpoint_path=checkpoint,
                        )
                    except (ValueError, OSError):
                        needs_review_row = {
                            "id": current.key,
                            "request": asdict(current),
                            "status": "NEEDS_REVIEW",
                            "main_status": "NEEDS_REVIEW",
                            "si_status": "NOT_ATTEMPTED",
                            "needs_review": True,
                            "resumed": False,
                            "reused": False,
                            "phase": "需要重新核对",
                            "reason_code": "main_evidence_changed_needs_review",
                            "reason": "所选正文、来源记录、哈希或保存位置已发生变化，需要重新核对；已停止仅补取 SI，未自动重新下载正文。",
                            "pdf": binding.get("pdf_path")
                            if isinstance(binding, dict)
                            else None,
                            "sidecar": binding.get("sidecar_path")
                            if isinstance(binding, dict)
                            else None,
                            "folder": str(destination(self.root, current.folder)),
                            "checkpoint": str(checkpoint),
                            "attempts": 0,
                        }
                        return needs_review_row, None

                    row = {
                        "id": current.key,
                        "request": asdict(current),
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "phase": "正文核验完成",
                        "reason": _MAIN_REASONS["VERIFIED"],
                        "reason_code": None,
                        "message": _MAIN_REASONS["VERIFIED"],
                        "base_status": None,
                        "source": None,
                        "source_kind": None,
                        "route": None,
                        "attempts": 0,
                        "retry_count": 0,
                        "error": None,
                        "diagnostics": [],
                        "diagnostics_truncated": False,
                        "resumed": True,
                        "reused": False,
                        "elapsed_seconds": time.monotonic() - item_started,
                        "folder": str(source.pdf_path.parent),
                        "checkpoint": str(checkpoint),
                        "si_status": "NOT_ATTEMPTED",
                        "pdf": str(source.pdf_path),
                        "sidecar": str(source.sidecar_path),
                        "pdf_sha256": source.pdf_sha256,
                        "identity_verified": True,
                    }
                    if source.title:
                        row.update(title=source.title, title_original=source.title)
                    recorded = json.loads(source.sidecar_path.read_text("utf-8"))
                    route = _diagnostic_url(
                        (recorded.get("access") or {}).get("source_page_url")
                        or (recorded.get("candidate") or {}).get("url")
                        or (recorded.get("retrieval") or {}).get("final_url")
                    )
                    if route:
                        row.update(route=route, source=urlsplit(route).hostname)
                    row["source_kind"] = (
                        "公共来源"
                        if recorded.get("schema")
                        == "aletheia-nexus/acquisition-record/v1"
                        else "原始获取来源（已复核）"
                    )
                    if (
                        si_snap := binding.get("si_evidence_snapshot")
                        if isinstance(binding, dict)
                        else None
                    ) and isinstance(si_snap, dict):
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
                                and it.get("path")
                            ],
                        }
                        if si_snap.get("resolved_inventory_path"):
                            snap_dict["inventory_path"] = si_snap[
                                "resolved_inventory_path"
                            ]
                        si_supp_data: dict[str, Any] | None = snap_dict
                    else:
                        si_supp_data = None
                    ev_root = (
                        lib_root_resolved
                        if getattr(self, "library", None) is not None
                        and source.pdf_path.resolve().is_relative_to(lib_root_resolved)
                        else self.root
                    )
                    si_ev = verify_bound_supplements(
                        source,
                        si_supp_data,
                        library=self.library,
                        root=ev_root,
                        include_si=bool(options["include_si"]),
                    )
                    # Detect post-preview tampering / corruption / hash mismatch on entries that were valid at preview time
                    preview_tamper_issue: str | None = None
                    if isinstance(si_snap, dict):
                        preview_valid_entries = [
                            it
                            for it in (si_snap.get("items") or ())
                            if isinstance(it, dict)
                            and it.get("valid") is True
                            and (it.get("resolved_path") or it.get("path"))
                        ]
                        if preview_valid_entries:
                            cur_by_path: dict[str, dict[str, Any]] = {}
                            for cur_it in si_ev.get("resolved_items") or ():
                                if not isinstance(cur_it, dict):
                                    continue
                                for pfield in (
                                    "resolved_path",
                                    "historical_path",
                                    "path",
                                ):
                                    pval = cur_it.get(pfield)
                                    if isinstance(pval, str) and pval:
                                        try:
                                            pkey = os.path.normcase(
                                                str(Path(pval).resolve())
                                            )
                                        except OSError:
                                            pkey = os.path.normcase(pval)
                                        cur_by_path.setdefault(pkey, cur_it)
                            for pv_it in preview_valid_entries:
                                raw_p = str(
                                    pv_it.get("resolved_path") or pv_it.get("path")
                                )
                                try:
                                    pkey = os.path.normcase(str(Path(raw_p).resolve()))
                                except OSError:
                                    pkey = os.path.normcase(raw_p)
                                cur_match = cur_by_path.get(pkey)
                                if (
                                    cur_match is None
                                    or cur_match.get("valid") is not True
                                ):
                                    preview_tamper_issue = (
                                        (
                                            cur_match.get("file_issue")
                                            or cur_match.get("receipt_issue")
                                        )
                                        if isinstance(cur_match, dict)
                                        else "MISSING_FILE"
                                    ) or "CORRUPT_FILE"
                                    break
                                pv_sha = pv_it.get("sha256")
                                if (
                                    isinstance(pv_sha, str)
                                    and pv_sha
                                    and cur_match.get("sha256") != pv_sha
                                ):
                                    preview_tamper_issue = "CORRUPT_FILE"
                                    break
                    if (
                        si_ev["category"] == "NEEDS_REVIEW"
                        or preview_tamper_issue is not None
                    ):
                        eff_issue = preview_tamper_issue or si_ev.get("evidence_issue")
                        eff_code = (
                            "si_file_changed_after_preview"
                            if preview_tamper_issue is not None
                            and si_ev["category"] != "NEEDS_REVIEW"
                            else (
                                si_ev.get("reason_code") or "si_evidence_needs_review"
                            )
                        )
                        eff_reason = (
                            "预览后 SI 附件物理文件或哈希已被篡改或缺失，已停止仅补取 SI；请人工核对原附件后重新预览。"
                            if preview_tamper_issue is not None
                            and si_ev["category"] != "NEEDS_REVIEW"
                            else (
                                si_ev.get("reason")
                                or "SI 证据在排队或执行前发生变化或存在冲突，请人工核对。"
                            )
                        )
                        row.update(
                            status="NEEDS_REVIEW",
                            main_status="VERIFIED",
                            si_status="NEEDS_REVIEW",
                            needs_review=True,
                            phase="SI 证据冲突，需要重新核对",
                            reason_code=eff_code,
                            reason=eff_reason,
                            evidence_issue=eff_issue,
                            supplements={
                                "status": "NEEDS_REVIEW",
                                "needs_review": True,
                                "reason_code": eff_code,
                                "reason": eff_reason,
                                "evidence_issue": eff_issue,
                                "evidence_status": "NEEDS_REVIEW"
                                if preview_tamper_issue is not None
                                else si_ev.get("evidence_status"),
                                "resolved_items": si_ev.get("resolved_items") or [],
                                "inventory_path": si_ev.get("resolved_inventory_path"),
                                "errors": [
                                    {
                                        "status": eff_issue or "NEEDS_REVIEW",
                                        "reason": eff_reason,
                                    }
                                ],
                            },
                        )
                        return row, None
                    if (self.root / "SI" / "independent").is_dir():
                        from .standalone_supplements import StandaloneSupplementService

                        try:
                            row["independent_si_binding"] = StandaloneSupplementService(
                                self.library
                            ).bind(source.pdf_path)
                        except Exception as exc:
                            row["independent_si_binding"] = {
                                "status": "FAILED",
                                "error": type(exc).__name__,
                            }
                    _run_supplements_for_verified_source(
                        row, source, paper_index, paper, bound_si_only=True
                    )
                    connection = (
                        session.connection_diagnostic if session is not None else None
                    )
                    si_connection_failed = any(
                        diagnostic.get("status") == "BROWSER_CONNECTION_UNAVAILABLE"
                        for diagnostic in (row.get("supplements") or {}).get(
                            "diagnostics", ()
                        )
                        if isinstance(diagnostic, dict)
                    )
                    if connection and si_connection_failed:
                        row["browser_connection"] = connection
                    if on_item is not None and row.get("status") == "VERIFIED":
                        if context is not None and _accepts_kwarg(on_item, "context"):
                            updated = on_item(
                                row,
                                context=pumped_context,
                            )
                        else:
                            updated = on_item(row)
                        if updated is not None:
                            row = updated
                    return row, None

                if recovery_scope == "si_only":
                    raise RuntimeError(
                        "Invariant violation: si_only recovery must never invoke main acquisition"
                    )
                kwargs = {
                    "output_dir": self.root,
                    "checkpoint_path": None if exec_ckpt_corrupt else checkpoint,
                    "resume": options["resume"],
                    "refresh": refresh,
                    "verified_cache": verified_cache,
                    "max_item_attempts": options["max_item_attempts"],
                    "retry_backoff": options["retry_backoff"],
                    **engine_options,
                }
                # Public-only ignores browser access exactly as the engine does.
                kwargs["browser_session"] = session
                try:
                    result = acquire_full_text_batch_maximized([current], **kwargs)
                    item = result.items[0]
                except _SkipInteraction:
                    item = SimpleNamespace(
                        status="SKIPPED",
                        result=None,
                        verified_path=None,
                        attempts=None,
                        error="user_skipped_interaction",
                        resumed=False,
                        elapsed_seconds=time.monotonic() - item_started,
                    )
                except _CancelAcquisition as stopped:
                    if context:
                        context.record(
                            current.key,
                            "CANCELLED",
                            main_status="CANCELLED",
                            phase="人工验证时取消",
                            reason=_MAIN_REASONS["CANCELLED"],
                            request=asdict(current),
                            route=interaction_route,
                            folder=str(destination(self.root, current.folder)),
                            checkpoint=str(checkpoint),
                            attempts=None,
                        )
                    raise stopped.original
                except _BrowserWaitFailed as stopped:
                    reason = (
                        "人工验证期间无法继续处理浏览器事件，已停止调度；"
                        "请检查浏览器窗口后创建恢复任务。"
                    )
                    if context:
                        context.record(
                            current.key,
                            "ERROR",
                            main_status="ERROR",
                            phase="人工验证浏览器事件处理失败",
                            reason=reason,
                            error_type=type(stopped.original).__name__,
                            request=asdict(current),
                            route=interaction_route,
                            folder=str(destination(self.root, current.folder)),
                            checkpoint=str(checkpoint),
                        )
                    raise ValueError(reason) from None
                if interaction_active:
                    context.finish_interaction("acquisition_returned")
                    interaction_active = False
                row = {
                    "id": current.key,
                    "request": asdict(current),
                    "status": _value(item.status),
                    **_outcome(item),
                    "resumed": item.resumed,
                    "reused": getattr(item, "reused", False),
                    "elapsed_seconds": item.elapsed_seconds,
                    "folder": str(destination(self.root, current.folder)),
                    "checkpoint": str(checkpoint),
                    "si_status": "NOT_ATTEMPTED"
                    if options["include_si"]
                    else "NOT_REQUESTED",
                }
                if interaction_skipped or (
                    options["interaction_policy"] == "skip"
                    and row["status"] in {"INTERACTION_REQUIRED", "AUTH_REQUIRED"}
                ):
                    prior_reason = (
                        row["reason"]
                        if row["status"] != "SKIPPED"
                        else "在人工登录或验证阶段停止当前论文。"
                    )
                    row.update(
                        status="SKIPPED",
                        main_status="SKIPPED",
                        acquisition_status=_value(item.status),
                        phase="人工验证时跳过",
                        reason=prior_reason + " " + _MAIN_REASONS["SKIPPED"],
                        reason_code="user_skipped_interaction",
                    )
                    if interaction_route:
                        row.update(
                            route=interaction_route,
                            source=urlsplit(interaction_route).hostname,
                            source_kind="浏览器来源",
                        )
                if item.verified_path:
                    if not Path(item.verified_path).resolve().is_relative_to(
                        self.root
                    ) or not acquisition_sidecar_path(
                        item.verified_path
                    ).resolve().is_relative_to(self.root):
                        raise ValueError("acquisition output outside library")
                    source = validate_parser_input(
                        item.verified_path, requested_doi=current.doi or item.doi
                    )
                    if (
                        source.document_role != "ARTICLE"
                        or source.identity_basis != "acquisition_verified"
                    ):
                        raise ValueError(
                            "acquisition engine returned an unverified main document"
                        )
                    row.update(
                        pdf=str(source.pdf_path),
                        sidecar=str(source.sidecar_path),
                        pdf_sha256=source.pdf_sha256,
                        identity_verified=True,
                        folder=str(source.pdf_path.parent),
                    )
                    if source.title:
                        # Display the recorded original title without changing
                        # the immutable DOI-only request or making a new query.
                        row.update(title=source.title, title_original=source.title)
                    recorded = json.loads(source.sidecar_path.read_text("utf-8"))
                    route = _diagnostic_url(
                        (recorded.get("access") or {}).get("source_page_url")
                        or (recorded.get("candidate") or {}).get("url")
                        or (recorded.get("retrieval") or {}).get("final_url")
                    )
                    if route:
                        row.update(route=route, source=urlsplit(route).hostname)
                    if not row.get("source_kind"):
                        row["source_kind"] = (
                            "公共来源"
                            if recorded.get("schema")
                            == "aletheia-nexus/acquisition-record/v1"
                            else "原始获取来源（已复核）"
                        )
                    bibliography = self._store_bibliography(item, source)
                    if bibliography is not None:
                        row["bibliography"] = bibliography
                    if (self.root / "SI" / "independent").is_dir():
                        from .standalone_supplements import StandaloneSupplementService

                        try:
                            row["independent_si_binding"] = StandaloneSupplementService(
                                self.library
                            ).bind(source.pdf_path)
                        except Exception as exc:
                            row["independent_si_binding"] = {
                                "status": "FAILED",
                                "error": type(exc).__name__,
                            }
                    if options["include_si"]:
                        _run_supplements_for_verified_source(
                            row, source, paper_index, current
                        )
                connection = (
                    session.connection_diagnostic if session is not None else None
                )
                si_connection_failed = any(
                    diagnostic.get("status") == "BROWSER_CONNECTION_UNAVAILABLE"
                    for diagnostic in (row.get("supplements") or {}).get(
                        "diagnostics", ()
                    )
                    if isinstance(diagnostic, dict)
                )
                # A previous paper's failed session is not a failure of this
                # paper when its public main/SI routes completed independently.
                if connection and (
                    row["status"] == "BROWSER_UNAVAILABLE" or si_connection_failed
                ):
                    row["browser_connection"] = connection
                    if row["status"] == "BROWSER_UNAVAILABLE":
                        row.update(
                            reason=connection["message"],
                            message=connection["message"],
                            reason_code=connection["code"],
                        )
                if on_item is not None:
                    if context is not None and _accepts_kwarg(on_item, "context"):
                        updated = on_item(
                            row,
                            context=pumped_context,
                        )
                    else:
                        updated = on_item(row)
                    if updated is not None:
                        row = updated
                return row, item

            for index, current in enumerate(prepared, 1):
                if context:
                    _call_checkpoint(context, session_pump)
                    if context.should_skip(current.key):
                        row = {
                            "id": current.key,
                            "status": "SKIPPED",
                            "request": asdict(current),
                            "main_status": "SKIPPED",
                            "si_status": "NOT_ATTEMPTED"
                            if options["include_si"]
                            else "NOT_REQUESTED",
                            "phase": "调度前跳过",
                            "reason": _MAIN_REASONS["SKIPPED"],
                            "reason_code": "user_skipped_before_dispatch",
                            "attempts": 0,
                            "retry_count": 0,
                            "folder": str(destination(self.root, current.folder)),
                            "checkpoint": str(checkpoint),
                        }
                        items.append(row)
                        context.record(
                            current.key,
                            "SKIPPED",
                            **{
                                k: v
                                for k, v in row.items()
                                if k not in {"id", "status"}
                            },
                        )
                        continue
                    context.progress(
                        index - 1,
                        len(prepared),
                        stage="acquisition",
                        task_phase="acquisition",
                        current=asdict(current),
                    )
                if index > 1 and options["bulk_interval"]:
                    deadline = time.monotonic() + options["bulk_interval"]
                    pump = session_pump
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        if context:
                            _call_checkpoint(context, pump)
                        slice_seconds = min(0.2, max(0.0, deadline - time.monotonic()))
                        if slice_seconds > 0:
                            if callable(pump):
                                pump(slice_seconds)
                            else:
                                time.sleep(slice_seconds)
                row, item = execute_paper(index, current)
                slot_index = len(items)
                items.append(row)
                if (
                    row["status"] in {"INTERACTION_REQUIRED", "AUTH_REQUIRED"}
                    and not options["public_only"]
                    and options["browser_enabled"]
                    and options["interaction_policy"] != "skip"
                    and row.get("reason_code") != "user_skipped_interaction"
                ):
                    gate_domains = _item_domains(row, item)
                    if gate_domains or current.doi:
                        deferred_gates.append(
                            (slot_index, current, gate_domains, row["status"])
                        )
                elif row["status"] == "VERIFIED":
                    verified_domains.update(_item_domains(row, item))
                if context:
                    context.record(
                        current.key,
                        row["status"],
                        **{k: v for k, v in row.items() if k not in {"id", "status"}},
                    )
                    context.progress(
                        index, len(prepared), item=row, stage="acquisition"
                    )
                    _call_checkpoint(context, session_pump)
                if (
                    row["status"]
                    in {
                        "INTERACTION_REQUIRED",
                        "AUTH_REQUIRED",
                    }
                    and options["interaction_policy"] in {"pause", "wait"}
                    and not automatic_wait
                ):
                    if context:
                        boundary_details = {
                            "paper": asdict(current),
                            "stage": "paper_boundary",
                            "status": row["status"],
                            "resume_instruction": "当前论文未获取，继续只调度后续；可使用相同检查点重试当前项。",
                        }
                        if use_browser and session is not None:
                            boundary_details["browser_session"] = (
                                _browser_session_label(session)
                            )
                        context.wait_interaction(
                            boundary_details,
                            timeout=options["interaction_timeout"] or None,
                            pump=session_pump,
                        )
                    else:
                        return {
                            "status": "WAITING_INTERACTION",
                            "items": items,
                            "checkpoint": str(checkpoint),
                            "remaining": [asdict(p) for p in prepared[index:]],
                            "relocations": relocations,
                        }

            # End-of-batch single revisit for earlier gated items on domains where
            # a later item in the same batch succeeded (or session auth cleared).
            ready_check = getattr(session, "interaction_ready", None)
            for (
                slot_index,
                deferred_request,
                gate_domains,
                initial_gate_status,
            ) in deferred_gates:
                if deferred_request.key in revisited_keys:
                    continue
                same_domain_cleared = any(
                    _domains_match(gate_host, verified_host)
                    for gate_host in gate_domains
                    for verified_host in verified_domains
                )
                session_ready = bool(
                    deferred_request.doi
                    and callable(ready_check)
                    and ready_check(deferred_request.doi)
                )
                if not (same_domain_cleared or session_ready):
                    continue
                revisited_keys.add(deferred_request.key)
                if context:
                    _call_checkpoint(context, session_pump)
                    context.progress(
                        slot_index,
                        len(prepared),
                        stage="acquisition",
                        task_phase="acquisition",
                        current=asdict(deferred_request),
                    )
                fresh_row, fresh_item = execute_paper(slot_index + 1, deferred_request)
                trigger = (
                    "same_domain_cleared" if same_domain_cleared else "session_ready"
                )
                audit_entry = {
                    "triggered": True,
                    "trigger": trigger,
                    "attempt_count": 1,
                    "initial_status": initial_gate_status,
                    "final_status": fresh_row.get("status"),
                    "domains": sorted(gate_domains),
                }
                fresh_row["deferred_revisit"] = dict(audit_entry)
                deferred_revisits.append(
                    {"request_key": deferred_request.key, **audit_entry}
                )
                items[slot_index] = fresh_row
                if fresh_row["status"] == "VERIFIED":
                    verified_domains.update(_item_domains(fresh_row, fresh_item))
                if context:
                    context.record(
                        deferred_request.key,
                        fresh_row["status"],
                        **{
                            k: v
                            for k, v in fresh_row.items()
                            if k not in {"id", "status"}
                        },
                    )
                    context.progress(
                        len(prepared),
                        len(prepared),
                        item=fresh_row,
                        stage="acquisition",
                    )
                    _call_checkpoint(context, session_pump)
        # Batch-end live re-verification across all earlier verified papers before settlement
        lib_rows_by_path: dict[str, dict[str, Any]] | None = None
        if getattr(self, "library", None) is not None and hasattr(self.library, "scan"):
            try:
                scan_res = self.library.scan() or {}
                lib_rows_by_path = {
                    os.path.normcase(str(Path(it["pdf_path"]).resolve())): it
                    for it in (scan_res.get("items") or ())
                    if isinstance(it, dict) and isinstance(it.get("pdf_path"), str)
                }
            except Exception:
                lib_rows_by_path = None
        for row in items:
            if not isinstance(row, dict) or row.get("status") != "VERIFIED":
                continue
            raw_pdf = row.get("pdf")
            if not isinstance(raw_pdf, str) or not raw_pdf:
                continue
            raw_sidecar = row.get("sidecar")
            req_raw = row.get("request")
            req_obj: dict[str, Any] = req_raw if isinstance(req_raw, dict) else {}
            checked_source = None
            main_valid = True
            try:
                pdf_p = Path(raw_pdf)
                if pdf_p.is_symlink() or (
                    hasattr(pdf_p, "is_junction") and pdf_p.is_junction()
                ):
                    main_valid = False
                else:
                    checked_source = validate_parser_input(
                        pdf_p,
                        requested_doi=req_obj.get("doi"),
                        sidecar_path=raw_sidecar
                        if isinstance(raw_sidecar, str) and raw_sidecar
                        else None,
                    )
                    if (
                        checked_source.document_role != "ARTICLE"
                        or checked_source.identity_basis != "acquisition_verified"
                    ):
                        main_valid = False
                    elif (
                        isinstance(row.get("pdf_sha256"), str)
                        and row["pdf_sha256"]
                        and checked_source.pdf_sha256 != row["pdf_sha256"]
                    ):
                        main_valid = False
                    elif lib_rows_by_path is not None:
                        norm_pdf_key = os.path.normcase(
                            str(checked_source.pdf_path.resolve())
                        )
                        lib_row = lib_rows_by_path.get(norm_pdf_key)
                        if lib_row is not None and (
                            lib_row.get("pdf_sha256") != checked_source.pdf_sha256
                            or (
                                isinstance(lib_row.get("sidecar_path"), str)
                                and Path(lib_row["sidecar_path"]).resolve()
                                != checked_source.sidecar_path.resolve()
                            )
                        ):
                            main_valid = False
            except (OSError, ValueError):
                main_valid = False
            if not main_valid or checked_source is None:
                row["status"] = "NEEDS_REVIEW"
                row["main_status"] = "NEEDS_REVIEW"
                row["needs_review"] = True
                row["reason_code"] = "main_evidence_changed_needs_review"
                row["reason"] = (
                    "批次结束核验发现已获取正文或来源记录发生变化或缺失，需要重新核对；未自动重新下载正文。"
                )
                row["phase"] = "需要重新核对"
                continue

            row.pop("si_task_status", None)
            orig_si_status = row.get("si_status")
            if options["include_si"] and orig_si_status not in {
                None,
                "NOT_REQUESTED",
                "NOT_ATTEMPTED",
            }:
                supp = row.get("supplements")
                if isinstance(supp, dict):
                    has_si_evidence = (
                        "inventory_path" in supp
                        or "inventory_persisted" in supp
                        or any(
                            isinstance(it, dict)
                            and isinstance(it.get("source_record"), str)
                            and bool(it.get("source_record"))
                            for it in (supp.get("items") or ())
                        )
                    )
                    if has_si_evidence:
                        ev_root = (
                            lib_root_resolved
                            if getattr(self, "library", None) is not None
                            and checked_source.pdf_path.resolve().is_relative_to(
                                lib_root_resolved
                            )
                            else self.root
                        )
                        si_ev = verify_bound_supplements(
                            checked_source,
                            supp,
                            library=self.library,
                            root=ev_root,
                            include_si=True,
                        )
                        # Recompute after readback. A stale completion flag must not
                        # survive an in-flight change to a file, binding or receipt.
                        clear_delivery_summary(supp)
                        delivery_fields = verified_delivery_fields(si_ev, supp)
                        if (
                            delivery_fields
                            and orig_si_status == "PARTIAL"
                            and not row.get("needs_review")
                        ):
                            supp.update(delivery_fields)
                            row["phase"] = "所选附件已核验，部分来源未核完"
                            row["si_task_status"] = "COMPLETED"
                        ev_issue = si_ev.get("evidence_issue")
                        disk_degraded_issue = ev_issue in {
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
                        if si_ev["category"] != "COMPLETE" and (
                            si_ev["category"] == "NEEDS_REVIEW"
                            or orig_si_status in {"COMPLETED", "SI_NOT_FOUND"}
                            or disk_degraded_issue
                        ):
                            resolved_list = si_ev.get("resolved_items") or []
                            invalid_by_sr = {}
                            invalid_by_path = {}
                            for ri in resolved_list:
                                if (
                                    not isinstance(ri, dict)
                                    or ri.get("valid") is not False
                                ):
                                    continue
                                if (
                                    isinstance(ri.get("source_record"), str)
                                    and ri["source_record"]
                                ):
                                    invalid_by_sr[
                                        os.path.normcase(
                                            str(Path(ri["source_record"]).resolve())
                                        )
                                    ] = ri
                                for pkey in (
                                    "resolved_path",
                                    "historical_path",
                                    "path",
                                ):
                                    pval = ri.get(pkey)
                                    if isinstance(pval, str) and pval:
                                        invalid_by_path[
                                            os.path.normcase(str(Path(pval).resolve()))
                                        ] = ri
                            if isinstance(supp.get("items"), list):
                                for idx_att, att in enumerate(supp["items"]):
                                    if not isinstance(att, dict) or att.get(
                                        "status"
                                    ) not in {
                                        "SAVED",
                                        "REUSED",
                                    }:
                                        continue
                                    matched_ri = None
                                    if (
                                        isinstance(att.get("source_record"), str)
                                        and att["source_record"]
                                    ):
                                        matched_ri = invalid_by_sr.get(
                                            os.path.normcase(
                                                str(
                                                    Path(att["source_record"]).resolve()
                                                )
                                            )
                                        )
                                    if (
                                        matched_ri is None
                                        and isinstance(att.get("path"), str)
                                        and att["path"]
                                    ):
                                        matched_ri = invalid_by_path.get(
                                            os.path.normcase(
                                                str(Path(att["path"]).resolve())
                                            )
                                        )
                                    if matched_ri is not None:
                                        r_iss = matched_ri.get("receipt_issue")
                                        f_iss = matched_ri.get("file_issue")
                                        if (
                                            r_iss is not None
                                            or f_iss == "FILE_CONFLICT"
                                        ):
                                            supp["items"][idx_att] = {
                                                **att,
                                                "status": "NEEDS_REVIEW",
                                                "reason": r_iss or f_iss,
                                                "needs_review": True,
                                            }
                                        else:
                                            supp["items"][idx_att] = {
                                                **att,
                                                "status": "FAILED",
                                                "error": f_iss or "EVIDENCE_INVALID",
                                            }
                            if si_ev["category"] == "NEEDS_REVIEW":
                                row["status"] = "NEEDS_REVIEW"
                                row["main_status"] = "VERIFIED"
                                row["si_status"] = "NEEDS_REVIEW"
                                row["needs_review"] = True
                                if ev_issue is not None:
                                    row["evidence_issue"] = ev_issue
                                row["reason_code"] = (
                                    si_ev.get("reason_code")
                                    or "si_evidence_needs_review"
                                )
                                row["reason"] = (
                                    si_ev.get("reason")
                                    or "批次结束核验发现 SI 证据冲突或回执缺失，请人工核对；已保留已验证正文。"
                                )
                                row["phase"] = "SI 证据冲突，需要重新核对"
                                supp["status"] = "NEEDS_REVIEW"
                                supp["needs_review"] = True
                                supp["resolved_items"] = resolved_list
                            else:
                                new_si = str(si_ev.get("si_status") or "")
                                if new_si in {"COMPLETED", "SI_NOT_FOUND", ""}:
                                    new_si = (
                                        "PARTIAL"
                                        if orig_si_status == "COMPLETED"
                                        else "FAILED"
                                    )
                                row["si_status"] = new_si
                                row["needs_review"] = True
                                if ev_issue is not None:
                                    row["evidence_issue"] = ev_issue
                                row["phase"] = "正文已验证，批次结束 SI 核验需核对"
                                supp["status"] = new_si
                                supp["needs_review"] = True
                                supp["resolved_items"] = resolved_list
                                if ev_issue:
                                    supp.setdefault("errors", []).append(
                                        {"status": ev_issue}
                                    )

        successes = sum(i["status"] == "VERIFIED" for i in items)
        needs_review = any(
            row.get("status") == "NEEDS_REVIEW" or bool(row.get("needs_review"))
            for row in items
        )
        persistence_incomplete_items = [
            row
            for row in items
            if row.get("si_status") == "PERSISTENCE_INCOMPLETE"
            or (row.get("supplements") or {}).get("inventory_persisted") is False
        ]
        coverage_warnings = sum(
            row.get("status") == "VERIFIED" and row.get("si_task_status") == "COMPLETED"
            for row in items
        )
        incomplete_si = [
            row["id"]
            for row in items
            if options["include_si"]
            and row["status"] == "VERIFIED"
            and row.get("si_task_status") != "COMPLETED"
            and (
                row.get("si_status") not in {"COMPLETED", "SI_NOT_FOUND"}
                or (row.get("supplements") or {}).get("truncated", False)
                or (row.get("supplements") or {}).get("inventory_persisted") is False
            )
        ]

        def _si_item_has_delivery(row: dict) -> bool:
            if row.get("status") != "VERIFIED":
                return False
            if row.get("si_status") in {
                "COMPLETED",
                "SI_NOT_FOUND",
                "PERSISTENCE_INCOMPLETE",
            }:
                return True
            supp = row.get("supplements") or {}
            return any(
                isinstance(att, dict) and att.get("status") in {"SAVED", "REUSED"}
                for att in (supp.get("items") or [])
            )

        if recovery_scope == "si_only":
            all_si_complete = len(items) == len(prepared) and all(
                row.get("status") == "VERIFIED"
                and (row.get("si_task_status") or row.get("si_status"))
                in {"COMPLETED", "SI_NOT_FOUND"}
                and not (row.get("supplements") or {}).get("truncated", False)
                and (row.get("supplements") or {}).get("inventory_persisted")
                is not False
                for row in items
            )
            any_si_progress = any(_si_item_has_delivery(row) for row in items)
            batch_status = (
                "COMPLETED"
                if all_si_complete
                else "PARTIAL"
                if any_si_progress
                else "FAILED"
            )
        else:
            batch_status = (
                "COMPLETED"
                if successes == len(prepared) and not incomplete_si
                else "PARTIAL"
                if successes
                else "FAILED"
            )
        warnings: list[str] = []
        if coverage_warnings:
            warnings.append(
                f"{coverage_warnings} 篇已取得并核验所选附件，部分来源未核完。可按需继续查找。"
            )
        if persistence_incomplete_items:
            saved_files = 0
            err_types: list[str] = []
            for p_row in persistence_incomplete_items:
                supp = p_row.get("supplements") or {}
                item_saved = sum(
                    1
                    for att in (supp.get("items") or [])
                    if isinstance(att, dict)
                    and att.get("status") in {"SAVED", "REUSED"}
                )
                if not item_saved:
                    inv_counts = (supp.get("inventory") or {}).get("counts") or {}
                    item_saved = int(inv_counts.get("unique_delivered_files") or 0)
                saved_files += item_saved
                inv_err = supp.get("inventory_error")
                if isinstance(inv_err, dict) and inv_err.get("error"):
                    err_types.append(str(inv_err["error"]))
            err_desc = (
                "、".join(dict.fromkeys(err_types)) or "SI_INVENTORY_WRITE_FAILED"
            )
            warnings.append(
                f"正文验证结果保留；已保存 {saved_files} 份 SI 附件与单件回执，但 {len(persistence_incomplete_items)} 篇论文的批次清单（.si-inventory.json）持久化未完成（{err_desc}）。恢复目录写入权限后可通过恢复入口重建清单，无需重复下载。"
            )
        other_incomplete = [
            rid
            for rid in incomplete_si
            if rid not in {r["id"] for r in persistence_incomplete_items}
        ]
        if other_incomplete:
            warnings.append(
                f"正文验证结果保留；{len(other_incomplete)} 篇论文的 SI 未完整取得或无法确认覆盖，请查看逐篇附件状态与诊断。"
            )
        return {
            "status": batch_status,
            "items": items,
            "checkpoint": str(checkpoint),
            "total": len(prepared),
            "success": successes,
            "si_incomplete_count": len(incomplete_si),
            "si_coverage_warning_count": coverage_warnings,
            "strict_status": "PARTIAL"
            if coverage_warnings and batch_status == "COMPLETED"
            else batch_status,
            "needs_review": needs_review,
            "persistence_incomplete": bool(persistence_incomplete_items),
            "recovery_scope": recovery_scope,
            "warnings": warnings,
            "network_access": True,
            "model_calls": 0,
            "relocations": relocations,
            "deferred_revisits": deferred_revisits,
        }


class _SkipInteraction(BaseException):
    """Private cooperative signal; bypass legacy Exception-as-retry handlers."""


class _CancelAcquisition(BaseException):
    def __init__(self, original):
        self.original = original


class _BrowserWaitFailed(BaseException):
    def __init__(self, original):
        self.original = original
