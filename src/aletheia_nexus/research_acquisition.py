"""Public DOI acquisition adapter; existing access batch owns retrieval and resume."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path

from aletheia_nexus.acquire.access.batch import acquire_full_text_batch_maximized
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.provider import ProcessingError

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
