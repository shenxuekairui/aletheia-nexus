"""Stage-0 / S2 regression tests for Issues 03, 04, 09, and T10 on Round-1 fixtures."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from an_testkit.r1_fixtures import build_r1_paper_pair

from aletheia_nexus.content.export import write_ai_export
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.research import WorkbenchResearch


def _canonical_evidence_digest(pack: dict) -> str:
    payload = {k: v for k, v in pack.items() if k != "artifact_id"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return "an:evidence:sha256:" + hashlib.sha256(encoded).hexdigest()


def test_r1_03_rollback_rename_a_preserves_unrelated_paper_b_attachments(
    tmp_path: Path,
) -> None:
    """Issue 03 (P1): Rolling back A's rename must leave B's attachment files, registry, and research notes intact."""
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(tmp_path / "fx", library=lib, include_excluded=False)
    paper_a = fx["paper_a"]["row"]
    paper_b = fx["paper_b"]["row"]

    plan_a = lib.preview_rename([paper_a["id"]], "renamed_alpha", folder="alpha_dir")
    op_a = lib.execute_rename(plan_a)
    assert op_a["status"] == "COMPLETED" and op_a["moves"]

    plan_b = lib.preview_rename([paper_b["id"]], "renamed_beta", folder="beta_dir")
    op_b = lib.execute_rename(plan_b)
    assert op_b["status"] == "COMPLETED" and op_b["moves"]

    pre_ws = WorkbenchResearch(lib, tmp_path / "ws_pre")
    try:
        pre_prep = pre_ws.prepare([paper_b["id"]], include_si=True)
        pre_notes = list(pre_prep["documents"][0].get("notes") or [])
        assert len(pre_notes) >= 1
    finally:
        pre_ws.close()

    rb = lib.rollback(op_a["id"])
    assert rb["status"] == "ROLLED_BACK"

    state = json.loads(lib.state_path.read_text(encoding="utf-8"))
    b_att_rows = [
        row
        for row in state["attachments"].values()
        if row.get("parent_id") == paper_b["id"]
    ]
    assert b_att_rows, "Paper B attachments missing from registry after rolling back A"
    for row in b_att_rows:
        assert (lib.root / row["path"]).is_file(), (
            f"Paper B registry path missing on disk after rollback A: {row['path']}"
        )
        assert (lib.root / row["source"]).is_file(), (
            f"Paper B registry source receipt missing on disk after rollback A: {row['source']}"
        )

    reopened = LibraryService(lib.root)
    reopened_b = reopened.get(paper_b["id"])
    assert reopened_b is not None
    assert len(reopened_b["attachments"]) == len(paper_b["attachments"])
    for att in reopened_b["attachments"]:
        assert Path(att["path"]).is_file(), f"Reopened B attachment missing: {att}"
        assert Path(att["source"]).is_file(), f"Reopened B receipt missing: {att}"

    post_ws = WorkbenchResearch(reopened, tmp_path / "ws_post")
    try:
        post_prep = post_ws.prepare([paper_b["id"]], include_si=True)
        assert len(post_prep.get("unparsed") or []) == 0, (
            f"Paper B became unparsed after rolling back A: {post_prep.get('unparsed')}"
        )
        assert len(post_prep["documents"][0].get("notes") or []) == len(pre_notes)
    finally:
        post_ws.close()


@pytest.mark.parametrize("winerror_code", [5, 32])
@pytest.mark.parametrize("writer_kind", ["write_json", "write_ai_export"])
def test_r1_09_engine_and_export_writes_retry_transient_windows_lock(
    tmp_path: Path, winerror_code: int, writer_kind: str
) -> None:
    """Issue 09 (P1): write_json and write_ai_export must retry transient WinError 5/32 on os.replace."""
    target = tmp_path / f"out_{writer_kind}_{winerror_code}.json"
    real_replace = os.replace
    attempts = 0

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            exc = PermissionError(f"Synthetic transient WinError={winerror_code}")
            exc.winerror = winerror_code
            raise exc
        return real_replace(src, dst)

    with patch("os.replace", flaky_replace):
        if writer_kind == "write_json":
            write_json(target, {"status": "ok", "code": winerror_code})
        else:
            write_ai_export(target, json.dumps({"status": "ok", "code": winerror_code}))

    assert attempts >= 2
    assert target.is_file()
    assert json.loads(target.read_text(encoding="utf-8"))["code"] == winerror_code


def test_r1_04_evidence_pack_sha256_covers_tabular_si_and_distinguishes_mixed_packs(
    tmp_path: Path,
) -> None:
    """Issue 04 (P1): PDF-only, PDF+row2, PDF+row3, and pure-tabular packs must have accurate hashes and distinct IDs."""
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(tmp_path / "fx", library=lib, include_excluded=False)
    paper_a = fx["paper_a"]["row"]

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False).get("status") == "COMPLETED"
        hits = ws.search("Alpha", [paper_a["id"]], include_si=True)["hits"]
        pdf_hits = [h for h in hits if not h.get("tabular_si")][:1]
        row2_hits = ws.search(
            fx["paper_a"]["markers"]["csv"], [paper_a["id"]], include_si=True
        )["hits"]
        row3_hits = ws.search(
            f"AN_CSV_A_ROW3_{fx['run_token']}", [paper_a["id"]], include_si=True
        )["hits"]
        assert pdf_hits and row2_hits and row3_hits

        def export_pack(selected_hits: list[dict]) -> dict:
            out_dir = Path(ws.export_evidence(selected_hits)["directory"])
            return json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))

        pack_pdf = export_pack(pdf_hits)
        pack_tab = export_pack(row2_hits)
        pack_mix_a = export_pack(pdf_hits + row2_hits)
        pack_mix_b = export_pack(pdf_hits + row3_hits)

        ids = {
            pack_pdf["artifact_id"],
            pack_mix_a["artifact_id"],
            pack_mix_b["artifact_id"],
        }
        assert len(ids) == 3, (
            f"Expected 3 distinct artifact_id values for PDF, PDF+row2, PDF+row3; got {ids}"
        )

        for label, pack in [
            ("pdf", pack_pdf),
            ("tabular", pack_tab),
            ("mixed_a", pack_mix_a),
            ("mixed_b", pack_mix_b),
        ]:
            assert pack["artifact_id"] == _canonical_evidence_digest(pack), (
                f"{label} pack artifact_id did not match canonical SHA-256 of complete payload"
            )
    finally:
        ws.close()


def test_r1_t10_same_sheet_same_cell_across_papers_binds_exact_attachment_sheet_cell_value(
    tmp_path: Path,
) -> None:
    """T10 (GATE): Citations from Measurements!B2 across Paper A and Paper B must preserve attachment SHA-256, sheet, cell, and literal."""
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(tmp_path / "fx", library=lib, include_excluded=False)
    paper_a = fx["paper_a"]["row"]
    paper_b = fx["paper_b"]["row"]
    att_a = fx["paper_a"]["attachments"]["xlsx"]
    att_b = fx["paper_b"]["attachments"]["xlsx"]
    stem_a = Path(att_a["path"]).stem
    stem_b = Path(att_b["path"]).stem

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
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

        class DualWorkbookProvider:
            identity = {"provider": "offline-t10"}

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
                                                "quote": f"{stem_a}!Measurements!B2=245.17",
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
                                                "quote": f"{stem_b}!Measurements!B2=812.93",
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
                raise AssertionError(f"Unexpected document notes: {notes_text[:200]}")

        receipt = ws.execute(task, consent=True, provider=DualWorkbookProvider())
        assert receipt["status"] == "COMPLETED", f"Execute failed: {receipt}"
        result_paths = list(
            (ws.workspace / "research" / "runs").glob("**/*.result.json")
        )
        assert len(result_paths) >= 1
        citations = [
            c
            for p in result_paths
            for c in json.loads(p.read_text(encoding="utf-8"))["validation"][
                "citations"
            ]
        ]
        assert len(citations) == 2

        for expected_att, expected_val in [(att_a, "245.17"), (att_b, "812.93")]:
            matching = [
                c
                for c in citations
                if expected_val in json.dumps(c, ensure_ascii=False)
            ]
            assert len(matching) == 1, (
                f"Missing citation for value {expected_val}: {citations}"
            )
            cit = matching[0]
            non_quote_payload = json.dumps(
                {k: v for k, v in cit.items() if k != "quote"}, ensure_ascii=False
            )
            assert cit.get("reading") != "page-unverified", (
                f"Tabular cell citation degraded to PDF page-unverified: {cit}"
            )
            assert expected_att["sha256"] in non_quote_payload, (
                f"Citation lacks exact attachment SHA-256 {expected_att['sha256']}: {cit}"
            )
            assert "Measurements" in non_quote_payload and "B2" in non_quote_payload, (
                f"Citation lacks structured sheet/cell coordinates beyond quote: {cit}"
            )
    finally:
        ws.close()
