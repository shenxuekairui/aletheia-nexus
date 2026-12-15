"""DOI-linked attachments without a fabricated main PDF or parser identity."""

from __future__ import annotations

import hashlib
import html
import inspect
import json
import math
import re
import unicodedata
import zipfile
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from aletheia_nexus.acquire.discovery import discover_openalex
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
from aletheia_nexus.acquire.fulltext.pmc_cloud import _pmc_ids, _version_prefixes
from aletheia_nexus.acquire.fulltext.resolution.parser import parse_html
from aletheia_nexus.acquire.metadata import get_metadata
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.urls import redact_url_for_record

from .settings import atomic_json
from .supplement_figshare import PUBLISHERS
from .supplement_interaction import (
    SIInteraction,
    SIWaitStopped,
    _browser_session_label,
)
from .supplement_inventory import (
    DELIVERED,
    candidate_id,
    incomplete_discovery_errors,
    preserve_verified_inventory_on_cancel,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)
from .supplement_repositories import _title
from .supplements import (
    _SUFFIXES,
    _is_attachment_too_large,
    _is_reparse,
    _load_existing_inventory,
    _oversized_attachment,
    _retrieve_official_file,
    _validate_attachment,
    _write_new_json,
    discover_supplement_candidates,
    supplement_outcome,
    validate_downloaded_attachment,
)

SCHEMA = "aletheia-nexus/standalone-attachment-source/v1"
ROOT = Path("SI") / "independent"
ROLES = {"SUPPLEMENT", "SOURCE_DATA", "REPORTING_SUMMARY", "PEER_REVIEW"}
_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*|10\.\d{4,9}/)", re.I
)
_LATEX_VARIANT_GREEK_RE = re.compile(
    r"\\var(epsilon|phi|theta|rho|sigma|pi|Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Upsilon|Phi|Psi|Omega)(?![A-Za-z])"
)
_LATEX_FONT_SWITCH_RE = re.compile(r"\{\\(?:rm|bf|it|tt|sf|sc|sl|cal)\b\s*")
_LATEX_FORMATTING_CMD_RE = re.compile(
    r"\\(?:mathrm|textrm|textnormal|text|textit|textbf|mathbf|mathit|mathsf|mathtt|mathcal|mathbb|boldsymbol|bm|emph|ce|textsubscript|textsuperscript|operatorname|rm|bf|it)\s*(?=\{)"
)
_GREEK_TO_ASCII = {
    "α": "alpha",
    "β": "beta",
    "γ": "gamma",
    "δ": "delta",
    "ε": "epsilon",
    "ζ": "zeta",
    "η": "eta",
    "θ": "theta",
    "ι": "iota",
    "κ": "kappa",
    "λ": "lambda",
    "μ": "mu",
    "µ": "mu",
    "ν": "nu",
    "ξ": "xi",
    "π": "pi",
    "ρ": "rho",
    "σ": "sigma",
    "ς": "sigma",
    "τ": "tau",
    "υ": "upsilon",
    "φ": "phi",
    "ϕ": "phi",
    "χ": "chi",
    "ψ": "psi",
    "ω": "omega",
    "ø": "o",
    "ł": "l",
    "đ": "d",
}


def is_doi_pseudo_title(title: str | None, doi: str | None) -> bool:
    """Return True when ``title`` is merely a bare DOI or DOI URL matching ``doi``."""
    if not isinstance(title, str) or not isinstance(doi, str):
        return False
    raw = title.strip()
    if not raw or not _DOI_PREFIX_RE.match(raw):
        return False
    try:
        return normalize_doi(raw) == normalize_doi(doi)
    except ValueError:
        return False


def normalize_requested_si_title(title: str | None, doi: str | None) -> str | None:
    """Strip empty or DOI-pseudo titles while preserving genuine user-supplied titles."""
    if not isinstance(title, str):
        return None
    cleaned = title.strip()
    if not cleaned:
        return None
    if is_doi_pseudo_title(cleaned, doi):
        return None
    return cleaned


def _standalone_failure_details(exc: Exception) -> dict[str, Any]:
    """Map standalone SI failure exceptions to safe, human-readable Chinese diagnostics."""
    err_type = type(exc).__name__
    msg = str(exc or "").strip()
    if isinstance(exc, ValueError) and (
        "requested SI title conflicts with DOI metadata" in msg
    ):
        return {
            "error": "requested_si_title_conflicts_with_doi_metadata",
            "error_type": err_type,
            "reason_code": "title_metadata_mismatch",
            "reason": (
                "所填论文标题与 DOI 官方元数据标题不一致，已拒绝继续发现附件；"
                "请留空标题仅提交 DOI，或核对并修正论文标题后重试。"
            ),
            "next_step": "留空标题仅提交 DOI，或核对并修正论文标题后重试。",
        }
    if isinstance(exc, ValueError) and "DOI metadata identity mismatch" in msg:
        return {
            "error": "doi_metadata_identity_mismatch",
            "error_type": err_type,
            "reason_code": "doi_metadata_mismatch",
            "reason": "元数据返回的 DOI 与输入不一致，已停止获取；请核对 DOI 拼写后重试。",
            "next_step": "核对 DOI 拼写后重试。",
        }
    if err_type == "AcquisitionUnsafeUrlError":
        return {
            "error": err_type,
            "error_type": err_type,
            "reason_code": "unsafe_url",
            "reason": (
                "目标地址未通过当前网络安全策略校验（如保留/本地地址或代理虚拟 IP），"
                "已拦截访问；请检查网络代理或 DNS 配置后重试。"
            ),
            "next_step": "检查网络代理或 DNS 配置后重试。",
        }
    safe_code = (
        msg
        if isinstance(exc, ValueError) and re.fullmatch(r"[a-z0-9_]+", msg)
        else err_type
    )
    return {
        "error": safe_code,
        "error_type": err_type,
        "reason_code": "standalone_si_failed",
        "reason": "独立 SI 获取失败；请核对 DOI、可选标题与网络/浏览器会话配置后重试。",
        "next_step": "核对 DOI、可选标题或网络/浏览器会话配置后重试。",
    }


def _now():
    return datetime.now(timezone.utc).isoformat()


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


def _raise_if_cancelled(
    context=None,
    *,
    cancel_check=None,
    cancel_event=None,
    pump=None,
):
    from aletheia_nexus.workbench.jobs import TaskCancelled

    if context is not None and callable(getattr(context, "checkpoint", None)):
        _call_checkpoint(context, pump=pump)
    if (cancel_event is not None and cancel_event.is_set()) or (
        callable(cancel_check) and cancel_check()
    ):
        raise TaskCancelled("cancelled_during_standalone_si")


def _id(doi, role, source_hash, digest):
    return (
        "si_"
        + hashlib.sha256(f"{doi}:{role}:{source_hash}:{digest}".encode()).hexdigest()[
            :24
        ]
    )


def _redact(value):
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return redact_url_for_record(value)
    return value


class StandaloneSupplementService:
    def __init__(self, library):
        self.library = library

    def _entry(self, record):
        record = self.library.path(record, existing=True)
        base = self.library.path(ROOT)
        if not record.is_relative_to(base):
            raise ValueError("standalone receipt is outside its storage directory")
        data = json.loads(record.read_text("utf-8"))
        if data.get("schema") != SCHEMA or data.get("association_status") != "DOI_ONLY":
            raise ValueError("invalid standalone receipt")
        doi = normalize_doi(data.get("doi"))
        if record.parent.name != hashlib.sha256(doi.encode()).hexdigest()[:16]:
            raise ValueError("standalone receipt DOI directory mismatch")
        name = data.get("file_name")
        if not isinstance(name, str) or Path(name).name != name or "\\" in name:
            raise ValueError("invalid standalone filename")
        path = self.library.path(record.parent / name, existing=True)
        if data.get("role") not in ROLES or sha256_file(path) != data.get("sha256"):
            raise ValueError("standalone file hash or role mismatch")
        suffix = path.suffix.lower()
        if suffix not in _SUFFIXES:
            raise ValueError("unsupported_attachment_extension")
        validation = _validate_attachment(path, suffix)
        expected = _id(doi, data["role"], data["source_url_sha256"], data["sha256"])
        if data.get("id") != expected or record.name != expected + ".standalone.json":
            raise ValueError("standalone receipt identity mismatch")
        entry = {
            "id": expected,
            "doi": doi,
            "title": data.get("title"),
            "role": data["role"],
            "path": str(path),
            "filename": name,
            "sha256": data["sha256"],
            "source_record": str(record),
            "source_record_sha256": sha256_file(record),
            "association_status": "DOI_ONLY",
            "parseable": False,
            "size_bytes": path.stat().st_size,
            "record": data,
        }
        if "unparseable_reason" in validation:
            entry["unparseable_reason"] = validation["unparseable_reason"]
        if "integrity_depth" in validation:
            entry["integrity_depth"] = validation["integrity_depth"]
        return entry

    def list(self, *, pending_only=False):
        base = self.library.path(ROOT)
        items, warnings = [], []
        if not base.exists():
            return {"items": [], "warnings": [], "pending": 0}
        state = self.library._load()
        bindings: dict[str, list[Any]] = {}
        for value in state.get("attachments", {}).values():
            for identifier in value.get("standalone_ids", []):
                bindings.setdefault(identifier, []).append(value["parent_id"])
        for record in sorted(base.glob("*/*.standalone.json")):
            try:
                item = self._entry(record)
                item.pop("record")
                item["bound_paper_ids"] = bindings.get(item["id"], [])
                if not pending_only or not item["bound_paper_ids"]:
                    items.append(item)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                zipfile.BadZipFile,
            ) as exc:
                warnings.append(
                    {"source_record": str(record), "error": type(exc).__name__}
                )
        return {
            "items": items,
            "warnings": warnings,
            "pending": sum(not item["bound_paper_ids"] for item in items),
        }

    def get(self, identifier):
        if not isinstance(identifier, str) or not re.fullmatch(
            r"si_[0-9a-f]{24}", identifier
        ):
            raise ValueError("invalid standalone attachment ID")
        records = list(
            self.library.path(ROOT).glob("*/" + identifier + ".standalone.json")
        )
        if len(records) != 1:
            raise ValueError("standalone attachment is missing or ambiguous")
        return self._entry(records[0])

    def _verified_doi_cache(self, doi):
        """Acquisition checks this DOI's receipts once, without sweeping the library."""
        directory = self.library.path(
            ROOT / hashlib.sha256(doi.encode()).hexdigest()[:16]
        )
        items, warnings = [], []
        for record in sorted(directory.glob("*.standalone.json")):
            try:
                item = self._entry(record)
                if item["doi"] != doi:
                    raise ValueError("standalone receipt belongs to another DOI")
                items.append(item)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                zipfile.BadZipFile,
            ) as exc:
                warnings.append(
                    {"source_record": str(record), "error": type(exc).__name__}
                )
        return items, warnings

    def _pmc_prefix(self, doi, timeout):
        ids = _pmc_ids(discover_openalex(doi, timeout=timeout))
        if not ids:
            return None
        if len(ids) != 1:
            raise ValueError("ambiguous PMC identity for independent SI")
        prefixes = _version_prefixes(ids[0], timeout=timeout)
        return max(prefixes, key=lambda prefix: int(prefix.rsplit(".", 1)[1]))

    def acquire(
        self,
        doi,
        *,
        browser_session=None,
        interaction_timeout=None,
        auto_resume_interaction=False,
        allow_fake_ip=False,
        **options,
    ):
        """Use only an explicitly selected session; public HTTP remains default.

        A task context may wait for a manual Continue/Skip decision. Continuing
        always reruns identity/file validation, never declares the page cleared.
        """
        if interaction_timeout is not None and (
            isinstance(interaction_timeout, bool)
            or not isinstance(interaction_timeout, (int, float))
            or not math.isfinite(interaction_timeout)
            or interaction_timeout < 0
        ):
            raise ValueError("SI interaction timeout must be non-negative or None")
        browser = None
        interaction = None
        if type(auto_resume_interaction) is not bool:
            raise ValueError("auto_resume_interaction must be boolean")
        if type(allow_fake_ip) is not bool:
            raise ValueError("allow_fake_ip must be boolean")
        context = options.get("context")
        cancel_check = (
            (lambda: bool(context.cancelled))
            if context is not None and hasattr(context, "cancelled")
            else None
        )
        norm_doi = normalize_doi(doi)
        if "title" in options:
            options = dict(options)
            options["title"] = normalize_requested_si_title(
                options.get("title"), norm_doi
            )
        if browser_session is not None:
            from .supplements_browser import SupplementBrowserTransport

            if auto_resume_interaction:
                interaction = SIInteraction(context, norm_doi, interaction_timeout or 0)
            browser = SupplementBrowserTransport(
                browser_session,
                doi=norm_doi,
                title=options.get("title"),
                **({"interaction": interaction} if interaction is not None else {}),
                **({"allow_fake_ip": True} if allow_fake_ip else {}),
                **({"cancel_check": cancel_check} if cancel_check is not None else {}),
            )
        result = None
        try:
            result = self._acquire(
                doi,
                browser=browser,
                interaction_timeout=None
                if auto_resume_interaction
                else interaction_timeout,
                **({"allow_fake_ip": True} if allow_fake_ip else {}),
                **options,
            )
            return result
        except SIWaitStopped as exc:
            if exc.error is not None:
                if isinstance(exc.error, AcquisitionCancelledError):
                    from aletheia_nexus.workbench.jobs import TaskCancelled

                    raise TaskCancelled(str(exc.error)) from exc.error
                raise exc.error
            return {
                "status": "SKIPPED",
                "doi": normalize_doi(doi),
                "items": [],
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
                "si_count": 0,
                "diagnostics": [],
                "interaction_skipped": True,
            }
        except AcquisitionCancelledError as exc:
            from aletheia_nexus.workbench.jobs import TaskCancelled

            raise TaskCancelled(str(exc)) from exc
        finally:
            if interaction is not None:
                interaction.close()
            if browser is not None:
                browser.close()
                if result is not None:
                    result["diagnostics"].extend(browser.diagnostics)

    @staticmethod
    def _wait_for_browser(browser, context, doi, stage, interaction_timeout):
        if (
            browser is None
            or context is None
            or interaction_timeout is None
            or not callable(getattr(context, "wait_interaction", None))
        ):
            return None
        gate: dict[str, Any] = next(
            (
                item
                for item in reversed(browser.diagnostics)
                if item.get("needs_manual_check")
            ),
            {},
        )
        decision = context.wait_interaction(
            {
                "paper": {"doi": doi},
                "stage": stage,
                "source": gate.get("page") or gate.get("url"),
                "challenge": gate.get("challenge"),
                "browser_session": _browser_session_label(browser.session),
                "auto_monitoring": False,
                "resume_instruction": "请在所选 AN 浏览器完成登录或验证，然后在任务中点击继续；系统将重新核验附件。",
            },
            timeout=interaction_timeout or None,
            pump=browser.session.pump_events,
        )
        context.checkpoint(pump=browser.session.pump_events)
        return decision == "continue"

    def _acquire(
        self,
        doi,
        *,
        title=None,
        max_files=20,
        max_bytes=100 * 1024**2,
        timeout=30.0,
        include_peer_review=False,
        context=None,
        metadata_lookup=None,
        page_fetch=None,
        file_fetch=None,
        pmc_lookup=None,
        browser=None,
        interaction_timeout=None,
        allow_fake_ip=False,
    ):
        doi = normalize_doi(doi)
        title = normalize_requested_si_title(title, doi)
        self.library.path(ROOT)
        if type(max_files) is not int or not 1 <= max_files <= 100:
            raise ValueError("SI file limit must be 1..100")
        if (
            type(max_bytes) is not int
            or max_bytes < 1
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("SI byte limit and timeout must be positive")
        if type(include_peer_review) is not bool:
            raise ValueError("include_peer_review must be boolean")
        cancel_check = (
            (lambda: bool(context.cancelled))
            if context is not None and hasattr(context, "cancelled")
            else None
        )
        cancel_event = (
            getattr(context, "cancel_event", None) if context is not None else None
        )
        register_cancel_hook = (
            getattr(context, "register_cancel_hook", None)
            if context is not None
            else None
        )
        pump_fn = (
            getattr(getattr(browser, "session", None), "pump_events", None)
            if browser is not None
            else None
        )
        doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]
        directory = self.library.path(ROOT / doi_hash)
        diagnostics: list[dict[str, Any]] = []
        metadata: dict[str, Any] | None = None
        items: list[dict[str, Any]] = []
        source_record = None
        deliveries: list[dict[str, Any]] = []
        all_candidates: list[dict[str, Any]] = []
        discovery_state: dict[str, Any] = {}
        reconciled_inventory: dict[str, Any] | None = None
        inv_path: Path | None = None
        inventory_write_failures = 0
        inventory_reconciled = True
        candidate_inv = self.library.path(
            directory / "json" / f"{doi_hash}.si-inventory.json"
        )
        excluded_roles = () if include_peer_review else ("PEER_REVIEW",)

        def _verify_standalone_entry_on_disk(entry: dict[str, Any]) -> dict[str, Any]:
            delivery = dict(entry.get("delivery") or {})
            prev_status = str(delivery.get("status") or "SAVED")
            expected_sha = delivery.get("sha256")
            role = str(entry.get("role") or "")
            if not isinstance(expected_sha, str) or not expected_sha:
                return {
                    "status": "TAMPERED_ON_DISK",
                    "reason": "DELIVERED_FILE_HASH_MISSING",
                    "previous_status": prev_status,
                }
            candidates_paths: list[Path] = []
            for key in ("current_path", "path"):
                raw = delivery.get(key)
                if isinstance(raw, str) and raw.strip():
                    candidates_paths.append(Path(raw))
            cached_live, _ = self._verified_doi_cache(doi)
            for item_live in cached_live:
                if item_live.get("sha256") == expected_sha and (
                    not role or item_live.get("role") == role
                ):
                    p = Path(item_live["path"])
                    if p not in candidates_paths:
                        candidates_paths.append(p)
            saw_existing = False
            dir_resolved = directory.resolve()
            for cand in candidates_paths:
                if _is_reparse(cand):
                    continue
                try:
                    resolved = cand.resolve()
                    if not resolved.is_relative_to(dir_resolved):
                        continue
                    if not cand.is_file():
                        continue
                    saw_existing = True
                    if sha256_file(cand) != expected_sha:
                        continue
                    suffix = cand.suffix.lower()
                    if suffix not in _SUFFIXES:
                        continue
                    validation_meta = _validate_attachment(cand, suffix)
                except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                    continue
                updated = dict(delivery)
                updated["status"] = (
                    prev_status if prev_status in {"SAVED", "REUSED"} else "REUSED"
                )
                if str(cand) != str(delivery.get("path") or ""):
                    updated["current_path"] = str(cand)
                updated["parseable"] = bool(validation_meta.get("parseable"))
                if "unparseable_reason" in validation_meta:
                    updated["unparseable_reason"] = validation_meta[
                        "unparseable_reason"
                    ]
                if "integrity_depth" in validation_meta:
                    updated["integrity_depth"] = validation_meta["integrity_depth"]
                return updated
            if saw_existing:
                return {
                    "status": "TAMPERED_ON_DISK",
                    "reason": "DELIVERED_FILE_HASH_MISMATCH",
                    "previous_status": prev_status,
                    "expected_sha256": expected_sha,
                }
            return {
                "status": "MISSING_ON_DISK",
                "reason": "DELIVERED_FILE_MISSING",
                "previous_status": prev_status,
                "sha256": expected_sha,
            }

        def _build_stopped_inventory(
            reason: str = "CANCELLED",
        ) -> tuple[dict[str, Any], bool]:
            existing = discovery_state.get("discovery")
            if isinstance(existing, dict) and isinstance(
                existing.get("inventory"), dict
            ):
                return existing["inventory"], False
            prev_inv = _load_existing_inventory(candidate_inv, expected_doi=doi)
            if prev_inv is None:
                rebuilt_info = self.rebuild_inventory(
                    doi,
                    include_peer_review=include_peer_review,
                    persist=False,
                )
                if rebuilt_info["verified_count"] > 0:
                    prev_inv = rebuilt_info["inventory"]
            if prev_inv is not None and prev_inv.get("entries"):
                preserved = preserve_verified_inventory_on_cancel(
                    prev_inv,
                    verify_entry=_verify_standalone_entry_on_disk,
                    excluded_roles=excluded_roles,
                    stop_reason=reason,
                )
                return preserved, True
            fallback_sources: list[dict[str, Any]] = []
            record_source(
                fallback_sources,
                "article",
                "official_article",
                {"status": reason, "reason": reason},
            )
            return reconcile_inventory(doi, fallback_sources, []), False

        def _persist_inventory(
            stop_reason: str | None = None,
            *,
            inventory_override: dict[str, Any] | None = None,
            preserve_direct: bool = False,
        ):
            nonlocal inventory_write_failures, inventory_reconciled
            if preserve_direct and inventory_override is not None:
                reconciled = json.loads(json.dumps(inventory_override))
            else:
                base_inventory = (
                    inventory_override
                    if inventory_override is not None
                    else discovery_state["discovery"]["inventory"]
                )
                reconciled = reconcile_delivery(
                    base_inventory,
                    deliveries,
                    excluded_roles=excluded_roles,
                    max_files=max_files,
                    stop_reason=stop_reason,
                )
            discovery_executed = any(
                source.get("status") != "NOT_CHECKED"
                for source in reconciled.get("sources", ())
            )
            if (
                not preserve_direct
                and not (all_candidates or items or deliveries or discovery_executed)
                and stop_reason != "CANCELLED"
            ):
                return reconciled, None
            try:
                atomic_json(candidate_inv, reconciled)
                if inventory_write_failures > 0:
                    diagnostics.append(
                        {
                            "status": "SI_INVENTORY_WRITE_RECOVERED",
                            "prior_failures": inventory_write_failures,
                        }
                    )
                inventory_reconciled = True
                return reconciled, candidate_inv
            except Exception as inv_exc:
                inventory_write_failures += 1
                inventory_reconciled = False
                diagnostics.append(
                    {
                        "status": "SI_INVENTORY_WRITE_FAILED",
                        "error": type(inv_exc).__name__,
                    }
                )
                return reconciled, None

        discovery_cancel_kwargs: dict[str, Any] = {}
        if cancel_check is not None:
            discovery_cancel_kwargs["cancel_check"] = cancel_check
        if cancel_event is not None:
            discovery_cancel_kwargs["cancel_event"] = cancel_event
        if register_cancel_hook is not None:
            discovery_cancel_kwargs["register_cancel_hook"] = register_cancel_hook

        interaction_skipped = False
        try:
            _raise_if_cancelled(
                context=context,
                cancel_check=cancel_check,
                cancel_event=cancel_event,
                pump=pump_fn,
            )

            def _load_doi_metadata() -> None:
                nonlocal metadata, title, source_record
                try:
                    model = (metadata_lookup or get_metadata)(doi)
                    raw_meta = asdict(model)
                    if normalize_doi(model.doi) != doi:
                        raise ValueError("DOI metadata identity mismatch")
                    if (
                        title
                        and model.title
                        and self._normalized_parent_title(title)
                        != self._normalized_parent_title(model.title)
                    ):
                        raise ValueError(
                            "requested SI title conflicts with DOI metadata"
                        )
                    title = (
                        parse_html(model.title or title or "").visible_text.strip()
                        or None
                    )
                    if model.url:
                        source_record = {
                            "candidate": {
                                "url": model.url,
                                "host_type": "publisher",
                                "url_type": "landing_page",
                            }
                        }
                    metadata = {
                        key: raw_meta.get(key)
                        for key in [
                            "doi",
                            "title",
                            "authors",
                            "journal",
                            "year",
                            "publisher",
                        ]
                    }
                except ValueError:
                    raise
                except Exception as exc:
                    from aletheia_nexus.workbench.jobs import TaskCancelled

                    if isinstance(
                        exc, (TaskCancelled, AcquisitionCancelledError, SIWaitStopped)
                    ):
                        raise
                    diagnostics.append(
                        {"status": "METADATA_UNAVAILABLE", "error": type(exc).__name__}
                    )

            # Registered official repositories supply an exact DOI-bound parent title.
            publisher_metadata = (
                metadata_lookup is None
                and not title
                and any(doi.startswith(prefix) for prefix, *_ in PUBLISHERS.values())
            )
            if not publisher_metadata:
                _load_doi_metadata()
            prefix = None
            try:
                prefix = (pmc_lookup or self._pmc_prefix)(doi, timeout)
            except Exception as exc:
                from aletheia_nexus.workbench.jobs import TaskCancelled

                if isinstance(
                    exc, (TaskCancelled, AcquisitionCancelledError, SIWaitStopped)
                ):
                    raise
                diagnostics.append(
                    {"status": "PMC_LOOKUP_UNAVAILABLE", "error": type(exc).__name__}
                )
            discovery = discover_supplement_candidates(
                doi=doi,
                title=title,
                source_record=source_record,
                pmc_version_prefix=prefix,
                allow_publisher_title=True,
                timeout=timeout,
                max_bytes=max_bytes,
                page_fetch=page_fetch,
                browser=browser,
                allow_fake_ip=allow_fake_ip,
                **discovery_cancel_kwargs,
            )
            discovery_state["discovery"] = discovery
            if publisher_metadata and not discovery.get("title") and not title:
                # When a registered Figshare publisher (such as ACS) has no
                # Figshare record for this DOI, fall back to DOI metadata so
                # receipts still get a verified parent title and any publisher
                # landing URL missing from the initial DOI-only route is tried.
                _load_doi_metadata()
                fallback_url = (
                    (source_record or {}).get("candidate", {}).get("url")
                    if isinstance(source_record, dict)
                    else None
                )
                checked_pages = {
                    attempt.get("page")
                    for src in discovery.get("inventory", {}).get("sources", ())
                    for attempt in src.get("attempts", ())
                    if isinstance(attempt, dict) and attempt.get("page")
                }
                discovery_incomplete = bool(discovery["errors"]) or (
                    discovery.get("inventory", {}).get("discovery", {}).get("status")
                    != "CHECKED"
                )
                if (
                    not discovery["items"]
                    and discovery_incomplete
                    and isinstance(fallback_url, str)
                    and fallback_url.strip()
                    and fallback_url not in checked_pages
                    and not any(
                        error.get("status") == "INTERACTION_REQUIRED"
                        for error in discovery["errors"]
                    )
                ):
                    previous_discovery = discovery
                    diagnostics.extend(previous_discovery["diagnostics"])
                    fallback_discovery = discover_supplement_candidates(
                        doi=doi,
                        title=title,
                        source_record=source_record,
                        page_urls=[fallback_url],
                        timeout=timeout,
                        max_bytes=max_bytes,
                        page_fetch=page_fetch,
                        browser=browser,
                        allow_fake_ip=allow_fake_ip,
                        **discovery_cancel_kwargs,
                    )
                    previous_sources = previous_discovery["inventory"]["sources"]
                    checked = {
                        s["id"]
                        for s in previous_sources
                        if s["status"] != "NOT_CHECKED"
                    }
                    sources = previous_sources + [
                        s
                        for s in fallback_discovery["inventory"]["sources"]
                        if s["status"] != "NOT_CHECKED" or s["id"] not in checked
                    ]
                    observations = (
                        previous_discovery["items"] + fallback_discovery["items"]
                    )
                    merged = dict(fallback_discovery)
                    merged["inventory"] = reconcile_inventory(
                        doi, sources, observations
                    )
                    merged["items"] = list(
                        {candidate_id(i): i for i in observations}.values()
                    )
                    merged["title"] = (
                        fallback_discovery.get("title")
                        or previous_discovery.get("title")
                        or title
                    )
                    if not merged["items"] and not merged["errors"]:
                        merged["errors"].extend(
                            incomplete_discovery_errors(merged["inventory"])
                        )
                    discovery = merged
                    discovery_state["discovery"] = discovery
            while any(
                error.get("status") == "INTERACTION_REQUIRED"
                for error in discovery["errors"]
            ):
                decision = self._wait_for_browser(
                    browser, context, doi, "si_article_page", interaction_timeout
                )
                if decision is not True:
                    interaction_skipped = decision is False
                    break
                diagnostics.extend(discovery["diagnostics"])
                diagnostics.extend(discovery["errors"])
                previous_discovery = discovery
                # A manual retry reuses the retained page, without repeating public
                # metadata/registry requests or crawling more publisher routes.
                discovery = discover_supplement_candidates(
                    doi=doi,
                    title=title,
                    page_urls=[],
                    timeout=timeout,
                    browser=browser,
                    allow_fake_ip=allow_fake_ip,
                    **discovery_cancel_kwargs,
                )
                previous_sources = previous_discovery["inventory"]["sources"]
                checked = {
                    s["id"] for s in previous_sources if s["status"] != "NOT_CHECKED"
                }
                sources = previous_sources + [
                    s
                    for s in discovery["inventory"]["sources"]
                    if s["status"] != "NOT_CHECKED" or s["id"] not in checked
                ]
                observations = previous_discovery["items"] + discovery["items"]
                discovery["inventory"] = reconcile_inventory(doi, sources, observations)
                discovery["items"] = list(
                    {candidate_id(i): i for i in observations}.values()
                )
                if not discovery["items"] and not discovery["errors"]:
                    discovery["errors"].extend(
                        incomplete_discovery_errors(discovery["inventory"])
                    )
                discovery_state["discovery"] = discovery
        except BaseException as exc:
            from aletheia_nexus.workbench.jobs import TaskCancelled

            if isinstance(exc, SIWaitStopped) and exc.error is None:
                stopped, preserve = _build_stopped_inventory("INTERACTION_SKIPPED")
                inventory, path = _persist_inventory(
                    stop_reason="INTERACTION_SKIPPED",
                    inventory_override=stopped,
                    preserve_direct=preserve,
                )
                return {
                    "status": "SKIPPED",
                    "items": [],
                    "errors": [],
                    "diagnostics": diagnostics,
                    "interaction_skipped": True,
                    "inventory": inventory,
                    "inventory_path": str(path) if path is not None else None,
                    "inventory_reconciled": inventory_reconciled,
                    "inventory_write_failed": not inventory_reconciled,
                    "doi": doi,
                    "si_count": 0,
                    "association_status": "DOI_ONLY",
                    "main_status": "NOT_REQUESTED",
                }
            inner_err = exc.error if isinstance(exc, SIWaitStopped) else exc
            if isinstance(inner_err, (TaskCancelled, AcquisitionCancelledError)):
                try:
                    cancel_inv, preserve_direct = _build_stopped_inventory()
                    _persist_inventory(
                        stop_reason="CANCELLED",
                        inventory_override=cancel_inv,
                        preserve_direct=preserve_direct,
                    )
                except Exception:
                    pass
                if isinstance(inner_err, TaskCancelled) and isinstance(
                    exc, SIWaitStopped
                ):
                    raise inner_err from exc
                if isinstance(inner_err, AcquisitionCancelledError):
                    raise TaskCancelled(str(inner_err)) from exc
                raise
            raise
        diagnostics.extend(discovery["diagnostics"])
        title = (
            parse_html(discovery.get("title") or title or "").visible_text.strip()
            or None
        )
        if metadata is None and title:
            metadata = {
                "doi": doi,
                "title": title,
                "source": "official_attachment_metadata",
            }
        all_candidates = discovery["items"]
        candidates = [
            item
            for item in all_candidates
            if include_peer_review or item["role"] != "PEER_REVIEW"
        ]
        if len(candidates) != len(all_candidates):
            diagnostics.append(
                {
                    "status": "PEER_REVIEW_EXCLUDED",
                    "count": len(all_candidates) - len(candidates),
                }
            )
        errors = discovery["errors"]
        cached, cache_warnings = self._verified_doi_cache(doi)
        diagnostics.extend(cache_warnings)
        by_url = {
            (item["record"]["source_url_sha256"], item["role"]): item for item in cached
        }
        by_content = {(item["role"], item["sha256"]): item for item in cached}

        # Boundary 1: persist initial discovery inventory
        reconciled_inventory, inv_path = _persist_inventory(
            stop_reason="INTERACTION_SKIPPED" if interaction_skipped else None
        )

        current_attachment = None
        current_recorded = False
        stop_reason = None
        try:
            for attachment in candidates[:max_files]:
                current_attachment = attachment
                current_recorded = False
                iteration_completed = False
                _raise_if_cancelled(
                    context=context,
                    cancel_check=cancel_check,
                    cancel_event=cancel_event,
                    pump=pump_fn,
                )
                resource, staged_receipt = None, None
                file_diagnostics: list[dict[str, Any]] = []
                transport = "http"
                try:
                    if attachment.get("expected_size", 0) > max_bytes:
                        items.append(
                            _oversized_attachment(attachment, max_bytes=max_bytes)
                        )
                        record_delivery(deliveries, attachment, items[-1])
                        current_recorded = True
                        iteration_completed = True
                        continue
                    source_hash = hashlib.sha256(attachment["url"].encode()).hexdigest()
                    previous = by_url.get((source_hash, attachment["role"]))
                    if previous:
                        if (
                            attachment.get("expected_size") is not None
                            and previous["size_bytes"] != attachment["expected_size"]
                        ):
                            previous = None
                        elif attachment.get("expected_md5"):
                            with Path(previous["path"]).open("rb") as stream:
                                if (
                                    hashlib.file_digest(stream, "md5").hexdigest()
                                    != attachment["expected_md5"]
                                ):
                                    previous = None
                    if previous and previous["doi"] == doi:
                        if previous["size_bytes"] > max_bytes:
                            items.append(
                                _oversized_attachment(
                                    attachment,
                                    max_bytes=max_bytes,
                                    size_bytes=previous["size_bytes"],
                                )
                            )
                            record_delivery(deliveries, attachment, items[-1])
                            current_recorded = True
                            iteration_completed = True
                            continue
                        if not any(item.get("id") == previous["id"] for item in items):
                            items.append(
                                {
                                    **{
                                        k: v
                                        for k, v in previous.items()
                                        if k != "record"
                                    },
                                    "status": "REUSED",
                                }
                            )
                        record_delivery(
                            deliveries, attachment, {**previous, "status": "REUSED"}
                        )
                        current_recorded = True
                        iteration_completed = True
                        continue
                    try:
                        directory.mkdir(parents=True, exist_ok=True)
                        while True:
                            try:
                                if transport == "browser_session":
                                    resource = browser.file_fetch(
                                        attachment["url"],
                                        source_page=attachment["page"],
                                        extension=attachment["extension"],
                                        output_dir=directory,
                                        max_bytes=max_bytes,
                                        timeout=timeout,
                                        diagnostics=file_diagnostics,
                                        attachment=attachment,
                                    )
                                else:
                                    kwargs = dict(
                                        output_dir=directory,
                                        max_bytes=max_bytes,
                                        timeout=timeout,
                                    )
                                    if file_fetch is None:
                                        kwargs.update(
                                            source_page=attachment["page"],
                                            attachment=attachment,
                                            diagnostics=file_diagnostics,
                                            **(
                                                {"allow_fake_ip": True}
                                                if allow_fake_ip
                                                else {}
                                            ),
                                            **discovery_cancel_kwargs,
                                        )
                                    resource = (file_fetch or _retrieve_official_file)(
                                        attachment["url"], **kwargs
                                    )
                                validation = validate_downloaded_attachment(
                                    resource,
                                    attachment,
                                    max_bytes=max_bytes,
                                    diagnostics=file_diagnostics,
                                )
                                break
                            except Exception as exc:
                                from aletheia_nexus.workbench.jobs import TaskCancelled

                                if isinstance(
                                    exc, (TaskCancelled, AcquisitionCancelledError)
                                ):
                                    raise
                                if resource is not None:
                                    resource.local_path.unlink(missing_ok=True)
                                    resource = None
                                if _is_attachment_too_large(exc):
                                    raise
                                if (
                                    transport == "http"
                                    and browser is not None
                                    and file_fetch is None
                                ):
                                    file_diagnostics.append(
                                        {
                                            "status": "HTTP_DELIVERY_FAILED",
                                            "error": type(exc).__name__,
                                        }
                                    )
                                    transport = "browser_session"
                                    continue
                                if str(exc) == "attachment_interaction_required":
                                    decision = self._wait_for_browser(
                                        browser,
                                        context,
                                        doi,
                                        "si_attachment_file",
                                        interaction_timeout,
                                    )
                                    if decision is True:
                                        continue
                                    interaction_skipped = decision is False
                                raise
                        if sha256_file(resource.local_path) != resource.sha256:
                            raise ValueError("attachment transport hash mismatch")
                        duplicate = by_content.get(
                            (attachment["role"], resource.sha256)
                        )
                        if duplicate:
                            diagnostics.append(
                                {
                                    "status": "DUPLICATE_ATTACHMENT_CONTENT",
                                    "id": duplicate["id"],
                                    "source_url": redact_url_for_record(
                                        attachment["url"]
                                    ),
                                }
                            )
                            if not any(
                                item.get("id") == duplicate["id"] for item in items
                            ):
                                items.append(
                                    {
                                        **{
                                            k: v
                                            for k, v in duplicate.items()
                                            if k != "record"
                                        },
                                        "status": "REUSED",
                                    }
                                )
                            record_delivery(
                                deliveries,
                                attachment,
                                {**duplicate, "status": "REUSED"},
                            )
                            current_recorded = True
                            iteration_completed = True
                            continue
                        identifier = _id(
                            doi, attachment["role"], source_hash, resource.sha256
                        )
                        stem = re.sub(
                            r'[<>:"/\\|?*\x00-\x1f]', "_", title or doi
                        ).strip(" .")[:55]
                        name = f"{stem}__{attachment['role']}-{identifier[-8:]}{attachment['extension']}"
                        target = self.library.path(directory / name)
                        record = self.library.path(
                            directory / (identifier + ".standalone.json")
                        )
                        if len(str(target)) > 240:
                            raise ValueError(
                                "standalone SI path exceeds 240 characters"
                            )
                        browser_profile = (
                            getattr(
                                getattr(
                                    getattr(browser, "session", None), "config", None
                                ),
                                "profile_name",
                                None,
                            )
                            if browser is not None
                            else None
                        )
                        browser_label = (
                            _browser_session_label(browser.session)
                            if browser is not None
                            else None
                        )
                        payload = {
                            "schema": SCHEMA,
                            "id": identifier,
                            "doi": doi,
                            "title": title,
                            "association_status": "DOI_ONLY",
                            "main_pdf": None,
                            "role": attachment["role"],
                            "sha256": resource.sha256,
                            "file_name": name,
                            "acquired_at": _now(),
                            "metadata": metadata,
                            "source_page": redact_url_for_record(attachment["page"]),
                            "source_url": redact_url_for_record(attachment["url"]),
                            "source_url_sha256": source_hash,
                            "final_url": redact_url_for_record(resource.final_url),
                            "link_label": attachment.get("label"),
                            "association_basis": attachment.get(
                                "association_basis",
                                "sole_scholarly_DOI_on_official_page_and_explicit_attachment_link",
                            ),
                            "association_evidence": _redact(attachment.get("evidence")),
                            "repository_provenance": discovery["repository_provenance"],
                            "validation": {**validation, "parser_ready": False},
                            "transport": transport,
                            "transport_diagnostics": file_diagnostics,
                            "browser_profile": browser_profile,
                            "browser_session": browser_label,
                            "limits": {"max_bytes": max_bytes},
                        }
                        staged_receipt = directory / (
                            "." + uuid4().hex + ".receipt.part"
                        )
                        _write_new_json(staged_receipt, payload)
                        with self.library._locked():
                            if record.exists():
                                existing = self._entry(record)
                                existing.pop("record")
                                items.append({**existing, "status": "REUSED"})
                            else:
                                self.library._publish_import(
                                    [
                                        (resource.local_path, target),
                                        (staged_receipt, record),
                                    ]
                                )
                                saved = self._entry(record)
                                items.append(
                                    {
                                        **{
                                            k: v
                                            for k, v in saved.items()
                                            if k != "record"
                                        },
                                        "status": "SAVED",
                                    }
                                )
                                by_content[(attachment["role"], resource.sha256)] = (
                                    saved
                                )
                        record_delivery(deliveries, attachment, items[-1])
                        current_recorded = True
                        iteration_completed = True
                    except SIWaitStopped as exc:
                        if exc.error is not None:
                            raise
                        interaction_skipped = True
                        items.append({"status": "SKIPPED", "role": attachment["role"]})
                        record_delivery(deliveries, attachment, items[-1])
                        current_recorded = True
                        iteration_completed = True
                    except Exception as exc:
                        from aletheia_nexus.workbench.jobs import TaskCancelled

                        if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                            raise
                        items.append(
                            {
                                "status": "REFERENCE_ONLY",
                                "role": attachment["role"],
                                "source_url": redact_url_for_record(attachment["url"]),
                                "error": "attachment_archive_contains_only_external_references",
                                "downloaded": False,
                            }
                            if str(exc)
                            == "attachment_archive_contains_only_external_references"
                            else _oversized_attachment(attachment, max_bytes=max_bytes)
                            if _is_attachment_too_large(exc)
                            else {
                                "status": "INTERACTION_REQUIRED"
                                if str(exc) == "attachment_interaction_required"
                                else "FAILED",
                                "role": attachment["role"],
                                "source_url": redact_url_for_record(attachment["url"]),
                                "error": str(exc)
                                if isinstance(exc, ValueError)
                                and re.fullmatch(r"[a-z_]+", str(exc))
                                else type(exc).__name__,
                                "error_type": type(exc).__name__,
                                "diagnostics": file_diagnostics,
                            }
                        )
                        record_delivery(deliveries, attachment, items[-1])
                        current_recorded = True
                        iteration_completed = True
                    finally:
                        if resource is not None:
                            resource.local_path.unlink(missing_ok=True)
                        if staged_receipt is not None:
                            staged_receipt.unlink(missing_ok=True)
                finally:
                    if iteration_completed:
                        reconciled_inventory, inv_path = _persist_inventory(
                            stop_reason="INTERACTION_SKIPPED"
                            if interaction_skipped
                            else None
                        )
                current_attachment = None
                if interaction_skipped:
                    break
            current_attachment = None
        except BaseException as exc:
            from aletheia_nexus.workbench.jobs import TaskCancelled

            inner_err = exc.error if isinstance(exc, SIWaitStopped) else exc
            is_cancel = isinstance(
                inner_err, (TaskCancelled, AcquisitionCancelledError)
            )
            if is_cancel:
                stop_reason = "CANCELLED"
                if current_attachment is not None and not current_recorded:
                    record_delivery(
                        deliveries,
                        current_attachment,
                        {"status": "CANCELLED", "reason": "CANCELLED"},
                    )
                    current_recorded = True
            else:
                err_name = (
                    type(inner_err).__name__
                    if inner_err is not None
                    else type(exc).__name__
                )
                stop_reason = err_name
                if current_attachment is not None and not current_recorded:
                    record_delivery(
                        deliveries,
                        current_attachment,
                        {
                            "status": "FAILED",
                            "error": err_name,
                            "error_type": err_name,
                        },
                    )
                    current_recorded = True
            if isinstance(exc, AcquisitionCancelledError):
                raise TaskCancelled(str(exc)) from exc
            raise
        finally:
            if stop_reason is None and interaction_skipped:
                stop_reason = "INTERACTION_SKIPPED"
            try:
                reconciled_inventory, inv_path = _persist_inventory(
                    stop_reason=stop_reason
                )
            except Exception:
                pass
        truncated = discovery["truncated"] or len(candidates) > max_files
        if len(candidates) > max_files:
            reused_within_limit = sum(
                1 for item in items if item.get("status") == "REUSED"
            )
            blocked_count = len(candidates) - max_files
            suggested_limit = min(len(candidates), 100)
            diagnostics.append(
                {
                    "status": "SI_FILE_LIMIT_REACHED",
                    "max_files": max_files,
                    "discovered_candidates": len(candidates),
                    "blocked_candidates": blocked_count,
                    "reused_within_limit": reused_within_limit,
                    "limit_scope": "per_paper_total",
                    "suggested_min_max_files": suggested_limit,
                    "hint": (
                        f"当前单篇 SI 总量上限为 {max_files} 份"
                        f"（含 {reused_within_limit} 份已交付复用附件），"
                        f"另有 {blocked_count} 份候选受 FILE_LIMIT 未下载；"
                        f"如需补齐剩余附件，请将单篇 SI 上限提高至至少 {suggested_limit} 后重试。"
                    ),
                }
            )
        base_status = supplement_outcome(items, errors, truncated=truncated)
        persistent_write_failure = (not inventory_reconciled) or (
            inventory_write_failures > 0 and inv_path is None
        )
        final_status = base_status
        if persistent_write_failure:
            if final_status in {"COMPLETED", "SI_NOT_FOUND"}:
                final_status = "PARTIAL"
            if isinstance(reconciled_inventory, dict) and isinstance(
                reconciled_inventory.get("delivery"), dict
            ):
                reconciled_inventory["delivery"]["inventory_reconciled"] = False
                reconciled_inventory["delivery"]["inventory_write_failed"] = True
        elif isinstance(reconciled_inventory, dict) and isinstance(
            reconciled_inventory.get("delivery"), dict
        ):
            reconciled_inventory["delivery"]["inventory_reconciled"] = True
            if inventory_write_failures > 0:
                reconciled_inventory["delivery"]["inventory_write_recovered"] = True
        payload_result: dict[str, Any] = {
            "status": final_status,
            "doi": doi,
            "title": title,
            "items": items,
            "errors": errors,
            "diagnostics": diagnostics,
            "truncated": truncated,
            "discovered": len(candidates),
            "inventory": reconciled_inventory,
            "inventory_path": str(inv_path) if inv_path is not None else None,
            "inventory_reconciled": not persistent_write_failure,
            "inventory_write_failed": persistent_write_failure,
            "inventory_write_recovered": bool(
                not persistent_write_failure and inventory_write_failures > 0
            ),
            "si_directory": str(directory) if directory.exists() else None,
            "association_status": "DOI_ONLY",
            "main_status": "NOT_REQUESTED",
            "interaction_skipped": interaction_skipped,
            "si_count": sum(
                item["status"] in {"SAVED", "REUSED"} and item["role"] == "SUPPLEMENT"
                for item in items
            ),
        }
        if persistent_write_failure:
            payload_result["reason_code"] = "si_inventory_write_failed"
            payload_result["reason"] = (
                "独立 SI 文件与单件回执已保留在磁盘，但 .si-inventory.json 对账清单持续写入失败；"
                "对账状态未完成，已降级为 PARTIAL，请检查磁盘权限并执行清单重建（无需重新下载附件）。"
            )
        return payload_result

    def rebuild_inventory(
        self,
        doi: str,
        *,
        include_peer_review: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Reconstruct a standalone DOI's .si-inventory.json from verified on-disk receipts."""
        if type(include_peer_review) is not bool:
            raise ValueError("include_peer_review must be boolean")
        if type(persist) is not bool:
            raise ValueError("persist must be boolean")
        norm_doi = normalize_doi(doi)
        doi_hash = hashlib.sha256(norm_doi.encode()).hexdigest()[:16]
        directory = self.library.path(ROOT / doi_hash)
        cached, warnings = self._verified_doi_cache(norm_doi)
        candidates: list[dict[str, Any]] = []
        deliveries: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for entry in cached:
            rec = entry.get("record") or {}
            role = str(entry.get("role") or "")
            sha = str(entry.get("sha256") or "")
            if not role or not sha or (role, sha) in seen:
                continue
            seen.add((role, sha))
            url = str(
                rec.get("source_url")
                or rec.get("final_url")
                or f"urn:an-standalone:{rec.get('source_url_sha256') or sha}"
            )
            cand = {
                "role": role,
                "url": url,
                "label": rec.get("link_label") or entry.get("file_name"),
            }
            candidates.append(cand)
            record_delivery(
                deliveries,
                cand,
                {
                    "status": "REUSED",
                    "path": entry["path"],
                    "role": role,
                    "sha256": sha,
                    "source_record": entry["source_record"],
                },
            )
        sources: list[dict[str, Any]] = []
        record_source(
            sources,
            "local_receipts",
            "local_receipt_rebuild",
            {
                "status": "DISCOVERED" if candidates else "NOT_FOUND",
                "items": candidates,
            },
            transport="local",
        )
        base_inv = reconcile_inventory(norm_doi, sources, candidates)
        rebuilt = reconcile_delivery(
            base_inv,
            deliveries,
            excluded_roles=() if include_peer_review else ("PEER_REVIEW",),
        )
        rebuilt["delivery"]["rebuilt_from_receipts"] = True
        rebuilt["delivery"]["inventory_reconciled"] = True
        inv_path: Path | None = None
        if persist:
            candidate_inv = self.library.path(
                directory / "json" / f"{doi_hash}.si-inventory.json"
            )
            atomic_json(candidate_inv, rebuilt)
            inv_path = candidate_inv
        return {
            "status": "COMPLETED" if candidates else "SI_NOT_FOUND",
            "doi": norm_doi,
            "rebuilt": True,
            "verified_count": len(candidates),
            "skipped_invalid": len(warnings),
            "inventory": rebuilt,
            "inventory_path": str(inv_path) if inv_path is not None else None,
            "inventory_reconciled": True,
            "warnings": warnings,
        }

    def acquire_many(
        self,
        requests,
        *,
        context=None,
        browser_config=None,
        browser_profile=None,
        public_only=None,
        browser_enabled=None,
        allow_fake_ip=False,
        **options,
    ):
        from contextlib import AbstractContextManager, nullcontext

        from .acquisition_input import normalize_request

        if type(allow_fake_ip) is not bool:
            raise ValueError("allow_fake_ip must be boolean")
        if public_only is not None and type(public_only) is not bool:
            raise ValueError("public_only must be boolean")
        if browser_enabled is not None and type(browser_enabled) is not bool:
            raise ValueError("browser_enabled must be boolean")

        if isinstance(options.get("browser_session"), str):
            raw_session_name = options.pop("browser_session")
            if not raw_session_name.strip():
                raise ValueError("浏览器会话名称必须为非空字符串或 None。")
            if browser_profile is not None and browser_profile != raw_session_name:
                raise ValueError("select either browser_profile or browser_session")
            browser_profile = raw_session_name

        if browser_profile is not None:
            if not isinstance(browser_profile, str) or not browser_profile.strip():
                raise ValueError("浏览器会话名称必须为非空字符串或 None。")
            browser_profile = browser_profile.strip()
            from aletheia_nexus.acquire.access.browser import browser_profile_dir
            from aletheia_nexus.acquire.access.models import BrowserAccessConfig

            browser_profile_dir(BrowserAccessConfig(profile_name=browser_profile))

        prepared = list(dict.fromkeys(normalize_request(value) for value in requests))
        if not prepared or any(not request.doi for request in prepared):
            raise ValueError("独立获取 SI 需要每篇论文的 DOI；请先核对输入。")

        explicit_session = options.pop("browser_session", None)
        if public_only is True or browser_enabled is False:
            use_browser = False
            explicit_session = None
            browser_config = None
        elif public_only is False and browser_enabled is True:
            use_browser = True
        else:
            use_browser = bool(
                (browser_enabled is True and public_only is not True)
                or browser_config is not None
                or explicit_session is not None
            )

        active_profile = None
        session_cm: AbstractContextManager[Any]
        if use_browser:
            from aletheia_nexus.acquire.access.browser import BrowserSession
            from aletheia_nexus.acquire.access.models import BrowserAccessConfig
            from aletheia_nexus.workbench.defaults import (
                ui_acquisition_defaults,
                validate_browser_profile_policy,
            )

            if explicit_session is not None:
                if browser_config is not None:
                    raise ValueError("select either browser_config or browser_session")
                session_cfg = getattr(explicit_session, "config", None)
                if isinstance(session_cfg, BrowserAccessConfig):
                    validate_browser_profile_policy(session_cfg)
                    active_profile = session_cfg.profile_name
                session_cm = nullcontext(explicit_session)
            else:
                if browser_config is not None:
                    if browser_profile is not None:
                        raise ValueError(
                            "select either browser_config or browser_profile"
                        )
                    cfg = browser_config
                else:
                    valid_fields = {f.name for f in fields(BrowserAccessConfig)}
                    defaults_browser = ui_acquisition_defaults()["browser"]
                    browser_opts = {
                        k: v for k, v in defaults_browser.items() if k in valid_fields
                    }
                    if browser_profile is not None:
                        browser_opts["profile_name"] = browser_profile
                    req_timeout = options.get("interaction_timeout")
                    if req_timeout is not None and not isinstance(req_timeout, bool):
                        browser_opts["interaction_timeout"] = (
                            float(req_timeout) if req_timeout else 180.0
                        )
                        if bool(options.get("auto_resume_interaction")):
                            browser_opts["wait_for_interaction"] = (
                                float(req_timeout) == 0.0
                            )
                    cfg = BrowserAccessConfig(**browser_opts)
                validate_browser_profile_policy(cfg)
                active_profile = cfg.profile_name
                # BrowserSession starts lazily, only if public acquisition needs it.
                session_cm = BrowserSession(cfg)
        else:
            session_cm = nullcontext(None)

        items = []
        with session_cm as session:
            session_pump = (
                getattr(session, "pump_events", None) if session is not None else None
            )
            acquire_options = dict(options)
            if session is not None:
                acquire_options["browser_session"] = session
            for index, request in enumerate(prepared, 1):
                if context is not None:
                    _call_checkpoint(context, session_pump)
                    context.progress(
                        index - 1,
                        len(prepared),
                        stage="单独获取 SI",
                        current={"doi": request.doi},
                    )
                req_title = normalize_requested_si_title(request.title, request.doi)
                try:
                    result = self.acquire(
                        request.doi,
                        title=req_title,
                        context=context,
                        **({"allow_fake_ip": True} if allow_fake_ip else {}),
                        **acquire_options,
                    )
                except Exception as exc:
                    from aletheia_nexus.workbench.jobs import TaskCancelled

                    if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                        cancel_exc = (
                            exc
                            if isinstance(exc, TaskCancelled)
                            else TaskCancelled(str(exc))
                        )
                        if context is not None:
                            try:
                                doi_norm = normalize_doi(request.doi)
                                doi_hash = hashlib.sha256(
                                    doi_norm.encode()
                                ).hexdigest()[:16]
                                inv_path = self.library.path(
                                    ROOT
                                    / doi_hash
                                    / "json"
                                    / f"{doi_hash}.si-inventory.json"
                                )
                                inv_data = None
                                if inv_path.is_file() and not inv_path.is_symlink():
                                    inv_data = json.loads(
                                        inv_path.read_text(encoding="utf-8")
                                    )
                                context.record(
                                    request.doi,
                                    "CANCELLED",
                                    doi=doi_norm,
                                    title=req_title,
                                    inventory_path=str(inv_path)
                                    if inv_data is not None
                                    else None,
                                    inventory=inv_data,
                                    main_status="NOT_REQUESTED",
                                    association_status="DOI_ONLY",
                                    browser_used=use_browser,
                                    browser_profile=active_profile,
                                )
                            except Exception:
                                pass
                        if isinstance(exc, AcquisitionCancelledError):
                            raise cancel_exc from exc
                        raise
                    failure = _standalone_failure_details(exc)
                    result = {
                        "status": "FAILED",
                        "doi": request.doi,
                        "title": req_title,
                        "items": [],
                        **failure,
                    }
                result.update(
                    main_status="NOT_REQUESTED",
                    association_status="DOI_ONLY",
                    browser_used=use_browser,
                    browser_profile=active_profile,
                )
                items.append(result)
                if context is not None:
                    context.record(request.doi, result["status"], result=result)
                    context.progress(
                        index, len(prepared), stage="单独获取 SI", item=result
                    )
        complete = sum(
            item["status"] in {"COMPLETED", "SI_NOT_FOUND"} for item in items
        )
        saved = any(
            entry["status"] in {"SAVED", "REUSED"}
            for row in items
            for entry in row["items"]
        )
        return {
            "status": "SI_NOT_FOUND"
            if all(item["status"] == "SI_NOT_FOUND" for item in items)
            else "COMPLETED"
            if complete == len(items)
            else "PARTIAL"
            if saved
            else "INTERACTION_REQUIRED"
            if any(item["status"] == "INTERACTION_REQUIRED" for item in items)
            else "SKIPPED_TOO_LARGE"
            if items and all(item["status"] == "SKIPPED_TOO_LARGE" for item in items)
            else "SI_NOT_FOUND"
            if items and all(item["status"] == "SI_NOT_FOUND" for item in items)
            else "FAILED",
            "items": items,
            "main_status": "NOT_REQUESTED",
            "network_access": True,
            "model_calls": 0,
            "browser_used": use_browser,
            "browser_profile": active_profile,
        }

    def bind(self, main_pdf, identifiers=None):
        main_path = self.library.path(main_pdf, existing=True)
        main = validate_parser_input(main_path)
        if main.document_role != "ARTICLE" or not main.doi:
            raise ValueError("select a registered main article with DOI")
        paper = next(
            (
                row
                for row in self.library.scan()["items"]
                if row["pdf_path"] == str(main_path)
            ),
            None,
        )
        if paper is None:
            raise ValueError("main article is not in the selected library")
        warnings = []
        if identifiers is not None:
            entries = [self.get(identifier) for identifier in identifiers]
        else:
            entries, warnings = self._verified_doi_cache(main.doi)
        for entry in entries:
            self.validate_parent(entry, main)
        items = [
            self.library.import_attachment(
                paper["id"],
                entry["path"],
                role=entry["role"],
                title=entry["title"],
                standalone_id=entry["id"],
            )
            for entry in entries
        ]
        doi_hash = hashlib.sha256(main.doi.encode()).hexdigest()[:16]
        inv_path = self.library.path(
            ROOT / doi_hash / "json" / f"{doi_hash}.si-inventory.json"
        )
        missing_items = []
        si_inventory_path = None
        if inv_path.is_file() and not inv_path.is_symlink():
            si_inventory_path = str(inv_path)
            try:
                inv_data = json.loads(inv_path.read_text("utf-8"))
                for inv_entry in inv_data.get("entries") or []:
                    if not isinstance(inv_entry, dict):
                        continue
                    delivery = inv_entry.get("delivery") or {}
                    if delivery.get("status") not in DELIVERED:
                        missing_items.append(
                            {
                                "id": inv_entry.get("id"),
                                "role": inv_entry.get("role"),
                                "label": inv_entry.get("label"),
                                "source_url": inv_entry.get("source_url"),
                                "status": delivery.get("status"),
                                "reason": delivery.get("reason"),
                                "error": delivery.get("error"),
                            }
                        )
            except (OSError, ValueError, TypeError):
                pass
        missing_candidate_ids = [
            m["id"] for m in missing_items if isinstance(m.get("id"), str)
        ]
        return {
            "status": "PARTIAL"
            if items and warnings
            else "FAILED"
            if warnings
            else "COMPLETED"
            if items
            else "NOT_FOUND",
            "items": items,
            "warnings": warnings,
            "missing_candidate_ids": missing_candidate_ids,
            "missing_items": missing_items,
            "si_inventory_path": si_inventory_path,
            "main_unchanged": True,
        }

    @staticmethod
    def _normalized_parent_title(value):
        if not isinstance(value, str):
            return ""
        text = html.unescape(value)
        text = parse_html(text).visible_text
        text = _LATEX_VARIANT_GREEK_RE.sub(r"\1", text)
        text = _LATEX_FONT_SWITCH_RE.sub("{", text)
        text = _LATEX_FORMATTING_CMD_RE.sub("", text)
        text = unicodedata.normalize("NFKC", text).casefold()
        text = "".join(_GREEK_TO_ASCII.get(ch, ch) for ch in text)
        text = "".join(
            ch
            for ch in unicodedata.normalize("NFKD", text)
            if unicodedata.category(ch) != "Mn"
        )
        text = re.sub(r"\s+", " ", text).strip()
        return _title(text)

    @staticmethod
    def validate_parent(entry, main):
        if entry["sha256"] == main.pdf_sha256:
            raise ValueError("standalone_attachment_duplicates_main_article")
        entry_title = StandaloneSupplementService._normalized_parent_title(
            entry.get("title")
        )
        main_title = StandaloneSupplementService._normalized_parent_title(main.title)
        if entry["doi"] != main.doi or (
            entry_title and main_title and entry_title != main_title
        ):
            raise ValueError(
                "standalone attachment DOI/title does not match the selected main article"
            )


__all__ = [
    "SCHEMA",
    "ROOT",
    "ROLES",
    "StandaloneSupplementService",
    "is_doi_pseudo_title",
    "normalize_requested_si_title",
]
