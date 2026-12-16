"""Reusable Round-1 synthetic Paper A / Paper B fixture builders for pytest tmp_path."""

from __future__ import annotations

import hashlib
import io
import json
import secrets
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape
from zipfile import ZIP_DEFLATED, ZipFile

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.workbench.library import LibraryService

_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _escape_pdf_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_r1_pdf_bytes(
    title: str, doi: str, lines: list[str], *, pages: int = 1
) -> bytes:
    """Create minimal valid PDF bytes with searchable text lines."""
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    for idx in range(max(1, pages)):
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        y = 750.0
        heading = title if idx == 0 else f"{title} (Page {idx + 1})"
        commands = [f"BT /F1 12 Tf 40 {y:.1f} Td ({_escape_pdf_text(heading)}) Tj ET"]
        y -= 20.0
        if idx == 0 and doi:
            commands.append(
                f"BT /F1 10 Tf 40 {y:.1f} Td ({_escape_pdf_text('DOI: ' + doi)}) Tj ET"
            )
            y -= 18.0
        if idx == 0:
            for line in lines:
                commands.append(
                    f"BT /F1 10 Tf 40 {y:.1f} Td ({_escape_pdf_text(line)}) Tj ET"
                )
                y -= 16.0
        else:
            commands.append(
                f"BT /F1 10 Tf 40 {y:.1f} Td ({_escape_pdf_text(f'Continuation page {idx + 1} for {doi}')}) Tj ET"
            )
        stream = DecodedStreamObject()
        stream.set_data(("\n".join(commands) + "\n").encode("ascii", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({"/Title": title, "/Author": "Aletheia Nexus R1 Fixture"})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _col_letter(col_idx_1based: int) -> str:
    letters: list[str] = []
    idx = col_idx_1based
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def make_r1_xlsx_bytes(
    sheets: list[tuple[str, list[list[str | int | float]]]],
) -> bytes:
    """Build a valid OOXML .xlsx workbook with explicit named worksheets and cell values."""
    parts: dict[str, str] = {}
    override_lines = [
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    ]
    sheet_defs: list[str] = []
    wb_rels: list[str] = []

    for s_idx, (sheet_name, rows) in enumerate(sheets, start=1):
        override_lines.append(
            f'<Override PartName="/xl/worksheets/sheet{s_idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        sheet_defs.append(
            f'<sheet name="{xml_escape(sheet_name)}" sheetId="{s_idx}" r:id="s{s_idx}"/>'
        )
        wb_rels.append(
            f'<Relationship Id="s{s_idx}" Type="{_XLSX_REL_NS}/worksheet" '
            f'Target="worksheets/sheet{s_idx}.xml"/>'
        )

        max_cols = max((len(r) for r in rows), default=1)
        max_rows = max(len(rows), 1)
        dim_ref = f"A1:{_col_letter(max_cols)}{max_rows}"

        row_xml_parts: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cell_xml_parts: list[str] = []
            for c_idx, val in enumerate(row, start=1):
                coord = f"{_col_letter(c_idx)}{r_idx}"
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    cell_xml_parts.append(f'<c r="{coord}"><v>{val}</v></c>')
                else:
                    cell_xml_parts.append(
                        f'<c r="{coord}" t="inlineStr"><is><t>{xml_escape(str(val))}</t></is></c>'
                    )
            row_xml_parts.append(f'<row r="{r_idx}">{"".join(cell_xml_parts)}</row>')

        parts[f"xl/worksheets/sheet{s_idx}.xml"] = (
            f'<worksheet xmlns="{_XLSX_MAIN_NS}"><dimension ref="{dim_ref}"/>'
            f"<sheetData>{''.join(row_xml_parts)}</sheetData></worksheet>"
        )

    parts["[Content_Types].xml"] = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-officedocument.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f"{''.join(override_lines)}</Types>"
    )
    parts["_rels/.rels"] = (
        f'<Relationships xmlns="{_XLSX_PKG_NS}">'
        f'<Relationship Id="book" Type="{_XLSX_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    parts["xl/workbook.xml"] = (
        f'<workbook xmlns="{_XLSX_MAIN_NS}" xmlns:r="{_XLSX_REL_NS}">'
        f"<sheets>{''.join(sheet_defs)}</sheets></workbook>"
    )
    parts["xl/_rels/workbook.xml.rels"] = (
        f'<Relationships xmlns="{_XLSX_PKG_NS}">{"".join(wb_rels)}</Relationships>'
    )

    buf = io.BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as zf:
        for name, xml_body in parts.items():
            zf.writestr(name, xml_body.encode("utf-8"))
    return buf.getvalue()


def make_oversized_csv_bytes(token: str, *, rows: int = 2501) -> bytes:
    """Create a CSV exceeding NATIVE_TABLE_LIMITS['max_cells'] (10,000 cells)."""
    lines = ["col_a,col_b,col_c,col_d,col_e"]
    for idx in range(1, rows + 1):
        if idx == rows:
            lines.append(f"tail_row_{idx},{token},999.9,mV,tail")
        else:
            lines.append(f"sample_{idx},marker_{idx},{idx * 0.5:.2f},mV,ok")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _register_verified_pdf(
    service: LibraryService,
    *,
    doi: str,
    title: str,
    filename: str,
    pdf_bytes_data: bytes,
    folder: str = "",
) -> dict[str, Any]:
    normalized_doi = normalize_doi(doi)
    target_dir = service.root / folder if folder else service.root
    target_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = target_dir / filename
    pdf_path.write_bytes(pdf_bytes_data)
    digest = sha256_file(pdf_path)
    sidecar = acquisition_sidecar_path(pdf_path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "aletheia-nexus/acquisition-record/v1",
        "acquired_at": "2026-12-13T00:00:00+00:00",
        "status": "VERIFIED",
        "target": {
            "doi": normalized_doi,
            "expected_title": title.strip(),
            "title": title.strip(),
            "article_id": f"doi:{normalized_doi}",
        },
        "retrieval": {"sha256": digest, "transport": "r1_fixture"},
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
    return next(
        item
        for item in service.scan()["items"]
        if Path(item["pdf_path"]).resolve() == pdf_path.resolve()
    )


def _attach_bytes(
    service: LibraryService,
    paper: dict[str, Any],
    *,
    filename: str,
    content: bytes,
    role: str,
) -> dict[str, Any]:
    staging = service.state_dir / "r1_staging"
    staging.mkdir(parents=True, exist_ok=True)
    src = staging / filename
    src.write_bytes(content)
    return service.import_attachment(paper["id"], src, role=role, title=src.stem)


def build_r1_paper_pair(
    base_dir: Path,
    *,
    library: LibraryService | None = None,
    run_token: str | None = None,
    include_oversized: bool = False,
    include_excluded: bool = True,
    include_paper_b: bool = True,
    include_unbound: bool = True,
) -> dict[str, Any]:
    """Create isolated Paper A & Paper B synthetic fixtures with unique per-run markers."""
    token = run_token or f"R1_{secrets.token_hex(5).upper()}"
    lib = library or LibraryService(Path(base_dir) / "lib")

    shared_csv = (
        f"standard,reference_mv,token\n"
        f"RHE_baseline,0.00,AN_SHARED_{token}\n"
        f"Ag_AgCl_offset,197.00,AN_SHARED_{token}\n"
    ).encode("utf-8")

    # Paper A
    a_doi = "10.5555/an.r1.paper.a"
    a_title = "Synthetic Electrocatalyst Study Alpha"
    a_obj = f"Extract overpotential and Tafel slope for Alpha catalyst ({token})"
    a_pdf_marker = f"AN_PDF_A_{token}"
    paper_a = _register_verified_pdf(
        lib,
        doi=a_doi,
        title=a_title,
        filename="paper_a.pdf",
        pdf_bytes_data=make_r1_pdf_bytes(
            a_title,
            a_doi,
            [
                f"Main Article Marker: {a_pdf_marker}",
                "Alpha catalyst baseline study in acidic electrolyte.",
            ],
            pages=2,
        ),
    )

    a_csv = _attach_bytes(
        lib,
        paper_a,
        filename="paper_a_metrics.csv",
        role="SOURCE_DATA",
        content=(
            f"catalyst,overpotential_mv,tafel_mv_dec,marker\n"
            f"Alpha_IrO2,245.17,42.3,AN_CSV_A_{token}\n"
            f"Alpha_Control,389.50,78.1,AN_CSV_A_ROW3_{token}\n"
        ).encode("utf-8"),
    )
    a_tsv = _attach_bytes(
        lib,
        paper_a,
        filename="paper_a_kinetics.tsv",
        role="SOURCE_DATA",
        content=(
            f"sample\tcurrent_ma_cm2\tmarker\nAlpha_10mA\t10.0\tAN_TSV_A_{token}\n"
        ).encode("utf-8"),
    )
    a_xlsx = _attach_bytes(
        lib,
        paper_a,
        filename="paper_a_workbook.xlsx",
        role="SOURCE_DATA",
        content=make_r1_xlsx_bytes(
            [
                (
                    "Measurements",
                    [
                        ["Sample", "Overpotential_mV", "Marker"],
                        ["Alpha_Core", 245.17, f"AN_XLSX_A_B2_{token}"],
                        ["Alpha_Shell", 268.40, f"AN_XLSX_A_B3_{token}"],
                    ],
                ),
                (
                    "Summary",
                    [
                        ["Metric", "Value", "Note"],
                        ["Best_Alpha", 245.17, f"AN_XLSX_A_SUMMARY_{token}"],
                    ],
                ),
            ]
        ),
    )
    a_si_pdf = _attach_bytes(
        lib,
        paper_a,
        filename="paper_a_si.pdf",
        role="SUPPLEMENT",
        content=make_r1_pdf_bytes(
            f"{a_title} - Supporting Information",
            a_doi,
            [f"Supporting Info PDF Marker: AN_PDFSI_A_{token}"],
            pages=1,
        ),
    )
    a_shared = _attach_bytes(
        lib,
        paper_a,
        filename="shared_calibration.csv",
        role="SOURCE_DATA",
        content=shared_csv,
    )
    a_oversized = None
    if include_oversized:
        a_oversized = _attach_bytes(
            lib,
            paper_a,
            filename="paper_a_oversized.csv",
            role="SOURCE_DATA",
            content=make_oversized_csv_bytes(f"AN_OVERSIZED_A_{token}", rows=2501),
        )
    a_excluded = None
    if include_excluded:
        a_excluded = _attach_bytes(
            lib,
            paper_a,
            filename="paper_a_peer_review.csv",
            role="PEER_REVIEW",
            content=(
                f"reviewer,decision,note\n"
                f"Reviewer_1,minor_revision,AN_EXCLUDED_ROLE_A_{token}\n"
            ).encode("utf-8"),
        )

    # Paper B
    paper_b_bundle: dict[str, Any] | None = None
    expected_bindings: list[dict[str, Any]] = [
        {
            "paper_key": "paper_a",
            "paper_id": paper_a["id"],
            "attachment_sha256": a_xlsx["sha256"],
            "sheet": "Measurements",
            "cell": "B2",
            "literal_value": "245.17",
        },
    ]
    if include_paper_b:
        b_doi = "10.5555/an.r1.paper.b"
        b_title = "Synthetic Photocatalyst Study Beta"
        b_obj = (
            f"Extract quantum yield and stability metrics for Beta catalyst ({token})"
        )
        b_pdf_marker = f"AN_PDF_B_{token}"
        paper_b = _register_verified_pdf(
            lib,
            doi=b_doi,
            title=b_title,
            filename="paper_b.pdf",
            pdf_bytes_data=make_r1_pdf_bytes(
                b_title,
                b_doi,
                [
                    f"Main Article Marker: {b_pdf_marker}",
                    "Beta catalyst hydrogen evolution benchmark.",
                ],
                pages=2,
            ),
        )
        b_csv = _attach_bytes(
            lib,
            paper_b,
            filename="paper_b_metrics.csv",
            role="SOURCE_DATA",
            content=(
                f"catalyst,aqy_percent,stability_hr,marker\n"
                f"Beta_CdS,41.80,120,AN_CSV_B_{token}\n"
            ).encode("utf-8"),
        )
        b_tsv = _attach_bytes(
            lib,
            paper_b,
            filename="paper_b_kinetics.tsv",
            role="SOURCE_DATA",
            content=(
                f"wavelength_nm\th2_umol_h\tmarker\n420\t812.93\tAN_TSV_B_{token}\n"
            ).encode("utf-8"),
        )
        b_xlsx = _attach_bytes(
            lib,
            paper_b,
            filename="paper_b_workbook.xlsx",
            role="SOURCE_DATA",
            content=make_r1_xlsx_bytes(
                [
                    (
                        "Measurements",
                        [
                            ["Sample", "Rate_umol_h", "Marker"],
                            ["Beta_Core", 812.93, f"AN_XLSX_B_B2_{token}"],
                            ["Beta_Doped", 905.11, f"AN_XLSX_B_B3_{token}"],
                        ],
                    ),
                ]
            ),
        )
        b_si_pdf = _attach_bytes(
            lib,
            paper_b,
            filename="paper_b_si.pdf",
            role="SUPPLEMENT",
            content=make_r1_pdf_bytes(
                f"{b_title} - Supporting Information",
                b_doi,
                [f"Supporting Info PDF Marker: AN_PDFSI_B_{token}"],
                pages=1,
            ),
        )
        b_shared = _attach_bytes(
            lib,
            paper_b,
            filename="shared_calibration.csv",
            role="SOURCE_DATA",
            content=shared_csv,
        )
        b_excluded = None
        if include_excluded:
            b_excluded = _attach_bytes(
                lib,
                paper_b,
                filename="paper_b_reporting_summary.pdf",
                role="REPORTING_SUMMARY",
                content=make_r1_pdf_bytes(
                    f"{b_title} - Reporting Summary",
                    b_doi,
                    [f"Excluded Role Marker: AN_EXCLUDED_ROLE_B_{token}"],
                    pages=1,
                ),
            )
        paper_b_bundle = {
            "row": lib.get(paper_b["id"]),
            "objective": b_obj,
            "markers": {
                "pdf_only": b_pdf_marker,
                "csv": f"AN_CSV_B_{token}",
                "tsv": f"AN_TSV_B_{token}",
                "xlsx_b2": f"AN_XLSX_B_B2_{token}",
                "pdf_si": f"AN_PDFSI_B_{token}",
                "shared_csv": f"AN_SHARED_{token}",
                "excluded_role": f"AN_EXCLUDED_ROLE_B_{token}",
            },
            "attachments": {
                "csv": b_csv,
                "tsv": b_tsv,
                "xlsx": b_xlsx,
                "si_pdf": b_si_pdf,
                "shared_csv": b_shared,
                "excluded": b_excluded,
            },
        }
        expected_bindings.append(
            {
                "paper_key": "paper_b",
                "paper_id": paper_b["id"],
                "attachment_sha256": b_xlsx["sha256"],
                "sheet": "Measurements",
                "cell": "B2",
                "literal_value": "812.93",
            }
        )

    # Unbound SI files (not imported/attached to Paper A or Paper B)
    unbound_si: dict[str, Any] = {}
    if include_unbound:
        unbound_dir = Path(base_dir) / "unbound_si"
        unbound_dir.mkdir(parents=True, exist_ok=True)
        unbound_pdf = unbound_dir / "unbound_si_orphan.pdf"
        unbound_pdf.write_bytes(
            make_r1_pdf_bytes(
                "Unbound Standalone Supporting Information",
                "10.5555/an.r1.unbound.si",
                [f"Unbound SI Marker: AN_UNBOUND_SI_{token}"],
                pages=1,
            )
        )
        unbound_csv = unbound_dir / "unbound_si_orphan.csv"
        unbound_csv.write_bytes(
            f"orphan_key,orphan_val,marker\nunbound_row,777.0,AN_UNBOUND_CSV_{token}\n".encode(
                "utf-8"
            )
        )
        unbound_si = {
            "pdf": unbound_pdf,
            "csv": unbound_csv,
            "markers": {
                "pdf": f"AN_UNBOUND_SI_{token}",
                "csv": f"AN_UNBOUND_CSV_{token}",
            },
        }

    return {
        "run_token": token,
        "library": lib,
        "paper_a": {
            "row": lib.get(paper_a["id"]),
            "objective": a_obj,
            "markers": {
                "pdf_only": a_pdf_marker,
                "csv": f"AN_CSV_A_{token}",
                "tsv": f"AN_TSV_A_{token}",
                "xlsx_b2": f"AN_XLSX_A_B2_{token}",
                "pdf_si": f"AN_PDFSI_A_{token}",
                "shared_csv": f"AN_SHARED_{token}",
                "oversized_csv": f"AN_OVERSIZED_A_{token}",
                "excluded_role": f"AN_EXCLUDED_ROLE_A_{token}",
            },
            "attachments": {
                "csv": a_csv,
                "tsv": a_tsv,
                "xlsx": a_xlsx,
                "si_pdf": a_si_pdf,
                "shared_csv": a_shared,
                "oversized_csv": a_oversized,
                "excluded": a_excluded,
            },
        },
        "paper_b": paper_b_bundle,
        "unbound_si": unbound_si,
        "shared_csv_sha256": hashlib.sha256(shared_csv).hexdigest(),
        "expected_bindings": expected_bindings,
    }
