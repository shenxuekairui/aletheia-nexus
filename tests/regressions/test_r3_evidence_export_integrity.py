"""Comprehensive R3 regressions for P1 Evidence Export Integrity (WO-10 / WO-12 / WO-13)."""

from __future__ import annotations

import hashlib
import io
import json
import os
from copy import deepcopy
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from an_testkit.library import make_attachment, make_verified_paper
from an_testkit.r1_fixtures import make_oversized_csv_bytes, make_r1_xlsx_bytes
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.content.evidence import (
    compute_evidence_artifact_id,
    evidence_markdown,
    read_evidence_pack,
    verify_evidence_pack,
)
from aletheia_nexus.processing.native_table import NativeTableLimitError
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.messages import error_record
from aletheia_nexus.workbench.research import WorkbenchResearch
from aletheia_nexus.workbench.web.presenters.search_presenter import SearchPresenter

_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _independent_evidence_id(pack: dict) -> str:
    payload = {k: v for k, v in pack.items() if k != "artifact_id"}
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return "an:evidence:sha256:" + hashlib.sha256(encoded).hexdigest()


def _make_rich_xlsx_bytes(sheet_name: str = "Measurements") -> bytes:
    """Build a valid OOXML workbook with leading zeros, units, blank cell, cached & uncached formulas."""
    sheet_xml = (
        f'<worksheet xmlns="{_XLSX_MAIN_NS}"><dimension ref="A1:F3"/><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>Code</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Overpotential</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>Note</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>FormulaCached</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>FormulaUncached</t></is></c>'
        '<c r="F1" t="inlineStr"><is><t>Catalyst</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>0042</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>245.17 mV</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t></t></is></c>'
        '<c r="D2"><f>SUM(G2:H2)</f><v>137.62</v></c>'
        '<c r="E2"><f>D2*2</f></c>'
        '<c r="F2" t="inlineStr"><is><t>CoFeOOH_alpha</t></is></c>'
        "</row>"
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t>0099</t></is></c>'
        '<c r="B3" t="inlineStr"><is><t>389.50 mV</t></is></c>'
        '<c r="C3" t="inlineStr"><is><t>control</t></is></c>'
        '<c r="D3"><f>SUM(G3:H3)</f><v>931.75</v></c>'
        '<c r="E3"><f>D3*2</f></c>'
        '<c r="F3" t="inlineStr"><is><t>NiFeOOH_beta</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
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
            f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="s1"/></sheets>'
            "</workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_XLSX_PKG_NS}">'
            f'<Relationship Id="s1" Type="{_XLSX_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": sheet_xml,
    }
    buf = io.BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body.encode("utf-8"))
    return buf.getvalue()


@pytest.mark.parametrize(
    "sample_key,real_val,tampered_val,other_row_key,other_row_val",
    [
        ("IrO2red", "137.62", "802.04", "RuO2blue", "931.75"),
        ("CoFeOOH", "00412.50 mV", "991.88 mV", "NiMoN", "00615.20 mV"),
    ],
)
def test_r3_evidence_export_integrity_all_adversarial_and_stale_cases(
    tmp_path: Path,
    sample_key: str,
    real_val: str,
    tampered_val: str,
    other_row_key: str,
    other_row_val: str,
) -> None:
    """Baseline IrO2red + unseen holdout CoFeOOH: valid exports; all tampering/missing/stale cases fail closed."""
    lib = LibraryService(tmp_path / "lib")
    paper_a = make_verified_paper(
        lib, doi="10.1000/r3.alpha", title="New Measurement Alpha"
    )
    paper_b = make_verified_paper(
        lib, doi="10.1000/r3.beta", title="New Measurement Beta"
    )
    csv_bytes = (
        f"sample,reading\n{sample_key},{real_val}\n{other_row_key},{other_row_val}\n"
    ).encode("utf-8")
    att = make_attachment(
        paper_a,
        suffix=".csv",
        filename="metrics.csv",
        content=csv_bytes,
        library=lib,
    )
    data_path = Path(att["path"])
    receipt_path = Path(att["source"])
    pdf_path = Path(paper_a["pdf_path"])
    sidecar_path = Path(paper_a["sidecar_path"])

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        ws.parse([paper_a["id"], paper_b["id"]], include_si=False)
        hit = ws.search(sample_key, [paper_a["id"]], include_si=True)["hits"][0]
        assert real_val in hit["text"]

        # 1. Valid export succeeds with verified provenance and independent artifact_id
        exported = ws.export_evidence([hit])
        out_dir = Path(exported["directory"])
        pack = read_evidence_pack(out_dir / "evidence.json")
        md = (out_dir / "evidence.md").read_text(encoding="utf-8")
        assert pack["artifact_id"] == _independent_evidence_id(pack)
        assert pack["artifact_id"] == compute_evidence_artifact_id(pack)
        assert exported["artifact_id"] == pack["artifact_id"]
        entry = pack["tabular_evidence"][0]
        assert entry["paper_id"] == paper_a["id"]
        assert entry["row"] == 2
        assert real_val in entry["text"]
        assert tampered_val not in md
        assert entry["parent_pdf_sha256"] == paper_a["pdf_sha256"]
        assert (
            entry["parent_sidecar_sha256"]
            == hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
        )
        assert entry["role"] == "SUPPLEMENT"
        assert len(entry["cells"]) == 2

        exports_root = ws.workspace / "exports"
        before_dirs = sorted(p.name for p in exports_root.iterdir())

        # 2. Tampered cached text -> rejected
        h_text = deepcopy(hit)
        h_text["text"] = h_text["text"].replace(real_val, tampered_val)
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([h_text])

        # 3. Tampered hit["cells"] literal without touching hit["text"] -> rejected
        h_cells = deepcopy(hit)
        h_cells["cells"][0]["literal"] = tampered_val
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([h_cells])

        # 4. Wrong paper_id (tab only AND both hit+tab) -> rejected
        h_paper_tab = deepcopy(hit)
        h_paper_tab["tabular_si"]["paper_id"] = paper_b["id"]
        with pytest.raises(ProcessingError, match="evidence_parent_binding_mismatch"):
            ws.export_evidence([h_paper_tab])

        h_paper_both = deepcopy(hit)
        h_paper_both["paper_id"] = paper_b["id"]
        h_paper_both["tabular_si"]["paper_id"] = paper_b["id"]
        with pytest.raises(ProcessingError, match="evidence_parent_binding_mismatch"):
            ws.export_evidence([h_paper_both])

        # 5. Row & coordinate mismatch (partial AND full row-3 spoofing against row-2 text) -> rejected
        h_coord = deepcopy(hit)
        h_coord["tabular_si"]["row"] = 3
        h_coord["tabular_si"]["coordinates"] = ["A3", "B3"]
        with pytest.raises(
            ProcessingError, match="evidence_tabular_coordinate_mismatch"
        ):
            ws.export_evidence([h_coord])

        h_coord_full = deepcopy(hit)
        sheet_name = h_coord_full["sheet"]
        h_coord_full["row"] = 3
        h_coord_full["tabular_si"]["row"] = 3
        h_coord_full["unit_id"] = f"{sheet_name}:row:3"
        h_coord_full["coordinate"] = f"{sheet_name}!A3"
        h_coord_full["tabular_si"]["coordinate"] = f"{sheet_name}!A3"
        h_coord_full["coordinates"] = [f"{sheet_name}!A3", f"{sheet_name}!B3"]
        h_coord_full["tabular_si"]["coordinates"] = [
            f"{sheet_name}!A3",
            f"{sheet_name}!B3",
        ]
        with pytest.raises(
            ProcessingError, match="evidence_tabular_coordinate_mismatch"
        ):
            ws.export_evidence([h_coord_full])

        # 6. Disk byte modifications: table, receipt, parent PDF, main sidecar (including trailing whitespace & same-size/same-mtime)
        for label, target in [
            ("table", data_path),
            ("receipt", receipt_path),
            ("pdf", pdf_path),
            ("main_sidecar", sidecar_path),
        ]:
            orig = target.read_bytes()
            try:
                target.write_bytes(orig + b" ")
                with pytest.raises(ProcessingError) as exc_info:
                    ws.export_evidence([hit])
                assert error_record(exc_info.value)["known"], label
            finally:
                target.write_bytes(orig)

        # Same-size, same-mtime modification of main sidecar still fails closed (cannot trust stat cache!)
        side_orig = sidecar_path.read_bytes()
        side_stat = sidecar_path.stat()
        assert b"testkit_fixture" in side_orig
        try:
            sidecar_path.write_bytes(
                side_orig.replace(b"testkit_fixture", b"tampered_record", 1)
            )
            os.utime(sidecar_path, ns=(side_stat.st_atime_ns, side_stat.st_mtime_ns))
            with pytest.raises(ProcessingError):
                ws.export_evidence([hit])
        finally:
            sidecar_path.write_bytes(side_orig)
            os.utime(sidecar_path, ns=(side_stat.st_atime_ns, side_stat.st_mtime_ns))

        # 7. Disk removals: main sidecar, parent PDF, receipt, table
        for label, target in [
            ("main_sidecar", sidecar_path),
            ("pdf", pdf_path),
            ("receipt", receipt_path),
            ("table", data_path),
        ]:
            held = target.with_suffix(target.suffix + ".held")
            target.rename(held)
            try:
                with pytest.raises(ProcessingError) as exc_info:
                    ws.export_evidence([hit])
                assert error_record(exc_info.value)["known"], label
            finally:
                held.rename(target)

        # Zero partial exports written during any blocked attempt!
        assert sorted(p.name for p in exports_root.iterdir()) == before_dirs
    finally:
        ws.close()


def test_r3_legitimate_library_rename_and_move_relocates_stale_hits(
    tmp_path: Path,
) -> None:
    """Stale-path search hits captured before LibraryService rename/move still export via stable identity."""
    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib, doi="10.1000/r3.relocate", title="Relocatable Catalyst Paper"
    )
    att_csv = make_attachment(
        paper,
        suffix=".csv",
        filename="metrics.csv",
        content=b"sample,overpotential\nRelocCSV,00218.5 mV\n",
        library=lib,
    )
    att_tsv = make_attachment(
        paper,
        suffix=".tsv",
        filename="metrics.tsv",
        content=b"sample\toverpotential\nRelocTSV\t00319.4 mV\n",
        library=lib,
        role="SOURCE_DATA",
    )
    att_xlsx = make_attachment(
        paper,
        suffix=".xlsx",
        filename="workbook.xlsx",
        content=_make_rich_xlsx_bytes("Measurements"),
        library=lib,
    )
    old_csv_path = Path(att_csv["path"])
    old_tsv_path = Path(att_tsv["path"])
    old_xlsx_path = Path(att_xlsx["path"])

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        ws.parse([paper["id"]], include_si=False)
        pdf_hit = [
            h
            for h in ws.search("Relocatable", [paper["id"]], include_si=True)["hits"]
            if not h.get("tabular_si")
        ][0]
        csv_hit = ws.search("RelocCSV", [paper["id"]], include_si=True)["hits"][0]
        tsv_hit = ws.search("RelocTSV", [paper["id"]], include_si=True)["hits"][0]
        xlsx_hit = ws.search("CoFeOOH_alpha", [paper["id"]], include_si=True)["hits"][0]

        # Legitimately rename and move paper + attachments into a subfolder via LibraryService
        preview = lib.preview_rename(
            [paper["id"]], "Moved_Catalyst", folder="electrochem"
        )
        op = lib.execute_rename(preview)
        assert op["status"] == "COMPLETED"
        assert not old_csv_path.exists()
        assert not old_tsv_path.exists()
        assert not old_xlsx_path.exists()

        # Exporting the PRE-RENAME hits (stale paths) succeeds via stable identity relocation!
        exported = ws.export_evidence([pdf_hit, csv_hit, tsv_hit, xlsx_hit])
        pack = read_evidence_pack(Path(exported["directory"]) / "evidence.json")
        md = (Path(exported["directory"]) / "evidence.md").read_text(encoding="utf-8")
        assert pack["artifact_id"] == _independent_evidence_id(pack)
        assert len(pack["included"]) == 1
        assert len(pack["tabular_evidence"]) == 3

        by_att = {e["attachment_id"]: e for e in pack["tabular_evidence"]}
        assert by_att[att_csv["id"]]["filename"].startswith("Moved_Catalyst__")
        assert "00218.5 mV" in by_att[att_csv["id"]]["text"]
        assert by_att[att_tsv["id"]]["role"] == "SOURCE_DATA"
        assert "00319.4 mV" in by_att[att_tsv["id"]]["text"]
        assert by_att[att_xlsx["id"]]["sheet"] == "Measurements"
        assert "0042" in by_att[att_xlsx["id"]]["text"]
        assert "245.17 mV" in by_att[att_xlsx["id"]]["text"]
        assert "[formula=SUM(G2:H2)]" in by_att[att_xlsx["id"]]["text"]
        assert "[formula=D2*2; cache=missing]" in by_att[att_xlsx["id"]]["text"]
        assert "Moved_Catalyst__" in md

        # Tampered pre-rename hit is STILL rejected even after legitimate move!
        tampered_pre = deepcopy(csv_hit)
        tampered_pre["text"] = tampered_pre["text"].replace("00218.5 mV", "999.9 mV")
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([tampered_pre])
    finally:
        ws.close()


def test_r3_csv_tsv_xlsx_fidelity_disambiguation_and_oversize_limits(
    tmp_path: Path,
) -> None:
    """Verify leading zeros, units, blank cells, formulas, same sheet/coord/bytes disambiguation, and oversize rejection."""
    lib = LibraryService(tmp_path / "lib")
    paper_a = make_verified_paper(
        lib, doi="10.1000/r3.fid.a", title="Fidelity Paper Alpha"
    )
    paper_b = make_verified_paper(
        lib, doi="10.1000/r3.fid.b", title="Fidelity Paper Beta"
    )

    # Rich XLSX with leading zeros, units, blank cell, cached + uncached formulas
    xlsx_rich = _make_rich_xlsx_bytes("Measurements")
    att_a_rich = make_attachment(
        paper_a,
        suffix=".xlsx",
        filename="rich_a.xlsx",
        content=xlsx_rich,
        library=lib,
    )
    # Second XLSX on SAME paper with SAME sheet name "Measurements" & SAME coordinate A2/B2
    xlsx_a2 = make_r1_xlsx_bytes(
        [
            (
                "Measurements",
                [
                    ["Code", "Overpotential"],
                    ["0042", "512.88 mV"],
                ],
            )
        ]
    )
    att_a_second = make_attachment(
        paper_a,
        suffix=".xlsx",
        filename="second_a.xlsx",
        content=xlsx_a2,
        library=lib,
    )
    # Identical bytes bound to Paper B (same-byte file, different parent!)
    att_b_same_bytes = make_attachment(
        paper_b,
        suffix=".xlsx",
        filename="same_bytes_b.xlsx",
        content=xlsx_rich,
        library=lib,
    )
    # TSV with blank middle column + leading zeros + units
    att_a_tsv = make_attachment(
        paper_a,
        suffix=".tsv",
        filename="blanks.tsv",
        content=b"id\tval\tnote\tstatus\n0007\t245.17 mV\t\tactive\n",
        library=lib,
    )
    # Oversized CSV (> 10,000 cells) on Paper A
    oversized_bytes = make_oversized_csv_bytes("OVERSIZED_TAIL_TOKEN")
    att_a_oversized = make_attachment(
        paper_a,
        suffix=".csv",
        filename="huge.csv",
        content=oversized_bytes,
        library=lib,
    )

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        ws.parse([paper_a["id"], paper_b["id"]], include_si=False)

        # Oversized CSV produces table_notice without silent truncation
        rep_a = ws.search("0042", [paper_a["id"]], include_si=True)
        notices = rep_a.get("table_notices") or []
        assert any(
            n.get("attachment_id") == att_a_oversized["id"]
            and n.get("reason") == "max_cells_exceeded"
            and n.get("available_sheets")
            for n in notices
        )
        assert (
            ws.search("OVERSIZED_TAIL_TOKEN", [paper_a["id"]], include_si=True)["hits"]
            == []
        )

        # Two attachments on Paper A share sheet="Measurements" and coordinate="Measurements!A2"
        hits_a_0042 = [h for h in rep_a["hits"] if h.get("tabular_si")]
        assert len(hits_a_0042) == 2
        assert {h["tabular_si"]["attachment_id"] for h in hits_a_0042} == {
            att_a_rich["id"],
            att_a_second["id"],
        }
        assert len({h["id"] for h in hits_a_0042}) == 2

        # Export both attachments on Paper A + TSV blank-cell hit together
        tsv_hit = ws.search("0007", [paper_a["id"]], include_si=True)["hits"][0]
        exp_a = ws.export_evidence([*hits_a_0042, tsv_hit])
        pack_a = read_evidence_pack(Path(exp_a["directory"]) / "evidence.json")
        assert len(pack_a["tabular_evidence"]) == 3
        by_att = {e["attachment_id"]: e for e in pack_a["tabular_evidence"]}

        # Check rich XLSX cells: leading zero, unit, blank cell, cached vs uncached formula
        rich_cells = {c["cell"]: c for c in by_att[att_a_rich["id"]]["cells"]}
        assert rich_cells["A2"]["literal"] == "0042"
        assert rich_cells["B2"]["literal"] == "245.17 mV"
        assert rich_cells["C2"]["is_blank"] is True
        assert rich_cells["C2"]["literal"] == ""
        assert rich_cells["D2"]["formula"] == "SUM(G2:H2)"
        assert rich_cells["D2"]["cached_value"] == "137.62"
        assert rich_cells["D2"]["cache_state"] == "cached"
        assert rich_cells["E2"]["formula"] == "D2*2"
        assert rich_cells["E2"]["cached_value"] is None
        assert rich_cells["E2"]["cache_state"] == "missing"

        # Check TSV blank cell & leading zero preserved
        tsv_cells = {c["cell"]: c for c in by_att[att_a_tsv["id"]]["cells"]}
        assert tsv_cells["A2"]["literal"] == "0007"
        assert tsv_cells["B2"]["literal"] == "245.17 mV"
        assert tsv_cells["C2"]["is_blank"] is True
        assert tsv_cells["D2"]["literal"] == "active"

        # Same-byte XLSX bound to Paper B has distinct hit_id & artifact_id
        hit_a_rich = next(
            h
            for h in hits_a_0042
            if h["tabular_si"]["attachment_id"] == att_a_rich["id"]
        )
        hit_b_rich = [
            h
            for h in ws.search("0042", [paper_b["id"]], include_si=True)["hits"]
            if h.get("tabular_si")
        ][0]
        assert hit_b_rich["tabular_si"]["attachment_id"] == att_b_same_bytes["id"]
        assert hit_a_rich["tabular_si"]["sha256"] == hit_b_rich["tabular_si"]["sha256"]
        assert hit_a_rich["id"] != hit_b_rich["id"]

        pack_only_a = read_evidence_pack(
            Path(ws.export_evidence([hit_a_rich])["directory"]) / "evidence.json"
        )
        pack_only_b = read_evidence_pack(
            Path(ws.export_evidence([hit_b_rich])["directory"]) / "evidence.json"
        )
        assert pack_only_a["artifact_id"] != pack_only_b["artifact_id"]
        assert (
            pack_only_a["tabular_evidence"][0]["parent_pdf_sha256"]
            != pack_only_b["tabular_evidence"][0]["parent_pdf_sha256"]
        )

        # Cross-parent spoofing using identical-byte file MUST fail closed!
        spoof_a_as_b = deepcopy(hit_a_rich)
        spoof_a_as_b["paper_id"] = paper_b["id"]
        spoof_a_as_b["tabular_si"]["paper_id"] = paper_b["id"]
        spoof_a_as_b["tabular_si"].pop("parent_pdf_sha256", None)
        spoof_a_as_b["tabular_si"].pop("parent_sidecar_sha256", None)
        spoof_a_as_b["source"] = {}
        with pytest.raises(ProcessingError, match="evidence_parent_binding_mismatch"):
            ws.export_evidence([spoof_a_as_b])

        # Direct export against oversized attachment raises NativeTableLimitError (never truncates)
        oversized_sheet = Path(att_a_oversized["path"]).stem
        oversized_receipt_sha = hashlib.sha256(
            Path(att_a_oversized["source"]).read_bytes()
        ).hexdigest()
        forged_oversized_hit = {
            "id": "hit:oversized-probe",
            "paper_id": paper_a["id"],
            "kind": "tabular_row",
            "sheet": oversized_sheet,
            "row": 2,
            "coordinates": [f"{oversized_sheet}!A2"],
            "tabular_si": {
                "attachment_id": att_a_oversized["id"],
                "filename": Path(att_a_oversized["path"]).name,
                "role": "SUPPLEMENT",
                "path": att_a_oversized["path"],
                "receipt_path": att_a_oversized["source"],
                "sha256": att_a_oversized["sha256"],
                "receipt_sha256": oversized_receipt_sha,
                "paper_id": paper_a["id"],
                "sheet": oversized_sheet,
                "row": 2,
                "coordinates": [f"{oversized_sheet}!A2"],
            },
        }
        with pytest.raises(NativeTableLimitError) as limit_exc:
            ws.export_evidence([forged_oversized_hit])
        assert limit_exc.value.available_sheets == [oversized_sheet]
        rec = error_record(limit_exc.value)
        assert rec["known"] is True
        assert oversized_sheet in rec["message"]
    finally:
        ws.close()


def test_r3_mixed_batch_atomic_fail_closed_and_pdf_library_verification(
    tmp_path: Path,
) -> None:
    """In a mixed PDF + tabular batch, any single failure rejects the entire batch with zero disk output."""
    lib = LibraryService(tmp_path / "lib")
    paper_a = make_verified_paper(
        lib, doi="10.1000/r3.batch.a", title="Batch Electrocatalysis Alpha"
    )
    paper_b = make_verified_paper(
        lib, doi="10.1000/r3.batch.b", title="Batch Photocatalysis Beta"
    )
    make_attachment(
        paper_a,
        suffix=".csv",
        filename="batch_a.csv",
        content=b"sample,reading\nBatchAlpha,137.62\n",
        library=lib,
    )

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        ws.parse([paper_a["id"], paper_b["id"]], include_si=False)
        pdf_hit_b = [
            h
            for h in ws.search("Photocatalysis", [paper_b["id"]], include_si=True)[
                "hits"
            ]
            if not h.get("tabular_si")
        ][0]
        tab_hit_a = ws.search("BatchAlpha", [paper_a["id"]], include_si=True)["hits"][0]

        exports_root = ws.workspace / "exports"
        exports_root.mkdir(parents=True, exist_ok=True)
        before_exports = list(exports_root.iterdir())

        # Case 1: Valid PDF B + tampered tabular A -> entire batch fails, 0 packs written
        bad_tab = deepcopy(tab_hit_a)
        bad_tab["text"] = bad_tab["text"].replace("137.62", "802.04")
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([pdf_hit_b, bad_tab])
        assert list(exports_root.iterdir()) == before_exports

        # Case 2: Valid tabular A + tampered PDF B text -> entire batch fails, 0 packs written
        bad_pdf_text = deepcopy(pdf_hit_b)
        bad_pdf_text["text"] = "Fabricated PDF text"
        with pytest.raises(ProcessingError, match="evidence_pdf_content_mismatch"):
            ws.export_evidence([tab_hit_a, bad_pdf_text])
        assert list(exports_root.iterdir()) == before_exports

        # Case 3: Valid tabular A + PDF B whose library PDF was removed (despite intact workspace snapshot) -> rejected
        b_pdf = Path(paper_b["pdf_path"])
        held_b_pdf = b_pdf.with_suffix(".pdf.held")
        b_pdf.rename(held_b_pdf)
        try:
            with pytest.raises(
                ProcessingError, match="evidence_source_missing_or_stale"
            ):
                ws.export_evidence([tab_hit_a, pdf_hit_b])
            assert list(exports_root.iterdir()) == before_exports
        finally:
            held_b_pdf.rename(b_pdf)

        # Case 4: Valid mixed batch succeeds cleanly once all sources are verified
        ok = ws.export_evidence([pdf_hit_b, tab_hit_a])
        pack = read_evidence_pack(Path(ok["directory"]) / "evidence.json")
        assert pack["artifact_id"] == _independent_evidence_id(pack)
        assert len(pack["included"]) == 1
        assert len(pack["tabular_evidence"]) == 1
        assert verify_evidence_pack(pack) == pack
        assert f"Evidence ID: {pack['artifact_id']}" in evidence_markdown(pack)
    finally:
        ws.close()


def test_r3_search_presenter_and_message_localization_boundary(tmp_path: Path) -> None:
    """SearchPresenter.export_hits_pack surfaces localized Chinese errors without silent success."""
    with workbench_app_context(tmp_path) as app:
        ctx = app.lease
        paper = make_verified_paper(
            ctx.library, doi="10.1000/r3.ui", title="UI Integrity Electrocatalyst"
        )
        make_attachment(
            paper,
            suffix=".csv",
            filename="ui_metrics.csv",
            content=b"sample,reading\nIrO2red,137.62\n",
            library=ctx.library,
        )
        ctx.research.parse([paper["id"]], include_si=True)
        presenter = SearchPresenter(ctx, app.drafts)
        report = presenter.run_search("IrO2red", ids=[paper["id"]], include_si=True)
        hits = report["hits"]
        assert len(hits) == 1

        # Valid export works via presenter
        exported = presenter.export_hits_pack(hits)
        assert exported["tabular_count"] == 1
        verify_evidence_pack(
            json.loads(
                (Path(exported["directory"]) / "evidence.json").read_text(
                    encoding="utf-8"
                )
            )
        )

        # Hold parent PDF & sidecar -> presenter fails with localized Chinese message
        pdf = Path(paper["pdf_path"])
        side = Path(paper["sidecar_path"])
        pdf.rename(pdf.with_suffix(".pdf.held"))
        side.rename(side.with_suffix(".json.held"))
        try:
            with pytest.raises(ProcessingError) as exc_info:
                presenter.export_hits_pack(hits)
            rec = error_record(exc_info.value)
            assert rec["known"] is True
            assert "刷新" in rec["message"]
        finally:
            pdf.with_suffix(".pdf.held").rename(pdf)
            side.with_suffix(".json.held").rename(side)

        # Every new backend error code has a known Chinese localization
        for code in (
            "evidence_source_missing_or_stale",
            "evidence_parent_binding_mismatch",
            "evidence_tabular_content_mismatch",
            "evidence_tabular_coordinate_mismatch",
            "evidence_pdf_content_mismatch",
            "evidence_tabular_limit_exceeded",
            "source_pdf_required",
        ):
            rec = error_record(ProcessingError(code))
            assert rec["known"] is True, code
            assert rec["code"] == code
            assert "请" in rec["message"]


def test_r3_adversarial_pdf_hit_unit_id_strip_and_malformed_pdf_hits(
    tmp_path: Path,
) -> None:
    """T1-P1-01 & T1-P2-01: stripped unit_id cannot bypass checks or seal forged IDs; malformed hits stay localized."""
    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib,
        doi="10.1000/r3.adv.pdf",
        title="NiFeLDH Electrocatalysis Two Page Study",
        pages=2,
    )
    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        ws.parse([paper["id"]], include_si=False)
        pdf_hit = [
            h
            for h in ws.search("NiFeLDH", [paper["id"]], include_si=False)["hits"]
            if not h.get("tabular_si")
        ][0]
        assert pdf_hit.get("unit_id")

        # T1-P1-01: Stripping unit_id while supplying tampered text/id/pages MUST fail closed!
        stripped_all = deepcopy(pdf_hit)
        stripped_all.pop("unit_id", None)
        stripped_all["text"] = "COMPLETELY FORGED TEXT"
        stripped_all["id"] = "hit:forged-pdf-id-xyz"
        stripped_all["pages"] = [2]
        with pytest.raises(ProcessingError, match="evidence_pdf_content_mismatch"):
            ws.export_evidence([stripped_all])

        # Stripping unit_id with forged id alone (even without text/kind) MUST fail closed!
        stripped_id_only = {
            "paper_id": paper["id"],
            "document": deepcopy(pdf_hit["document"]),
            "pdf": pdf_hit["pdf"],
            "artifact": pdf_hit["artifact"],
            "pages": [1],
            "id": "hit:forged-unverified-id",
        }
        with pytest.raises(ProcessingError, match="evidence_pdf_content_mismatch"):
            ws.export_evidence([stripped_id_only])

        # Stripping unit_id with text alone MUST fail closed!
        stripped_text_only = {
            "paper_id": paper["id"],
            "document": deepcopy(pdf_hit["document"]),
            "pdf": pdf_hit["pdf"],
            "artifact": pdf_hit["artifact"],
            "pages": [1],
            "text": "Unverified forged text",
        }
        with pytest.raises(ProcessingError, match="evidence_pdf_content_mismatch"):
            ws.export_evidence([stripped_text_only])

        # Pure page-range hit without unit_id/text/id/kind succeeds but NEVER injects unverified selected_hit_ids
        page_only_hit = {
            "paper_id": paper["id"],
            "document": deepcopy(pdf_hit["document"]),
            "pdf": pdf_hit["pdf"],
            "artifact": pdf_hit["artifact"],
            "pages": [1],
        }
        exported = ws.export_evidence([page_only_hit])
        pack = read_evidence_pack(Path(exported["directory"]) / "evidence.json")
        assert pack["selected_hit_ids"] == []
        assert pack["included"][0]["pages_requested"] == [1]

        # T1-P2-01: Malformed PDF hit missing pdf/artifact keys or document={} raises localized ProcessingError
        for malformed in (
            {"paper_id": paper["id"], "pages": [1]},
            {"paper_id": paper["id"], "document": {}, "pages": [1]},
            {"paper_id": paper["id"], "pdf": "", "artifact": "", "pages": [1]},
        ):
            with pytest.raises(
                ProcessingError, match="evidence_source_missing_or_stale"
            ) as exc_info:
                ws.export_evidence([malformed])
            assert error_record(exc_info.value)["known"] is True
    finally:
        ws.close()


def test_r3_adversarial_tabular_partial_tamper_unmoved_filename_and_midwrite_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T1-P1-02 & T1-P2-02: non-hex id, cells subfields/empty, same-row coord shift, unmoved filename spoof, mid-write cleanup."""
    from aletheia_nexus.workbench import research as research_mod

    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib, doi="10.1000/r3.adv.tab", title="NiFeLDH Tabular Integrity Study"
    )
    make_attachment(
        paper,
        suffix=".xlsx",
        filename="nifeldh_rich.xlsx",
        content=_make_rich_xlsx_bytes("Measurements"),
        library=lib,
    )
    make_attachment(
        paper,
        suffix=".csv",
        filename="nifeldh_row.csv",
        content=b"sample,reading,note\nNiFeLDH,0089.40 mV,keep_marker\n",
        library=lib,
    )

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        ws.parse([paper["id"]], include_si=False)
        xlsx_hit = [
            h
            for h in ws.search("137.62", [paper["id"]], include_si=True)["hits"]
            if h.get("tabular_si")
        ][0]
        csv_hit = [
            h
            for h in ws.search("NiFeLDH", [paper["id"]], include_si=True)["hits"]
            if h.get("tabular_si")
        ][0]

        # T1-P1-02 (1): Non-hex / non-string hit["id"] MUST be rejected
        for bad_id in ("hit:tampered-non-hex", "bogus", 12345):
            h_bad_id = deepcopy(csv_hit)
            h_bad_id["id"] = bad_id
            with pytest.raises(
                ProcessingError, match="evidence_tabular_coordinate_mismatch"
            ):
                ws.export_evidence([h_bad_id])

        # T1-P1-02 (2): Empty hit["cells"] and tampered cached_value / cache_state / cell / sheet / is_blank MUST be rejected
        h_empty_cells = deepcopy(csv_hit)
        h_empty_cells["cells"] = []
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([h_empty_cells])

        h_cached = deepcopy(xlsx_hit)
        h_cached["cells"][0]["cached_value"] = "777.11"
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([h_cached])

        h_cstate = deepcopy(xlsx_hit)
        h_cstate["cells"][0]["cache_state"] = "stale_or_fake"
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([h_cstate])

        h_is_blank = deepcopy(xlsx_hit)
        h_is_blank["cells"][0]["is_blank"] = True
        with pytest.raises(ProcessingError, match="evidence_tabular_content_mismatch"):
            ws.export_evidence([h_is_blank])

        h_cell_ref = deepcopy(xlsx_hit)
        h_cell_ref["cells"][0]["cell"] = "Z99"
        with pytest.raises(
            ProcessingError, match="evidence_tabular_coordinate_mismatch"
        ):
            ws.export_evidence([h_cell_ref])

        h_sheet_ref = deepcopy(xlsx_hit)
        h_sheet_ref["cells"][0]["sheet"] = "Kinetics"
        with pytest.raises(
            ProcessingError, match="evidence_tabular_coordinate_mismatch"
        ):
            ws.export_evidence([h_sheet_ref])

        # T1-P1-02 (3): Same-row coordinate shift (A2 -> C2 while cells stays on A2) MUST be rejected
        h_shift = deepcopy(csv_hit)
        sheet = h_shift["sheet"]
        shifted = f"{sheet}!C2"
        h_shift["coordinate"] = shifted
        h_shift["coordinates"] = [shifted]
        h_shift["tabular_si"]["coordinate"] = shifted
        h_shift["tabular_si"]["coordinates"] = [shifted]
        with pytest.raises(
            ProcessingError, match="evidence_tabular_coordinate_mismatch"
        ):
            ws.export_evidence([h_shift])

        # T1-P2-02 (1): Spoofed tabular_si.filename on an UNMOVED file MUST be rejected
        h_spoof_name = deepcopy(xlsx_hit)
        h_spoof_name["tabular_si"]["filename"] = "spoofed_name.xlsx"
        with pytest.raises(
            ProcessingError, match="evidence_tabular_coordinate_mismatch"
        ):
            ws.export_evidence([h_spoof_name])

        # T1-P2-02 (2): Mid-write failure in write_ai_export cleans up partial export directory completely
        exports_root = ws.workspace / "exports"
        exports_root.mkdir(parents=True, exist_ok=True)
        before_dirs = sorted(p.name for p in exports_root.iterdir())

        def boom_write_md(*args, **kwargs):
            raise OSError("Simulated disk failure while writing evidence.md")

        monkeypatch.setattr(research_mod, "write_ai_export", boom_write_md)
        with pytest.raises(OSError, match="Simulated disk failure"):
            ws.export_evidence([csv_hit])
        assert sorted(p.name for p in exports_root.iterdir()) == before_dirs
    finally:
        ws.close()


def test_r3_cli_evidence_pack_with_corpus_root_verifies_without_tamper_bypass(
    tmp_path: Path,
) -> None:
    """T4-P1-02: CLI ``an-evidence --output --format json`` and historical v0.7.2 packs with ``corpus_root`` verify cleanly while content tampering still fails."""
    from aletheia_nexus.content import parse_document
    from aletheia_nexus.research_cli import export_main

    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib,
        doi="10.1000/r3.cli.corpus_root",
        title="NiFeLDH Historical Evidence CLI Pack Study",
        pages=1,
    )
    parse_document(Path(paper["path"]))

    out_a = tmp_path / "exports_a" / "selected-evidence.json"
    out_b = tmp_path / "nested" / "exports_b" / "selected-evidence.json"
    out_a.parent.mkdir(parents=True, exist_ok=True)
    out_b.parent.mkdir(parents=True, exist_ok=True)

    rc_a = export_main([str(lib.root), "--format", "json", "--output", str(out_a)])
    rc_b = export_main([str(lib.root), "--format", "json", "--output", str(out_b)])
    assert rc_a == 0
    assert rc_b == 0

    pack_a = json.loads(out_a.read_text(encoding="utf-8"))
    pack_b = json.loads(out_b.read_text(encoding="utf-8"))
    assert len(pack_a["included"]) == 1
    assert isinstance(pack_a.get("corpus_root"), str) and pack_a["corpus_root"]
    assert isinstance(pack_b.get("corpus_root"), str) and pack_b["corpus_root"]
    assert pack_a["corpus_root"] != pack_b["corpus_root"]

    # Both CLI-exported packs must pass strict verify_evidence_pack AND share the exact same content artifact_id
    before_a = deepcopy(pack_a)
    verified_a = verify_evidence_pack(pack_a)
    verified_b = verify_evidence_pack(pack_b)
    assert pack_a == before_a
    assert verified_a["artifact_id"] == verified_b["artifact_id"]
    assert read_evidence_pack(out_a)["artifact_id"] == pack_a["artifact_id"]

    # Historical v0.7.2 style pack with Windows-relative corpus_root must verify cleanly
    legacy_pack = deepcopy(pack_a)
    legacy_pack["corpus_root"] = r"..\..\..\downloads\AN072_legacy_20261022"
    assert verify_evidence_pack(legacy_pack)["artifact_id"] == pack_a["artifact_id"]

    # Invalid corpus_root types/empty values must fail closed
    for bad_root in ("", "   ", 123, [".."], None):
        bad_pack = deepcopy(pack_a)
        bad_pack["corpus_root"] = bad_root
        with pytest.raises(ValueError, match="corpus_root"):
            verify_evidence_pack(bad_pack)

    # Content tampering and arbitrary extra top-level keys must STILL fail closed
    tampered_scope = deepcopy(pack_a)
    tampered_scope["scope"] = "selected_search_results"
    with pytest.raises(ValueError, match="artifact_id does not match"):
        verify_evidence_pack(tampered_scope)

    tampered_extra = deepcopy(pack_a)
    tampered_extra["injected_key"] = "forged"
    with pytest.raises(ValueError, match="artifact_id does not match"):
        verify_evidence_pack(tampered_extra)
