"""Stage-2 Item 04 core unit & regression tests for canonical evidence packs."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path

import pytest

from aletheia_nexus.content import parse_document
from aletheia_nexus.content.corpus import search_corpus
from aletheia_nexus.content.evidence import (
    EVIDENCE_PACK_SCHEMA,
    build_evidence_pack,
    canonical_evidence_payload,
    compute_evidence_artifact_id,
    evidence_markdown,
    finalize_evidence_pack,
    read_evidence_pack,
    verify_evidence_pack,
)
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.schemas import check_schema_version

FIXTURES_V07 = Path(__file__).resolve().parents[2] / "benchmarks" / "v07_fixtures"
FIXTURES_V08 = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "schemas_v08"
)


def _independent_evidence_sha256(pack: dict[str, object]) -> str:
    payload = {k: v for k, v in pack.items() if k != "artifact_id"}
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return "an:evidence:sha256:" + hashlib.sha256(encoded).hexdigest()


def _make_parsed_corpus(tmp_path: Path) -> Path:
    pdf = register_local_pdf(
        FIXTURES_V07 / "native_article.pdf",
        output_dir=tmp_path,
        title="Canonical Evidence Article",
    )
    parse_document(pdf)
    return tmp_path


def _sample_tabular_entry(
    *,
    hit_id: str = "hit:tab-row-2",
    attachment_id: str = "att_001",
    paper_id: str = "paper_a",
    filename: str = "paper_a_metrics.csv",
    sha256: str = "a" * 64,
    receipt_sha256: str = "b" * 64,
    sheet: str = "paper_a_metrics",
    row: int = 2,
    coordinates: list[str] | None = None,
    text: str = "[paper_a_metrics.csv] paper_a_metrics!A2=Alpha_IrO2 | paper_a_metrics!B2=245.17",
) -> dict[str, object]:
    return {
        "id": hit_id,
        "attachment_id": attachment_id,
        "paper_id": paper_id,
        "filename": filename,
        "sha256": sha256,
        "receipt_sha256": receipt_sha256,
        "sheet": sheet,
        "row": row,
        "coordinates": coordinates
        if coordinates is not None
        else [f"{sheet}!A{row}", f"{sheet}!B{row}"],
        "text": text,
    }


def test_r1_04_distinct_artifact_ids_and_independent_sha256_across_modes(
    tmp_path: Path,
) -> None:
    root = _make_parsed_corpus(tmp_path)
    report = search_corpus(root, "source-linked")
    assert report["hits"]
    selector = [str(report["hits"][0]["number"])]

    row2 = _sample_tabular_entry(
        hit_id="hit:row2",
        row=2,
        coordinates=["metrics!B2", "metrics!A2"],
        text="[metrics.csv] metrics!A2=Alpha | metrics!B2=245.17",
    )
    row3 = _sample_tabular_entry(
        hit_id="hit:row3",
        row=3,
        coordinates=["metrics!A3", "metrics!B3"],
        text="[metrics.csv] metrics!A3=Control | metrics!B3=389.50",
    )

    pack_pdf = build_evidence_pack(root, report=report, selectors=selector)
    pack_pdf_row2 = build_evidence_pack(
        root,
        report=report,
        selectors=selector,
        tabular_evidence=[row2],
    )
    pack_pdf_row3 = build_evidence_pack(
        root,
        report=report,
        selectors=selector,
        tabular_evidence=[row3],
    )
    pack_tab_only = build_evidence_pack(None, tabular_evidence=[row2])

    ids = {
        pack_pdf["artifact_id"],
        pack_pdf_row2["artifact_id"],
        pack_pdf_row3["artifact_id"],
        pack_tab_only["artifact_id"],
    }
    assert len(ids) == 4

    # PDF-only keeps v1 key footprint without injecting tabular metadata.
    assert "tabular_evidence" not in pack_pdf
    assert "tabular_count" not in pack_pdf["size"]

    for label, pack in [
        ("pdf_only", pack_pdf),
        ("pdf_row2", pack_pdf_row2),
        ("pdf_row3", pack_pdf_row3),
        ("tabular_only", pack_tab_only),
    ]:
        assert pack["schema"] == EVIDENCE_PACK_SCHEMA
        assert pack["artifact_id"] == _independent_evidence_sha256(pack), label
        assert pack["artifact_id"] == compute_evidence_artifact_id(pack), label
        verified = verify_evidence_pack(pack)
        assert verified == pack


def test_r1_04_mutations_change_artifact_id_and_fail_verification(
    tmp_path: Path,
) -> None:
    root = _make_parsed_corpus(tmp_path)
    report = search_corpus(root, "source-linked")
    selector = [str(report["hits"][0]["number"])]
    base_row = _sample_tabular_entry()

    baseline = build_evidence_pack(
        root, report=report, selectors=selector, tabular_evidence=[base_row]
    )

    mutations = [
        {"id": "hit:other"},
        {"attachment_id": "att_002"},
        {"paper_id": "paper_b"},
        {"filename": "other.csv"},
        {"sha256": "c" * 64},
        {"receipt_sha256": "d" * 64},
        {"sheet": "Summary"},
        {"row": 9},
        {"coordinates": ["paper_a_metrics!A2", "paper_a_metrics!C2"]},
        {"text": "[paper_a_metrics.csv] mutated measurement"},
    ]
    for patch_fields in mutations:
        mutated_entry = {**base_row, **patch_fields}
        mutated_pack = build_evidence_pack(
            root, report=report, selectors=selector, tabular_evidence=[mutated_entry]
        )
        assert mutated_pack["artifact_id"] != baseline["artifact_id"], patch_fields

    # Changing PDF selection also changes artifact_id
    all_pages_pack = build_evidence_pack(root, tabular_evidence=[base_row])
    zero_ctx_pack = build_evidence_pack(
        root,
        report=report,
        selectors=selector,
        context_pages=0,
        tabular_evidence=[base_row],
    )
    assert all_pages_pack["artifact_id"] != baseline["artifact_id"]
    if (
        baseline["included"][0]["pages_requested"]
        != zero_ctx_pack["included"][0]["pages_requested"]
    ):
        assert zero_ctx_pack["artifact_id"] != baseline["artifact_id"]

    # Post-finalization tampering without re-sealing is rejected by verify_evidence_pack
    tampered = copy.deepcopy(baseline)
    tampered["tabular_evidence"][0]["text"] = "tampered"
    with pytest.raises(ValueError, match="artifact_id does not match"):
        verify_evidence_pack(tampered)

    # Attaching tabular_evidence onto a previously sealed PDF-only pack must fail verification
    pdf_only = build_evidence_pack(root, report=report, selectors=selector)
    hybrid_unsealed = copy.deepcopy(pdf_only)
    hybrid_unsealed["tabular_evidence"] = [base_row]
    with pytest.raises(ValueError, match="artifact_id does not match"):
        verify_evidence_pack(hybrid_unsealed)


def test_r1_04_deterministic_canonical_ordering_across_reexports(
    tmp_path: Path,
) -> None:
    root = _make_parsed_corpus(tmp_path)
    pdf2 = register_local_pdf(
        FIXTURES_V07 / "two_column_article.pdf",
        output_dir=root,
        title="Second Article",
    )
    parse_document(pdf2)

    report = search_corpus(root, "article")
    if len(report["hits"]) < 2:
        report = search_corpus(root, "the", mode="or")
    selectors_fwd = [str(h["number"]) for h in report["hits"][:2]]
    selectors_rev = list(reversed(selectors_fwd))

    row2 = _sample_tabular_entry(
        hit_id="hit:row2",
        row=2,
        coordinates=["Measurements!B2", "Measurements!A2"],
        text="row2 value",
    )
    row3 = _sample_tabular_entry(
        hit_id="hit:row3",
        row=3,
        coordinates=["Measurements!C3", "Measurements!A3"],
        text="row3 value",
    )
    row2_permuted_coords = {
        **row2,
        "coordinates": ["Measurements!A2", "Measurements!B2"],
    }

    pack_a = build_evidence_pack(
        root,
        report=report,
        selectors=selectors_fwd,
        tabular_evidence=[row3, row2],
    )
    pack_b = build_evidence_pack(
        root,
        report=report,
        selectors=selectors_rev,
        tabular_evidence=[row2_permuted_coords, row3, row2_permuted_coords],
    )
    assert pack_a == pack_b
    assert pack_a["artifact_id"] == pack_b["artifact_id"]
    assert [t["row"] for t in pack_a["tabular_evidence"]] == [2, 3]
    assert pack_a["tabular_evidence"][0]["coordinates"] == [
        "Measurements!A2",
        "Measurements!B2",
    ]
    assert evidence_markdown(pack_a) == evidence_markdown(pack_b)


def test_r1_04_size_stats_budget_and_markdown_consistency(tmp_path: Path) -> None:
    root = _make_parsed_corpus(tmp_path)
    report = search_corpus(root, "source-linked")
    selector = [str(report["hits"][0]["number"])]

    row2 = _sample_tabular_entry(
        hit_id="hit:row2",
        row=2,
        text="1234567890",
    )
    row3 = _sample_tabular_entry(
        hit_id="hit:row3",
        row=3,
        text="ABCDEFGHIJKLMNO",
    )

    pdf_only = build_evidence_pack(root, report=report, selectors=selector)
    pdf_chars = pdf_only["size"]["text_characters"]

    hybrid = build_evidence_pack(
        root,
        report=report,
        selectors=selector,
        tabular_evidence=[row2, row3],
    )
    tab_chars = len(row2["text"]) + len(row3["text"])
    expected_total = pdf_chars + tab_chars
    assert hybrid["size"]["pdf_text_characters"] == pdf_chars
    assert hybrid["size"]["tabular_text_characters"] == tab_chars
    assert hybrid["size"]["text_characters"] == expected_total
    assert hybrid["size"]["approximate_tokens"] == math.ceil(expected_total / 3)
    assert hybrid["size"]["tabular_count"] == 2

    md = evidence_markdown(hybrid)
    assert f"Evidence ID: {hybrid['artifact_id']}" in md
    assert (
        f"Text characters: {expected_total}; approximate tokens: {math.ceil(expected_total / 3)}; tabular evidence entries: 2"
        in md
    )
    assert "## Tabular SI evidence" in md
    for item in hybrid["tabular_evidence"]:
        assert item["filename"] in md
        assert item["sha256"] in md
        assert item["receipt_sha256"] in md
        assert item["paper_id"] in md
        assert item["attachment_id"] in md
        assert item["text"] in md
        for coord in item["coordinates"]:
            assert coord in md

    # Pure-tabular markdown and size consistency
    tab_only = build_evidence_pack(None, tabular_evidence=[row2])
    assert tab_only["size"]["pdf_text_characters"] == 0
    assert tab_only["size"]["tabular_text_characters"] == len(row2["text"])
    assert tab_only["size"]["text_characters"] == len(row2["text"])
    assert tab_only["size"]["tabular_count"] == 1
    tab_md = evidence_markdown(tab_only)
    assert f"Evidence ID: {tab_only['artifact_id']}" in tab_md
    assert "tabular evidence entries: 1" in tab_md
    assert row2["text"] in tab_md

    # Budget enforcement skips tabular rows that do not fit
    tight_pack = build_evidence_pack(
        None,
        tabular_evidence=[row2, row3],
        max_characters=len(row2["text"]),
    )
    assert len(tight_pack["tabular_evidence"]) == 1
    assert tight_pack["tabular_evidence"][0]["id"] == "hit:row2"
    assert len(tight_pack["skipped"]) == 1
    assert tight_pack["skipped"][0]["id"] == "hit:row3"
    assert tight_pack["size"]["text_characters"] == len(row2["text"])
    verify_evidence_pack(tight_pack)


def test_r1_04_finalize_canonical_payload_and_error_guards() -> None:
    tab = _sample_tabular_entry(coordinates=["S!B2", "S!A2"], text="val=42")
    raw_pack = {
        "schema": EVIDENCE_PACK_SCHEMA,
        "scope": "selected_search_results",
        "query": None,
        "selected_hit_ids": ["hit:tab-row-2"],
        "context_pages": 1,
        "included": [],
        "skipped": [],
        "tabular_evidence": [tab],
        "artifact_id": "an:evidence:sha256:" + "0" * 64,
    }
    raw_before = copy.deepcopy(raw_pack)
    finalized = finalize_evidence_pack(raw_pack)
    assert raw_pack == raw_before  # non-mutating
    assert finalized["artifact_id"] == _independent_evidence_sha256(finalized)
    assert canonical_evidence_payload(finalized) == {
        k: v for k, v in finalized.items() if k != "artifact_id"
    }
    verify_evidence_pack(finalized)

    # Rejects bare string coordinates, invalid rows, NaN, and empty corpus without tabular_evidence
    with pytest.raises(ValueError):
        build_evidence_pack(None)
    with pytest.raises(ValueError, match="coordinates"):
        build_evidence_pack(None, tabular_evidence=[{**tab, "coordinates": "S!A2"}])
    with pytest.raises(ValueError, match="row"):
        build_evidence_pack(None, tabular_evidence=[{**tab, "row": True}])
    with pytest.raises(ValueError):
        compute_evidence_artifact_id({**finalized, "extra": float("nan")})


def test_r1_04_historical_v1_packs_and_v08_fixtures_read_without_mutation(
    tmp_path: Path,
) -> None:
    root = _make_parsed_corpus(tmp_path / "corpus")
    legacy_pdf_pack = build_evidence_pack(root)

    # Simulate a historical v1 PDF-only file written on disk
    legacy_path = tmp_path / "legacy_evidence.json"
    legacy_bytes = (
        json.dumps(legacy_pdf_pack, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    legacy_path.write_bytes(legacy_bytes)
    disk_sha_before = hashlib.sha256(legacy_path.read_bytes()).hexdigest()

    loaded = read_evidence_pack(legacy_path)
    assert loaded == legacy_pdf_pack
    assert check_schema_version(loaded, "evidence-pack") == legacy_pdf_pack
    assert "Evidence ID: " + legacy_pdf_pack["artifact_id"] in evidence_markdown(loaded)
    assert hashlib.sha256(legacy_path.read_bytes()).hexdigest() == disk_sha_before

    # Legacy tabular v1 pack without receipt_sha256 / attachment_id / tabular_count
    legacy_tab_payload = {
        "schema": EVIDENCE_PACK_SCHEMA,
        "scope": "selected_search_results",
        "query": None,
        "selected_hit_ids": ["hit:legacy-tab"],
        "context_pages": 1,
        "coverage": {
            "completed": 0,
            "partial": 0,
            "failed": 0,
            "searched_documents": 0,
            "unsearched": [],
            "duplicates": [],
            "partial_documents": [],
            "complete": True,
        },
        "included": [],
        "skipped": [],
        "size": {
            "text_characters": 12,
            "approximate_tokens": 4,
            "token_estimate_method": "characters / 3; model-dependent estimate",
            "character_budget": None,
        },
        "notes": ["Legacy tabular v1 note."],
        "tabular_evidence": [
            {
                "id": "hit:legacy-tab",
                "paper_id": "paper_legacy",
                "filename": "legacy.csv",
                "sha256": "e" * 64,
                "sheet": "legacy",
                "row": 2,
                "coordinates": ["legacy!A2"],
                "text": "legacy value",
            }
        ],
    }
    legacy_tab_payload["artifact_id"] = _independent_evidence_sha256(legacy_tab_payload)
    legacy_tab_path = tmp_path / "legacy_tabular_evidence.json"
    legacy_tab_path.write_text(
        json.dumps(legacy_tab_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tab_sha_before = hashlib.sha256(legacy_tab_path.read_bytes()).hexdigest()
    loaded_tab = read_evidence_pack(legacy_tab_path)
    assert loaded_tab == legacy_tab_payload
    assert "legacy.csv" in evidence_markdown(loaded_tab)
    assert hashlib.sha256(legacy_tab_path.read_bytes()).hexdigest() == tab_sha_before

    # Frozen v0.8 schema fixtures remain byte-identical and readable
    v08_before = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(FIXTURES_V08.glob("*.json"))
    }
    assert len(v08_before) == 13
    for path in sorted(FIXTURES_V08.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(payload.get("schema"), str)
    v08_after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(FIXTURES_V08.glob("*.json"))
    }
    assert v08_after == v08_before
