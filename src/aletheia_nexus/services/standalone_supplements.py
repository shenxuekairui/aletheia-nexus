"""DOI-linked attachments without a fabricated main PDF or parser identity."""

from __future__ import annotations

import builtins
import hashlib
import html
import inspect
import json
import math
import re
import unicodedata
import zipfile
from dataclasses import asdict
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

from .settings import atomic_json as _SETTINGS_ATOMIC_JSON
from .supplement_evidence import (
    discovery_allows_completion,
    finalize_si_outcome,
    validate_inventory_payload,
    verified_delivery_fields,
    verify_attachment_receipt_file,
    verify_standalone_supplements,
    with_delivery_summary,
)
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
    inventory_result_fields,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)
from .supplement_repositories import _title
from .supplements import (
    _ACTIVE_INVENTORY_STAGING,
    _COMMIT_SCHEMA,
    _SUFFIXES,
    _TEMP_REGISTRY_LOCK,
    _acquire_owner_lock,
    _cleanup_stale_temps,
    _collect_commit_temp_paths,
    _is_attachment_too_large,
    _is_symlink_or_junction,
    _journal_lock,
    _normalize_resolved,
    _oversized_attachment,
    _read_journal_json,
    _record_staging_temp_path,
    _register_staging_dir,
    _reject_json_constant,
    _retrieve_official_file,
    _safe_within,
    _try_cleanup_file,
    _unlink_journal_file,
    _unregister_staging_dir,
    _validate_attachment,
    _write_journal_json,
    _write_new_json,
    _write_verified_atomic_json,
    discover_supplement_candidates,
    validate_downloaded_attachment,
)

atomic_json = _SETTINGS_ATOMIC_JSON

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
    from aletheia_nexus.core.task_control import TaskCancelled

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


def _normalize_standalone_title(doi: str, title: Any) -> str | None:
    if title is None:
        return None
    if not isinstance(title, str):
        raise ValueError("standalone SI title must be a string or None")
    return normalize_requested_si_title(title, doi)


def _commit_standalone_receipt_matches(
    receipt: dict[str, Any],
    *,
    doi: str,
    role: str,
    expected_sha: str,
    target_name: str,
    record_name: str,
) -> bool:
    if not isinstance(receipt, dict):
        return False
    if (
        receipt.get("schema") != SCHEMA
        or receipt.get("association_status") != "DOI_ONLY"
    ):
        return False
    if receipt.get("main_pdf") is not None:
        return False
    if receipt.get("role") != role or receipt.get("sha256") != expected_sha:
        return False
    if receipt.get("file_name") != target_name:
        return False
    raw_doi = receipt.get("doi")
    if not isinstance(raw_doi, str) or not raw_doi.strip():
        return False
    try:
        if normalize_doi(raw_doi) != doi:
            return False
    except (TypeError, ValueError):
        return False
    url_sha = receipt.get("source_url_sha256")
    if not isinstance(url_sha, str) or not url_sha.strip():
        return False
    expected_id = _id(doi, role, url_sha, expected_sha)
    if (
        receipt.get("id") != expected_id
        or record_name != f"{expected_id}.standalone.json"
    ):
        return False
    return True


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
        data = json.loads(
            record.read_text("utf-8"), parse_constant=_reject_json_constant
        )
        if not isinstance(data, dict):
            raise ValueError("invalid standalone receipt")
        if data.get("schema") != SCHEMA or data.get("association_status") != "DOI_ONLY":
            raise ValueError("invalid standalone receipt")
        if "main_pdf" in data and data["main_pdf"] is not None:
            raise ValueError("standalone receipt cannot bind main_pdf")
        raw_doi = data.get("doi")
        if not isinstance(raw_doi, str) or not raw_doi.strip():
            raise ValueError("invalid standalone DOI")
        doi = normalize_doi(raw_doi)
        if record.parent.name != hashlib.sha256(doi.encode()).hexdigest()[:16]:
            raise ValueError("standalone receipt DOI directory mismatch")
        name = data.get("file_name")
        if (
            not isinstance(name, str)
            or not name.strip()
            or Path(name).name != name
            or "\\" in name
            or "/" in name
            or name in {".", ".."}
        ):
            raise ValueError("invalid standalone filename")
        role = data.get("role")
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("invalid standalone role")
        sha = data.get("sha256")
        if not isinstance(sha, str) or not sha.strip():
            raise ValueError("invalid standalone sha256")
        url_sha = data.get("source_url_sha256")
        if not isinstance(url_sha, str) or not url_sha.strip():
            raise ValueError("invalid standalone source_url_sha256")
        rec_id = data.get("id")
        if not isinstance(rec_id, str):
            raise ValueError("invalid standalone id")
        if (
            "title" in data
            and data["title"] is not None
            and not isinstance(data["title"], str)
        ):
            raise ValueError("invalid standalone title")
        path = self.library.path(record.parent / name, existing=True)
        if sha256_file(path) != sha:
            raise ValueError("standalone file hash or role mismatch")
        suffix = path.suffix.lower()
        if suffix not in _SUFFIXES:
            raise ValueError("unsupported_attachment_extension")
        validation = _validate_attachment(path, suffix)
        expected = _id(doi, role, url_sha, sha)
        if rec_id != expected or record.name != expected + ".standalone.json":
            raise ValueError("standalone receipt identity mismatch")
        entry = {
            "id": expected,
            "doi": doi,
            "title": data.get("title"),
            "role": role,
            "path": str(path),
            "filename": name,
            "sha256": sha,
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

    def _scan_doi_receipt_conflicts(
        self, doi: str
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Detect valid DOI receipts whose target file exists on disk with conflicting content."""
        doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]
        directory = self.library.path(ROOT / doi_hash)
        conflicts: dict[tuple[str, str], dict[str, Any]] = {}
        if not directory.is_dir():
            return conflicts
        for record in sorted(directory.glob("*.standalone.json")):
            if _is_symlink_or_junction(record):
                continue
            try:
                data = json.loads(
                    record.read_text("utf-8"), parse_constant=_reject_json_constant
                )
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if (
                data.get("schema") != SCHEMA
                or data.get("association_status") != "DOI_ONLY"
            ):
                continue
            if "main_pdf" in data and data["main_pdf"] is not None:
                continue
            raw_doi = data.get("doi")
            role = data.get("role")
            name = data.get("file_name")
            sha = data.get("sha256")
            url_sha = data.get("source_url_sha256")
            rec_id = data.get("id")
            if (
                not isinstance(raw_doi, str)
                or not isinstance(role, str)
                or role not in ROLES
                or not isinstance(name, str)
                or not name.strip()
                or Path(name).name != name
                or "\\" in name
                or "/" in name
                or name in {".", ".."}
                or not isinstance(sha, str)
                or not sha.strip()
                or not isinstance(url_sha, str)
                or not url_sha.strip()
                or not isinstance(rec_id, str)
            ):
                continue
            try:
                if normalize_doi(raw_doi) != doi:
                    continue
            except (TypeError, ValueError):
                continue
            if (
                rec_id != _id(doi, role, url_sha, sha)
                or record.name != f"{rec_id}.standalone.json"
            ):
                continue
            try:
                target = self.library.path(record.parent / name)
            except ValueError:
                continue
            if not target.exists() and not _is_symlink_or_junction(target):
                continue
            is_conflict = False
            if _is_symlink_or_junction(target) or not target.is_file():
                is_conflict = True
            else:
                try:
                    if sha256_file(target) != sha:
                        is_conflict = True
                except OSError:
                    is_conflict = True
            if is_conflict:
                conflicts[(url_sha, role)] = {
                    "record_path": record,
                    "record": data,
                    "target": target,
                }
        return conflicts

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
                    from aletheia_nexus.core.task_control import TaskCancelled

                    tc = TaskCancelled(str(exc.error))
                    for attr in (
                        "inventory_persisted",
                        "si_persistence_error",
                        "inventory",
                    ):
                        if hasattr(exc.error, attr):
                            setattr(tc, attr, getattr(exc.error, attr))
                    raise tc from exc.error
                raise exc.error
            return {
                "status": "SKIPPED",
                "doi": normalize_doi(doi),
                "items": [],
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
                "si_count": 0,
                "diagnostics": [],
                "inventory_persisted": True,
                "inventory_error": None,
                "interaction_skipped": True,
            }
        except AcquisitionCancelledError as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            tc = TaskCancelled(str(exc))
            for attr in ("inventory_persisted", "si_persistence_error", "inventory"):
                if hasattr(exc, attr):
                    setattr(tc, attr, getattr(exc, attr))
            raise tc from exc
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

    def _recover_incomplete_commits(
        self,
        doi: str,
        doi_hash: str,
        directory: Path,
        records_dir: Path,
        diagnostics: builtins.list[dict[str, Any]],
    ) -> None:
        commits_dir = records_dir / ".commits"
        active_commit_temps = _collect_commit_temp_paths(commits_dir, records_dir)
        commit_snapshots: builtins.list[
            tuple[Path, str | None, dict[str, Any] | None]
        ] = []
        with _journal_lock(records_dir, diagnostics=diagnostics):
            if commits_dir.is_dir() and _safe_within(commits_dir, records_dir):
                for commit_file in sorted(commits_dir.glob("*.commit.json")):
                    if _is_symlink_or_junction(commit_file):
                        commit_snapshots.append(
                            (commit_file, "commit_file_is_symlink", None)
                        )
                        continue
                    try:
                        cdata = _read_journal_json(commit_file)
                    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                        commit_snapshots.append(
                            (commit_file, "corrupt_commit_journal", None)
                        )
                        continue
                    if (
                        not isinstance(cdata, dict)
                        or cdata.get("schema") != _COMMIT_SCHEMA
                    ):
                        commit_snapshots.append(
                            (commit_file, "invalid_commit_schema", None)
                        )
                        continue
                    commit_snapshots.append((commit_file, None, cdata))

        dir_root = _normalize_resolved(directory.resolve())
        commit_roots = (dir_root,)

        if commit_snapshots:
            for commit_file, err_reason, cdata in commit_snapshots:
                if err_reason is not None or cdata is None:
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": err_reason or "corrupt_commit_journal",
                            "needs_review": True,
                        }
                    )
                    continue
                raw_cdoi = cdata.get("doi")
                if not isinstance(raw_cdoi, str) or not raw_cdoi.strip():
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "missing_commit_doi",
                            "needs_review": True,
                        }
                    )
                    continue
                try:
                    cdoi_norm = normalize_doi(raw_cdoi)
                except (TypeError, ValueError):
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "invalid_commit_doi",
                            "needs_review": True,
                        }
                    )
                    continue
                if cdoi_norm != doi:
                    continue
                if cdata.get("stage") in {
                    "CONFLICT_PRESERVED",
                    "UNPROVEN_COMMIT_ARTIFACT",
                }:
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_id": cdata.get("commit_id"),
                            "target_path": cdata.get("target_path"),
                            "reason": "conflict_preserved",
                            "needs_review": True,
                        }
                    )
                    continue
                raw_target = cdata.get("target_path")
                raw_record = cdata.get("receipt_path")
                raw_temp = cdata.get("temp_path")
                expected_sha = cdata.get("sha256")
                role = cdata.get("role")
                receipt = cdata.get("receipt")
                if (
                    not isinstance(raw_target, str)
                    or not isinstance(raw_record, str)
                    or not isinstance(raw_temp, str)
                    or not isinstance(expected_sha, str)
                    or not isinstance(role, str)
                    or role not in ROLES
                    or not isinstance(receipt, dict)
                ):
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "incomplete_commit_fields",
                            "needs_review": True,
                        }
                    )
                    continue
                target_path = Path(raw_target)
                record_path = Path(raw_record)
                temp_path = Path(raw_temp)
                raw_staged_rec = cdata.get("staged_receipt_path")
                staged_rec_ok = raw_staged_rec is None or (
                    isinstance(raw_staged_rec, str)
                    and _safe_within(Path(raw_staged_rec), directory)
                )
                if (
                    not _safe_within(target_path, directory)
                    or not _safe_within(record_path, directory)
                    or not _safe_within(temp_path, directory)
                    or not staged_rec_ok
                ):
                    cdata["stage"] = "CONFLICT_PRESERVED"
                    with _journal_lock(records_dir, diagnostics=diagnostics):
                        _write_journal_json(commit_file, cdata)
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_id": cdata.get("commit_id"),
                            "target_path": raw_target,
                            "reason": "unsafe_commit_paths",
                            "needs_review": True,
                        }
                    )
                    continue

                if target_path.exists() or _is_symlink_or_junction(target_path):
                    valid_target = False
                    if (
                        not _is_symlink_or_junction(target_path)
                        and target_path.is_file()
                        and sha256_file(target_path) == expected_sha
                    ):
                        suffix = target_path.suffix.lower()
                        if suffix in _SUFFIXES:
                            try:
                                _validate_attachment(target_path, suffix)
                                valid_target = True
                            except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                                valid_target = False
                    if not valid_target:
                        if temp_path.is_file() and _safe_within(
                            temp_path, records_dir / ".staging"
                        ):
                            _try_cleanup_file(temp_path, diagnostics)
                        if isinstance(raw_staged_rec, str):
                            srp = Path(raw_staged_rec)
                            if srp.is_file() and _safe_within(
                                srp, records_dir / ".staging"
                            ):
                                _try_cleanup_file(srp, diagnostics)
                        active_commit_temps.discard(raw_temp)
                        if isinstance(raw_staged_rec, str):
                            active_commit_temps.discard(raw_staged_rec)
                        cdata["stage"] = "CONFLICT_PRESERVED"
                        with _journal_lock(records_dir, diagnostics=diagnostics):
                            _write_journal_json(commit_file, cdata)
                        diagnostics.append(
                            {
                                "status": "UNPROVEN_COMMIT_ARTIFACT",
                                "commit_id": cdata.get("commit_id"),
                                "target_path": str(target_path),
                                "reason": "target_hash_or_format_mismatch",
                                "needs_review": True,
                            }
                        )
                        continue

                    conflict_reason: str | None = None
                    rc_check = verify_attachment_receipt_file(
                        record_path,
                        expected_doi=doi,
                        expected_role=role,
                        expected_sha256=expected_sha,
                        file_path=target_path,
                        roots=commit_roots,
                        standalone=True,
                    )
                    if not rc_check["valid"]:
                        if rc_check["issue"] in {"MISSING_RECEIPT", "INVALID_RECEIPT"}:
                            existing_valid_conflict = False
                            if record_path.exists() and not _is_symlink_or_junction(
                                record_path
                            ):
                                try:
                                    existing_json = json.loads(
                                        record_path.read_text(encoding="utf-8"),
                                        parse_constant=_reject_json_constant,
                                    )
                                    if isinstance(
                                        existing_json, dict
                                    ) and existing_json.get("schema") in {
                                        SCHEMA,
                                        "aletheia-nexus/attachment-source/v1",
                                        "aletheia-nexus/local-attachment/v1",
                                    }:
                                        existing_valid_conflict = True
                                except (
                                    OSError,
                                    UnicodeError,
                                    json.JSONDecodeError,
                                    ValueError,
                                ):
                                    existing_valid_conflict = False
                            if existing_valid_conflict:
                                conflict_reason = "conflicting_receipt_preserved"
                            elif not _commit_standalone_receipt_matches(
                                receipt,
                                doi=doi,
                                role=role,
                                expected_sha=expected_sha,
                                target_name=target_path.name,
                                record_name=record_path.name,
                            ):
                                conflict_reason = "commit_receipt_invalid"
                            else:
                                with self.library._locked():
                                    _write_verified_atomic_json(
                                        record_path,
                                        receipt,
                                        allow_overwrite=True,
                                        diagnostics=diagnostics,
                                        records_dir=records_dir,
                                    )
                                recheck = verify_attachment_receipt_file(
                                    record_path,
                                    expected_doi=doi,
                                    expected_role=role,
                                    expected_sha256=expected_sha,
                                    file_path=target_path,
                                    roots=commit_roots,
                                    standalone=True,
                                )
                                if not recheck["valid"]:
                                    conflict_reason = str(
                                        recheck["issue"] or "receipt_reverify_failed"
                                    )
                        else:
                            conflict_reason = str(
                                rc_check["issue"] or "conflicting_receipt_preserved"
                            )

                    if conflict_reason is not None:
                        if temp_path.is_file() and _safe_within(
                            temp_path, records_dir / ".staging"
                        ):
                            _try_cleanup_file(temp_path, diagnostics)
                        if isinstance(raw_staged_rec, str):
                            srp = Path(raw_staged_rec)
                            if srp.is_file() and _safe_within(
                                srp, records_dir / ".staging"
                            ):
                                _try_cleanup_file(srp, diagnostics)
                        active_commit_temps.discard(raw_temp)
                        if isinstance(raw_staged_rec, str):
                            active_commit_temps.discard(raw_staged_rec)
                        cdata["stage"] = "CONFLICT_PRESERVED"
                        with _journal_lock(records_dir, diagnostics=diagnostics):
                            _write_journal_json(commit_file, cdata)
                        diagnostics.append(
                            {
                                "status": "UNPROVEN_COMMIT_ARTIFACT",
                                "commit_id": cdata.get("commit_id"),
                                "target_path": str(target_path),
                                "reason": conflict_reason,
                                "needs_review": True,
                            }
                        )
                        continue

                    if temp_path.is_file() and _safe_within(temp_path, directory):
                        _unlink_journal_file(temp_path)
                    if isinstance(raw_staged_rec, str):
                        srp = Path(raw_staged_rec)
                        if _safe_within(srp, directory) and srp.is_file():
                            _unlink_journal_file(srp)
                    active_commit_temps.discard(raw_temp)
                    if isinstance(raw_staged_rec, str):
                        active_commit_temps.discard(raw_staged_rec)
                    with _journal_lock(records_dir, diagnostics=diagnostics):
                        _unlink_journal_file(commit_file)
                    diagnostics.append(
                        {
                            "status": "RECOVERED_INCOMPLETE_COMMIT",
                            "commit_id": cdata.get("commit_id"),
                            "path": str(target_path),
                            "source_record": str(record_path),
                        }
                    )
                else:
                    if temp_path.is_file() and _safe_within(temp_path, directory):
                        _unlink_journal_file(temp_path)
                    if isinstance(raw_staged_rec, str):
                        srp = Path(raw_staged_rec)
                        if _safe_within(srp, directory) and srp.is_file():
                            _unlink_journal_file(srp)
                    active_commit_temps.discard(raw_temp)
                    if isinstance(raw_staged_rec, str):
                        active_commit_temps.discard(raw_staged_rec)
                    with _journal_lock(records_dir, diagnostics=diagnostics):
                        _unlink_journal_file(commit_file)

            with _journal_lock(records_dir, diagnostics=diagnostics):
                if commits_dir.is_dir() and not any(commits_dir.iterdir()):
                    try:
                        commits_dir.rmdir()
                    except OSError:
                        pass

        _cleanup_stale_temps(
            directory,
            records_dir,
            active_commit_temps=active_commit_temps,
            inventory_stem=doi_hash,
            diagnostics=diagnostics,
        )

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
        prior_inventory=None,
    ):
        doi = normalize_doi(doi)
        title = _normalize_standalone_title(doi, title)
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
        records_dir = directory / "json"
        if records_dir.is_symlink() or (
            hasattr(records_dir, "is_junction") and records_dir.is_junction()
        ):
            raise ValueError("unsafe_SI_record_directory")
        diagnostics: list[dict[str, Any]] = []
        metadata: dict[str, Any] | None = None
        items: list[dict[str, Any]] = []
        source_record = None
        deliveries: list[dict[str, Any]] = []
        all_candidates: list[dict[str, Any]] = []
        discovery_state: dict[str, Any] = {}
        reconciled_inventory: dict[str, Any] | None = None
        inv_path: Path | None = None
        inventory_required = False
        inventory_persisted = True
        inventory_persistence_error: dict[str, Any] | None = None

        if directory.exists() or records_dir.exists():
            self._recover_incomplete_commits(
                doi, doi_hash, directory, records_dir, diagnostics
            )

        ev_check = verify_standalone_supplements(
            doi,
            library=self.library,
            prior_inventory=prior_inventory,
            include_peer_review=include_peer_review,
        )
        has_unproven_commit = any(
            isinstance(d, dict) and d.get("status") == "UNPROVEN_COMMIT_ARTIFACT"
            for d in diagnostics
        )
        if ev_check["category"] == "NEEDS_REVIEW" or has_unproven_commit:
            valid_items = [
                {
                    "status": "REUSED",
                    "path": ri["resolved_path"],
                    "role": ri["role"],
                    "sha256": ri["sha256"],
                    "source_record": ri["source_record"],
                }
                for ri in (ev_check.get("resolved_items") or ())
                if isinstance(ri, dict) and ri.get("valid") and ri.get("resolved_path")
            ]
            conflict_nr_items = [
                {
                    "status": "NEEDS_REVIEW",
                    "reason": "FILE_CONFLICT",
                    "role": ri.get("role") or "SUPPLEMENT",
                    "path": ri.get("historical_path") or ri.get("path"),
                    "source_record": ri.get("source_record"),
                    "sha256": ri.get("sha256"),
                    "needs_review": True,
                    "can_retry": False,
                }
                for ri in (ev_check.get("resolved_items") or ())
                if isinstance(ri, dict) and ri.get("file_issue") == "FILE_CONFLICT"
            ]
            nr_items = [*valid_items, *conflict_nr_items]
            nr_reason_code = (
                ev_check["reason_code"]
                if ev_check["category"] == "NEEDS_REVIEW"
                else "si_unproven_commit_artifact"
            )
            nr_reason = (
                ev_check["reason"]
                if ev_check["category"] == "NEEDS_REVIEW"
                else "发现未完成或存在冲突的独立 SI 提交日志，已中止以保留原文件并人工核对。"
            )
            nr_issue = (
                ev_check["evidence_issue"]
                if ev_check["category"] == "NEEDS_REVIEW"
                else "UNPROVEN_COMMIT_ARTIFACT"
            )
            nr_status = (
                ev_check["evidence_status"]
                if ev_check["category"] == "NEEDS_REVIEW"
                else "NEEDS_REVIEW"
            )
            nr_conflict_count = (
                int(ev_check["conflict_count"])
                if type(ev_check.get("conflict_count")) is int
                else sum(
                    1
                    for ri in (ev_check.get("resolved_items") or ())
                    if isinstance(ri, dict)
                    and (
                        ri.get("conflict")
                        or ri.get("file_issue") == "FILE_CONFLICT"
                        or ri.get("receipt_issue") is not None
                    )
                )
            )
            return {
                "status": "NEEDS_REVIEW",
                "doi": doi,
                "title": title,
                "needs_review": True,
                "reason_code": nr_reason_code,
                "reason": nr_reason,
                "evidence_issue": nr_issue,
                "evidence_status": nr_status,
                "items": nr_items,
                "resolved_items": ev_check.get("resolved_items") or [],
                "conflict_count": nr_conflict_count,
                "errors": [
                    {
                        "status": nr_issue or "NEEDS_REVIEW",
                        "reason": nr_reason,
                    }
                ],
                "diagnostics": diagnostics,
                "truncated": False,
                "discovered": 0,
                "inventory": None,
                "inventory_path": ev_check.get("resolved_inventory_path"),
                "inventory_persisted": ev_check.get("resolved_inventory_path")
                is not None,
                "inventory_error": None,
                "si_directory": str(directory) if directory.exists() else None,
                "association_status": "DOI_ONLY",
                "main_status": "NOT_REQUESTED",
                "interaction_skipped": False,
                "reused_count": len(valid_items),
                "saved_count": 0,
                "inventory_rebuilt": False,
                "needs_network": False,
                "discovery_incomplete": False,
                "si_count": sum(
                    1 for it in valid_items if it.get("role") == "SUPPLEMENT"
                ),
            }

        historical_state: dict[str, Any] = {
            "loaded": False,
            "historical_inventory": None,
            "cached": [],
            "conflicts": {},
            "verified_historical": [],
        }

        def _ensure_historical_loaded() -> None:
            if historical_state["loaded"]:
                return
            historical_state["loaded"] = True
            hist_inv = None
            hist_inv_path = records_dir / f"{doi_hash}.si-inventory.json"
            if hist_inv_path.exists() or _is_symlink_or_junction(hist_inv_path):
                if _safe_within(hist_inv_path, records_dir) and hist_inv_path.is_file():
                    try:
                        parsed = json.loads(
                            hist_inv_path.read_text(encoding="utf-8"),
                            parse_constant=_reject_json_constant,
                        )
                        validated_inv, _ = validate_inventory_payload(
                            parsed, expected_doi=doi
                        )
                        if validated_inv is not None:
                            hist_inv = validated_inv
                        else:
                            diagnostics.append(
                                {
                                    "status": "HISTORICAL_INVENTORY_INVALID",
                                    "path": str(hist_inv_path),
                                }
                            )
                    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                        diagnostics.append(
                            {
                                "status": "HISTORICAL_INVENTORY_INVALID",
                                "path": str(hist_inv_path),
                            }
                        )
            historical_state["historical_inventory"] = hist_inv
            hist_id_by_url_role: dict[tuple[str, str], str] = {}
            hist_id_by_sha_role: dict[tuple[str, str], str] = {}
            if isinstance(hist_inv, dict):
                for e in hist_inv.get("entries") or ():
                    if not isinstance(e, dict) or not isinstance(e.get("id"), str):
                        continue
                    role = e.get("role")
                    url_sha = e.get("source_url_sha256")
                    if isinstance(role, str) and isinstance(url_sha, str) and url_sha:
                        hist_id_by_url_role.setdefault((role, url_sha), e["id"])
                    deliv = e.get("delivery")
                    if (
                        isinstance(deliv, dict)
                        and isinstance(deliv.get("sha256"), str)
                        and isinstance(role, str)
                    ):
                        hist_id_by_sha_role.setdefault((role, deliv["sha256"]), e["id"])

            cached_entries, cache_warnings = self._verified_doi_cache(doi)
            diagnostics.extend(cache_warnings)
            historical_state["cached"] = cached_entries
            historical_state["conflicts"] = self._scan_doi_receipt_conflicts(doi)
            vh_list: list[dict[str, Any]] = []
            for entry in cached_entries:
                rec = entry.get("record") or {}
                url_sha = rec.get("source_url_sha256")
                role = entry["role"]
                sha = entry["sha256"]
                cid = (
                    rec.get("candidate_id")
                    or (
                        hist_id_by_url_role.get((role, url_sha))
                        if isinstance(url_sha, str)
                        else None
                    )
                    or hist_id_by_sha_role.get((role, sha))
                )
                vh_entry: dict[str, Any] = {
                    "candidate_id": cid,
                    "role": role,
                    "sha256": sha,
                    "path": entry["path"],
                    "source_record": entry["source_record"],
                    "source_url": rec.get("source_url"),
                    "source_url_sha256": url_sha,
                    "label": rec.get("link_label"),
                    "size_bytes": entry.get("size_bytes"),
                    "parseable": bool(entry.get("parseable")),
                }
                if "unparseable_reason" in entry:
                    vh_entry["unparseable_reason"] = entry["unparseable_reason"]
                if "integrity_depth" in entry:
                    vh_entry["integrity_depth"] = entry["integrity_depth"]
                vh_list.append(vh_entry)
            historical_state["verified_historical"] = vh_list

        # Load historical inventory before Boundary 1 can overwrite it (when directory exists)
        if directory.is_dir():
            _ensure_historical_loaded()

        run_token = uuid4().hex
        staging_dir: Path | None = None
        owner_lock_handle = None
        owner_lock_path: Path | None = None

        def _ensure_staging_dir() -> Path:
            nonlocal staging_dir, owner_lock_handle, owner_lock_path
            if staging_dir is None:
                staging_dir = records_dir / ".staging" / run_token
                staging_dir.mkdir(parents=True, exist_ok=True)
                owner_lock_path = staging_dir / ".owner.lock"
                owner_lock_handle = _acquire_owner_lock(owner_lock_path)
                _register_staging_dir(
                    records_dir, run_token, staging_dir, owner_lock_path
                )
            return staging_dir

        def _attach_cancel_persistence(target_exc):
            if inventory_required and not inventory_persisted:
                target_exc.inventory_persisted = False
                target_exc.si_persistence_error = (
                    dict(inventory_persistence_error)
                    if inventory_persistence_error is not None
                    else {"status": "SI_INVENTORY_WRITE_FAILED", "error": "OSError"}
                )
                target_exc.inventory = reconciled_inventory
            else:
                target_exc.inventory_persisted = inventory_persisted
                target_exc.si_persistence_error = None
                target_exc.inventory = reconciled_inventory
            return target_exc

        def _build_stopped_inventory(reason="CANCELLED") -> dict[str, Any]:
            existing = discovery_state.get("discovery")
            if isinstance(existing, dict) and isinstance(
                existing.get("inventory"), dict
            ):
                return existing["inventory"]
            fallback_sources: list[dict[str, Any]] = []
            record_source(
                fallback_sources,
                "article",
                "official_article",
                {"status": reason, "reason": reason},
            )
            return reconcile_inventory(doi, fallback_sources, [])

        def _persist_inventory(
            stop_reason: str | None = None,
            *,
            inventory_override: dict[str, Any] | None = None,
        ):
            nonlocal \
                inventory_required, \
                inventory_persisted, \
                inventory_persistence_error
            _ensure_historical_loaded()
            base_inventory = (
                inventory_override
                if inventory_override is not None
                else discovery_state["discovery"]["inventory"]
            )
            effective_stop_reason = stop_reason
            discovery_errors = (discovery_state.get("discovery") or {}).get(
                "errors"
            ) or ()
            if (
                effective_stop_reason is None
                and not all_candidates
                and discovery_errors
                and historical_state["verified_historical"]
            ):
                effective_stop_reason = str(
                    discovery_errors[0].get("status") or "DISCOVERY_FAILED"
                )
            reconciled = reconcile_delivery(
                base_inventory,
                deliveries,
                excluded_roles=() if include_peer_review else ("PEER_REVIEW",),
                max_files=max_files,
                stop_reason=effective_stop_reason,
                historical_inventory=historical_state["historical_inventory"],
                verified_historical_deliveries=historical_state["verified_historical"],
            )
            discovery_executed = any(
                source.get("status") != "NOT_CHECKED"
                for source in reconciled.get("sources", ())
            )
            if (
                not (
                    all_candidates
                    or items
                    or deliveries
                    or discovery_executed
                    or historical_state["verified_historical"]
                    or historical_state["historical_inventory"] is not None
                )
                and effective_stop_reason != "CANCELLED"
            ):
                return reconciled, None
            inventory_required = True
            inv_key: str | None = None
            try:
                with _journal_lock(records_dir, create=True, diagnostics=diagnostics):
                    records_dir.mkdir(parents=True, exist_ok=True)
                    candidate_inv = self.library.path(
                        records_dir / f"{doi_hash}.si-inventory.json"
                    )
                    if _is_symlink_or_junction(candidate_inv) or not _safe_within(
                        candidate_inv, records_dir
                    ):
                        raise ValueError("unsafe_SI_inventory_path")
                    inv_key = str(_normalize_resolved(candidate_inv)).casefold()
                    with _TEMP_REGISTRY_LOCK:
                        _ACTIVE_INVENTORY_STAGING.add(inv_key)
                    if atomic_json is not _SETTINGS_ATOMIC_JSON:
                        atomic_json(candidate_inv, reconciled)
                    else:
                        _write_verified_atomic_json(
                            candidate_inv,
                            reconciled,
                            allow_overwrite=True,
                            diagnostics=diagnostics,
                            records_dir=records_dir,
                            run_token=run_token,
                        )
                    if not candidate_inv.is_file() or candidate_inv.stat().st_size <= 0:
                        raise OSError("inventory_file_missing_after_write")
                    reloaded_inv = _read_journal_json(candidate_inv)
                    validated_inv, inv_errs = validate_inventory_payload(
                        reloaded_inv, expected_doi=doi
                    )
                    if validated_inv is None:
                        code = inv_errs[0]["code"] if inv_errs else "INVALID"
                        raise ValueError(
                            f"inventory_post_write_validation_failed:{code}"
                        )
                inventory_persisted = True
                inventory_persistence_error = None
                return reconciled, candidate_inv
            except Exception as inv_exc:
                inventory_persisted = False
                inventory_persistence_error = {
                    "status": "SI_INVENTORY_WRITE_FAILED",
                    "error": type(inv_exc).__name__,
                }
                diagnostics.append(dict(inventory_persistence_error))
                reconciled["delivery"]["persisted"] = False
                reconciled["delivery"]["persistence_error"] = dict(
                    inventory_persistence_error
                )
                return reconciled, None
            finally:
                if inv_key is not None:
                    with _TEMP_REGISTRY_LOCK:
                        _ACTIVE_INVENTORY_STAGING.discard(inv_key)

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
                    from aletheia_nexus.core.task_control import TaskCancelled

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
                from aletheia_nexus.core.task_control import TaskCancelled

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
                sources_by_id: dict[str, dict[str, Any]] = {}
                source_order: list[str] = []
                extra_sources: list[dict[str, Any]] = []
                for prev_src in previous_sources:
                    if (
                        isinstance(prev_src, dict)
                        and isinstance(prev_src.get("id"), str)
                        and prev_src["id"]
                    ):
                        sid = prev_src["id"]
                        sources_by_id[sid] = prev_src
                        if sid not in source_order:
                            source_order.append(sid)
                    elif isinstance(prev_src, dict):
                        extra_sources.append(prev_src)
                for src in discovery["inventory"]["sources"]:
                    if not isinstance(src, dict):
                        continue
                    attempts = src.get("attempts") or []
                    latest_att = (
                        attempts[-1]
                        if attempts and isinstance(attempts[-1], dict)
                        else {}
                    )
                    is_spoofed_explicit = (
                        src.get("status") == "NOT_CHECKED"
                        and latest_att.get("reason") == "EXPLICIT_PAGE_SCOPE"
                    )
                    sid = (
                        src.get("id")
                        if isinstance(src.get("id"), str) and src.get("id")
                        else None
                    )
                    if is_spoofed_explicit:
                        if sid is not None and sid in sources_by_id:
                            continue
                        cleaned_src = {
                            **src,
                            "attempts": [
                                {**a, "reason": "RETRY_SKIPPED"}
                                if isinstance(a, dict)
                                and a.get("reason") == "EXPLICIT_PAGE_SCOPE"
                                else a
                                for a in attempts
                            ],
                        }
                        if sid is not None:
                            sources_by_id[sid] = cleaned_src
                            source_order.append(sid)
                        else:
                            extra_sources.append(cleaned_src)
                    elif src.get("status") != "NOT_CHECKED" or (
                        sid is None or sid not in sources_by_id
                    ):
                        if sid is not None and sid in sources_by_id:
                            prev_attempts = list(
                                sources_by_id[sid].get("attempts") or ()
                            )
                            merged_src = {
                                **src,
                                "attempts": [*prev_attempts, *attempts]
                                if attempts
                                else prev_attempts,
                            }
                            sources_by_id[sid] = merged_src
                        elif sid is not None:
                            sources_by_id[sid] = src
                            source_order.append(sid)
                        else:
                            extra_sources.append(src)
                sources = [sources_by_id[sid] for sid in source_order] + extra_sources
                observations = previous_discovery["items"] + discovery["items"]
                discovery["inventory"] = reconcile_inventory(doi, sources, observations)
                discovery["items"] = list(
                    {candidate_id(i): i for i in observations}.values()
                )
                retry_article_clear = any(
                    isinstance(src, dict)
                    and src.get("id") == "article"
                    and src.get("status") in {"DISCOVERED", "NOT_FOUND", "COMPLETED"}
                    and not (src.get("attempts") or [{}])[-1].get("errors")
                    and not any(
                        isinstance(ex, dict) and ex.get("role")
                        for ex in (
                            (src.get("attempts") or [{}])[-1].get("excluded") or ()
                        )
                    )
                    for src in discovery["inventory"].get("sources", ())
                )
                resolved_article_statuses = (
                    {"INTERACTION_REQUIRED", "PAGE_FAILED", "BROWSER_PAGE_UNAVAILABLE"}
                    if retry_article_clear
                    else {"INTERACTION_REQUIRED"}
                )
                preserved_prev_errors = [
                    err
                    for err in previous_discovery["errors"]
                    if not (
                        isinstance(err, dict)
                        and (
                            err.get("status") in resolved_article_statuses
                            or (
                                retry_article_clear
                                and err.get("status") == "DISCOVERY_INCOMPLETE"
                                and err.get("source") in {None, "article"}
                            )
                        )
                    )
                ]
                merged_errors = list(preserved_prev_errors)
                for err in discovery["errors"]:
                    if err not in merged_errors:
                        merged_errors.append(err)
                discovery["errors"] = merged_errors
                if (
                    not discovery_allows_completion(discovery["inventory"])
                    and not discovery["errors"]
                ):
                    discovery["errors"].extend(
                        incomplete_discovery_errors(discovery["inventory"])
                    )
                discovery_state["discovery"] = discovery
        except BaseException as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            inner_err = exc.error if isinstance(exc, SIWaitStopped) else exc
            if isinstance(exc, SIWaitStopped) and inner_err is None:
                stopped, path = _persist_inventory(
                    stop_reason="INTERACTION_SKIPPED",
                    inventory_override=_build_stopped_inventory("INTERACTION_SKIPPED"),
                )
                return {
                    "status": "SKIPPED",
                    "items": [],
                    "errors": [],
                    "diagnostics": diagnostics,
                    "interaction_skipped": True,
                    "inventory": stopped,
                    "inventory_path": str(path) if path is not None else None,
                    "inventory_persisted": inventory_persisted,
                    "inventory_error": inventory_persistence_error,
                    **inventory_result_fields(
                        stopped, inventory_persisted, diagnostics
                    ),
                    "doi": doi,
                    "main_status": "NOT_REQUESTED",
                    "association_status": "DOI_ONLY",
                    "si_count": 0,
                }
            if isinstance(inner_err, (TaskCancelled, AcquisitionCancelledError)):
                reconciled_inventory, inv_path = _persist_inventory(
                    stop_reason="CANCELLED",
                    inventory_override=_build_stopped_inventory(),
                )
                if isinstance(inner_err, TaskCancelled) and isinstance(
                    exc, SIWaitStopped
                ):
                    _attach_cancel_persistence(inner_err)
                    raise inner_err from exc
                if isinstance(inner_err, AcquisitionCancelledError):
                    tc = TaskCancelled(str(inner_err))
                    _attach_cancel_persistence(tc)
                    raise tc from exc
                _attach_cancel_persistence(inner_err)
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
        _ensure_historical_loaded()
        cached = historical_state["cached"]
        by_url = {
            (item["record"]["source_url_sha256"], item["role"]): item for item in cached
        }
        by_content = {(item["role"], item["sha256"]): item for item in cached}
        conflict_by_url = historical_state["conflicts"]

        # Boundary 1: persist initial discovery inventory
        reconciled_inventory, inv_path = _persist_inventory(
            stop_reason="INTERACTION_SKIPPED" if interaction_skipped else None
        )

        current_attachment = None
        current_recorded = False
        stop_reason = None
        caught_cancel_exc = None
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
                resource, staged_receipt, commit_path = None, None, None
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
                    conflict_hit = conflict_by_url.get(
                        (source_hash, attachment["role"])
                    )
                    if conflict_hit is not None:
                        conf_rec = conflict_hit["record"]
                        conf_item = {
                            "status": "NEEDS_REVIEW",
                            "reason": "FILE_CONFLICT",
                            "role": attachment["role"],
                            "path": str(conflict_hit["target"]),
                            "filename": conf_rec["file_name"],
                            "source_record": str(conflict_hit["record_path"]),
                            "source_url": redact_url_for_record(attachment["url"]),
                            "sha256": conf_rec["sha256"],
                            "needs_review": True,
                            "can_retry": False,
                        }
                        items.append(conf_item)
                        record_delivery(deliveries, attachment, conf_item)
                        current_recorded = True
                        iteration_completed = True
                        continue
                    try:
                        directory.mkdir(parents=True, exist_ok=True)
                        dl_dir = _ensure_staging_dir()
                        while True:
                            try:
                                if transport == "browser_session":
                                    resource = browser.file_fetch(
                                        attachment["url"],
                                        source_page=attachment["page"],
                                        extension=attachment["extension"],
                                        output_dir=dl_dir,
                                        max_bytes=max_bytes,
                                        timeout=timeout,
                                        diagnostics=file_diagnostics,
                                        attachment=attachment,
                                    )
                                else:
                                    kwargs = dict(
                                        output_dir=dl_dir,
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
                                _record_staging_temp_path(
                                    records_dir, run_token, resource.local_path
                                )
                                validation = validate_downloaded_attachment(
                                    resource,
                                    attachment,
                                    max_bytes=max_bytes,
                                    diagnostics=file_diagnostics,
                                )
                                break
                            except Exception as exc:
                                from aletheia_nexus.core.task_control import (
                                    TaskCancelled,
                                )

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
                            "candidate_id": candidate_id(attachment),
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
                        staged_receipt = dl_dir / ("." + uuid4().hex + ".receipt.part")
                        _write_new_json(
                            staged_receipt,
                            payload,
                            records_dir=records_dir,
                            run_token=run_token,
                        )
                        with self.library._locked():
                            if record.exists():
                                if target.exists() or _is_symlink_or_junction(target):
                                    if (
                                        not _is_symlink_or_junction(target)
                                        and target.is_file()
                                        and sha256_file(target) == resource.sha256
                                    ):
                                        reuse_entry = self._entry(record)
                                        reuse_entry.pop("record", None)
                                        items.append(
                                            {**reuse_entry, "status": "REUSED"}
                                        )
                                    else:
                                        items.append(
                                            {
                                                "status": "NEEDS_REVIEW",
                                                "reason": "FILE_CONFLICT",
                                                "role": attachment["role"],
                                                "path": str(target),
                                                "filename": name,
                                                "source_record": str(record),
                                                "source_url": redact_url_for_record(
                                                    attachment["url"]
                                                ),
                                                "sha256": resource.sha256,
                                                "needs_review": True,
                                                "can_retry": False,
                                            }
                                        )
                                else:
                                    try:
                                        rec_data = json.loads(record.read_text("utf-8"))
                                    except (
                                        OSError,
                                        UnicodeError,
                                        json.JSONDecodeError,
                                    ):
                                        rec_data = None
                                    rec_doi_ok = False
                                    if isinstance(rec_data, dict) and isinstance(
                                        rec_data.get("doi"), str
                                    ):
                                        try:
                                            rec_doi_ok = (
                                                normalize_doi(rec_data["doi"]) == doi
                                            )
                                        except (TypeError, ValueError):
                                            rec_doi_ok = False
                                    if (
                                        isinstance(rec_data, dict)
                                        and rec_data.get("schema") == SCHEMA
                                        and rec_data.get("id") == identifier
                                        and rec_doi_ok
                                        and rec_data.get("role") == attachment["role"]
                                        and rec_data.get("sha256") == resource.sha256
                                        and rec_data.get("file_name") == name
                                    ):
                                        self.library._publish_import(
                                            [(resource.local_path, target)]
                                        )
                                        restored = self._entry(record)
                                        restored.pop("record", None)
                                        restored_item = {
                                            **restored,
                                            "status": "SAVED",
                                            "restored_from_network": True,
                                        }
                                        items.append(restored_item)
                                        by_content[
                                            (attachment["role"], resource.sha256)
                                        ] = restored
                                        historical_state["verified_historical"].append(
                                            {
                                                "candidate_id": candidate_id(
                                                    attachment
                                                ),
                                                "role": attachment["role"],
                                                "sha256": resource.sha256,
                                                "path": str(target),
                                                "source_record": str(record),
                                                "source_url": redact_url_for_record(
                                                    attachment["url"]
                                                ),
                                                "source_url_sha256": source_hash,
                                                "label": attachment.get("label"),
                                                "size_bytes": restored.get(
                                                    "size_bytes"
                                                ),
                                                "parseable": False,
                                            }
                                        )
                                    else:
                                        items.append(
                                            {
                                                "status": "NEEDS_REVIEW",
                                                "reason": "INVALID_RECEIPT",
                                                "role": attachment["role"],
                                                "path": str(target),
                                                "filename": name,
                                                "source_record": str(record),
                                                "source_url": redact_url_for_record(
                                                    attachment["url"]
                                                ),
                                                "needs_review": True,
                                                "can_retry": False,
                                            }
                                        )
                            elif target.exists() or _is_symlink_or_junction(target):
                                items.append(
                                    {
                                        "status": "NEEDS_REVIEW",
                                        "reason": "FILE_CONFLICT",
                                        "role": attachment["role"],
                                        "path": str(target),
                                        "filename": name,
                                        "source_record": str(record),
                                        "source_url": redact_url_for_record(
                                            attachment["url"]
                                        ),
                                        "sha256": resource.sha256,
                                        "needs_review": True,
                                        "can_retry": False,
                                    }
                                )
                            else:
                                commit_id = uuid4().hex
                                commits_dir = records_dir / ".commits"
                                commit_path = commits_dir / f"{commit_id}.commit.json"
                                commit_payload = {
                                    "schema": _COMMIT_SCHEMA,
                                    "commit_id": commit_id,
                                    "stage": "PREPARED",
                                    "created_at": _now(),
                                    "run_token": run_token,
                                    "doi": doi,
                                    "id": identifier,
                                    "target_path": str(target),
                                    "receipt_path": str(record),
                                    "temp_path": str(resource.local_path),
                                    "staged_receipt_path": str(staged_receipt),
                                    "sha256": resource.sha256,
                                    "role": attachment["role"],
                                    "source_url_sha256": source_hash,
                                    "receipt": payload,
                                }
                                with _journal_lock(
                                    records_dir, create=True, diagnostics=diagnostics
                                ):
                                    _write_journal_json(
                                        commit_path,
                                        commit_payload,
                                        records_dir=records_dir,
                                        run_token=run_token,
                                    )
                                try:
                                    self.library._publish_import(
                                        [
                                            (resource.local_path, target),
                                            (staged_receipt, record),
                                        ]
                                    )
                                except Exception:
                                    if not target.exists() and not record.exists():
                                        with _journal_lock(
                                            records_dir, diagnostics=diagnostics
                                        ):
                                            _unlink_journal_file(commit_path)
                                        commit_path = None
                                    raise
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
                                historical_state["verified_historical"].append(
                                    {
                                        "candidate_id": candidate_id(attachment),
                                        "role": attachment["role"],
                                        "sha256": resource.sha256,
                                        "path": str(target),
                                        "source_record": str(record),
                                        "source_url": redact_url_for_record(
                                            attachment["url"]
                                        ),
                                        "source_url_sha256": source_hash,
                                        "label": attachment.get("label"),
                                        "size_bytes": saved.get("size_bytes"),
                                        "parseable": False,
                                    }
                                )
                                # Step 7: unlink temporary files BEFORE unlinking commit_path
                                resource.local_path.unlink(missing_ok=True)
                                resource = None
                                staged_receipt.unlink(missing_ok=True)
                                staged_receipt = None
                                with _journal_lock(
                                    records_dir, diagnostics=diagnostics
                                ):
                                    _unlink_journal_file(commit_path)
                                commit_path = None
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
                        from aletheia_nexus.core.task_control import TaskCancelled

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
                        if commit_path is None:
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
            from aletheia_nexus.core.task_control import TaskCancelled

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
                caught_cancel_exc = TaskCancelled(str(exc))
                raise caught_cancel_exc from exc
            if isinstance(exc, SIWaitStopped) and isinstance(
                exc.error, AcquisitionCancelledError
            ):
                caught_cancel_exc = TaskCancelled(str(exc.error))
                raise caught_cancel_exc from exc
            if isinstance(exc, SIWaitStopped) and isinstance(exc.error, TaskCancelled):
                caught_cancel_exc = exc.error
                raise caught_cancel_exc from exc
            elif isinstance(exc, TaskCancelled):
                caught_cancel_exc = exc
            raise
        finally:
            try:
                if stop_reason is None and interaction_skipped:
                    stop_reason = "INTERACTION_SKIPPED"
                reconciled_inventory, inv_path = _persist_inventory(
                    stop_reason=stop_reason
                )
                if caught_cancel_exc is not None:
                    _attach_cancel_persistence(caught_cancel_exc)
            finally:
                commits_dir = records_dir / ".commits"
                with _journal_lock(records_dir, diagnostics=diagnostics):
                    if commits_dir.is_dir() and not any(commits_dir.iterdir()):
                        try:
                            commits_dir.rmdir()
                        except OSError:
                            pass
                if staging_dir is not None and owner_lock_path is not None:
                    _unregister_staging_dir(
                        records_dir,
                        run_token,
                        staging_dir,
                        owner_lock_handle,
                        owner_lock_path,
                    )
        un_delivered_over_limit = (
            any(
                isinstance(e.get("delivery"), dict)
                and e["delivery"].get("reason") == "FILE_LIMIT"
                for e in reconciled_inventory.get("entries", [])
            )
            if isinstance(reconciled_inventory, dict)
            else len(candidates) > max_files
        )
        truncated = discovery["truncated"] or un_delivered_over_limit
        discovery_incomplete = isinstance(
            reconciled_inventory, dict
        ) and not discovery_allows_completion(reconciled_inventory)
        if (
            discovery_incomplete
            and not errors
            and isinstance(reconciled_inventory, dict)
        ):
            errors = list(incomplete_discovery_errors(reconciled_inventory))

        # Pre-settlement live verification gate on disk before finalizing COMPLETED / SI_NOT_FOUND
        post_ev: dict[str, Any] | None = None
        mutated_items = False
        if not (inventory_required and not inventory_persisted):
            prelim_status = finalize_si_outcome(
                items,
                errors,
                truncated=truncated,
                inventory=reconciled_inventory,
                inventory_persisted=inventory_persisted,
            )
            post_ev = verify_standalone_supplements(
                doi,
                library=self.library,
                supplements_data={
                    "status": prelim_status,
                    "errors": errors,
                    "items": items,
                    "inventory": reconciled_inventory,
                    "inventory_path": str(inv_path)
                    if (inv_path is not None and inventory_persisted)
                    else None,
                    "inventory_persisted": inventory_persisted,
                    "truncated": truncated,
                },
                include_peer_review=include_peer_review,
            )
            invalid_by_sr: dict[str, dict[str, Any]] = {}
            invalid_by_path: dict[str, dict[str, Any]] = {}
            for ri in post_ev.get("resolved_items") or ():
                if not isinstance(ri, dict) or ri.get("valid") is not False:
                    continue
                if isinstance(ri.get("source_record"), str) and ri["source_record"]:
                    invalid_by_sr[
                        str(_normalize_resolved(Path(ri["source_record"]))).casefold()
                    ] = ri
                for pkey in ("resolved_path", "historical_path", "path"):
                    pval = ri.get(pkey)
                    if isinstance(pval, str) and pval:
                        invalid_by_path[
                            str(_normalize_resolved(Path(pval))).casefold()
                        ] = ri
            mutated_items = False
            for idx_it, it in enumerate(items):
                if not isinstance(it, dict) or it.get("status") not in {
                    "SAVED",
                    "REUSED",
                }:
                    continue
                matched_ri = None
                it_sr = it.get("source_record")
                if isinstance(it_sr, str) and it_sr:
                    matched_ri = invalid_by_sr.get(
                        str(_normalize_resolved(Path(it_sr))).casefold()
                    )
                if (
                    matched_ri is None
                    and isinstance(it.get("path"), str)
                    and it["path"]
                ):
                    matched_ri = invalid_by_path.get(
                        str(_normalize_resolved(Path(it["path"]))).casefold()
                    )
                if matched_ri is not None:
                    mutated_items = True
                    r_issue = matched_ri.get("receipt_issue")
                    f_issue = matched_ri.get("file_issue")
                    if r_issue is not None or f_issue == "FILE_CONFLICT":
                        updated_it = {
                            **it,
                            "status": "NEEDS_REVIEW",
                            "reason": r_issue or f_issue,
                            "needs_review": True,
                            "can_retry": False,
                        }
                    else:
                        updated_it = {
                            **it,
                            "status": "FAILED",
                            "error": f_issue or "EVIDENCE_INVALID",
                        }
                    items[idx_it] = updated_it
                    for deliv in deliveries:
                        if not isinstance(deliv, dict):
                            continue
                        same_sr = (
                            isinstance(it_sr, str)
                            and it_sr
                            and deliv.get("source_record") == it_sr
                        )
                        same_path = (
                            isinstance(it.get("path"), str)
                            and it["path"]
                            and deliv.get("path") == it["path"]
                        )
                        if same_sr or same_path:
                            deliv["status"] = updated_it["status"]
                            if updated_it.get("reason"):
                                deliv["reason"] = updated_it["reason"]
                            if updated_it.get("error"):
                                deliv["error"] = updated_it["error"]
            if mutated_items:
                reconciled_inventory, inv_path = _persist_inventory(
                    stop_reason=stop_reason
                )
                post_ev = verify_standalone_supplements(
                    doi,
                    library=self.library,
                    supplements_data={
                        "status": "PARTIAL",
                        "items": items,
                        "inventory": reconciled_inventory,
                        "inventory_path": str(inv_path)
                        if (inv_path is not None and inventory_persisted)
                        else None,
                        "inventory_persisted": inventory_persisted,
                        "truncated": truncated,
                    },
                    include_peer_review=include_peer_review,
                )

        delivered_sr_keys = {
            str(_normalize_resolved(Path(sr))).casefold()
            for sr in (
                *(
                    e["delivery"].get("source_record")
                    for e in (
                        reconciled_inventory.get("entries", ())
                        if isinstance(reconciled_inventory, dict)
                        else ()
                    )
                    if isinstance(e, dict) and isinstance(e.get("delivery"), dict)
                ),
                *(it.get("source_record") for it in items if isinstance(it, dict)),
            )
            if isinstance(sr, str) and sr
        }
        all_entries_excluded = bool(
            isinstance(reconciled_inventory, dict)
            and reconciled_inventory.get("entries")
            and all(
                isinstance(e, dict)
                and isinstance(e.get("delivery"), dict)
                and e["delivery"].get("status") == "EXCLUDED"
                for e in reconciled_inventory.get("entries", ())
            )
        )
        post_ev_non_superseded = post_ev
        if isinstance(post_ev, dict) and post_ev.get("category") != "COMPLETE":
            if (
                not items
                and not errors
                and all_entries_excluded
                and post_ev.get("evidence_issue") == "INCOMPLETE_INVENTORY"
                and not (post_ev.get("resolved_items") or ())
            ):
                post_ev_non_superseded = {**post_ev, "category": "COMPLETE"}
            elif (
                post_ev.get("category") == "SI_INCOMPLETE"
                and post_ev.get("evidence_issue") == "CORRUPT_FILE"
            ):
                unresolved_real = [
                    ri
                    for ri in (post_ev.get("resolved_items") or ())
                    if isinstance(ri, dict)
                    and ri.get("valid") is False
                    and not (
                        ri.get("file_issue") == "CORRUPT_FILE"
                        and ri.get("receipt_issue") is None
                        and not ri.get("conflict")
                        and isinstance(ri.get("source_record"), str)
                        and str(
                            _normalize_resolved(Path(ri["source_record"]))
                        ).casefold()
                        not in delivered_sr_keys
                    )
                ]
                if not unresolved_real:
                    post_ev_non_superseded = {**post_ev, "category": "COMPLETE"}

        saved_only = sum(item.get("status") == "SAVED" for item in items)
        reused_only = sum(item.get("status") == "REUSED" for item in items)
        conflict_count = sum(item.get("status") == "NEEDS_REVIEW" for item in items)
        saved_count = saved_only + reused_only
        has_unproven_commit_diag = any(
            isinstance(d, dict) and d.get("status") == "UNPROVEN_COMMIT_ARTIFACT"
            for d in diagnostics
        )
        needs_review = (
            conflict_count > 0
            or has_unproven_commit_diag
            or (
                post_ev_non_superseded is not None
                and post_ev_non_superseded.get("category") == "NEEDS_REVIEW"
            )
        )
        needs_network = bool(
            post_ev_non_superseded is not None
            and post_ev_non_superseded.get("category") == "SI_INCOMPLETE"
            and post_ev_non_superseded.get("needs_network")
        )
        if inventory_required and not inventory_persisted:
            if (
                inventory_persistence_error
                and inventory_persistence_error not in errors
            ):
                errors = [*errors, dict(inventory_persistence_error)]
            final_status = "PERSISTENCE_INCOMPLETE" if saved_count > 0 else "FAILED"
        else:
            effective_ev = post_ev_non_superseded
            if (
                saved_only > 0
                and not mutated_items
                and isinstance(post_ev_non_superseded, dict)
                and post_ev_non_superseded.get("category") == "NEEDS_REVIEW"
                and post_ev_non_superseded.get("evidence_issue") == "FILE_CONFLICT"
                and conflict_count > 0
                and len(post_ev_non_superseded.get("conflict_items") or ())
                <= conflict_count
            ):
                effective_ev = {**post_ev_non_superseded, "category": "SI_INCOMPLETE"}
            final_status = finalize_si_outcome(
                items,
                errors,
                truncated=truncated,
                inventory=reconciled_inventory,
                inventory_persisted=inventory_persisted,
                evidence_check=effective_ev,
            )
            if (
                post_ev_non_superseded is not None
                and post_ev_non_superseded.get("category") != "COMPLETE"
                and final_status in {"COMPLETED", "SI_NOT_FOUND"}
            ):
                if post_ev_non_superseded.get("category") == "NEEDS_REVIEW":
                    final_status = "NEEDS_REVIEW"
                elif (
                    post_ev_non_superseded.get("evidence_issue")
                    == "PERSISTENCE_INCOMPLETE"
                    and saved_count > 0
                ):
                    final_status = "PERSISTENCE_INCOMPLETE"
                elif saved_count > 0:
                    final_status = "PARTIAL"
                else:
                    final_status = "FAILED"
        result_payload = {
            "status": final_status,
            **inventory_result_fields(
                reconciled_inventory, inventory_persisted, diagnostics
            ),
            "doi": doi,
            "title": title,
            "items": items,
            "resolved_items": (post_ev.get("resolved_items") or [])
            if post_ev is not None
            else [],
            "errors": errors,
            "diagnostics": diagnostics,
            "truncated": truncated,
            "discovered": len(candidates),
            "inventory": reconciled_inventory,
            "inventory_path": str(inv_path)
            if (inv_path is not None and inventory_persisted)
            else None,
            "inventory_persisted": inventory_persisted,
            "inventory_error": dict(inventory_persistence_error)
            if inventory_persistence_error is not None
            else None,
            "si_directory": str(directory) if directory.exists() else None,
            "association_status": "DOI_ONLY",
            "main_status": "NOT_REQUESTED",
            "interaction_skipped": interaction_skipped,
            "reused_count": reused_only,
            "saved_count": saved_only,
            "conflict_count": conflict_count,
            "inventory_rebuilt": False,
            "needs_network": needs_network,
            "needs_review": needs_review,
            "discovery_incomplete": discovery_incomplete,
            "evidence_issue": post_ev.get("evidence_issue")
            if post_ev is not None
            else None,
            "si_count": sum(
                item["status"] in {"SAVED", "REUSED"} and item["role"] == "SUPPLEMENT"
                for item in items
            ),
        }
        result_payload.update(verified_delivery_fields(post_ev, result_payload))
        return result_payload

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
            from aletheia_nexus.services.browser_policy import (
                interactive_browser_options,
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
                    browser_opts = interactive_browser_options()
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
                    from aletheia_nexus.core.task_control import TaskCancelled

                    if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                        cancel_exc = (
                            exc
                            if isinstance(exc, TaskCancelled)
                            else TaskCancelled(str(exc))
                        )
                        self._record_cancelled_to_context(
                            context, request.doi, req_title, cancel_exc
                        )
                        if isinstance(exc, AcquisitionCancelledError):
                            for attr in (
                                "inventory_persisted",
                                "si_persistence_error",
                                "inventory",
                            ):
                                if hasattr(exc, attr):
                                    setattr(cancel_exc, attr, getattr(exc, attr))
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
            for entry in row.get("items", [])
        )
        has_persistence_incomplete = any(
            item.get("status") == "PERSISTENCE_INCOMPLETE"
            or (
                item.get("inventory_persisted") is False
                and any(
                    entry.get("status") in {"SAVED", "REUSED"}
                    for entry in item.get("items", [])
                )
            )
            for item in items
        )
        any_needs_review = any(
            item.get("status") == "NEEDS_REVIEW" or bool(item.get("needs_review"))
            for item in items
        )
        any_discovery_incomplete = any(
            bool(item.get("discovery_incomplete")) for item in items
        )
        return with_delivery_summary(
            {
                "status": "SI_NOT_FOUND"
                if items
                and all(item["status"] == "SI_NOT_FOUND" for item in items)
                and not any_discovery_incomplete
                else "COMPLETED"
                if items
                and complete == len(items)
                and not has_persistence_incomplete
                and not any_needs_review
                and not any_discovery_incomplete
                else "PARTIAL"
                if (
                    saved
                    or has_persistence_incomplete
                    or complete > 0
                    or any(item.get("status") == "PARTIAL" for item in items)
                )
                else "INTERACTION_REQUIRED"
                if any(item["status"] == "INTERACTION_REQUIRED" for item in items)
                else "SKIPPED_TOO_LARGE"
                if items
                and all(item["status"] == "SKIPPED_TOO_LARGE" for item in items)
                else "NEEDS_REVIEW"
                if items and all(item["status"] == "NEEDS_REVIEW" for item in items)
                else "FAILED",
                "items": items,
                "persistence_incomplete": has_persistence_incomplete,
                "needs_review": any_needs_review,
                "discovery_incomplete": any_discovery_incomplete,
                "reused_count": sum(int(it.get("reused_count") or 0) for it in items),
                "saved_count": sum(int(it.get("saved_count") or 0) for it in items),
                "conflict_count": sum(
                    int(it.get("conflict_count") or 0) for it in items
                ),
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
                "network_access": True,
                "model_calls": 0,
                "browser_used": use_browser,
                "browser_profile": active_profile,
            }
        )

    def recover_many(
        self,
        requests,
        *,
        context=None,
        prior_inventories: dict[str, dict[str, Any]] | None = None,
        local_repair_only: bool = False,
        browser_config=None,
        allow_fake_ip: bool = False,
        **options,
    ) -> dict[str, Any]:
        from .acquisition_input import normalize_request

        if type(allow_fake_ip) is not bool:
            raise ValueError("allow_fake_ip must be boolean")
        if type(local_repair_only) is not bool:
            raise ValueError("local_repair_only must be boolean")
        if prior_inventories is not None and not isinstance(prior_inventories, dict):
            raise ValueError("prior_inventories must be a mapping or None")
        prepared = list(dict.fromkeys(normalize_request(value) for value in requests))
        if not prepared or any(not request.doi for request in prepared):
            raise ValueError("独立获取 SI 需要每篇论文的 DOI；请先核对输入。")

        max_files = options.get("max_files", 20)
        max_bytes = options.get("max_bytes", 100 * 1024**2)
        timeout = options.get("timeout", 30.0)
        include_peer_review = options.get("include_peer_review", False)
        interaction_timeout = options.get("interaction_timeout", None)
        auto_resume_interaction = options.get("auto_resume_interaction", False)
        force_recheck_si = bool(options.get("force_recheck_si", False))
        if type(max_files) is not int or not 1 <= max_files <= 100:
            raise ValueError("SI file limit must be 1..100")
        if (
            type(max_bytes) is not int
            or max_bytes < 1
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("SI byte limit and timeout must be positive")
        if type(include_peer_review) is not bool:
            raise ValueError("include_peer_review must be boolean")
        if type(auto_resume_interaction) is not bool:
            raise ValueError("auto_resume_interaction must be boolean")
        if interaction_timeout is not None and (
            isinstance(interaction_timeout, bool)
            or not isinstance(interaction_timeout, (int, float))
            or not math.isfinite(interaction_timeout)
            or interaction_timeout < 0
        ):
            raise ValueError("SI interaction timeout must be non-negative or None")

        if browser_config is not None and not local_repair_only:
            from aletheia_nexus.acquire.access.browser import BrowserSession

            if options.get("browser_session") is not None:
                raise ValueError("select either browser_config or browser_session")
            with BrowserSession(browser_config) as session:
                return self.recover_many(
                    prepared,
                    context=context,
                    prior_inventories=prior_inventories,
                    local_repair_only=local_repair_only,
                    browser_session=session,
                    allow_fake_ip=allow_fake_ip,
                    **options,
                )

        acquire_opts = {k: v for k, v in options.items() if k != "force_recheck_si"}
        session = acquire_opts.get("browser_session")
        session_pump = (
            getattr(session, "pump_events", None) if session is not None else None
        )

        def _persist_rebuilt_inventory(
            doi: str,
            doi_hash: str,
            records_dir: Path,
            payload: dict[str, Any],
            diagnostics: builtins.list[dict[str, Any]],
        ) -> tuple[bool, str | None, dict[str, Any] | None]:
            inv_key: str | None = None
            try:
                with _journal_lock(records_dir, create=True, diagnostics=diagnostics):
                    records_dir.mkdir(parents=True, exist_ok=True)
                    candidate_inv = self.library.path(
                        records_dir / f"{doi_hash}.si-inventory.json"
                    )
                    if _is_symlink_or_junction(candidate_inv) or not _safe_within(
                        candidate_inv, records_dir
                    ):
                        raise ValueError("unsafe_SI_inventory_path")
                    inv_key = str(_normalize_resolved(candidate_inv)).casefold()
                    with _TEMP_REGISTRY_LOCK:
                        _ACTIVE_INVENTORY_STAGING.add(inv_key)
                    if atomic_json is not _SETTINGS_ATOMIC_JSON:
                        atomic_json(candidate_inv, payload)
                    else:
                        _write_verified_atomic_json(
                            candidate_inv,
                            payload,
                            allow_overwrite=True,
                            diagnostics=diagnostics,
                            records_dir=records_dir,
                        )
                    if not candidate_inv.is_file() or candidate_inv.stat().st_size <= 0:
                        raise OSError("inventory_file_missing_after_write")
                    reloaded_inv = _read_journal_json(candidate_inv)
                    validated_inv, inv_errs = validate_inventory_payload(
                        reloaded_inv, expected_doi=doi
                    )
                    if validated_inv is None:
                        code = inv_errs[0]["code"] if inv_errs else "INVALID"
                        raise ValueError(
                            f"inventory_post_write_validation_failed:{code}"
                        )
                return True, str(candidate_inv), None
            except Exception as inv_exc:
                err_obj = {
                    "status": "SI_INVENTORY_WRITE_FAILED",
                    "error": type(inv_exc).__name__,
                }
                diagnostics.append(dict(err_obj))
                return False, None, err_obj
            finally:
                if inv_key is not None:
                    with _TEMP_REGISTRY_LOCK:
                        _ACTIVE_INVENTORY_STAGING.discard(inv_key)

        def _build_vh_from_cached(
            cached_entries: builtins.list[dict[str, Any]],
            hist_inv: dict[str, Any] | None,
        ) -> builtins.list[dict[str, Any]]:
            hist_id_by_url_role: dict[tuple[str, str], str] = {}
            hist_id_by_sha_role: dict[tuple[str, str], str] = {}
            if isinstance(hist_inv, dict):
                for e in hist_inv.get("entries") or ():
                    if not isinstance(e, dict) or not isinstance(e.get("id"), str):
                        continue
                    role = e.get("role")
                    url_sha = e.get("source_url_sha256")
                    if isinstance(role, str) and isinstance(url_sha, str) and url_sha:
                        hist_id_by_url_role.setdefault((role, url_sha), e["id"])
                    deliv = e.get("delivery")
                    if (
                        isinstance(deliv, dict)
                        and isinstance(deliv.get("sha256"), str)
                        and isinstance(role, str)
                    ):
                        hist_id_by_sha_role.setdefault((role, deliv["sha256"]), e["id"])
            vh_list: builtins.list[dict[str, Any]] = []
            for entry in cached_entries:
                rec = entry.get("record") or {}
                url_sha = rec.get("source_url_sha256")
                role = entry["role"]
                sha = entry["sha256"]
                cid = (
                    rec.get("candidate_id")
                    or (
                        hist_id_by_url_role.get((role, url_sha))
                        if isinstance(url_sha, str)
                        else None
                    )
                    or hist_id_by_sha_role.get((role, sha))
                )
                vh_entry: dict[str, Any] = {
                    "candidate_id": cid,
                    "role": role,
                    "sha256": sha,
                    "path": entry["path"],
                    "source_record": entry["source_record"],
                    "source_url": rec.get("source_url"),
                    "source_url_sha256": url_sha,
                    "label": rec.get("link_label"),
                    "size_bytes": entry.get("size_bytes"),
                    "parseable": bool(entry.get("parseable")),
                }
                if "unparseable_reason" in entry:
                    vh_entry["unparseable_reason"] = entry["unparseable_reason"]
                if "integrity_depth" in entry:
                    vh_entry["integrity_depth"] = entry["integrity_depth"]
                vh_list.append(vh_entry)
            return vh_list

        items = []
        any_network_used = False
        for index, request in enumerate(prepared, 1):
            if context is not None:
                _call_checkpoint(context, session_pump)
                context.progress(
                    index - 1,
                    len(prepared),
                    stage="恢复独立 SI",
                    current={"doi": request.doi},
                )
            diagnostics: builtins.list[dict[str, Any]] = []
            try:
                doi = normalize_doi(request.doi)
                title = _normalize_standalone_title(doi, request.title)
                doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]
                directory = self.library.path(ROOT / doi_hash)
                records_dir = directory / "json"
                if directory.exists() or records_dir.exists():
                    self._recover_incomplete_commits(
                        doi, doi_hash, directory, records_dir, diagnostics
                    )

                raw_prior = None
                if isinstance(prior_inventories, dict):
                    raw_prior = (
                        prior_inventories.get(doi)
                        or prior_inventories.get(request.doi)
                        or prior_inventories.get(request.batch_key)
                        or prior_inventories.get(request.key)
                    )
                valid_prior_inv: dict[str, Any] | None = None
                if raw_prior is not None:
                    valid_prior_inv, _ = validate_inventory_payload(
                        raw_prior, expected_doi=doi
                    )

                ev = verify_standalone_supplements(
                    doi,
                    library=self.library,
                    prior_inventory=valid_prior_inv,
                    include_peer_review=include_peer_review,
                    force_recheck_si=force_recheck_si,
                )
                cached_entries, cache_warnings = (
                    self._verified_doi_cache(doi) if directory.is_dir() else ([], [])
                )
                diagnostics.extend(cache_warnings)
                reused_items = [
                    {
                        **{k: v for k, v in entry.items() if k != "record"},
                        "status": "REUSED",
                    }
                    for entry in cached_entries
                ]

                has_unproven_commit = any(
                    isinstance(d, dict)
                    and d.get("status") == "UNPROVEN_COMMIT_ARTIFACT"
                    for d in diagnostics
                )
                recover_conflict_count = (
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
                if ev["category"] == "NEEDS_REVIEW" or has_unproven_commit:
                    conflict_nr_items = [
                        {
                            "status": "NEEDS_REVIEW",
                            "reason": "FILE_CONFLICT",
                            "role": ri.get("role") or "SUPPLEMENT",
                            "path": ri.get("historical_path") or ri.get("path"),
                            "source_record": ri.get("source_record"),
                            "sha256": ri.get("sha256"),
                            "needs_review": True,
                            "can_retry": False,
                        }
                        for ri in (ev.get("resolved_items") or ())
                        if isinstance(ri, dict)
                        and ri.get("file_issue") == "FILE_CONFLICT"
                    ]
                    nr_recover_items = [*reused_items, *conflict_nr_items]
                    nr_reason_code = (
                        ev["reason_code"]
                        if ev["category"] == "NEEDS_REVIEW"
                        else "si_unproven_commit_artifact"
                    )
                    nr_reason = (
                        ev["reason"]
                        if ev["category"] == "NEEDS_REVIEW"
                        else "发现未完成或存在冲突的独立 SI 提交日志，已中止恢复以保护原文件并请人工核对。"
                    )
                    nr_issue = (
                        ev["evidence_issue"]
                        if ev["category"] == "NEEDS_REVIEW"
                        else "UNPROVEN_COMMIT_ARTIFACT"
                    )
                    nr_status = (
                        ev["evidence_status"]
                        if ev["category"] == "NEEDS_REVIEW"
                        else "NEEDS_REVIEW"
                    )
                    result = {
                        "status": "NEEDS_REVIEW",
                        "doi": doi,
                        "title": title,
                        "needs_review": True,
                        "reason_code": nr_reason_code,
                        "reason": nr_reason,
                        "evidence_issue": nr_issue,
                        "evidence_status": nr_status,
                        "items": nr_recover_items,
                        "resolved_items": ev.get("resolved_items") or [],
                        "errors": [
                            {
                                "status": nr_issue or "NEEDS_REVIEW",
                                "reason": nr_reason,
                            }
                        ],
                        "diagnostics": diagnostics,
                        "truncated": False,
                        "discovered": 0,
                        "inventory": valid_prior_inv,
                        "inventory_path": ev.get("resolved_inventory_path"),
                        "inventory_persisted": ev.get("resolved_inventory_path")
                        is not None,
                        "inventory_error": None,
                        "si_directory": str(directory) if directory.exists() else None,
                        "association_status": "DOI_ONLY",
                        "main_status": "NOT_REQUESTED",
                        "reused_count": len(reused_items),
                        "saved_count": 0,
                        "conflict_count": recover_conflict_count,
                        "inventory_rebuilt": False,
                        "needs_network": False,
                        "si_count": sum(
                            1 for it in reused_items if it.get("role") == "SUPPLEMENT"
                        ),
                    }
                elif ev["category"] == "COMPLETE" and not force_recheck_si:
                    result = {
                        "status": ev["si_status"],
                        "doi": doi,
                        "title": title,
                        "needs_review": False,
                        "items": reused_items,
                        "errors": [],
                        "diagnostics": diagnostics,
                        "truncated": False,
                        "discovered": len(reused_items),
                        "inventory": valid_prior_inv,
                        "inventory_path": ev.get("resolved_inventory_path"),
                        "inventory_persisted": bool(ev.get("resolved_inventory_path"))
                        or ev["si_status"] == "SI_NOT_FOUND",
                        "inventory_error": None,
                        "si_directory": str(directory) if directory.exists() else None,
                        "association_status": "DOI_ONLY",
                        "main_status": "NOT_REQUESTED",
                        "reused_count": len(reused_items),
                        "saved_count": 0,
                        "conflict_count": 0,
                        "inventory_rebuilt": False,
                        "needs_network": False,
                        "si_count": sum(
                            1 for it in reused_items if it.get("role") == "SUPPLEMENT"
                        ),
                    }
                elif (
                    ev.get("local_repair_only") is True
                    and ev.get("inventory_reconstructible") is True
                    and valid_prior_inv is not None
                    and not force_recheck_si
                    and reused_items
                ):
                    vh_list = _build_vh_from_cached(cached_entries, valid_prior_inv)
                    rebuilt_inv = reconcile_delivery(
                        valid_prior_inv,
                        [],
                        excluded_roles=() if include_peer_review else ("PEER_REVIEW",),
                        max_files=max_files,
                        stop_reason=None,
                        historical_inventory=valid_prior_inv,
                        verified_historical_deliveries=vh_list,
                    )
                    deliv_obj = (
                        rebuilt_inv.get("delivery")
                        if isinstance(rebuilt_inv, dict)
                        else None
                    )
                    rebuilt_complete = (
                        isinstance(deliv_obj, dict)
                        and deliv_obj.get("status") == "COMPLETED"
                        and deliv_obj.get("all_selected_candidates_delivered") is True
                    )
                    if rebuilt_complete:
                        inv_ok, inv_path_str, pers_err = _persist_rebuilt_inventory(
                            doi, doi_hash, records_dir, rebuilt_inv, diagnostics
                        )
                        if inv_ok:
                            result = {
                                "status": "COMPLETED",
                                "doi": doi,
                                "title": title,
                                "needs_review": recover_conflict_count > 0,
                                "items": reused_items,
                                "errors": [],
                                "diagnostics": diagnostics,
                                "truncated": False,
                                "discovered": len(reused_items),
                                "inventory": rebuilt_inv,
                                "inventory_path": inv_path_str,
                                "inventory_persisted": True,
                                "inventory_error": None,
                                "si_directory": str(directory)
                                if directory.exists()
                                else None,
                                "association_status": "DOI_ONLY",
                                "main_status": "NOT_REQUESTED",
                                "reused_count": len(reused_items),
                                "saved_count": 0,
                                "conflict_count": recover_conflict_count,
                                "inventory_rebuilt": True,
                                "needs_network": False,
                                "si_count": sum(
                                    1
                                    for it in reused_items
                                    if it.get("role") == "SUPPLEMENT"
                                ),
                            }
                        else:
                            rebuilt_inv["delivery"]["persisted"] = False
                            if pers_err is not None:
                                rebuilt_inv["delivery"]["persistence_error"] = dict(
                                    pers_err
                                )
                            result = {
                                "status": "PERSISTENCE_INCOMPLETE",
                                "doi": doi,
                                "title": title,
                                "needs_review": recover_conflict_count > 0,
                                "items": reused_items,
                                "errors": [dict(pers_err)] if pers_err else [],
                                "diagnostics": diagnostics,
                                "truncated": False,
                                "discovered": len(reused_items),
                                "inventory": rebuilt_inv,
                                "inventory_path": None,
                                "inventory_persisted": False,
                                "inventory_error": dict(pers_err) if pers_err else None,
                                "si_directory": str(directory)
                                if directory.exists()
                                else None,
                                "association_status": "DOI_ONLY",
                                "main_status": "NOT_REQUESTED",
                                "reused_count": len(reused_items),
                                "saved_count": 0,
                                "conflict_count": recover_conflict_count,
                                "inventory_rebuilt": False,
                                "needs_network": False,
                                "si_count": sum(
                                    1
                                    for it in reused_items
                                    if it.get("role") == "SUPPLEMENT"
                                ),
                            }
                    elif local_repair_only:
                        partial_stop_inv = reconcile_delivery(
                            valid_prior_inv,
                            [],
                            excluded_roles=()
                            if include_peer_review
                            else ("PEER_REVIEW",),
                            max_files=max_files,
                            stop_reason="LOCAL_REPAIR_ONLY",
                            historical_inventory=valid_prior_inv,
                            verified_historical_deliveries=vh_list,
                        )
                        p_ok, p_path, p_err = _persist_rebuilt_inventory(
                            doi, doi_hash, records_dir, partial_stop_inv, diagnostics
                        )
                        if not p_ok:
                            partial_stop_inv["delivery"]["persisted"] = False
                            if p_err is not None:
                                partial_stop_inv["delivery"]["persistence_error"] = (
                                    dict(p_err)
                                )
                        result = {
                            "status": "PARTIAL" if p_ok else "PERSISTENCE_INCOMPLETE",
                            "doi": doi,
                            "title": title,
                            "needs_review": recover_conflict_count > 0,
                            "reason": "已恢复本地可信存量并重建清单，但仍有未交付候选（如新增同行评审附件），仍需联网获取。",
                            "items": reused_items,
                            "errors": [dict(p_err)] if (not p_ok and p_err) else [],
                            "diagnostics": diagnostics,
                            "truncated": False,
                            "discovered": len(reused_items),
                            "inventory": partial_stop_inv,
                            "inventory_path": p_path if p_ok else None,
                            "inventory_persisted": p_ok,
                            "inventory_error": dict(p_err) if p_err else None,
                            "si_directory": str(directory)
                            if directory.exists()
                            else None,
                            "association_status": "DOI_ONLY",
                            "main_status": "NOT_REQUESTED",
                            "reused_count": len(reused_items),
                            "saved_count": 0,
                            "conflict_count": recover_conflict_count,
                            "inventory_rebuilt": p_ok,
                            "needs_network": True,
                            "si_count": sum(
                                1
                                for it in reused_items
                                if it.get("role") == "SUPPLEMENT"
                            ),
                        }
                    else:
                        any_network_used = True
                        net_res = None
                        net_exc = None
                        try:
                            net_res = self.acquire(
                                doi,
                                title=title,
                                context=context,
                                prior_inventory=valid_prior_inv,
                                **({"allow_fake_ip": True} if allow_fake_ip else {}),
                                **acquire_opts,
                            )
                        except Exception as exc:
                            from aletheia_nexus.core.task_control import TaskCancelled

                            if isinstance(
                                exc, (TaskCancelled, AcquisitionCancelledError)
                            ):
                                raise
                            net_exc = exc

                        if (
                            net_res is None or net_res.get("status") == "FAILED"
                        ) and reused_items:
                            err_list = (
                                list(net_res.get("errors") or [])
                                if isinstance(net_res, dict)
                                else [
                                    {
                                        "status": "FAILED",
                                        "error": type(net_exc).__name__
                                        if net_exc
                                        else "NETWORK_ERROR",
                                    }
                                ]
                            )
                            result = {
                                "status": "PARTIAL",
                                "doi": doi,
                                "title": title,
                                "needs_review": recover_conflict_count > 0,
                                "reason": "存量已恢复；联网补取未成功，仍需联网核对。",
                                "items": reused_items,
                                "errors": err_list,
                                "diagnostics": [
                                    *diagnostics,
                                    *(
                                        net_res.get("diagnostics") or []
                                        if isinstance(net_res, dict)
                                        else []
                                    ),
                                ],
                                "truncated": bool(net_res.get("truncated"))
                                if isinstance(net_res, dict)
                                else False,
                                "discovered": len(reused_items),
                                "inventory": net_res.get("inventory")
                                if isinstance(net_res, dict)
                                else rebuilt_inv,
                                "inventory_path": net_res.get("inventory_path")
                                if isinstance(net_res, dict)
                                else None,
                                "inventory_persisted": bool(
                                    net_res.get("inventory_persisted")
                                )
                                if isinstance(net_res, dict)
                                else False,
                                "inventory_error": net_res.get("inventory_error")
                                if isinstance(net_res, dict)
                                else None,
                                "si_directory": str(directory)
                                if directory.exists()
                                else None,
                                "association_status": "DOI_ONLY",
                                "main_status": "NOT_REQUESTED",
                                "reused_count": len(reused_items),
                                "saved_count": 0,
                                "conflict_count": recover_conflict_count,
                                "inventory_rebuilt": bool(
                                    isinstance(net_res, dict)
                                    and net_res.get("inventory_persisted")
                                ),
                                "needs_network": True,
                                "si_count": sum(
                                    1
                                    for it in reused_items
                                    if it.get("role") == "SUPPLEMENT"
                                ),
                            }
                        elif net_exc is not None:
                            raise net_exc
                        else:
                            assert net_res is not None
                            raw_r2 = net_res.get("reused_count")
                            r2_val = (
                                raw_r2
                                if type(raw_r2) is int
                                else sum(
                                    1
                                    for it in (net_res.get("items") or [])
                                    if isinstance(it, dict)
                                    and it.get("status") == "REUSED"
                                )
                            )
                            raw_s2 = net_res.get("saved_count")
                            s2_val = (
                                raw_s2
                                if type(raw_s2) is int
                                else sum(
                                    1
                                    for it in (net_res.get("items") or [])
                                    if isinstance(it, dict)
                                    and it.get("status") == "SAVED"
                                )
                            )
                            result = {
                                **net_res,
                                "diagnostics": [
                                    *diagnostics,
                                    *(net_res.get("diagnostics") or []),
                                ],
                                "reused_count": r2_val,
                                "saved_count": s2_val,
                                "conflict_count": max(
                                    recover_conflict_count,
                                    int(net_res.get("conflict_count") or 0),
                                ),
                                "inventory_rebuilt": bool(
                                    net_res.get("inventory_persisted")
                                ),
                                "needs_network": bool(
                                    net_res.get("status")
                                    not in {"COMPLETED", "SI_NOT_FOUND", "NEEDS_REVIEW"}
                                ),
                                "needs_review": bool(
                                    net_res.get("needs_review")
                                    or net_res.get("status") == "NEEDS_REVIEW"
                                    or recover_conflict_count > 0
                                ),
                            }
                else:
                    had_inv_issue = ev.get("evidence_issue") in {
                        "MISSING_INVENTORY",
                        "INVALID_INVENTORY",
                        "PERSISTENCE_INCOMPLETE",
                        "INCOMPLETE_INVENTORY",
                        "PENDING_COMMIT",
                    } or not ev.get("inventory_exists")
                    partial_inv: dict[str, Any] | None = None
                    partial_ok = False
                    partial_path: str | None = ev.get("resolved_inventory_path")
                    partial_err: dict[str, Any] | None = None
                    if reused_items and (had_inv_issue or local_repair_only):
                        vh_list = _build_vh_from_cached(cached_entries, valid_prior_inv)
                        if valid_prior_inv is not None:
                            base_inv = valid_prior_inv
                        else:
                            repair_sources: builtins.list[dict[str, Any]] = []
                            record_source(
                                repair_sources,
                                "local_repair",
                                "local",
                                {
                                    "status": "FAILED",
                                    "reason": "LOCAL_REPAIR_ONLY"
                                    if local_repair_only
                                    else "DISCOVERY_INCOMPLETE",
                                    "truncated": False,
                                },
                            )
                            base_inv = reconcile_inventory(doi, repair_sources, [])
                        partial_inv = reconcile_delivery(
                            base_inv,
                            [],
                            excluded_roles=()
                            if include_peer_review
                            else ("PEER_REVIEW",),
                            max_files=max_files,
                            stop_reason="LOCAL_REPAIR_ONLY"
                            if local_repair_only
                            else "DISCOVERY_INCOMPLETE",
                            historical_inventory=valid_prior_inv,
                            verified_historical_deliveries=vh_list,
                        )
                        partial_ok, written_path, partial_err = (
                            _persist_rebuilt_inventory(
                                doi, doi_hash, records_dir, partial_inv, diagnostics
                            )
                        )
                        if partial_ok:
                            partial_path = written_path
                        else:
                            partial_inv["delivery"]["persisted"] = False
                            if partial_err is not None:
                                partial_inv["delivery"]["persistence_error"] = dict(
                                    partial_err
                                )

                    if local_repair_only:
                        if reused_items:
                            result = {
                                "status": "PARTIAL"
                                if partial_ok
                                else "PERSISTENCE_INCOMPLETE",
                                "doi": doi,
                                "title": title,
                                "needs_review": recover_conflict_count > 0,
                                "reason": "存量已恢复；本地证据不足以确认全部候选，仍需联网核对。",
                                "items": reused_items,
                                "errors": [dict(partial_err)]
                                if (not partial_ok and partial_err)
                                else [],
                                "diagnostics": diagnostics,
                                "truncated": False,
                                "discovered": len(reused_items),
                                "inventory": partial_inv,
                                "inventory_path": partial_path if partial_ok else None,
                                "inventory_persisted": partial_ok,
                                "inventory_error": dict(partial_err)
                                if partial_err
                                else None,
                                "si_directory": str(directory)
                                if directory.exists()
                                else None,
                                "association_status": "DOI_ONLY",
                                "main_status": "NOT_REQUESTED",
                                "reused_count": len(reused_items),
                                "saved_count": 0,
                                "conflict_count": recover_conflict_count,
                                "inventory_rebuilt": partial_ok,
                                "needs_network": True,
                                "si_count": sum(
                                    1
                                    for it in reused_items
                                    if it.get("role") == "SUPPLEMENT"
                                ),
                            }
                        else:
                            result = {
                                "status": "FAILED",
                                "doi": doi,
                                "title": title,
                                "needs_review": recover_conflict_count > 0,
                                "reason": "本地无可复用独立 SI 文件，需要联网重新发现与获取。",
                                "items": [],
                                "errors": [
                                    {
                                        "status": "NEEDS_NETWORK",
                                        "reason": "local_repair_no_files",
                                    }
                                ],
                                "diagnostics": diagnostics,
                                "truncated": False,
                                "discovered": 0,
                                "inventory": None,
                                "inventory_path": None,
                                "inventory_persisted": True,
                                "inventory_error": None,
                                "si_directory": str(directory)
                                if directory.exists()
                                else None,
                                "association_status": "DOI_ONLY",
                                "main_status": "NOT_REQUESTED",
                                "reused_count": 0,
                                "saved_count": 0,
                                "conflict_count": recover_conflict_count,
                                "inventory_rebuilt": False,
                                "needs_network": True,
                                "si_count": 0,
                            }
                    else:
                        any_network_used = True
                        net_res = None
                        net_exc = None
                        try:
                            net_res = self.acquire(
                                doi,
                                title=title,
                                context=context,
                                prior_inventory=valid_prior_inv,
                                **({"allow_fake_ip": True} if allow_fake_ip else {}),
                                **acquire_opts,
                            )
                        except Exception as exc:
                            from aletheia_nexus.core.task_control import TaskCancelled

                            if isinstance(
                                exc, (TaskCancelled, AcquisitionCancelledError)
                            ):
                                raise
                            net_exc = exc

                        if (
                            net_res is None or net_res.get("status") == "FAILED"
                        ) and reused_items:
                            err_list = (
                                list(net_res.get("errors") or [])
                                if isinstance(net_res, dict)
                                else [
                                    {
                                        "status": "FAILED",
                                        "error": type(net_exc).__name__
                                        if net_exc
                                        else "NETWORK_ERROR",
                                    }
                                ]
                            )
                            eff_inv = (
                                net_res.get("inventory")
                                if isinstance(net_res, dict)
                                and net_res.get("inventory_persisted")
                                and isinstance(net_res.get("inventory"), dict)
                                else partial_inv
                            )
                            eff_inv_path = (
                                net_res.get("inventory_path")
                                if isinstance(net_res, dict)
                                and net_res.get("inventory_persisted")
                                else (partial_path if partial_ok else None)
                            )
                            eff_persisted = bool(eff_inv_path)
                            result = {
                                "status": "PARTIAL",
                                "doi": doi,
                                "title": title,
                                "needs_review": recover_conflict_count > 0,
                                "reason": "存量已恢复；联网发现或下载未成功，仍需联网核对。",
                                "items": reused_items,
                                "errors": err_list,
                                "diagnostics": [
                                    *diagnostics,
                                    *(
                                        net_res.get("diagnostics") or []
                                        if isinstance(net_res, dict)
                                        else []
                                    ),
                                ],
                                "truncated": bool(net_res.get("truncated"))
                                if isinstance(net_res, dict)
                                else False,
                                "discovered": len(reused_items),
                                "inventory": eff_inv,
                                "inventory_path": eff_inv_path,
                                "inventory_persisted": eff_persisted,
                                "inventory_error": (
                                    net_res.get("inventory_error")
                                    if isinstance(net_res, dict)
                                    else partial_err
                                ),
                                "si_directory": str(directory)
                                if directory.exists()
                                else None,
                                "association_status": "DOI_ONLY",
                                "main_status": "NOT_REQUESTED",
                                "reused_count": len(reused_items),
                                "saved_count": 0,
                                "conflict_count": recover_conflict_count,
                                "inventory_rebuilt": bool(partial_ok or eff_persisted),
                                "needs_network": True,
                                "si_count": sum(
                                    1
                                    for it in reused_items
                                    if it.get("role") == "SUPPLEMENT"
                                ),
                            }
                        elif net_exc is not None:
                            raise net_exc
                        else:
                            assert net_res is not None
                            raw_reused = net_res.get("reused_count")
                            reused_val = (
                                raw_reused
                                if type(raw_reused) is int
                                else sum(
                                    1
                                    for it in (net_res.get("items") or [])
                                    if isinstance(it, dict)
                                    and it.get("status") == "REUSED"
                                )
                            )
                            raw_saved = net_res.get("saved_count")
                            saved_val = (
                                raw_saved
                                if type(raw_saved) is int
                                else sum(
                                    1
                                    for it in (net_res.get("items") or [])
                                    if isinstance(it, dict)
                                    and it.get("status") == "SAVED"
                                )
                            )
                            result = {
                                **net_res,
                                "diagnostics": [
                                    *diagnostics,
                                    *(net_res.get("diagnostics") or []),
                                ],
                                "reused_count": reused_val,
                                "saved_count": saved_val,
                                "conflict_count": max(
                                    recover_conflict_count,
                                    int(net_res.get("conflict_count") or 0),
                                ),
                                "inventory_rebuilt": bool(
                                    net_res.get("inventory_persisted") and had_inv_issue
                                ),
                                "needs_network": bool(
                                    net_res.get("status")
                                    not in {"COMPLETED", "SI_NOT_FOUND", "NEEDS_REVIEW"}
                                ),
                                "needs_review": bool(
                                    net_res.get("needs_review")
                                    or net_res.get("status") == "NEEDS_REVIEW"
                                    or recover_conflict_count > 0
                                ),
                            }
            except Exception as exc:
                from aletheia_nexus.core.task_control import TaskCancelled

                if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                    cancel_exc = (
                        exc
                        if isinstance(exc, TaskCancelled)
                        else TaskCancelled(str(exc))
                    )
                    self._record_cancelled_to_context(
                        context, request.doi, request.title, cancel_exc
                    )
                    if isinstance(exc, AcquisitionCancelledError):
                        for attr in (
                            "inventory_persisted",
                            "si_persistence_error",
                            "inventory",
                        ):
                            if hasattr(exc, attr):
                                setattr(cancel_exc, attr, getattr(exc, attr))
                        raise cancel_exc from exc
                    raise
                result = {
                    "status": "FAILED",
                    "doi": request.doi,
                    "items": [],
                    "error": type(exc).__name__,
                    "reused_count": 0,
                    "saved_count": 0,
                    "conflict_count": 0,
                    "inventory_rebuilt": False,
                    "needs_network": not local_repair_only,
                    "needs_review": False,
                }
            result.update(main_status="NOT_REQUESTED", association_status="DOI_ONLY")
            items.append(result)
            if context is not None:
                context.record(request.doi, result["status"], result=result)
                context.progress(index, len(prepared), stage="恢复独立 SI", item=result)

        complete = sum(
            item["status"] in {"COMPLETED", "SI_NOT_FOUND"} for item in items
        )
        saved = any(
            entry.get("status") in {"SAVED", "REUSED"}
            for row in items
            for entry in row.get("items", [])
            if isinstance(entry, dict)
        )
        has_persistence_incomplete = any(
            item.get("status") == "PERSISTENCE_INCOMPLETE"
            or (
                item.get("inventory_persisted") is False
                and any(
                    entry.get("status") in {"SAVED", "REUSED"}
                    for entry in item.get("items", [])
                    if isinstance(entry, dict)
                )
            )
            for item in items
        )
        any_needs_review = any(
            item.get("status") == "NEEDS_REVIEW" or bool(item.get("needs_review"))
            for item in items
        )
        any_discovery_incomplete = any(
            bool(item.get("discovery_incomplete")) for item in items
        )
        any_delivered_or_complete = (
            complete > 0
            or saved
            or has_persistence_incomplete
            or any(item.get("status") == "PARTIAL" for item in items)
        )
        if (
            items
            and all(item["status"] == "SI_NOT_FOUND" for item in items)
            and not any_discovery_incomplete
        ):
            batch_status = "SI_NOT_FOUND"
        elif (
            items
            and complete == len(items)
            and not has_persistence_incomplete
            and not any_needs_review
            and not any_discovery_incomplete
        ):
            batch_status = "COMPLETED"
        elif items and all(item["status"] == "NEEDS_REVIEW" for item in items):
            batch_status = "NEEDS_REVIEW"
        elif any_delivered_or_complete:
            batch_status = "PARTIAL"
        elif any(item["status"] == "INTERACTION_REQUIRED" for item in items):
            batch_status = "INTERACTION_REQUIRED"
        elif items and all(item["status"] == "SKIPPED_TOO_LARGE" for item in items):
            batch_status = "SKIPPED_TOO_LARGE"
        else:
            batch_status = "FAILED"

        return with_delivery_summary(
            {
                "status": batch_status,
                "items": items,
                "persistence_incomplete": has_persistence_incomplete,
                "reused_count": sum(int(it.get("reused_count") or 0) for it in items),
                "saved_count": sum(int(it.get("saved_count") or 0) for it in items),
                "conflict_count": sum(
                    int(it.get("conflict_count") or 0) for it in items
                ),
                "inventory_rebuilt": any(
                    bool(it.get("inventory_rebuilt")) for it in items
                ),
                "needs_network": any(bool(it.get("needs_network")) for it in items),
                "needs_review": any_needs_review,
                "discovery_incomplete": any_discovery_incomplete,
                "association_status": "DOI_ONLY",
                "main_status": "NOT_REQUESTED",
                "network_access": any_network_used,
                "browser_used": session is not None and not local_repair_only,
                "browser_profile": getattr(
                    getattr(session, "config", None), "profile_name", None
                )
                if not local_repair_only
                else None,
                "model_calls": 0,
            }
        )

    def _record_cancelled_to_context(
        self,
        context,
        raw_doi: str,
        title: str | None,
        cancel_exc: BaseException,
    ) -> None:
        if context is None:
            return
        try:
            doi_norm = normalize_doi(raw_doi)
            persist_failed = (
                getattr(cancel_exc, "inventory_persisted", None) is False
                or getattr(cancel_exc, "si_persistence_error", None) is not None
            )
            if persist_failed:
                persistence_err = getattr(cancel_exc, "si_persistence_error", None)
                inv_data = getattr(cancel_exc, "inventory", None)
                context.record(
                    raw_doi,
                    "CANCELLED",
                    doi=doi_norm,
                    title=title,
                    inventory_path=None,
                    inventory_persisted=False,
                    inventory_error=persistence_err,
                    inventory=inv_data,
                    diagnostics=[persistence_err]
                    if persistence_err is not None
                    else [],
                    main_status="NOT_REQUESTED",
                    association_status="DOI_ONLY",
                )
            else:
                doi_hash = hashlib.sha256(doi_norm.encode()).hexdigest()[:16]
                inv_path = self.library.path(
                    ROOT / doi_hash / "json" / f"{doi_hash}.si-inventory.json"
                )
                inv_data = None
                if inv_path.is_file() and not inv_path.is_symlink():
                    parsed_cancel_inv = json.loads(
                        inv_path.read_text(encoding="utf-8"),
                        parse_constant=_reject_json_constant,
                    )
                    inv_data, _ = validate_inventory_payload(
                        parsed_cancel_inv, expected_doi=doi_norm
                    )
                context.record(
                    raw_doi,
                    "CANCELLED",
                    doi=doi_norm,
                    title=title,
                    inventory_path=str(inv_path) if inv_data is not None else None,
                    inventory_persisted=True,
                    inventory_error=None,
                    inventory=inv_data,
                    main_status="NOT_REQUESTED",
                    association_status="DOI_ONLY",
                )
        except Exception:
            pass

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
