"""Register researcher-supplied PDFs without claiming acquisition verification."""

from __future__ import annotations

import errno
import json
import os
import shutil
import time
from pathlib import Path
from uuid import uuid4

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi

LOCAL_DOCUMENT_SCHEMA = "aletheia-nexus/local-document/v1"
_FSYNC_IGNORED_ERRNOS = {
    err
    for err in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EROFS", None),
    )
    if err is not None
}
_REPLACE_RETRY_ERRNOS = {
    err
    for err in (
        getattr(errno, "EACCES", None),
        getattr(errno, "EBUSY", None),
    )
    if err is not None
}


def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _reject_reparse_path(path: Path, label: str) -> None:
    if _is_reparse_point(path):
        raise ValueError(f"{label} must not be a symbolic link or junction: {path}")


def _fsync_handle(handle) -> None:
    handle.flush()
    try:
        os.fsync(handle.fileno())
    except OSError as exc:
        if exc.errno not in _FSYNC_IGNORED_ERRNOS:
            raise


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            retryable = winerror in {5, 32} or exc.errno in _REPLACE_RETRY_ERRNOS
            if not retryable or attempt >= 9:
                raise
            time.sleep(0.02 * (attempt + 1))


def reject_standalone_as_article(source):
    """A known DOI-linked SI must not gain ARTICLE identity through a bare import."""
    source = Path(source)
    for path in source.parent.glob("*.standalone.json"):
        if _is_reparse_point(path):
            raise ValueError("standalone source receipt must not be a symbolic link")
        try:
            value = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(value, dict)
            and value.get("schema") == "aletheia-nexus/standalone-attachment-source/v1"
            and value.get("file_name") == source.name
        ):
            raise ValueError(
                "独立获取的 SI 不能作为正文导入；请先选择所属正文并关联附件。"
            )


def register_local_pdf(
    pdf_path: str | Path,
    *,
    output_dir: str | Path,
    title: str,
    doi: str | None = None,
    role: str = "ARTICLE",
    parent_pdf: str | Path | None = None,
    parent_sidecar: str | Path | None = None,
) -> Path:
    """Copy a local PDF and record explicit bibliographic/parent declarations.

    No network access or inferred DOI. REGISTERED/DECLARED is deliberately
    distinct from an acquisition record's VERIFIED/MATCH assertion.
    """
    raw_source = Path(pdf_path)
    _reject_reparse_path(raw_source, "local PDF")
    source = raw_source.resolve()
    _reject_reparse_path(source, "local PDF")
    if role == "ARTICLE":
        reject_standalone_as_article(source)
    if not title.strip():
        raise ValueError("a local document requires a title")
    if role not in {"ARTICLE", "SUPPLEMENT"}:
        raise ValueError("role must be ARTICLE or SUPPLEMENT")
    if (role == "SUPPLEMENT") != (parent_pdf is not None):
        raise ValueError("a supplement requires --parent; an article has no parent")
    try:
        reader = PdfReader(source, strict=False)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("local PDF requires a password")
        page_count = len(reader.pages)
    except PyPdfError as exc:
        raise ValueError(f"local PDF is unreadable: {exc}") from exc
    if not page_count:
        raise ValueError("local PDF contains no pages")
    digest = sha256_file(source)
    parent = None
    if parent_pdf is not None:
        main = validate_parser_input(parent_pdf, sidecar_path=parent_sidecar)
        if main.document_role != "ARTICLE" or main.pdf_sha256 == digest:
            raise ValueError("the parent must be a distinct main article")
        parent = {
            "article_id": main.article_id,
            "pdf_sha256": main.pdf_sha256,
            "doi": main.doi,
            "title": main.title,
        }
    normalized_doi = normalize_doi(doi) if doi else None
    if role == "SUPPLEMENT" and normalized_doi:
        raise ValueError("a supplement inherits its parent's citation; omit --doi")
    payload = {
        "schema": LOCAL_DOCUMENT_SCHEMA,
        "status": "REGISTERED",
        "target": {
            "title": title.strip(),
            "doi": normalized_doi,
            "article_id": "doi:" + normalized_doi
            if normalized_doi
            else f"an:source:sha256:{digest}",
        },
        "retrieval": {"sha256": digest, "transport": "user_selected_local_file"},
        "pdf_validation": {"valid_pdf": True, "page_count": page_count},
        "identity_validation": {"status": "DECLARED", "document_role": role},
        "parent": parent,
    }
    raw_output_dir = Path(output_dir)
    _reject_reparse_path(raw_output_dir, "output directory")
    destination = raw_output_dir.resolve()
    _reject_reparse_path(destination, "output directory")
    destination.mkdir(parents=True, exist_ok=True)
    pdf = destination / source.name
    _reject_reparse_path(pdf, "target PDF")
    sidecar = acquisition_sidecar_path(pdf)
    _reject_reparse_path(sidecar.parent, "sidecar directory")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    _reject_reparse_path(sidecar, "target sidecar")
    if pdf.exists() and sha256_file(pdf) != digest:
        raise FileExistsError(f"a different PDF already exists: {pdf}")
    if sidecar.exists():
        if json.loads(sidecar.read_text(encoding="utf-8")) != payload:
            raise FileExistsError(
                f"a different source record already exists: {sidecar}"
            )
        if pdf.is_file():
            return pdf
    temp_pdf = destination / f".{uuid4().hex}.part"
    # Keep the acquisition marker used by SI crash recovery without copying
    # an arbitrarily long article filename into the temporary basename.
    temp_sidecar = sidecar.with_name(f".an.acquisition.json.{uuid4().hex}.part")
    try:
        if not pdf.exists():
            with source.open("rb") as src_fh, temp_pdf.open("xb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
                _fsync_handle(dst_fh)
            if sha256_file(temp_pdf) != digest:
                raise ValueError("PDF changed while copying")
            _reject_reparse_path(pdf, "target PDF")
            _replace_with_retry(temp_pdf, pdf)
        with temp_sidecar.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            _fsync_handle(handle)
        _reject_reparse_path(sidecar, "target sidecar")
        _replace_with_retry(temp_sidecar, sidecar)
    finally:
        temp_pdf.unlink(missing_ok=True)
        temp_sidecar.unlink(missing_ok=True)
    return pdf
