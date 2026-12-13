"""Regression tests for Round-1 T10 Tabular Provenance Core (S2-4)."""

from __future__ import annotations

import csv
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.r1_fixtures import (
    build_r1_paper_pair,
    make_oversized_csv_bytes,
    make_r1_xlsx_bytes,
)

from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.content.service import parse_document
from aletheia_nexus.processing.contracts import TASK_SCHEMA, validate_task
from aletheia_nexus.processing.materials import (
    build_package,
    load_source,
    model_material,
    task_has_si,
    verify_task_material_boundary,
)
from aletheia_nexus.processing.native_table import (
    NativeTableLimitError,
    build_tabular_cell_index,
    format_native_table_evidence,
    make_table_notice,
    parse_tabular_evidence_note,
    read_native_delimited,
    read_native_xlsx,
)
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import (
    check_response,
    export_results,
    make_result,
    resolve_citation_source_ids,
    revise_result,
    verify_result,
    verify_tabular_sources_on_disk,
)

_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_P = "http://schemas.openxmlformats.org/package/2006/relationships"


def _make_parsed_article(tmp_path: Path, name: str, title: str, text: str) -> Path:
    pdf_src = tmp_path / f"{name}.pdf"
    write_pdf(pdf_src, [[(50, 700, 12, text)]], title=title)
    lib_dir = tmp_path / "library"
    pdf = register_local_pdf(pdf_src, output_dir=lib_dir, title=title)
    parse_document(pdf)
    return pdf.with_suffix(".parsed.json")


def _make_formula_xlsx(path: Path) -> Path:
    sheet1 = (
        f'<worksheet xmlns="{_S}"><dimension ref="A1:F4"/>'
        "<sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Sample</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Value</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t> α µM 10⁻³ </t></is></c>'
        '<c r="B2"><v>0.000</v></c></row>'
        '<row r="3"><c r="C3"><f>A3+B3</f><v>42.5</v></c></row>'
        '<row r="4"><c r="C4"><f>SUM(A1:A2)</f></c><c r="D4" s="0"/></row>'
        "</sheetData></worksheet>"
    )
    sheet2 = (
        f'<worksheet xmlns="{_S}"><dimension ref="A1:A2"/>'
        "<sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Hidden</t></is></c></row>'
        '<row r="2"><c r="A2"><v>99</v></c></row>'
        "</sheetData></worksheet>"
    )
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-officedocument.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{_P}">'
            f'<Relationship Id="book" Type="{_R}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{_S}" xmlns:r="{_R}">'
            '<sheets><sheet name="Measurements" sheetId="1" r:id="s1"/>'
            '<sheet name="LargeSheet" sheetId="2" r:id="s2"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_P}">'
            f'<Relationship Id="s1" Type="{_R}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="s2" Type="{_R}/worksheet" Target="worksheets/sheet2.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": sheet1,
        "xl/worksheets/sheet2.xml": sheet2,
    }
    with ZipFile(path, "w", ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body.encode("utf-8"))
    return path


def _tabular_source_descriptor(
    att_row: dict,
    *,
    paper_id: str,
    source_id: str,
    sheets: list[str] | None = None,
) -> tuple[dict, str]:
    att_path = Path(att_row["path"])
    view = (
        read_native_xlsx(att_path, sheets=sheets)
        if att_path.suffix.lower() == ".xlsx"
        else read_native_delimited(att_path)
    )
    receipt_path = Path(att_row["source"])
    receipt_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    note = format_native_table_evidence(view, filename=att_path.name)
    ts = {
        "paper_id": paper_id,
        "source_id": source_id,
        "attachment_id": att_row["id"],
        "attachment_filename": att_path.name,
        "attachment_sha256": att_row["sha256"],
        "receipt_sha256": receipt_sha,
        "path": str(att_path),
        "receipt_path": str(receipt_path),
        "role": att_row.get("role", "SOURCE_DATA"),
    }
    return ts, note


def _single_field_task(doc: dict, *, task_id: str = "t10_task") -> dict:
    return validate_task(
        {
            "schema": TASK_SCHEMA,
            "id": task_id,
            "type": "extract",
            "objective": "Extract measured values from SI table",
            "documents": [doc],
            "fields": [
                {
                    "id": "metric",
                    "label": "Metric",
                    "type": "string",
                    "description": "Metric",
                }
            ],
            "mode": "parsed",
            "allow_remote": False,
            "budget": {"max_review_rounds": 0},
        }
    )


def _single_field_response(
    *,
    source_id: str,
    value: str,
    raw_value: str,
    citation: dict,
    status: str = "reported",
    nature: str = "reported",
    context: str = "From SI table",
) -> dict:
    return {
        "records": [
            {
                "id": "rec1",
                "subject": "Sample",
                "stage": "measurement",
                "fields": {
                    "metric": {
                        "value": value,
                        "raw_value": raw_value,
                        "unit": None,
                        "status": status,
                        "nature": nature,
                        "context": context,
                        "step_ids": [],
                        "citations": [citation],
                    }
                },
                "steps": [],
            }
        ],
        "claims": [],
        "issues": [],
        "requests": [],
    }


def test_r1_t10_two_papers_same_sheet_same_cell_and_cross_mismatch(
    tmp_path: Path,
) -> None:
    fx = build_r1_paper_pair(tmp_path / "fx", include_excluded=False)
    lib = fx["library"]
    paper_a = fx["paper_a"]["row"]
    paper_b = fx["paper_b"]["row"]
    att_a = fx["paper_a"]["attachments"]["xlsx"]
    att_b = fx["paper_b"]["attachments"]["xlsx"]

    ts_a, note_a = _tabular_source_descriptor(
        att_a, paper_id=paper_a["id"], source_id="paper_a"
    )
    ts_b, note_b = _tabular_source_descriptor(
        att_b, paper_id=paper_b["id"], source_id="paper_b"
    )

    parsed_a = tmp_path / "paper_a.parsed.json"
    parsed_b = tmp_path / "paper_b.parsed.json"
    parse_document(
        Path(paper_a["pdf_path"]),
        sidecar_path=Path(paper_a["sidecar_path"]),
        output_path=parsed_a,
    )
    parse_document(
        Path(paper_b["pdf_path"]),
        sidecar_path=Path(paper_b["sidecar_path"]),
        output_path=parsed_b,
    )
    task = validate_task(
        {
            "schema": TASK_SCHEMA,
            "id": "t10_dual",
            "type": "extract",
            "objective": "Compare Measurements!B2",
            "documents": [
                {
                    "id": "paper_a",
                    "artifact": str(parsed_a),
                    "notes": [note_a],
                    "tabular_sources": [ts_a],
                },
                {
                    "id": "paper_b",
                    "artifact": str(parsed_b),
                    "notes": [note_b],
                    "tabular_sources": [ts_b],
                },
            ],
            "fields": [{"id": "metric", "type": "string", "description": "Metric"}],
            "mode": "parsed",
            "budget": {"max_review_rounds": 0},
        }
    )

    sources = [load_source(doc, tmp_path, "parsed") for doc in task["documents"]]
    package, _ = build_package(task, sources)

    # Model material must never leak local filesystem paths
    projected = model_material(package)
    projected_json = json.dumps(projected, ensure_ascii=False)
    assert str(Path(att_a["path"]).parent) not in projected_json
    assert any("sheet!cell" in g for g in projected["reading_guidance"])

    response = {
        "records": [
            {
                "id": "rec_a",
                "subject": "Alpha_Core",
                "stage": "measurement",
                "fields": {
                    "metric": {
                        "value": "245.17",
                        "raw_value": "245.17",
                        "unit": "mV",
                        "status": "reported",
                        "nature": "reported",
                        "context": "Paper A Measurements!B2",
                        "step_ids": [],
                        "citations": [
                            {
                                "source_id": "paper_a",
                                "page": 1,
                                "block_id": None,
                                "quote": "Measurements!B2=245.17",
                            }
                        ],
                    }
                },
                "steps": [],
            },
            {
                "id": "rec_b",
                "subject": "Beta_Core",
                "stage": "measurement",
                "fields": {
                    "metric": {
                        "value": "812.93",
                        "raw_value": "812.93",
                        "unit": "umol/h",
                        "status": "reported",
                        "nature": "reported",
                        "context": "Paper B Measurements!B2",
                        "step_ids": [],
                        "citations": [
                            {
                                "source_id": "paper_b",
                                "page": 1,
                                "block_id": None,
                                "quote": "Measurements!B2=812.93",
                            }
                        ],
                    }
                },
                "steps": [],
            },
        ],
        "claims": [],
        "issues": [],
        "requests": [],
    }
    result = make_result(task, package, {"provider": "offline"}, response)
    verify_result(result)
    assert result["validation"]["record_states"] == {
        "rec_a": "source_located",
        "rec_b": "source_located",
    }
    assert result["validation"]["scientific_support"] == "not-verified"
    cits = result["validation"]["citations"]
    assert len(cits) == 2

    cit_a, cit_b = cits
    assert cit_a["reading"] == "tabular-cell-located"
    assert cit_a["source_kind"] == "tabular_cell"
    assert cit_a["locator_kind"] == "tabular_cell"
    assert cit_a["parent_paper_id"] == paper_a["id"]
    assert cit_a["attachment_id"] == att_a["id"]
    assert cit_a["attachment_sha256"] == att_a["sha256"]
    assert cit_a["sheet"] == "Measurements"
    assert cit_a["cell"] == "B2"
    assert cit_a["cell_ref"] == "Measurements!B2"
    assert cit_a["literal_value"] == "245.17"
    assert cit_a["support"] == "not-verified"
    assert cit_a["scientific_support"] == "not-verified"

    assert cit_b["reading"] == "tabular-cell-located"
    assert cit_b["parent_paper_id"] == paper_b["id"]
    assert cit_b["attachment_id"] == att_b["id"]
    assert cit_b["attachment_sha256"] == att_b["sha256"]
    assert cit_b["literal_value"] == "812.93"
    assert cit_a["attachment_sha256"] != cit_b["attachment_sha256"]

    # Cross-paper value mismatch under paper_a must fail closed to tabular-cell-mismatch
    bad_resp = deepcopy(response)
    bad_resp["records"][0]["fields"]["metric"]["citations"][0]["quote"] = (
        "Measurements!B2=812.93"
    )
    checked_bad = check_response(bad_resp, task, package)
    assert checked_bad["citations"][0]["reading"] == "tabular-cell-mismatch"
    assert checked_bad["citations"][0]["literal_value"] == "245.17"
    assert checked_bad["record_states"]["rec_a"] == "review_required"

    # Unused library ref check
    assert lib.get(paper_a["id"]) is not None


def test_r1_t10_same_value_different_attachments_disambiguation_and_ambiguity(
    tmp_path: Path,
) -> None:
    artifact = _make_parsed_article(tmp_path, "main", "Main", "Overview.")
    csv1 = tmp_path / "run_one.csv"
    csv2 = tmp_path / "run_two.csv"
    csv1.write_text("sample,val\nAlpha,245.17\n", encoding="utf-8")
    csv2.write_text("sample,val\nBeta,245.17\n", encoding="utf-8")
    sha1 = hashlib.sha256(csv1.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(csv2.read_bytes()).hexdigest()

    # Rename sheet inside workbook or two xlsx attachments sharing sheet Measurements!B2=245.17
    xlsx1 = tmp_path / "batch1.xlsx"
    xlsx2 = tmp_path / "batch2.xlsx"
    xlsx1.write_bytes(
        make_r1_xlsx_bytes([("Measurements", [["S", "V"], ["A", 245.17]])])
    )
    xlsx2.write_bytes(
        make_r1_xlsx_bytes([("Measurements", [["S", "V"], ["B", 245.17]])])
    )
    xsha1 = hashlib.sha256(xlsx1.read_bytes()).hexdigest()
    xsha2 = hashlib.sha256(xlsx2.read_bytes()).hexdigest()
    assert xsha1 != xsha2

    doc = {
        "id": "paper",
        "artifact": str(artifact),
        "tabular_sources": [
            {
                "attachment_id": "att_batch1",
                "attachment_filename": "batch1.xlsx",
                "attachment_sha256": xsha1,
                "path": str(xlsx1),
            },
            {
                "attachment_id": "att_batch2",
                "attachment_filename": "batch2.xlsx",
                "attachment_sha256": xsha2,
                "path": str(xlsx2),
            },
        ],
    }
    task = _single_field_task(doc)
    source = load_source(task["documents"][0], tmp_path, "parsed")
    package, _ = build_package(task, [source])

    # Explicit attachment_id / stem prefix binds unambiguously to batch2
    resp_ok = _single_field_response(
        source_id="paper",
        value="245.17",
        raw_value="245.17",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "batch2!Measurements!B2=245.17",
            "attachment_id": "att_batch2",
            "attachment_sha256": xsha2,
            "sheet": "Measurements",
            "cell": "B2",
        },
    )
    checked_ok = check_response(resp_ok, task, package)
    assert checked_ok["citations"][0]["reading"] == "tabular-cell-located"
    assert checked_ok["citations"][0]["attachment_id"] == "att_batch2"
    assert checked_ok["citations"][0]["attachment_sha256"] == xsha2
    assert checked_ok["record_states"]["rec1"] == "source_located"

    # Without attachment disambiguation when two attachments share identical sheet+cell+value
    resp_ambig = _single_field_response(
        source_id="paper",
        value="245.17",
        raw_value="245.17",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "Measurements!B2=245.17",
        },
    )
    checked_ambig = check_response(resp_ambig, task, package)
    assert checked_ambig["citations"][0]["reading"] == "tabular-cell-unverified"
    assert checked_ambig["record_states"]["rec1"] == "review_required"

    # CSV/TSV helper check unused variable silence
    assert sha1 != sha2


def test_r1_t10_csv_tsv_xlsx_formulas_blanks_units_and_precision(
    tmp_path: Path,
) -> None:
    artifact = _make_parsed_article(tmp_path, "main", "Main", "245.17")
    xlsx_path = _make_formula_xlsx(tmp_path / "formulas.xlsx")
    tsv_path = tmp_path / "spectra.tsv"
    tsv_path.write_text("sample\tpotential\nIrO2\t1.48 V\n", encoding="utf-8")
    csv_path = tmp_path / "prec.csv"
    csv_path.write_text("a,b\nx,0.000\n,\n", encoding="utf-8")

    xlsx_sha = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    tsv_sha = hashlib.sha256(tsv_path.read_bytes()).hexdigest()
    csv_sha = hashlib.sha256(csv_path.read_bytes()).hexdigest()

    doc = {
        "id": "paper",
        "artifact": str(artifact),
        "tabular_sources": [
            {
                "attachment_id": "att_xlsx",
                "attachment_filename": "formulas.xlsx",
                "attachment_sha256": xlsx_sha,
                "path": str(xlsx_path),
            },
            {
                "attachment_id": "att_tsv",
                "attachment_filename": "spectra.tsv",
                "attachment_sha256": tsv_sha,
                "path": str(tsv_path),
            },
            {
                "attachment_id": "att_csv",
                "attachment_filename": "prec.csv",
                "attachment_sha256": csv_sha,
                "path": str(csv_path),
            },
        ],
    }
    task = _single_field_task(doc)
    source = load_source(task["documents"][0], tmp_path, "parsed")
    package, _ = build_package(task, [source])

    # 1. XLSX formula with cached value -> located, retains formula & cached_value
    r_cached = _single_field_response(
        source_id="paper",
        value="42.5",
        raw_value="42.5",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "formulas!Measurements!C3=42.5 [formula=A3+B3]",
        },
    )
    c_cached = check_response(r_cached, task, package)
    assert c_cached["citations"][0]["reading"] == "tabular-cell-located"
    assert c_cached["citations"][0]["formula"] == "A3+B3"
    assert c_cached["citations"][0]["cached_value"] == "42.5"
    assert c_cached["citations"][0]["cache_state"] == "cached"
    assert c_cached["citations"][0]["support"] == "not-verified"
    assert c_cached["record_states"]["rec1"] == "source_located"

    # 2. XLSX formula WITHOUT cached value -> tabular-cell-unverified + review_required
    r_missing_cache = _single_field_response(
        source_id="paper",
        value="unverified",
        raw_value="SUM(A1:A2)",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "formulas!Measurements!C4=[formula=SUM(A1:A2); cache=missing]",
        },
    )
    c_missing = check_response(r_missing_cache, task, package)
    assert c_missing["citations"][0]["reading"] == "tabular-cell-unverified"
    assert c_missing["citations"][0]["formula"] == "SUM(A1:A2)"
    assert c_missing["citations"][0]["cached_value"] is None
    assert c_missing["citations"][0]["cache_state"] == "missing"
    assert c_missing["record_states"]["rec1"] == "review_required"

    # 3. Blank cell (D4 styled empty in XLSX, A3 empty in CSV) -> tabular-cell-unverified
    for quote in (
        "formulas!Measurements!D4=0",
        "prec!prec!A3=blank",
        "formulas!Measurements!Z99=1",
    ):
        r_blank = _single_field_response(
            source_id="paper",
            value="0",
            raw_value="0",
            citation={
                "source_id": "paper",
                "page": 1,
                "block_id": None,
                "quote": quote,
            },
        )
        c_blank = check_response(r_blank, task, package)
        assert c_blank["citations"][0]["reading"] == "tabular-cell-unverified"
        assert c_blank["record_states"]["rec1"] == "review_required"

    # 4. Unit string + superscript preservation (never NFKC-collapsed!)
    r_unit_ok = _single_field_response(
        source_id="paper",
        value="α µM 10⁻³",
        raw_value=" α µM 10⁻³ ",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "formulas!Measurements!A2= α µM 10⁻³ ",
        },
    )
    assert (
        check_response(r_unit_ok, task, package)["citations"][0]["reading"]
        == "tabular-cell-located"
    )

    r_unit_nfkc_corrupt = _single_field_response(
        source_id="paper",
        value="α µM 10-3",
        raw_value="α µM 10-3",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "formulas!Measurements!A2=α µM 10-3",
        },
    )
    c_nfkc = check_response(r_unit_nfkc_corrupt, task, package)
    assert c_nfkc["citations"][0]["reading"] == "tabular-cell-mismatch"
    assert c_nfkc["record_states"]["rec1"] == "review_required"

    # 5. Trailing zeros ("0.000" != "0") and TSV literal ("1.48 V")
    r_prec_bad = _single_field_response(
        source_id="paper",
        value="0",
        raw_value="0",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "prec!prec!B2=0",
        },
    )
    assert (
        check_response(r_prec_bad, task, package)["citations"][0]["reading"]
        == "tabular-cell-mismatch"
    )

    r_tsv_ok = _single_field_response(
        source_id="paper",
        value="1.48 V",
        raw_value="1.48 V",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "spectra!spectra!B2=1.48 V",
        },
    )
    c_tsv = check_response(r_tsv_ok, task, package)
    assert c_tsv["citations"][0]["reading"] == "tabular-cell-located"
    assert c_tsv["citations"][0]["attachment_id"] == "att_tsv"
    assert c_tsv["citations"][0]["literal_value"] == "1.48 V"


def test_r1_t10_oversized_table_notice_and_unselected_sheet_notices(
    tmp_path: Path,
) -> None:
    artifact = _make_parsed_article(tmp_path, "main", "Main", "Overview.")
    big_csv = tmp_path / "oversized.csv"
    big_csv.write_bytes(make_oversized_csv_bytes("AN_OVERSIZED_TOKEN", rows=2501))
    big_sha = hashlib.sha256(big_csv.read_bytes()).hexdigest()

    with pytest.raises(NativeTableLimitError) as exc_info:
        read_native_delimited(big_csv)
    notice = make_table_notice(
        paper_id="paper",
        source_id="paper",
        attachment_id="att_big",
        filename="oversized.csv",
        attachment_sha256=big_sha,
        reason=exc_info.value.reason or "max_cells_exceeded",
        available_sheets=exc_info.value.available_sheets,
        detail=str(exc_info.value),
        max_cells=10_000,
    )

    # Also test partial XLSX (selected Measurements, unselected LargeSheet)
    xlsx_path = _make_formula_xlsx(tmp_path / "partial.xlsx")
    xlsx_sha = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    partial_view = read_native_xlsx(xlsx_path, sheets=["Measurements"])

    doc = {
        "id": "paper",
        "artifact": str(artifact),
        "tabular_sources": [
            {
                "attachment_id": "att_partial",
                "attachment_filename": "partial.xlsx",
                "attachment_sha256": xlsx_sha,
                "path": str(xlsx_path),
                "sheets": [
                    {
                        "sheet": s["sheet"],
                        "state": s["state"],
                        "dimension": s["dimension"],
                        "populated_cells": s["populated_cells"],
                        "cells": [
                            c
                            for c in build_tabular_cell_index(partial_view).values()
                            if c["sheet"] == s["sheet"]
                        ],
                    }
                    for s in partial_view["sheets"]
                ],
                "unselected_sheets": partial_view["unselected_sheets"],
            }
        ],
        "table_notices": [notice],
    }
    task = _single_field_task(doc)
    source = load_source(task["documents"][0], tmp_path, "parsed")
    package, _ = build_package(task, [source])
    assert package["documents"][0]["table_notices"] == [notice]
    assert (
        model_material(package)["documents"][0]["table_notices"][0]["reason"]
        == "max_cells_exceeded"
    )

    # Citing oversized sheet attaches table_notice and flags review_required
    r_big = _single_field_response(
        source_id="paper",
        value="999.9",
        raw_value="999.9",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "oversized!oversized!C2502=999.9",
        },
    )
    c_big = check_response(r_big, task, package)
    assert c_big["citations"][0]["reading"] == "tabular-cell-unverified"
    assert c_big["citations"][0]["table_notice"]["reason"] == "max_cells_exceeded"
    assert c_big["record_states"]["rec1"] == "review_required"

    # Citing unselected sheet in partial.xlsx also fails closed
    r_unselected = _single_field_response(
        source_id="paper",
        value="99",
        raw_value="99",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "partial!LargeSheet!A2=99",
        },
    )
    c_unsel = check_response(r_unselected, task, package)
    assert c_unsel["citations"][0]["reading"] == "tabular-cell-unverified"
    assert c_unsel["record_states"]["rec1"] == "review_required"


def test_r1_t10_tampered_and_missing_attachment_sha256_mismatch(tmp_path: Path) -> None:
    fx = build_r1_paper_pair(tmp_path / "fx", include_excluded=False)
    paper_a = fx["paper_a"]["row"]
    att_a = fx["paper_a"]["attachments"]["xlsx"]
    ts_a, note_a = _tabular_source_descriptor(
        att_a, paper_id=paper_a["id"], source_id="paper_a"
    )
    parsed = tmp_path / "paper_a.parsed.json"
    parse_document(
        Path(paper_a["pdf_path"]),
        sidecar_path=Path(paper_a["sidecar_path"]),
        output_path=parsed,
    )
    task = _single_field_task(
        {
            "id": "paper_a",
            "artifact": str(parsed),
            "notes": [note_a],
            "tabular_sources": [ts_a],
        }
    )
    source = load_source(task["documents"][0], tmp_path, "parsed")
    package, _ = build_package(task, [source])

    # Citation SHA-256 mismatch
    r_bad_sha = _single_field_response(
        source_id="paper_a",
        value="245.17",
        raw_value="245.17",
        citation={
            "source_id": "paper_a",
            "page": 1,
            "block_id": None,
            "quote": "Measurements!B2=245.17",
            "attachment_id": att_a["id"],
            "attachment_sha256": "0" * 64,
            "sheet": "Measurements",
            "cell": "B2",
        },
    )
    c_bad_sha = check_response(r_bad_sha, task, package)
    assert c_bad_sha["citations"][0]["reading"] == "tabular-cell-mismatch"
    assert c_bad_sha["record_states"]["rec1"] == "review_required"

    # Missing attachment ID
    r_missing_att = _single_field_response(
        source_id="paper_a",
        value="245.17",
        raw_value="245.17",
        citation={
            "source_id": "paper_a",
            "page": 1,
            "block_id": None,
            "quote": "Measurements!B2=245.17",
            "attachment_id": "att_nonexistent",
            "sheet": "Measurements",
            "cell": "B2",
        },
    )
    c_missing_att = check_response(r_missing_att, task, package)
    assert c_missing_att["citations"][0]["reading"] == "tabular-cell-unverified"
    assert c_missing_att["record_states"]["rec1"] == "review_required"

    # Valid result built before tampering
    r_valid = _single_field_response(
        source_id="paper_a",
        value="245.17",
        raw_value="245.17",
        citation={
            "source_id": "paper_a",
            "page": 1,
            "block_id": None,
            "quote": "Measurements!B2=245.17",
        },
    )
    result = make_result(task, package, {"provider": "offline"}, r_valid)
    verify_result(result)
    assert verify_tabular_sources_on_disk(result)["ok"] is True

    # Tamper attachment file on disk after result creation
    Path(att_a["path"]).write_bytes(b"TAMPERED_BYTES")
    # Sealed historical JSON verification remains valid (offline compatible)
    verify_result(result)
    # Live disk verification & check_response(verify_disk=True) catch the tampering
    disk_report = verify_tabular_sources_on_disk(result)
    assert disk_report["ok"] is False
    assert disk_report["state"] == "review_required"
    assert disk_report["attachments"][0]["status"] == "sha256_mismatch"

    checked_disk = check_response(r_valid, task, package, verify_disk=True)
    assert checked_disk["citations"][0]["reading"] == "tabular-cell-mismatch"
    assert checked_disk["record_states"]["rec1"] == "review_required"

    with pytest.raises(ProcessingError, match="tabular_source_verification_failed"):
        verify_result(result, verify_disk=True)
    # And load_source refuses tampered attachment on disk
    with pytest.raises(ProcessingError, match="source_changed"):
        load_source(task["documents"][0], tmp_path, "parsed")

    # Missing file on disk
    Path(att_a["path"]).unlink()
    disk_missing = verify_tabular_sources_on_disk(result)
    assert disk_missing["ok"] is False
    assert disk_missing["attachments"][0]["status"] == "missing"
    checked_missing = check_response(r_valid, task, package, verify_disk=True)
    assert checked_missing["citations"][0]["reading"] == "tabular-cell-unverified"
    assert checked_missing["record_states"]["rec1"] == "review_required"


def test_r1_t10_item01_scope_guard_legacy_v1_readback_and_export(
    tmp_path: Path,
) -> None:
    # 1. Item 01 scope guard rejects tabular_sources when include_si=False
    artifact = _make_parsed_article(tmp_path, "main", "Main", "245.17")
    csv_path = tmp_path / "m.csv"
    csv_path.write_text("a,b\nalpha,245.17\n", encoding="utf-8")
    csv_sha = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    doc = {
        "id": "paper",
        "artifact": str(artifact),
        "tabular_sources": [
            {
                "attachment_id": "att_m",
                "attachment_filename": "m.csv",
                "attachment_sha256": csv_sha,
                "path": str(csv_path),
            }
        ],
    }
    task = _single_field_task(doc)
    assert task_has_si(task) is True
    source = load_source(task["documents"][0], tmp_path, "parsed")
    with pytest.raises(ProcessingError, match="scope_si_excluded_mismatch"):
        verify_task_material_boundary(task, [source], include_si=False)

    # 2. _resolve_same_source_locations must never rewrite tabular citation to PDF block
    #    even when PDF block text contains "245.17"!
    package, _ = build_package(task, [source])
    resp_tab = _single_field_response(
        source_id="paper",
        value="245.17",
        raw_value="245.17",
        citation={
            "source_id": "paper",
            "page": 1,
            "block_id": None,
            "quote": "245.17",
            "attachment_id": "att_m",
            "sheet": "m",
            "cell": "B2",
        },
    )
    adjusted, changes = resolve_citation_source_ids(resp_tab, package, version=2)
    assert changes == []
    assert adjusted == resp_tab

    # 3. Export MD / CSV / JSONL includes tabular provenance & scientific_support=not-verified
    resp_tab["claims"] = [
        {
            "text": "Measured 245.17 in m!B2",
            "nature": "reported",
            "citations": [
                deepcopy(resp_tab["records"][0]["fields"]["metric"]["citations"][0])
            ],
        }
    ]
    result = make_result(task, package, {"provider": "offline"}, resp_tab)
    out_dir = tmp_path / "export"
    outputs = export_results([result], task, out_dir)
    assert set(outputs) == {
        "report.md",
        "table.csv",
        "records.jsonl",
        "claims.jsonl",
        "claims.csv",
    }

    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "paper SI m.csv" in md
    assert "m!B2" in md
    assert csv_sha in md
    assert "tabular-cell-located" in md
    assert "scientific_support=not-verified" in md

    with (out_dir / "table.csv").open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames is not None
        assert "sources" in reader.fieldnames
        rows = list(reader)
    exported_cits = json.loads(rows[0]["sources"])
    assert exported_cits[0]["attachment_id"] == "att_m"
    assert exported_cits[0]["attachment_sha256"] == csv_sha
    assert exported_cits[0]["sheet"] == "m"
    assert exported_cits[0]["cell"] == "B2"
    assert exported_cits[0]["literal_value"] == "245.17"
    assert exported_cits[0]["reading"] == "tabular-cell-located"
    assert exported_cits[0]["scientific_support"] == "not-verified"

    rec_jsonl = json.loads(
        (out_dir / "records.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert rec_jsonl["scientific_support"] == "not-verified"
    assert rec_jsonl["citation_provenance"][0]["attachment_sha256"] == csv_sha
    assert rec_jsonl["citation_provenance"][0]["cell_ref"] == "m!B2"

    # 4. Human revision confirms record without mutating parent result
    revised = revise_result(
        result,
        {
            "record_id": "rec1",
            "replacement": deepcopy(result["response"]["records"][0]),
            "author": "reviewer",
            "authority": "human",
            "at": "2026-12-13T10:00:00Z",
            "reason": "Checked m.csv B2",
            "confirm": True,
        },
    )
    verify_result(revised)
    assert revised["validation"]["record_states"]["rec1"] == "human_confirmed"
    assert result["validation"]["record_states"]["rec1"] == "source_located"

    # 5. Legacy v0.8 extraction_result_v1.json remains readable & verifiable without disk mutation
    v08_fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "schemas_v08"
        / "extraction_result_v1.json"
    )
    raw_bytes = v08_fixture.read_bytes()
    v08 = json.loads(raw_bytes.decode("utf-8"))
    verify_result(v08)
    v08_out = tmp_path / "v08_export"
    export_results([v08], v08["task"], v08_out)
    assert (v08_out / "report.md").is_file()
    assert v08_fixture.read_bytes() == raw_bytes

    # 6. parse_tabular_evidence_note round-trip check
    note = format_native_table_evidence(read_native_delimited(csv_path))
    parsed_note = parse_tabular_evidence_note(note)
    assert parsed_note is not None
    assert parsed_note["attachment_sha256"] == csv_sha
    assert parsed_note["cell_index"]["m!B2"]["literal_value"] == "245.17"


def test_r1_t10_pre_s2_3a4e79e_tabular_result_verifies_exports_and_revises_without_mutation(
    tmp_path: Path,
) -> None:
    """Historical 3a4e79e tabular-SI extraction-result/v1 (page-unverified, no source_kind) must verify & export."""
    from aletheia_nexus.processing.results import RESULT_SCHEMA, seal_result

    artifact = _make_parsed_article(tmp_path, "main", "Main", "Overview paragraph.")
    csv_path = tmp_path / "legacy_si.csv"
    csv_path.write_text("sample,overpotential_mv\nAlpha,245.17\n", encoding="utf-8")
    csv_sha = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    note = format_native_table_evidence(read_native_delimited(csv_path))

    task = _single_field_task(
        {"id": "paper", "artifact": str(artifact), "notes": [note]},
        task_id="legacy_3a4e79e_tab",
    )
    source = load_source(task["documents"][0], tmp_path, "parsed")
    package, _ = build_package(task, [source])
    # Simulate exact 3a4e79e package (notes only, no pre-computed tabular_sources)
    package["documents"][0].pop("tabular_sources", None)
    doc = package["documents"][0]

    citation = {
        "source_id": "paper",
        "block_id": None,
        "page": 1,
        "quote": "legacy_si!B2=245.17",
    }
    response = _single_field_response(
        source_id="paper",
        value="245.17",
        raw_value="245.17",
        citation=citation,
    )
    response["claims"] = [
        {
            "text": "Overpotential is 245.17 mV.",
            "nature": "reported",
            "citations": [deepcopy(citation)],
        }
    ]

    # Exact 3a4e79e validation payload (no source_kind/locator_kind, reading="page-unverified")
    legacy_cit = {
        **citation,
        "source_artifact_id": doc["source"]["artifact_id"],
        "parsed_artifact_id": doc["parsed_artifact_id"],
        "pdf_sha256": doc["source"]["pdf_sha256"],
        "bbox": None,
        "reading": "page-unverified",
        "support": "not-verified",
    }
    legacy_result = seal_result(
        {
            "schema": RESULT_SCHEMA,
            "task": deepcopy(task),
            "package": deepcopy(package),
            "provider": {"provider": "mock"},
            "response": deepcopy(response),
            "comparison": False,
            "history": [],
            "validation": {
                "record_states": {"rec1": "review_required"},
                "citations": [deepcopy(legacy_cit), deepcopy(legacy_cit)],
                "claim_states": {"0": "review_required"},
                "scientific_support": "not-verified",
                "absence_scope": "supplied_material_only",
            },
        }
    )

    legacy_file = tmp_path / "legacy_3a4e79e.result.json"
    legacy_bytes = json.dumps(legacy_result, ensure_ascii=False, indent=2).encode(
        "utf-8"
    )
    legacy_file.write_bytes(legacy_bytes)

    loaded = json.loads(legacy_file.read_text(encoding="utf-8"))
    verify_result(loaded)

    out_dir = tmp_path / "legacy_export"
    outputs = export_results([loaded], loaded["task"], out_dir)
    assert "report.md" in outputs
    assert (out_dir / "records.jsonl").is_file()
    assert legacy_file.read_bytes() == legacy_bytes

    # Revising creates a new child without touching the legacy parent bytes
    revised = revise_result(
        loaded,
        {
            "record_id": "rec1",
            "replacement": deepcopy(loaded["response"]["records"][0]),
            "author": "human reviewer",
            "authority": "human",
            "at": "2026-12-13T11:00:00Z",
            "reason": "Verified against legacy_si.csv",
            "confirm": True,
        },
    )
    verify_result(revised)
    assert revised["validation"]["record_states"]["rec1"] == "human_confirmed"
    assert legacy_file.read_bytes() == legacy_bytes

    # Fail closed if someone forges human_confirmed without history
    forged = deepcopy(loaded)
    forged["validation"]["record_states"]["rec1"] = "human_confirmed"
    seal_result(forged)
    with pytest.raises(ValueError, match="result validation mismatch"):
        verify_result(forged)

    # Fail closed if a new T10 citation with source_kind is tampered
    modern = make_result(task, package, {"provider": "mock"}, response)
    modern_tampered = deepcopy(modern)
    modern_tampered["validation"]["citations"][0]["literal_value"] = "999.99"
    seal_result(modern_tampered)
    with pytest.raises(ValueError, match="result validation mismatch"):
        verify_result(modern_tampered)

    # Unused variable silence
    assert csv_sha
