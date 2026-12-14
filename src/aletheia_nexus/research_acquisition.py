"""Public DOI acquisition adapter; existing access batch owns retrieval and resume."""

from __future__ import annotations

import json
import os
import re
import zipfile
from copy import deepcopy
from pathlib import Path

from aletheia_nexus.acquire.access.batch import acquire_full_text_batch_maximized
from aletheia_nexus.content.errors import ParserInputError
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.logging_utils import is_reparse_point
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.provider import ProcessingError

_STANDALONE_ID_RE = re.compile(r"^si_[0-9a-f]{24}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

POLICY = {
    "public_only": True,
    "auto_official_api": False,
    "source_preference": "exclude_cnki",
    "max_route_attempts": 4,
    "max_file_attempts": 4,
    "discovery_max_attempts": 1,
    "metadata_max_attempts": 1,
    "max_attempts_per_route": 1,
    "max_attempts_per_file": 1,
    "timeout": 30,
    "keep_unverified": False,
}
SI_POLICY = {
    "public_only": True,
    "max_files": 20,
    "max_bytes": 100 * 1024**2,
    "timeout": 30.0,
    "include_peer_review": False,
}


def public_acquisition_plan(app, payload: dict) -> dict:
    if not isinstance(payload, dict) or payload.keys() - {
        "papers",
        "resume_job_id",
        "si_only",
    }:
        raise ValueError("acquisition accepts papers and optional resume_job_id")
    papers = payload.get("papers")
    if not isinstance(papers, list) or not 1 <= len(papers) <= 10:
        raise ValueError("select between 1 and 10 DOI requests")
    selected = []
    for paper in papers:
        if not isinstance(paper, dict) or paper.keys() - {"doi", "title"}:
            raise ValueError("each paper accepts DOI and optional expected title")
        value = {"doi": normalize_doi(paper.get("doi"))}
        if "title" in paper:
            if not isinstance(paper["title"], str) or not paper["title"].strip():
                raise ValueError("expected title must be nonempty")
            value["title"] = paper["title"].strip()
        if value not in selected:
            selected.append(value)
    normalized = {"papers": selected}
    if type(payload.get("si_only", False)) is not bool:
        raise ValueError("si_only must be boolean")
    si_only = payload.get("si_only", False)
    if si_only:
        normalized["si_only"] = True
        if payload.get("resume_job_id") is not None:
            raise ValueError("SI-only jobs do not use main-PDF checkpoints")
    resume = None
    if "resume_job_id" in payload:
        job_id = payload["resume_job_id"]
        if not isinstance(job_id, str) or not re.fullmatch("[0-9a-f]{32}", job_id):
            raise ValueError("invalid acquisition resume job ID")
        parent = app.path(app.workspace / "jobs" / job_id, write=True)
        saved = json.loads((parent / "acquisition-request.json").read_text("utf-8"))
        if saved.get("si_only", False) != si_only:
            raise ProcessingError("acquisition_resume_scope_changed")
        if saved["papers"] != selected:
            raise ProcessingError("acquisition_resume_scope_changed")
        state = app.get_run_status(job_id)
        if state.get("kind") != "acquisition":
            raise ProcessingError("not_an_acquisition_job")
        if state["status"] in {"QUEUED", "RUNNING"}:
            raise ProcessingError("acquisition_job_still_running")
        checkpoint = app.path(parent / "acquisition-checkpoint.json", write=True)
        data = (
            json.loads(checkpoint.read_text("utf-8"))
            if checkpoint.exists()
            else {"schema": "aletheia-nexus/access-batch-checkpoint/v1", "records": {}}
        )
        if data.get(
            "schema"
        ) != "aletheia-nexus/access-batch-checkpoint/v1" or not isinstance(
            data.get("records"), dict
        ):
            raise ValueError("invalid acquisition checkpoint")
        downloads = app.path(parent / "downloads", write=True)
        records = {}
        for paper in selected:
            key = PaperRequest(**paper).batch_key
            record = data["records"].get(key)
            if record is None:
                continue
            path = record.get("verified_path")
            if isinstance(path, str):
                target = app.path(path)
                if not target.is_relative_to(downloads):
                    raise ProcessingError("acquisition_checkpoint_path_outside_job")
                if not app.path(acquisition_sidecar_path(target)).is_relative_to(
                    downloads
                ):
                    raise ProcessingError("acquisition_checkpoint_path_outside_job")
            records[key] = record
        resume = {
            "job_id": job_id,
            "checkpoint": checkpoint,
            "sha256": sha256_file(checkpoint) if checkpoint.exists() else None,
            "records": records,
        }
        normalized["resume_job_id"] = job_id
    binding = {
        "request": normalized,
        "policy": SI_POLICY if si_only else POLICY,
        "resume_checkpoint_sha256": resume["sha256"] if resume else None,
    }
    target_library = getattr(app, "library", None)
    lines = [
        f"Public full-text acquisition: {len(selected)} article(s) (DOI only, optional title identity constraint)",
        *[
            f"  {p['doi']} · {p.get('title', 'verify identity by DOI')}"
            for p in selected
        ],
        f"New files are written only to a new job directory under {app.workspace / 'jobs'}.",
        "The DOIs and optional titles above will be sent to public metadata/publisher services; no local paper content is sent.",
        "Up to 4 source routes and 4 file candidates per article; 30s per-request timeout and 1 attempt per route/file.",
        "No browser, institutional/official credentials, or AI models are used; failures never escalate access.",
    ]
    if resume:
        lines.append(
            "Resume existing job: only copy and re-verify valid files for the selected scope without altering old checkpoints/history; retry failed items."
        )
        if resume["sha256"] is None:
            lines.append(
                "No checkpoint file was left by the original job; re-acquiring the selected scope without trusting legacy files."
            )
    if si_only:
        si_destination = (
            f"the library standalone SI pool ({target_library.root / 'SI' / 'independent'})"
            if target_library is not None
            else f"a new job directory under {app.workspace / 'jobs'}"
        )
        lines = [
            f"Independent public SI acquisition: {len(selected)} article(s) (main PDF not required)",
            *[
                f"  {p['doi']} · {p.get('title', 'verify attachment source by DOI')}"
                for p in selected
            ],
            f"Attachments are saved only to {si_destination}.",
            "The DOIs and optional titles above will be sent to public metadata/publisher services; no local paper content is sent.",
            "Up to 20 attachments per article, 100 MiB per file; saved by DOI only without fabricating a verified main article.",
            "No browser, institutional/official credentials, or AI models are used; peer-review materials are excluded by default.",
        ]
    return {
        "payload": normalized,
        "binding": binding,
        "resume": resume,
        "plan": "\n".join(lines),
    }


def _resume_checkpoint(app, plan: dict, directory: Path) -> Path:
    target = app.path(directory / "acquisition-checkpoint.json", write=True)
    resume = plan["resume"]
    if resume is None:
        return target
    current_hash = (
        sha256_file(resume["checkpoint"]) if resume["checkpoint"].exists() else None
    )
    if current_hash != resume["sha256"]:
        raise ProcessingError("acquisition_checkpoint_changed_after_authorization")
    records = deepcopy(resume["records"])
    for record in records.values():
        old = record.get("verified_path")
        copied = False
        if record.get("status") == "VERIFIED" and isinstance(old, str):
            source = app.path(old)
            sidecar = app.path(acquisition_sidecar_path(source))
            if (
                source.is_file()
                and sidecar.is_file()
                and sha256_file(source) == record.get("sha256")
                and sha256_file(sidecar) == record.get("sidecar_sha256")
            ):
                check = app.get_acquisition_status(
                    str(sidecar), pdf=str(source), expected_doi=record["doi"]
                )["current_check"]
                if check.get("identity_verified"):
                    pdf = app._copy_source_file(
                        source, directory / "downloads" / source.name
                    )
                    app._copy_source_file(sidecar, acquisition_sidecar_path(pdf))
                    record["verified_path"] = str(pdf)
                    copied = True
        if not copied:
            record.update(status="ERROR", verified_path=None)
    write_json(
        target,
        {"schema": "aletheia-nexus/access-batch-checkpoint/v1", "records": records},
    )
    write_json(
        directory / "resume-source.json",
        {
            "job_id": resume["job_id"],
            "checkpoint_sha256": resume["sha256"],
            "original_unchanged": True,
        },
    )
    return target


def _check_no_reparse_within(candidate: Path, stop_roots: tuple[Path, ...]) -> None:
    def _is_stop(part: Path) -> bool:
        if os.name == "nt":
            folded = str(part).casefold()
            return any(folded == str(root).casefold() for root in stop_roots)
        return any(part == root for root in stop_roots)

    for probe in (candidate, Path(os.path.abspath(candidate))):
        for part in (probe, *probe.parents):
            if is_reparse_point(part):
                raise ProcessingError(
                    "path_outside_allowed_directories",
                    {"detail": "Symbolic links and reparse points are not permitted."},
                )
            if _is_stop(part):
                break


def _checked_library_and_roots(app, library=None):
    target_library = library if library is not None else getattr(app, "library", None)
    if target_library is None:
        raise ProcessingError(
            "library_not_configured",
            {
                "detail": "A configured library is required for standalone SI operations."
            },
        )
    if app is not None and hasattr(app, "path"):
        app.path(target_library.root)
    allowed_roots = (
        tuple(getattr(app, "roots", ()))
        + ((app.workspace,) if getattr(app, "workspace", None) is not None else ())
        + (target_library.root.resolve(),)
    )
    _check_no_reparse_within(target_library.root, allowed_roots)
    return target_library, allowed_roots


def _checked_controlled_file(
    app,
    target_library,
    allowed_roots: tuple[Path, ...],
    raw_value: str | Path,
    *,
    existing: bool = True,
    missing_code: str = "path_not_found",
) -> Path:
    if not isinstance(raw_value, (str, Path)):
        raise ProcessingError(
            "path_outside_allowed_directories",
            {"detail": "Path must be a nonempty string or Path."},
        )
    text = str(raw_value)
    if not text.strip() or "\x00" in text:
        raise ProcessingError(
            "path_outside_allowed_directories",
            {"detail": "Path must not be empty or contain null bytes."},
        )
    raw = Path(text)
    if ".." in raw.parts:
        raise ProcessingError(
            "path_outside_allowed_directories",
            {"detail": "Parent-directory traversal ('..') is not permitted."},
        )
    candidate = raw if raw.is_absolute() else target_library.root / raw
    _check_no_reparse_within(candidate, allowed_roots)
    resolved_app = (
        app.path(candidate)
        if app is not None and hasattr(app, "path")
        else candidate.resolve()
    )
    try:
        resolved_lib = target_library.path(resolved_app, existing=False)
    except (ValueError, OSError) as exc:
        raise ProcessingError(
            "path_outside_allowed_directories",
            {"detail": str(exc)},
        ) from None
    _check_no_reparse_within(resolved_lib, allowed_roots)
    if existing and not resolved_lib.is_file():
        raise ProcessingError(
            missing_code,
            {"detail": "Selected file does not exist in the configured library."},
        )
    return resolved_lib


def list_standalone_supplements(
    app,
    *,
    pending_only: bool = False,
    doi: str | None = None,
    library=None,
) -> dict:
    """List standalone DOI-only attachments pooled in the configured library."""
    from .services.standalone_supplements import StandaloneSupplementService

    if type(pending_only) is not bool:
        raise ValueError("pending_only must be boolean")
    wanted_doi = None
    if doi is not None:
        if not isinstance(doi, str) or not doi.strip():
            raise ValueError("doi must be a nonempty string")
        wanted_doi = normalize_doi(doi)
    target_library, _ = _checked_library_and_roots(app, library=library)
    result = StandaloneSupplementService(target_library).list(pending_only=pending_only)
    items = result["items"]
    if wanted_doi is not None:
        items = [item for item in items if item.get("doi") == wanted_doi]
    return {
        "items": items,
        "warnings": result["warnings"],
        "pending": sum(not item["bound_paper_ids"] for item in items),
        "library_root": str(target_library.root),
        "network_access": False,
    }


def attach_standalone_supplement(
    app,
    main_pdf: str | Path,
    attachment_ids: list[str],
    *,
    confirm_attach: bool = False,
    expected_receipt_sha256: dict[str, str] | None = None,
    library=None,
) -> dict:
    """Validate and bind user-selected standalone SI attachments to a main paper.

    All authorization, path, parent-paper, receipt, DOI, title, role, and SHA-256
    checks run before calling StandaloneSupplementService.bind() so rejected
    requests leave zero file side effects.
    """
    from .services.standalone_supplements import ROOT as STANDALONE_ROOT
    from .services.standalone_supplements import StandaloneSupplementService

    if app is not None and not getattr(app, "network", False):
        raise ProcessingError(
            "network_disabled",
            {
                "detail": (
                    "Server must be started with --enable-acquisition to attach "
                    "standalone supplements."
                )
            },
        )
    if type(confirm_attach) is not bool:
        raise ProcessingError(
            "invalid_confirm_attach",
            {"detail": "confirm_attach must be a boolean."},
        )
    if not confirm_attach:
        raise ProcessingError(
            "attach_confirmation_required",
            {
                "detail": (
                    "Explicit user confirmation is required: inspect the target "
                    "paper and selected standalone attachment IDs, then pass "
                    "confirm_attach=true."
                )
            },
        )
    if not isinstance(attachment_ids, list) or not attachment_ids:
        raise ProcessingError(
            "standalone_attachment_selection_required",
            {
                "detail": (
                    "attachment_ids must be a nonempty list of explicitly "
                    "selected standalone attachment IDs (si_<24-hex>)."
                )
            },
        )
    selected_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in attachment_ids:
        if not isinstance(raw_id, str) or not _STANDALONE_ID_RE.fullmatch(raw_id):
            raise ProcessingError(
                "invalid_standalone_attachment_id",
                {
                    "detail": (
                        "Each attachment ID must be a valid standalone pool ID "
                        "(si_<24-hex>); raw file paths and non-standalone files "
                        "cannot be attached with this tool."
                    )
                },
            )
        if raw_id in seen_ids:
            raise ProcessingError(
                "ambiguous_standalone_attachment_selection",
                {"detail": "Duplicate standalone attachment IDs are not permitted."},
            )
        seen_ids.add(raw_id)
        selected_ids.append(raw_id)

    pinned_receipts: dict[str, str] = {}
    if expected_receipt_sha256 is not None:
        if not isinstance(expected_receipt_sha256, dict):
            raise ProcessingError(
                "invalid_expected_receipt_sha256",
                {"detail": "expected_receipt_sha256 must map attachment_id -> sha256."},
            )
        for key, digest_value in expected_receipt_sha256.items():
            if (
                key not in seen_ids
                or not isinstance(digest_value, str)
                or not _SHA256_HEX_RE.fullmatch(digest_value)
            ):
                raise ProcessingError(
                    "invalid_expected_receipt_sha256",
                    {
                        "detail": (
                            "expected_receipt_sha256 keys must match selected "
                            "attachment_ids and values must be 64-hex SHA-256 digests."
                        )
                    },
                )
            pinned_receipts[key] = digest_value.casefold()

    target_library, allowed_roots = _checked_library_and_roots(app, library=library)
    main_path = _checked_controlled_file(
        app,
        target_library,
        allowed_roots,
        main_pdf,
        existing=True,
        missing_code="main_paper_not_found",
    )
    standalone_base = target_library.path(STANDALONE_ROOT, existing=False)
    if main_path.is_relative_to(standalone_base):
        raise ProcessingError(
            "main_paper_not_verified",
            {"detail": "A standalone SI file cannot be used as the parent main paper."},
        )
    sidecar_path = acquisition_sidecar_path(main_path)
    _checked_controlled_file(
        app,
        target_library,
        allowed_roots,
        sidecar_path,
        existing=True,
        missing_code="main_paper_not_verified",
    )
    try:
        main = validate_parser_input(main_path, sidecar_path=sidecar_path)
    except (ParserInputError, ValueError, OSError) as exc:
        raise ProcessingError(
            "main_paper_not_verified",
            {"detail": f"Parent main paper failed verification: {type(exc).__name__}."},
        ) from None
    if main.document_role != "ARTICLE" or not main.doi:
        raise ProcessingError(
            "main_paper_not_verified",
            {
                "detail": (
                    "Parent paper must be a verified/registered ARTICLE with a "
                    "valid DOI."
                )
            },
        )

    service = StandaloneSupplementService(target_library)
    _check_no_reparse_within(standalone_base, allowed_roots)
    if app is not None and hasattr(app, "path"):
        app.path(standalone_base)

    for identifier in selected_ids:
        records = (
            list(standalone_base.glob("*/" + identifier + ".standalone.json"))
            if standalone_base.is_dir()
            else []
        )
        if not records:
            raise ProcessingError(
                "standalone_attachment_not_found",
                {"detail": f"Standalone attachment {identifier} was not found."},
            )
        if len(records) > 1:
            raise ProcessingError(
                "ambiguous_standalone_attachment_selection",
                {
                    "detail": (
                        f"Standalone attachment {identifier} matches multiple "
                        "receipts; resolve ambiguity before attaching."
                    )
                },
            )
        record_path = _checked_controlled_file(
            app,
            target_library,
            allowed_roots,
            records[0],
            existing=True,
            missing_code="standalone_attachment_not_found",
        )
        try:
            entry = service._entry(record_path)
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
            raise ProcessingError(
                "standalone_integrity_mismatch",
                {
                    "detail": (
                        f"Standalone attachment {identifier} failed receipt/hash/"
                        f"format verification: {exc}"
                    )
                },
            ) from None
        _checked_controlled_file(
            app,
            target_library,
            allowed_roots,
            entry["path"],
            existing=True,
            missing_code="standalone_integrity_mismatch",
        )
        if identifier in pinned_receipts and (
            entry["source_record_sha256"].casefold() != pinned_receipts[identifier]
        ):
            raise ProcessingError(
                "standalone_integrity_mismatch",
                {
                    "detail": (
                        f"Standalone receipt SHA-256 for {identifier} changed "
                        "since inspection."
                    )
                },
            )
        try:
            service.validate_parent(entry, main)
        except ValueError as exc:
            raise ProcessingError(
                "standalone_parent_mismatch",
                {"detail": str(exc)},
            ) from None

    bound = service.bind(main_path, list(selected_ids))
    if hasattr(target_library, "_invalidate_cache"):
        target_library._invalidate_cache()
    paper = next(
        (
            row
            for row in target_library.scan()["items"]
            if row["pdf_path"] == str(main_path)
        ),
        None,
    )
    items = bound.get("items") or []
    return {
        **bound,
        "parent": {
            "paper_id": paper["id"] if paper else None,
            "pdf": str(main_path),
            "sidecar": str(main.sidecar_path),
            "doi": main.doi,
            "title": main.title,
            "identity_basis": main.identity_basis,
            "identity_verified": main.identity_basis == "acquisition_verified",
        },
        "attached_standalone_ids": list(selected_ids),
        "idempotent_reuse": bool(items)
        and all(item.get("import_status") == "ALREADY_PRESENT" for item in items),
        "network_access": False,
        "model_calls": 0,
    }


def bind_standalone_supplements(
    app,
    main_pdf: str | Path,
    attachment_ids: list[str] | None = None,
    *,
    library=None,
) -> dict:
    """Bind standalone DOI-only attachments from the library pool to a registered main PDF."""
    from .services.standalone_supplements import StandaloneSupplementService

    target_library = library if library is not None else getattr(app, "library", None)
    if target_library is None:
        raise ValueError("library is not configured")
    main_path = (
        app.path(main_pdf)
        if app is not None and hasattr(app, "path")
        else Path(main_pdf)
    )
    return StandaloneSupplementService(target_library).bind(main_path, attachment_ids)


def acquire_public_documents(app, plan: dict, directory: Path, progress) -> dict:
    if plan["payload"].get("si_only"):
        from .services.library import LibraryService
        from .services.standalone_supplements import StandaloneSupplementService

        target_library = getattr(app, "library", None)
        service = StandaloneSupplementService(
            target_library
            if target_library is not None
            else LibraryService(app.path(directory / "downloads", write=True))
        )

        class SIContext:
            def checkpoint(self):
                pass

            def record(self, *_args, **_kwargs):
                pass

            def progress(self, completed=0, total=0, **data):
                progress({"completed": completed, "total": total, **data})

        return service.acquire_many(
            plan["payload"]["papers"],
            context=SIContext(),
            **{key: value for key, value in SI_POLICY.items() if key != "public_only"},
        )
    checkpoint = _resume_checkpoint(app, plan, directory)
    items = []

    def completed(item, index, total):
        row = {
            "doi": item.doi,
            "status": item.status.value,
            "resumed": item.resumed,
            "attempts": item.attempts,
            "elapsed_seconds": item.elapsed_seconds,
        }
        if item.status.value == "RUNNER_ERROR":
            # The existing batch stores exception class names, never messages.
            row["error_type"] = item.error
        if item.result is not None:
            row["public_status"] = item.result.base_result.status.value
        if item.status.value == "VERIFIED" and item.verified_path is None:
            row.update(status="ERROR", error="acquisition_verified_file_missing")
        if item.verified_path is not None:
            pdf = app.path(item.verified_path, write=True)
            if not pdf.is_relative_to(app.path(directory / "downloads", write=True)):
                raise ProcessingError("acquisition_output_path_outside_job")
            sidecar = app.path(acquisition_sidecar_path(pdf), write=True)
            verified = app.get_acquisition_status(
                str(sidecar), pdf=str(pdf), expected_doi=item.doi
            )
            check = verified["current_check"]
            if check.get("status") != "PASSED" or not check.get("identity_verified"):
                row.update(
                    status="ERROR", error="acquisition_source_verification_failed"
                )
            else:
                row.update(
                    pdf=str(pdf),
                    sidecar=str(sidecar),
                    pdf_sha256=check["pdf_sha256"],
                    page_count=check["page_count"],
                    identity_verified=True,
                )
        items.append(row)
        progress(
            {
                "completed": index,
                "total": total,
                "latest": row,
                "items": deepcopy(items),
            }
        )

    result = acquire_full_text_batch_maximized(
        [PaperRequest(**p) for p in plan["payload"]["papers"]],
        output_dir=app.path(directory / "downloads", write=True),
        checkpoint_path=checkpoint,
        resume=True,
        max_item_attempts=1,
        progress_callback=completed,
        **POLICY,
    )
    success = sum(
        row["status"] == "VERIFIED" and row.get("identity_verified") is True
        for row in items
    )
    return {
        "status": "COMPLETED"
        if success == len(items)
        else "PARTIAL"
        if success
        else "FAILED",
        "items": items,
        "checkpoint": str(checkpoint),
        "elapsed_seconds": result.elapsed_seconds,
        "network_access": True,
        "model_calls": 0,
    }
