"""One-line verified paper and attachment builders backed by real LibraryService."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from pypdf import PdfReader

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.workbench.library import LibraryService
from an_testkit.pdf import pdf_bytes, write_pdf

_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._-")
    return cleaned or "paper"


def _minimal_xlsx_bytes() -> bytes:
    """Build a valid, non-encrypted OOXML .xlsx archive accepted by import and native_table."""
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{_XLSX_PKG_NS}">'
            f'<Relationship Id="book" Type="{_XLSX_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{_XLSX_MAIN_NS}" xmlns:r="{_XLSX_REL_NS}">'
            '<sheets><sheet name="Data" sheetId="1" r:id="s1"/></sheets>'
            "</workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_XLSX_PKG_NS}">'
            f'<Relationship Id="s1" Type="{_XLSX_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": (
            f'<worksheet xmlns="{_XLSX_MAIN_NS}"><dimension ref="A1:B2"/><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>Sample</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>Value</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>alpha</t></is></c>'
            '<c r="B2"><v>1.25</v></c></row>'
            "</sheetData></worksheet>"
        ),
    }
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            archive.writestr(name, body.encode("utf-8"))
    return buffer.getvalue()


def _minimal_zip_bytes() -> bytes:
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("data.csv", b"col_a,col_b\n1,2\n")
    return buffer.getvalue()


def make_verified_paper(
    root: str | Path | LibraryService,
    *,
    doi: str,
    title: str,
    folder: str = "",
    pages: int = 1,
    filename: str | None = None,
) -> dict:
    """Create a VERIFIED main article PDF + .acquisition.json sidecar in a library."""
    service = root if isinstance(root, LibraryService) else LibraryService(Path(root))
    normalized_doi = normalize_doi(doi)
    target_dir = service.root / folder if folder else service.root
    target_dir.mkdir(parents=True, exist_ok=True)
    name = filename or f"{_slug(normalized_doi)}.pdf"
    pdf_path = target_dir / name
    write_pdf(pdf_path, title, doi=normalized_doi, pages=pages, width=612, height=792)
    digest = sha256_file(pdf_path)
    sidecar = acquisition_sidecar_path(pdf_path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "aletheia-nexus/acquisition-record/v1",
        "acquired_at": "2026-09-28T00:00:00+00:00",
        "status": "VERIFIED",
        "target": {
            "doi": normalized_doi,
            "expected_title": title.strip(),
            "title": title.strip(),
            "article_id": f"doi:{normalized_doi}",
        },
        "retrieval": {"sha256": digest, "transport": "testkit_fixture"},
        "pdf_validation": {
            "valid_pdf": True,
            "page_count": len(PdfReader(pdf_path).pages),
        },
        "identity_validation": {
            "status": "MATCH",
            "document_role": "ARTICLE",
        },
    }
    sidecar.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    row = next(
        item
        for item in service.scan()["items"]
        if Path(item["pdf_path"]).resolve() == pdf_path.resolve()
    )
    return row


def make_attachment(
    paper: dict,
    *,
    suffix: str = ".pdf",
    role: str = "SUPPLEMENT",
    content: bytes | None = None,
    filename: str | None = None,
    library: LibraryService | None = None,
    title: str | None = None,
) -> dict:
    """Create and register an attachment with real SHA-256 and .attachment.json receipt."""
    pdf_path = Path(paper["pdf_path"])
    if library is None:
        folder = paper.get("folder") or ""
        lib_root = (
            pdf_path.parents[len(Path(folder).parts)] if folder else pdf_path.parent
        )
        library = LibraryService(lib_root)
    ext = suffix if suffix.startswith(".") else f".{suffix}"
    ext_lower = ext.lower()
    staging = library.state_dir / "testkit_staging"
    staging.mkdir(parents=True, exist_ok=True)
    source = staging / (filename or f"{pdf_path.stem}_si{ext}")
    if content is None:
        if ext_lower == ".pdf":
            source.write_bytes(pdf_bytes(title=title or "Supporting Information"))
        elif ext_lower == ".csv":
            source.write_bytes(b"col_a,col_b\n1,2\n")
        elif ext_lower == ".tsv":
            source.write_bytes(b"col_a\tcol_b\n1\t2\n")
        elif ext_lower == ".xlsx":
            source.write_bytes(_minimal_xlsx_bytes())
        elif ext_lower == ".zip":
            source.write_bytes(_minimal_zip_bytes())
        elif ext_lower == ".json":
            source.write_bytes(b'{"sample": 1}\n')
        elif ext_lower == ".xml":
            source.write_bytes(b"<root><item>1</item></root>\n")
        else:
            source.write_bytes(b"synthetic attachment payload\n")
    else:
        source.write_bytes(content)
    return library.import_attachment(
        paper["id"], source, role=role, title=title or source.stem
    )
