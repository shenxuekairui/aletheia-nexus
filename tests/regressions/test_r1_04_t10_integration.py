"""Integration regression tests for S2-M2: Items 04, 09, and T10 end-to-end wiring."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from an_testkit.r1_fixtures import build_r1_paper_pair
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.content.evidence import verify_evidence_pack
from aletheia_nexus.core import atomic as core_atomic
from aletheia_nexus.processing.contracts import digest, validate_task
from aletheia_nexus.processing.materials import (
    build_package,
    load_source,
    model_material,
)
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import make_result, verify_result
from aletheia_nexus.processing_cli import main as research_cli_main
from aletheia_nexus.research_app import ResearchApplication
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.workbench.research import WorkbenchResearch
from aletheia_nexus.workbench.web.components.tabular_reader import (
    build_tabular_inspector_model,
    render_tabular_reader,
)
from aletheia_nexus.workbench.web.presenters.results_presenter import (
    ResultsPresenter,
    build_source_aliases,
    format_citation_button_label,
    format_citations_summary,
    is_tabular_citation,
    resolve_validated_citation,
)


def _independent_evidence_id(pack: dict) -> str:
    payload = {k: v for k, v in pack.items() if k != "artifact_id"}
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return "an:evidence:sha256:" + hashlib.sha256(encoded).hexdigest()


def _make_formula_xlsx_bytes() -> bytes:
    import io

    s_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    p_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    sheet1 = (
        f'<worksheet xmlns="{s_ns}"><dimension ref="A1:C3"/>'
        "<sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Sample</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Measured</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>Calculated</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>Alpha_Formula</t></is></c>'
        '<c r="B2"><v>245.17</v></c>'
        '<c r="C2"><f>B2*2</f><v>490.34</v></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>MissingCache</t></is></c>'
        '<c r="C3"><f>SUM(B2:B2)</f></c></row>'
        "</sheetData></worksheet>"
    )
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-officedocument.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{p_ns}">'
            f'<Relationship Id="book" Type="{r_ns}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{s_ns}" xmlns:r="{r_ns}">'
            '<sheets><sheet name="Measurements" sheetId="1" r:id="s1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{p_ns}">'
            f'<Relationship Id="s1" Type="{r_ns}/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": sheet1,
    }
    buf = io.BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body.encode("utf-8"))
    return buf.getvalue()


def _run_dual_paper_t10_extraction(ws: WorkbenchResearch, fx: dict) -> list[Path]:
    paper_a = fx["paper_a"]["row"]
    paper_b = fx["paper_b"]["row"]
    att_a = fx["paper_a"]["attachments"]["xlsx"]
    att_b = fx["paper_b"]["attachments"]["xlsx"]
    stem_a = Path(att_a["path"]).stem
    stem_b = Path(att_b["path"]).stem

    assert (
        ws.parse([paper_a["id"], paper_b["id"]], include_si=False).get("status")
        == "COMPLETED"
    )
    task = ws.local_plan(
        "Compare Measurements!B2 across Paper A and Paper B",
        [paper_a["id"], paper_b["id"]],
        include_si=True,
        mode="parsed",
    )
    validate_task(task)
    assert "table_notices" not in task
    for doc in task["documents"]:
        if doc["id"] in {paper_a["id"], paper_b["id"]}:
            assert doc.get("tabular_sources"), (
                f"prepare() omitted tabular_sources on {doc['id']}"
            )
            for ts in doc["tabular_sources"]:
                assert ts["attachment_id"]
                assert ts["attachment_sha256"]
                assert ts["receipt_sha256"]
                assert ts["sheets"]

    sources = [load_source(doc, ws.workspace, "parsed") for doc in task["documents"]]
    package, _ = build_package(task, sources)
    projected_json = json.dumps(model_material(package), ensure_ascii=False)
    assert str(ws.library.root) not in projected_json

    class DualWorkbookProvider:
        identity = {"provider": "offline-s2-5-t10"}

        def generate(self, request, schema, images, budget, max_output_tokens):
            budget.reserve(0.0).update(status="completed", estimated_cost=0)
            doc = request["material"]["documents"][0]
            notes_text = "\n".join(doc["notes"])
            if fx["paper_a"]["markers"]["xlsx_b2"] in notes_text:
                return {
                    "records": [
                        {
                            "id": "rec_a",
                            "subject": "Alpha_Core",
                            "stage": "measurement",
                            "fields": {
                                "finding": {
                                    "value": "245.17 mV",
                                    "raw_value": "245.17",
                                    "unit": "mV",
                                    "status": "normalized",
                                    "nature": "reported",
                                    "context": f"From {stem_a} Measurements!B2",
                                    "step_ids": [],
                                    "citations": [
                                        {
                                            "source_id": doc["id"],
                                            "page": 1,
                                            "block_id": None,
                                            "quote": f"{Path(att_a['path']).name}!Measurements!B2=245.17",
                                        }
                                    ],
                                }
                            },
                            "steps": [],
                        }
                    ],
                    "claims": [],
                    "issues": [],
                    "requests": [],
                }
            if fx["paper_b"]["markers"]["xlsx_b2"] in notes_text:
                return {
                    "records": [
                        {
                            "id": "rec_b",
                            "subject": "Beta_Core",
                            "stage": "measurement",
                            "fields": {
                                "finding": {
                                    "value": "812.93 umol/h",
                                    "raw_value": "812.93",
                                    "unit": "umol/h",
                                    "status": "normalized",
                                    "nature": "reported",
                                    "context": f"From {stem_b} Measurements!B2",
                                    "step_ids": [],
                                    "citations": [
                                        {
                                            "source_id": doc["id"],
                                            "page": 1,
                                            "block_id": None,
                                            "quote": f"{Path(att_b['path']).name}!Measurements!B2=812.93",
                                        }
                                    ],
                                }
                            },
                            "steps": [],
                        }
                    ],
                    "claims": [],
                    "issues": [],
                    "requests": [],
                }
            raise AssertionError(f"Unexpected notes: {notes_text[:200]}")

    receipt = ws.execute(task, consent=True, provider=DualWorkbookProvider())
    assert receipt["status"] == "COMPLETED", receipt
    return sorted((ws.workspace / "research" / "runs").glob("**/*.result.json"))


def test_r1_04_export_evidence_finalized_hashes(tmp_path: Path) -> None:
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        pdf_hits = [
            h
            for h in ws.search("Alpha", [paper_a["id"]], include_si=True)["hits"]
            if not h.get("tabular_si")
        ][:1]
        row2_hits = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )["hits"]
        row3_hits = ws.search(
            f"AN_CSV_A_ROW3_{fx['run_token']}", [paper_a["id"]], include_si=True
        )["hits"]
        assert pdf_hits and row2_hits and row3_hits

        def run_export(hits: list[dict]) -> tuple[dict, dict, str]:
            res = ws.export_evidence(hits)
            out_dir = Path(res["directory"])
            pack = json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))
            md = (out_dir / "evidence.md").read_text(encoding="utf-8")
            return res, pack, md

        res_pdf, pack_pdf, md_pdf = run_export(pdf_hits)
        res_tab, pack_tab, md_tab = run_export(row2_hits)
        res_m2, pack_m2, md_m2 = run_export(pdf_hits + row2_hits)
        res_m3, pack_m3, md_m3 = run_export(pdf_hits + row3_hits)

        assert (
            len(
                {
                    pack_pdf["artifact_id"],
                    pack_tab["artifact_id"],
                    pack_m2["artifact_id"],
                    pack_m3["artifact_id"],
                }
            )
            == 4
        )

        for res, pack, md in [
            (res_pdf, pack_pdf, md_pdf),
            (res_tab, pack_tab, md_tab),
            (res_m2, pack_m2, md_m2),
            (res_m3, pack_m3, md_m3),
        ]:
            assert pack["artifact_id"] == _independent_evidence_id(pack)
            assert res["artifact_id"] == pack["artifact_id"]
            assert res["size"] == pack["size"]
            assert f"Evidence ID: {pack['artifact_id']}" in md
            verify_evidence_pack(pack)

        # Hybrid and tabular packs carry receipt_sha256, attachment_id, and combined size
        tab_entry = pack_m2["tabular_evidence"][0]
        assert tab_entry["attachment_id"] == fx["paper_a"]["attachments"]["csv"]["id"]
        assert tab_entry["receipt_sha256"]
        assert pack_m2["size"]["tabular_count"] == 1
        assert pack_m2["size"]["text_characters"] == (
            pack_m2["size"]["pdf_text_characters"]
            + pack_m2["size"]["tabular_text_characters"]
        )
        assert pack_tab["size"]["pdf_text_characters"] == 0
        assert pack_tab["size"]["tabular_count"] == 1
    finally:
        ws.close()


def test_r1_04_cache_invalidation_on_tabular_and_sidecar_edits(
    tmp_path: Path,
) -> None:
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"

        # Item 04: mutating tabular attachment or .attachment.json invalidates stale search cache
        csv_att = fx["paper_a"]["attachments"]["csv"]
        csv_path = Path(csv_att["path"])
        receipt_path = Path(csv_att["source"])

        warm = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )
        assert len(warm["hits"]) == 1
        assert ws._search_session is not None

        # 1) Mutate .attachment.json receipt preserving size & mtime -> must refuse stale cache & invalidate
        rec_before = receipt_path.read_bytes()
        rec_stat = receipt_path.stat()
        mutated_rec = rec_before.replace(b'"SOURCE_DATA"', b'"SUPPLEMENT"')
        assert len(mutated_rec) != len(rec_before) or mutated_rec != rec_before
        receipt_path.write_bytes(mutated_rec)
        os.utime(receipt_path, ns=(rec_stat.st_atime_ns, rec_stat.st_mtime_ns))

        with pytest.raises(ProcessingError, match="source_changed"):
            ws.search(fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True)
        assert ws._search_session is None
        after_rec_edit = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )
        assert after_rec_edit["hits"] == []

        # Restore receipt and re-warm
        receipt_path.write_bytes(rec_before)
        os.utime(receipt_path, ns=(rec_stat.st_atime_ns, rec_stat.st_mtime_ns))
        rewarmed = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )
        assert len(rewarmed["hits"]) == 1

        # 2) Mutate CSV attachment preserving mtime -> must refuse stale cache & invalidate
        csv_before = csv_path.read_bytes()
        csv_stat = csv_path.stat()
        csv_path.write_bytes(csv_before.replace(b"245.17", b"999.99"))
        os.utime(csv_path, ns=(csv_stat.st_atime_ns, csv_stat.st_mtime_ns))
        with pytest.raises(ProcessingError, match="source_changed"):
            ws.search(fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True)
        assert ws._search_session is None
        after_csv_edit = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )
        assert after_csv_edit["hits"] == []
    finally:
        ws.close()


@pytest.mark.parametrize("winerror", [32])
def test_r1_09_export_evidence_retries_transient_windows_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int
) -> None:
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        hits = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )["hits"]
        assert hits

        real_replace = os.replace
        attempts: dict[str, int] = {}
        sleeps: list[float] = []

        def flaky_replace(src, dst):
            name = Path(dst).name
            if name in {"evidence.json", "evidence.md"}:
                attempts[name] = attempts.get(name, 0) + 1
                if attempts[name] <= 2:
                    err = PermissionError(f"Synthetic WinError={winerror}")
                    err.winerror = winerror
                    raise err
            return real_replace(src, dst)

        monkeypatch.setattr(core_atomic.os, "replace", flaky_replace)
        monkeypatch.setattr(core_atomic.time, "sleep", sleeps.append)
        retried = ws.export_evidence(hits)
        assert attempts["evidence.json"] == 3
        assert attempts["evidence.md"] == 3
        assert len(sleeps) == 4
        assert Path(retried["directory"], "evidence.json").is_file()
        assert Path(retried["directory"], "evidence.md").is_file()
        assert list(Path(retried["directory"]).glob("*.part")) == []
    finally:
        ws.close()


def test_r1_04_standalone_receipt_edit_invalidates_search_cache(tmp_path: Path) -> None:
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]
    csv_att = fx["paper_a"]["attachments"]["csv"]
    receipt_path = Path(csv_att["source"])

    # Attach standalone_origin pointing to a .standalone.json under library root
    standalone_dir = lib.root / "SI" / "independent" / "deadbeef"
    standalone_dir.mkdir(parents=True, exist_ok=True)
    standalone_path = standalone_dir / "si_test123.standalone.json"
    standalone_payload = {
        "schema": "aletheia-nexus/standalone-attachment-source/v1",
        "id": "si_test123",
        "doi": paper_a["doi"],
        "association_status": "DOI_ONLY",
        "role": "SOURCE_DATA",
        "sha256": csv_att["sha256"],
        "file_name": Path(csv_att["path"]).name,
    }
    standalone_path.write_text(
        json.dumps(standalone_payload, ensure_ascii=False), encoding="utf-8"
    )
    standalone_sha = hashlib.sha256(standalone_path.read_bytes()).hexdigest()

    rec_data = json.loads(receipt_path.read_text(encoding="utf-8"))
    rec_data["standalone_origin"] = {
        "id": "si_test123",
        "source_record": standalone_path.relative_to(lib.root).as_posix(),
        "sha256": standalone_sha,
    }
    receipt_path.write_text(json.dumps(rec_data, ensure_ascii=False), encoding="utf-8")

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        warm = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )
        assert len(warm["hits"]) == 1

        # Tamper .standalone.json -> stale search cache must be refused & invalidated
        st_stat = standalone_path.stat()
        standalone_path.write_text(
            json.dumps({**standalone_payload, "sha256": "0" * 64}), encoding="utf-8"
        )
        os.utime(standalone_path, ns=(st_stat.st_atime_ns, st_stat.st_mtime_ns))
        with pytest.raises(ProcessingError, match="source_changed"):
            ws.search(fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True)
        assert ws._search_session is None
        invalidated = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )
        assert invalidated["hits"] == []
    finally:
        ws.close()


@pytest.mark.slow
def test_r1_t10_end_to_end_rename_restart_revision_cli_mcp_legacy_and_ui(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_oversized=True,
        include_excluded=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]
    paper_b = fx["paper_b"]["row"]
    att_a = fx["paper_a"]["attachments"]["xlsx"]

    # Also attach a formula-bearing XLSX to Paper A to verify formula/cached note
    formula_src = tmp_path / "formula_wb.xlsx"
    formula_src.write_bytes(_make_formula_xlsx_bytes())
    lib.import_attachment(
        paper_a["id"], formula_src, role="SOURCE_DATA", title="FormulaWB"
    )

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        # Oversized notice check via prepare(include_si=True)
        prep_oversized = ws.prepare([paper_a["id"]], include_si=True)
        assert prep_oversized["table_notices"]
        assert prep_oversized["documents"][0]["table_notices"]

        result_paths = _run_dual_paper_t10_extraction(ws, fx)
        assert len(result_paths) == 2

        res_a_path = next(p for p in result_paths if paper_a["id"] in p.name)
        res_b_path = next(p for p in result_paths if paper_b["id"] in p.name)
        res_b_v1 = json.loads(res_b_path.read_text(encoding="utf-8"))
        cit_b = res_b_v1["validation"]["citations"][0]
        res_a_v1_bytes = res_a_path.read_bytes()
        res_a_v1 = json.loads(res_a_v1_bytes.decode("utf-8"))
        cit_a = res_a_v1["validation"]["citations"][0]
        assert cit_a["reading"] == "tabular-cell-located"
        assert cit_a["scientific_support"] == "not-verified"
        assert cit_a["attachment_sha256"] == att_a["sha256"]
        assert cit_a["sheet"] == "Measurements"
        assert cit_a["cell"] == "B2"
        assert cit_a["literal_value"] == "245.17"
        assert cit_b["reading"] == "tabular-cell-located"
        assert cit_b["scientific_support"] == "not-verified"
        assert (
            cit_b["attachment_sha256"] == fx["paper_b"]["attachments"]["xlsx"]["sha256"]
        )
        assert cit_b["sheet"] == "Measurements"
        assert cit_b["cell"] == "B2"
        assert cit_b["literal_value"] == "812.93"
        assert cit_a["attachment_sha256"] != cit_b["attachment_sha256"]

        # Presenter & Tabular Source Inspector view-model verification
        aliases = build_source_aliases(res_a_v1)
        raw_cit = res_a_v1["response"]["records"][0]["fields"]["finding"]["citations"][
            0
        ]
        enriched = resolve_validated_citation(raw_cit, res_a_v1)
        assert is_tabular_citation(enriched) is True
        assert (
            format_citation_button_label(enriched, aliases)
            == "文献1 SI · Measurements!B2"
        )
        assert (
            format_citations_summary([enriched], aliases)
            == "文献1 SI · Measurements!B2"
        )

        pdf_cit_label = format_citation_button_label(
            {
                "source_id": raw_cit["source_id"],
                "page": 3,
                "block_id": "b1",
                "quote": "text",
            },
            aliases,
        )
        assert pdf_cit_label == "文献1 P.3"

        loc_info = ws.citation_document(
            str(res_a_path), raw_cit["source_id"], citation=enriched
        )
        assert loc_info["ok"] is True
        assert loc_info["verification_status"] == "verified"
        assert loc_info["resolved_via_rename"] is False
        model = build_tabular_inspector_model(loc_info, citation=enriched)
        assert model["locator_badge"] == "定位一致"
        assert model["needs_review"] is False
        assert model["scientific_support"] == "not-verified"
        assert model["cell_detail"]["literal_value"] == "245.17"
        assert any(
            cell["is_target"] and cell["display"] == "245.17"
            for row in model["grid_rows"]
            for cell in row["cells"]
        )

        # CLI `read` & `export`
        capsys.readouterr()
        rc_read = research_cli_main(["read", str(res_a_path), "--json"])
        assert rc_read == 0
        cli_read = json.loads(capsys.readouterr().out)
        assert cli_read["scientific_support"] == "not-verified"
        assert cli_read["tabular_citations"][0]["attachment_sha256"] == att_a["sha256"]
        assert cli_read["tabular_citations"][0]["cell_ref"] == "Measurements!B2"
        assert cli_read["tabular_citations"][0]["literal_value"] == "245.17"

        cli_export_dir = tmp_path / "cli_export"
        assert (
            research_cli_main(
                ["export", str(res_a_path), "--output-dir", str(cli_export_dir)]
            )
            == 0
        )
        assert att_a["sha256"] in (cli_export_dir / "report.md").read_text(
            encoding="utf-8"
        )

        # MCP / ResearchApplication read_research_result
        mcp_read = ws.read_result(str(res_a_path))
        assert mcp_read["scientific_support"] == "not-verified"
        assert mcp_read["tabular_citations"][0]["attachment_sha256"] == att_a["sha256"]
        assert att_a["id"] in {
            ts["attachment_id"] for ts in mcp_read["sources"][0]["tabular_sources"]
        }

        app_read_live = ResearchApplication([ws.workspace], tmp_path / "app_live_ws")
        try:
            app_live = app_read_live.read_research_result(str(res_a_path))
            assert app_live["scientific_support"] == "not-verified"
            assert (
                app_live["tabular_citations"][0]["attachment_sha256"] == att_a["sha256"]
            )
            assert att_a["id"] in {
                ts["attachment_id"] for ts in app_live["sources"][0]["tabular_sources"]
            }
        finally:
            app_read_live.close()

        # Rename Paper A in library, then close and reopen LibraryService + WorkbenchResearch (post-restart!)
        plan_a = lib.preview_rename(
            [paper_a["id"]], "renamed_alpha", folder="moved_alpha"
        )
        op_a = lib.execute_rename(plan_a)
        assert op_a["status"] == "COMPLETED"
    finally:
        ws.close()

    reopened_lib = LibraryService(lib.root)
    reopened_ws = WorkbenchResearch(reopened_lib, tmp_path / "ws")
    try:
        # Post-rename & post-restart: citation_document resolves moved tabular SI by SHA-256 + receipt
        loc_post = reopened_ws.citation_document(
            str(res_a_path), raw_cit["source_id"], citation=enriched
        )
        assert loc_post["ok"] is True
        assert loc_post["resolved_via_rename"] is True
        assert loc_post["verification_status"] == "verified"
        model_post = build_tabular_inspector_model(loc_post, citation=enriched)
        assert model_post["locator_badge"] == "定位一致"
        assert model_post["cell_detail"]["literal_value"] == "245.17"

        # Immutable revision v1 -> v2 post-rename & post-restart
        orig_rec = deepcopy(res_a_v1["response"]["records"][0])
        rev_rec = deepcopy(orig_rec)
        rev_rec["fields"]["finding"]["context"] = (
            "Verified post-rename against Measurements!B2"
        )
        rev_res = reopened_ws.revise(
            str(res_a_path),
            {"record_id": "rec_a"},
            rev_rec,
            reason="Post-rename human review",
            author="researcher",
            confirm=True,
            human=True,
        )
        v2_path = Path(rev_res["result"])
        v2 = reopened_ws.read_result(str(v2_path))
        assert v2["artifact_id"] != res_a_v1["artifact_id"]
        assert v2["history"][0]["parent_result_id"] == res_a_v1["artifact_id"]
        assert v2["history"][0]["before"] == orig_rec
        assert v2["validation"]["record_states"]["rec_a"] == "human_confirmed"
        assert v2["tabular_citations"][0]["attachment_sha256"] == att_a["sha256"]
        # v1 file remains byte-identical on disk
        assert res_a_path.read_bytes() == res_a_v1_bytes

        # Tamper moved attachment -> inspector must show 待核对 and revise must fail closed
        moved_att_path = Path(loc_post["resolved_path"])
        saved_bytes = moved_att_path.read_bytes()
        moved_att_path.write_bytes(b"TAMPERED")
        loc_tampered = reopened_ws.citation_document(
            str(res_a_path), raw_cit["source_id"], citation=enriched
        )
        assert loc_tampered["ok"] is False
        assert loc_tampered["verification_status"] == "sha256_mismatch"
        model_tampered = build_tabular_inspector_model(loc_tampered, citation=enriched)
        assert model_tampered["locator_badge"] == "待核对"
        assert model_tampered["needs_review"] is True
        assert any("待核对" in r for r in model_tampered["warning_reasons"])

        with pytest.raises(ProcessingError, match="tabular_source_verification_failed"):
            reopened_ws.revise(
                str(res_a_path),
                {"record_id": "rec_a"},
                rev_rec,
                reason="Should fail on tampered attachment",
                author="researcher",
                confirm=False,
                human=True,
            )
        moved_att_path.write_bytes(saved_bytes)
    finally:
        reopened_ws.close()

    # Legacy v0.8 extraction_result_v1.json readback via CLI, ResearchApplication, & ResultsPresenter
    v08_fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "schemas_v08"
        / "extraction_result_v1.json"
    )
    v08_bytes = v08_fixture.read_bytes()
    capsys.readouterr()
    assert research_cli_main(["read", str(v08_fixture), "--json"]) == 0
    v08_cli = json.loads(capsys.readouterr().out)
    assert v08_cli["tabular_citations"] == []
    assert v08_cli["scientific_support"] == "not-verified"

    app = ResearchApplication([v08_fixture.parent], tmp_path / "legacy_ws")
    try:
        v08_app = app.read_research_result(str(v08_fixture))
        assert v08_app["tabular_citations"] == []
        assert v08_app["scientific_support"] == "not-verified"
    finally:
        app.close()
    assert v08_fixture.read_bytes() == v08_bytes
    assert paper_b["id"]


@pytest.mark.slow
def test_r1_t10_nicegui_results_and_search_render_tabular_inspector(
    tmp_path: Path,
) -> None:
    pytest.importorskip("nicegui")
    from nicegui import ui

    from aletheia_nexus.workbench.web.pages.results import render_results_page
    from aletheia_nexus.workbench.web.pages.search import render_search_page

    with workbench_app_context(tmp_path) as app_ctx:
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=app_ctx.raw_context.library,
            include_excluded=False,
            include_unbound=False,
        )
        result_paths = _run_dual_paper_t10_extraction(app_ctx.raw_context.research, fx)
        paper_a = fx["paper_a"]["row"]
        res_a_path = next(p for p in result_paths if paper_a["id"] in p.name)
        res_a = json.loads(res_a_path.read_text(encoding="utf-8"))

        rp = ResultsPresenter(app_ctx.lease)
        bundle = rp.load_result(str(res_a_path))
        assert bundle["scientific_support"] == "not-verified"
        raw_cit = res_a["response"]["records"][0]["fields"]["finding"]["citations"][0]
        enriched = resolve_validated_citation(raw_cit, res_a)
        loc_info = rp.verify_citation_locator(
            str(res_a_path), raw_cit["source_id"], citation=enriched
        )

        # Render /results page and Tabular Source Inspector
        with ui.column() as root:
            render_results_page(app_ctx, artifact_id=res_a["artifact_id"])
            inspector_box = ui.column()
            render_tabular_reader(
                app_ctx.lease,
                loc_info,
                citation=enriched,
                title="文献1 SI · Measurements!B2",
                container=inspector_box,
            )

        labels = [
            getattr(el, "text", "")
            for el in root.descendants()
            if hasattr(el, "text") and getattr(el, "text", "")
        ]
        all_text = "\n".join(str(x) for x in labels)
        assert "文献1 SI · Measurements!B2" in all_text
        assert "定位一致" in all_text
        assert "科学结论待人工确认" in all_text
        assert "245.17" in all_text
        assert fx["paper_a"]["attachments"]["xlsx"]["sha256"] in all_text

        # Render /search page cleanly
        with ui.column():
            render_search_page(app_ctx)


def test_r1_t10_formula_xlsx_and_oversized_notice_inspector(tmp_path: Path) -> None:
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_oversized=True,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]
    formula_src = tmp_path / "formula_wb.xlsx"
    formula_src.write_bytes(_make_formula_xlsx_bytes())
    formula_att = lib.import_attachment(
        paper_a["id"], formula_src, role="SOURCE_DATA", title="FormulaWB"
    )

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        prep = ws.prepare([paper_a["id"]], include_si=True)
        assert prep["table_notices"]
        doc_prep = prep["documents"][0]
        assert doc_prep["table_notices"]

        formula_ts = next(
            ts
            for ts in doc_prep["tabular_sources"]
            if ts["attachment_id"] == formula_att["id"]
        )
        loc_info = {
            "ok": True,
            "verification_status": "verified",
            "source_kind": "tabular_cell",
            "paper_id": paper_a["id"],
            "paper_title": paper_a["title"],
            "paper_doi": paper_a["doi"],
            "attachment_id": formula_att["id"],
            "attachment_filename": Path(formula_att["path"]).name,
            "attachment_sha256": formula_att["sha256"],
            "receipt_sha256": hashlib.sha256(
                Path(formula_att["source"]).read_bytes()
            ).hexdigest(),
            "sheet": "Measurements",
            "cell": "C2",
            "cell_ref": "Measurements!C2",
            "reading": "tabular-cell-located",
            "scientific_support": "not-verified",
            "quote": f"{Path(formula_att['path']).name}!Measurements!C2=490.34",
            "table_notices": doc_prep["table_notices"],
            "sheets": formula_ts["sheets"],
            "cells": formula_ts["cells"],
            "unselected_sheets": [],
            "path": formula_att["path"],
        }
        model = build_tabular_inspector_model(
            loc_info,
            citation={
                "source_id": paper_a["id"],
                "attachment_id": formula_att["id"],
                "attachment_sha256": formula_att["sha256"],
                "attachment_filename": Path(formula_att["path"]).name,
                "sheet": "Measurements",
                "cell": "C2",
                "cell_ref": "Measurements!C2",
                "formula": "=B2*2",
                "cached_value": "490.34",
                "literal_value": "490.34",
                "cache_state": "cached_present",
                "scientific_support": "not-verified",
            },
        )
        assert model["cell_detail"]["formula"] == "B2*2"
        assert model["cell_detail"]["cached_value"] == "490.34"
        assert model["cell_detail"]["formula_note"]
        assert model["table_notices"]
        assert model["locator_badge"] == "定位一致"
        assert model["scientific_notice"].startswith("科学结论待人工确认")
    finally:
        ws.close()


def test_r1_t10_pre_s2_3a4e79e_tabular_result_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1: Verify pre-S2 (3a4e79e) tabular-SI extraction-result/v1 across all read/export/revise/UI paths."""
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(
        tmp_path / "fx",
        library=lib,
        include_excluded=False,
        include_paper_b=False,
        include_unbound=False,
    )
    paper_a = fx["paper_a"]["row"]
    att_xlsx = fx["paper_a"]["attachments"]["xlsx"]
    xlsx_name = Path(att_xlsx["path"]).name

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        task = ws.local_plan(
            "Extract Measurements!B2",
            [paper_a["id"]],
            include_si=True,
            mode="parsed",
        )
        # Keep only paper_a + notes-only (strip S2 tabular_sources & table_notices to match pre-S2 3a4e79e)
        task_3a = deepcopy(task)
        doc_t = next(d for d in task_3a["documents"] if d["id"] == paper_a["id"])
        doc_t.pop("tabular_sources", None)
        doc_t.pop("table_notices", None)
        doc_t["notes"] = [
            n
            for n in (doc_t.get("notes") or [])
            if xlsx_name in n and n.startswith("Tabular SI coordinate evidence")
        ]
        assert doc_t["notes"], "Expected Tabular SI coordinate evidence note for xlsx"
        task_3a["documents"] = [doc_t]
        task_3a["id"] = digest({k: v for k, v in task_3a.items() if k != "id"})

        package, _ = build_package(
            task_3a,
            [load_source(doc_t, ws.workspace, "parsed")],
        )
        # Build via make_result then downgrade validation to exact 3a4e79e legacy shape
        quote_str = f"{xlsx_name}!Measurements!B2=245.17"
        response = {
            "records": [
                {
                    "id": "rec_a_3a",
                    "subject": "Alpha_Core",
                    "stage": "measurement",
                    "fields": {
                        "finding": {
                            "value": "245.17 mV",
                            "raw_value": "245.17",
                            "unit": "mV",
                            "status": "normalized",
                            "nature": "reported",
                            "context": "From Measurements!B2",
                            "step_ids": [],
                            "citations": [
                                {
                                    "source_id": doc_t["id"],
                                    "page": 1,
                                    "block_id": None,
                                    "quote": quote_str,
                                }
                            ],
                        }
                    },
                    "steps": [],
                }
            ],
            "claims": [],
            "issues": [],
            "requests": [],
        }
        modern = make_result(
            task_3a, package, {"provider": "offline-3a4e79e"}, response
        )
        modern_cit = modern["validation"]["citations"][0]
        assert modern_cit["source_kind"] == "tabular_cell"

        legacy_3a = deepcopy(modern)
        for doc_p in legacy_3a["package"]["documents"]:
            doc_p.pop("tabular_sources", None)
            doc_p.pop("table_notices", None)
        for doc_k in legacy_3a["task"]["documents"]:
            doc_k.pop("tabular_sources", None)
            doc_k.pop("table_notices", None)
        legacy_3a["validation"] = {
            "record_states": {"rec_a_3a": "review_required"},
            "citations": [
                {
                    "source_id": modern_cit["source_id"],
                    "block_id": None,
                    "page": 1,
                    "quote": quote_str,
                    "source_artifact_id": modern_cit["source_artifact_id"],
                    "parsed_artifact_id": modern_cit["parsed_artifact_id"],
                    "pdf_sha256": modern_cit["pdf_sha256"],
                    "bbox": None,
                    "reading": "page-unverified",
                    "support": "not-verified",
                }
            ],
            "scientific_support": "not-verified",
            "absence_scope": "supplied_material_only",
        }
        legacy_payload = {k: v for k, v in legacy_3a.items() if k != "artifact_id"}
        legacy_3a["artifact_id"] = "an:extraction:sha256:" + digest(legacy_payload)
        verify_result(legacy_3a)

        legacy_dir = ws.workspace / "research" / "runs" / "pre_s2_3a4e79e"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_path = legacy_dir / f"{paper_a['id']}.result.json"
        legacy_path.write_text(
            json.dumps(legacy_3a, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        legacy_bytes_before = legacy_path.read_bytes()

        # 1) WorkbenchResearch.read_result
        ws_read = ws.read_result(str(legacy_path))
        assert ws_read["artifact_id"] == legacy_3a["artifact_id"]
        assert ws_read["scientific_support"] == "not-verified"
        assert (
            ws_read["sources"][0]["tabular_sources"][0]["attachment_sha256"]
            == att_xlsx["sha256"]
        )

        # 2) ResearchApplication.read_research_result
        app_read = ws.app.read_research_result(str(legacy_path))
        assert app_read["scientific_support"] == "not-verified"
        assert (
            app_read["sources"][0]["tabular_sources"][0]["attachment_sha256"]
            == att_xlsx["sha256"]
        )

        # 3) processing_cli.py read
        capsys.readouterr()
        assert research_cli_main(["read", str(legacy_path), "--json"]) == 0
        cli_read = json.loads(capsys.readouterr().out)
        assert cli_read["artifact_id"] == legacy_3a["artifact_id"]
        assert cli_read["scientific_support"] == "not-verified"

        # 4) MCP server read_research_result (when mcp SDK is available)
        if importlib.util.find_spec("mcp") is not None:
            # The SDK binds stderr on first import. Keep the temporary capsys
            # stream out of subsequent Windows stdio subprocess launches.
            with capsys.disabled():
                from aletheia_nexus.mcp_server import create_server

                server = create_server(ws.app)
            tools = getattr(getattr(server, "_tool_manager", None), "_tools", {})
            if "read_research_result" in tools:
                mcp_out = tools["read_research_result"].fn(str(legacy_path))
                assert mcp_out["artifact_id"] == legacy_3a["artifact_id"]
                assert mcp_out["scientific_support"] == "not-verified"

        # 5) ResearchApplication.export_research_results
        exported = ws.app.export_research_results(
            [str(legacy_path)],
            "exports_3a4e79e",
            formats=["markdown", "jsonl"],
        )
        export_dir = Path(exported["directory"])
        assert export_dir.exists()
        assert (export_dir / "report.md").is_file()

        # 6) WorkbenchResearch.revise (immutable v2 while preserving original bytes)
        rev = ws.revise(
            str(legacy_path),
            {"record_id": "rec_a_3a"},
            {
                "id": "rec_a_3a",
                "subject": "Alpha_Core",
                "stage": "measurement",
                "fields": {
                    "finding": {
                        **legacy_3a["response"]["records"][0]["fields"]["finding"],
                        "context": "Reviewed pre-S2 3a4e79e tabular citation",
                    }
                },
                "steps": [],
            },
            reason="Human review of pre-S2 3a4e79e result",
            author="researcher",
            human=True,
        )
        rev_path = Path(rev["result"])
        assert rev_path.is_file()
        rev_loaded = ws.read_result(str(rev_path))
        assert len(rev_loaded["history"]) == 1
        assert rev_loaded["history"][0]["parent_result_id"] == legacy_3a["artifact_id"]
        assert rev_loaded["scientific_support"] == "not-verified"

        # 7) ResultsPresenter + Tabular Source Inspector routing
        rp = ResultsPresenter(SimpleNamespace(research=ws))
        bundle = rp.load_result(str(legacy_path))
        assert bundle["scientific_support"] == "not-verified"
        raw_cit = legacy_3a["response"]["records"][0]["fields"]["finding"]["citations"][
            0
        ]
        enriched = resolve_validated_citation(raw_cit, legacy_3a)
        assert is_tabular_citation(enriched) is True
        aliases = build_source_aliases(legacy_3a)
        assert (
            format_citation_button_label(enriched, aliases)
            == "文献1 SI · Measurements!B2"
        )

        loc_info = rp.verify_citation_locator(
            str(legacy_path), raw_cit["source_id"], citation=enriched
        )
        assert loc_info["locator_kind"] == "tabular_cell"
        assert loc_info["ok"] is True
        assert loc_info["attachment_sha256"] == att_xlsx["sha256"]
        insp = build_tabular_inspector_model(loc_info, citation=enriched)
        assert insp["attachment_sha256"] == att_xlsx["sha256"]
        assert insp["target_cell_ref"] == "Measurements!B2"
        # Legacy page-unverified citation stays flagged for human confirmation (待核对)
        assert insp["locator_badge"] == "待核对"
        assert insp["scientific_notice"].startswith("科学结论待人工确认")

        # Original pre-S2 file bytes remain 100% untouched on disk
        assert legacy_path.read_bytes() == legacy_bytes_before
    finally:
        ws.close()
