"""Regression tests for Issue 03 (P1): Scoped Library Rollback."""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest
from an_testkit.library import make_attachment, make_verified_paper

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.services.library import _write
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.research import WorkbenchResearch


def _make_pair(tmp_path: Path) -> tuple[LibraryService, dict, dict]:
    lib = LibraryService(tmp_path / "lib")
    paper_a = make_verified_paper(
        lib,
        doi="10.5555/r1.03.alpha",
        title="Electrocatalyst Alpha Study",
        filename="paper_a.pdf",
    )
    make_attachment(
        paper_a,
        suffix=".csv",
        role="SOURCE_DATA",
        content=b"sample,value,marker\nalpha,245.17,ALPHA_CSV_MARKER\n",
        filename="paper_a_si.csv",
        library=lib,
    )
    paper_b = make_verified_paper(
        lib,
        doi="10.5555/r1.03.beta",
        title="Photocatalyst Beta Study",
        filename="paper_b.pdf",
    )
    make_attachment(
        paper_b,
        suffix=".csv",
        role="SOURCE_DATA",
        content=b"sample,value,marker\nbeta,812.93,BETA_CSV_MARKER\n",
        filename="paper_b_si.csv",
        library=lib,
    )
    return lib, lib.get(paper_a["id"]), lib.get(paper_b["id"])


def _snapshot_paper_files(lib: LibraryService, paper_id: str) -> dict[str, bytes]:
    row = lib.get(paper_id)
    assert row is not None
    files: dict[str, bytes] = {
        "pdf": Path(row["pdf_path"]).read_bytes(),
        "sidecar": Path(row["sidecar_path"]).read_bytes(),
    }
    for att in row["attachments"]:
        key = Path(att["path"]).suffix.lstrip(".") + ":" + att["role"]
        files[f"att:{key}:file"] = Path(att["path"]).read_bytes()
        if att.get("source"):
            files[f"att:{key}:source"] = Path(att["source"]).read_bytes()
        if att.get("sidecar_path"):
            files[f"att:{key}:sidecar"] = Path(att["sidecar_path"]).read_bytes()
    return files


def test_r1_03a_scoped_rollback_restores_a_and_preserves_b_across_reopen_and_research(
    tmp_path: Path,
) -> None:
    """03-A: Rename A -> rename B -> rollback A -> reopen LibraryService & WorkbenchResearch.

    Verifies A is fully restored (PDF, CSV SI, .attachment.json, sidecar, search,
    prepare, export_evidence) and B remains intact at its new location, while
    subsequent edits to tags, translations, selection, and collections survive.
    """
    lib, paper_a, paper_b = _make_pair(tmp_path)
    make_attachment(
        paper_b,
        suffix=".tsv",
        role="SOURCE_DATA",
        content=b"wavelength_nm\th2_umol_h\tmarker\n420\t812.93\tBETA_TSV_MARKER\n",
        filename="paper_b_kinetics.tsv",
        library=lib,
    )
    paper_b = lib.get(paper_b["id"])
    assert paper_b is not None and len(paper_b["attachments"]) >= 2

    ws_init = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert (
            ws_init.parse([paper_a["id"], paper_b["id"]], include_si=False).get(
                "status"
            )
            == "COMPLETED"
        )
    finally:
        ws_init.close()

    a_before_bytes = _snapshot_paper_files(lib, paper_a["id"])
    a_orig_pdf = paper_a["pdf_path"]
    a_orig_csv = paper_a["attachments"][0]["path"]
    a_orig_csv_source = paper_a["attachments"][0]["source"]

    plan_a = lib.preview_rename([paper_a["id"]], "renamed_alpha", folder="alpha_dir")
    op_a = lib.execute_rename(plan_a)
    assert op_a["status"] == "COMPLETED"
    a_att_ids = {att["id"] for att in paper_a["attachments"]}
    b_att_ids = {att["id"] for att in paper_b["attachments"]}
    assert set(op_a["attachment_moves"]) == a_att_ids
    assert not (set(op_a["attachment_moves"]) & b_att_ids)
    assert set(op_a["paper_moves"]) == {paper_a["id"]}

    plan_b = lib.preview_rename([paper_b["id"]], "renamed_beta", folder="beta_dir")
    op_b = lib.execute_rename(plan_b)
    assert op_b["status"] == "COMPLETED"
    b_moved_row = lib.get(paper_b["id"])
    assert b_moved_row is not None
    b_after_bytes = _snapshot_paper_files(lib, paper_b["id"])
    b_moved_pdf = b_moved_row["pdf_path"]
    b_moved_by_id = {att["id"]: att for att in b_moved_row["attachments"]}

    pre_ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        pre_prep = pre_ws.prepare([paper_b["id"]], include_si=True)
        pre_notes = list(pre_prep["documents"][0].get("notes") or [])
        assert len(pre_notes) >= 1
    finally:
        pre_ws.close()

    # Subsequent edits after op_a: tags on B, translations/metadata on A & B,
    # selection, and collections.
    lib.update_tags([paper_b["id"]], add=["post-move-tag"])
    lib.update_metadata(
        paper_a["id"],
        title_zh="甲论文后续译名",
        custom_name="甲保留编辑",
        translation={"confirmed": True, "source": "manual"},
    )
    lib.update_metadata(
        paper_b["id"],
        title_zh="乙论文后续译名",
        custom_name="乙保留编辑",
        translation={"confirmed": True, "source": "manual"},
    )
    lib.set_selection([paper_a["id"], paper_b["id"]])
    lib.save_collection("后续集合", [paper_b["id"]])

    rb = lib.rollback(op_a["id"])
    assert rb["status"] == "ROLLED_BACK"

    raw_state = json.loads(lib.state_path.read_text(encoding="utf-8"))
    b_att_rows = [
        row
        for row in raw_state["attachments"].values()
        if row.get("parent_id") == paper_b["id"]
    ]
    assert len(b_att_rows) == len(paper_b["attachments"])
    for row in b_att_rows:
        assert (lib.root / row["path"]).is_file(), (
            f"Paper B registry path missing on disk after rollback A: {row['path']}"
        )
        assert (lib.root / row["source"]).is_file(), (
            f"Paper B registry source receipt missing on disk after rollback A: {row['source']}"
        )

    # Reopen both LibraryService and WorkbenchResearch cleanly.
    reopened_lib = LibraryService(lib.root)
    reopened_a = reopened_lib.get(paper_a["id"])
    reopened_b = reopened_lib.get(paper_b["id"])
    assert reopened_a is not None and reopened_b is not None

    # Paper A restored at original paths with identical bytes and sidecars.
    assert reopened_a["pdf_path"] == a_orig_pdf
    assert Path(reopened_a["pdf_path"]).is_file()
    assert Path(reopened_a["sidecar_path"]).is_file()
    a_restored_csv = reopened_a["attachments"][0]
    assert a_restored_csv["path"] == a_orig_csv
    assert a_restored_csv["source"] == a_orig_csv_source
    assert a_restored_csv["source_status"] == "PRESENT"
    assert _snapshot_paper_files(reopened_lib, paper_a["id"]) == a_before_bytes
    assert not Path(op_a["preview"]["items"][0]["new_path"]).exists()

    # Paper B intact at new location with identical bytes and sidecars.
    assert reopened_b["pdf_path"] == b_moved_pdf
    assert Path(reopened_b["pdf_path"]).is_file()
    assert Path(reopened_b["sidecar_path"]).is_file()
    assert len(reopened_b["attachments"]) == len(paper_b["attachments"])
    for b_reopened_att in reopened_b["attachments"]:
        b_moved_att = b_moved_by_id[b_reopened_att["id"]]
        assert b_reopened_att["path"] == b_moved_att["path"]
        assert b_reopened_att["source"] == b_moved_att["source"]
        assert b_reopened_att["source_status"] == "PRESENT"
        assert Path(b_reopened_att["path"]).is_file()
        assert Path(b_reopened_att["source"]).is_file()
    assert _snapshot_paper_files(reopened_lib, paper_b["id"]) == b_after_bytes

    # Subsequent edits preserved.
    assert "post-move-tag" in reopened_b["tags"]
    assert reopened_a["title_zh"] == "甲论文后续译名"
    assert reopened_a["custom_name"] == "甲保留编辑"
    assert reopened_b["title_zh"] == "乙论文后续译名"
    assert reopened_b["custom_name"] == "乙保留编辑"
    assert reopened_lib.selection() == [paper_a["id"], paper_b["id"]]
    assert reopened_lib.collections()["后续集合"] == [paper_b["id"]]

    # Verify search, prepare, and export_evidence for BOTH A and B after reopen.
    reopened_ws = WorkbenchResearch(reopened_lib, tmp_path / "ws")
    try:
        # Paper A
        a_pdf_hits = reopened_ws.search(
            "Electrocatalyst Alpha", [paper_a["id"]], include_si=True
        )["hits"]
        a_csv_hits = reopened_ws.search(
            "ALPHA_CSV_MARKER", [paper_a["id"]], include_si=True
        )["hits"]
        assert a_pdf_hits and a_csv_hits
        a_prep = reopened_ws.prepare([paper_a["id"]], include_si=True)
        assert not a_prep.get("unparsed")
        a_notes = "\n".join(a_prep["documents"][0].get("notes") or [])
        assert "ALPHA_CSV_MARKER" in a_notes
        a_ev_dir = Path(
            reopened_ws.export_evidence(a_pdf_hits[:1] + a_csv_hits[:1])["directory"]
        )
        assert (a_ev_dir / "evidence.json").is_file()
        assert (a_ev_dir / "evidence.md").is_file()

        # Paper B
        b_pdf_hits = reopened_ws.search(
            "Photocatalyst Beta", [paper_b["id"]], include_si=True
        )["hits"]
        b_csv_hits = reopened_ws.search(
            "BETA_CSV_MARKER", [paper_b["id"]], include_si=True
        )["hits"]
        assert b_pdf_hits and b_csv_hits
        b_prep = reopened_ws.prepare([paper_b["id"]], include_si=True)
        assert not b_prep.get("unparsed")
        assert len(b_prep["documents"][0].get("notes") or []) == len(pre_notes)
        b_notes = "\n".join(b_prep["documents"][0].get("notes") or [])
        assert "BETA_CSV_MARKER" in b_notes
        assert "BETA_TSV_MARKER" in b_notes
        b_ev_dir = Path(
            reopened_ws.export_evidence(b_pdf_hits[:1] + b_csv_hits[:1])["directory"]
        )
        assert (b_ev_dir / "evidence.json").is_file()
        assert (b_ev_dir / "evidence.md").is_file()
    finally:
        reopened_ws.close()


def test_r1_03b_preserves_attachments_added_after_operation(tmp_path: Path) -> None:
    """03-B: Attachments added to B (or A) after A's rename must survive A's rollback."""
    lib, paper_a, paper_b = _make_pair(tmp_path)

    op_a = lib.execute_rename(
        lib.preview_rename([paper_a["id"]], "renamed_alpha", folder="alpha_dir")
    )
    assert op_a["status"] == "COMPLETED"

    new_b_csv = tmp_path / "later_b.csv"
    new_b_csv.write_text("col,val\nlater_b,99\n", encoding="utf-8")
    added_b = lib.import_attachment(paper_b["id"], new_b_csv, role="SOURCE_DATA")

    new_a_csv = tmp_path / "later_a.csv"
    new_a_csv.write_text("col,val\nlater_a,77\n", encoding="utf-8")
    added_a = lib.import_attachment(paper_a["id"], new_a_csv, role="SOURCE_DATA")

    rb = lib.rollback(op_a["id"])
    assert rb["status"] == "ROLLED_BACK"

    reopened = LibraryService(lib.root)
    b_row = reopened.get(paper_b["id"])
    a_row = reopened.get(paper_a["id"])
    assert b_row is not None and a_row is not None
    assert any(att["id"] == added_b["id"] for att in b_row["attachments"])
    assert any(att["id"] == added_a["id"] for att in a_row["attachments"])
    assert Path(added_b["path"]).is_file()
    assert Path(added_b["source"]).is_file()
    assert Path(added_a["path"]).is_file()
    assert Path(added_a["source"]).is_file()


def test_r1_03b_conflict_when_same_item_moved_again_aborts_without_overwriting(
    tmp_path: Path,
) -> None:
    """03-B: Rolling back A after A (or its attachment) was moved again must fail closed."""
    lib, paper_a, _ = _make_pair(tmp_path)

    op_a1 = lib.execute_rename(
        lib.preview_rename([paper_a["id"]], "alpha_step1", folder="step1")
    )
    assert op_a1["status"] == "COMPLETED"

    op_a2 = lib.execute_rename(
        lib.preview_rename([paper_a["id"]], "alpha_step2", folder="step2")
    )
    assert op_a2["status"] == "COMPLETED"

    state_before_conflict = lib.state_path.read_bytes()
    step2_row = lib.get(paper_a["id"])
    assert step2_row is not None
    step2_bytes = _snapshot_paper_files(lib, paper_a["id"])

    # Even if an unrelated/new file sits at step1's target, registry conflict must
    # block rollback before mutating files or registry.
    step1_pdf = Path(op_a1["preview"]["items"][0]["new_path"])
    step1_pdf.parent.mkdir(parents=True, exist_ok=True)
    step1_pdf.write_bytes(b"newer-unrelated-file")

    rb = lib.rollback(op_a1["id"])
    assert rb["status"] == "ROLLBACK_REQUIRED"
    assert rb["errors"]
    assert lib.state_path.read_bytes() == state_before_conflict
    assert step1_pdf.read_bytes() == b"newer-unrelated-file"
    assert not Path(paper_a["pdf_path"]).exists()
    assert _snapshot_paper_files(lib, paper_a["id"]) == step2_bytes

    # Repeated attempt remains ROLLBACK_REQUIRED without false ROLLED_BACK.
    rb2 = lib.rollback(op_a1["id"])
    assert rb2["status"] == "ROLLBACK_REQUIRED"
    assert lib.state_path.read_bytes() == state_before_conflict


def test_r1_03b_conflict_on_target_collision_and_idempotent_repeated_rollback(
    tmp_path: Path,
) -> None:
    """03-B: Conflicting file at original destination blocks rollback; valid rollback is idempotent."""
    lib, paper_a, _ = _make_pair(tmp_path)
    orig_pdf = Path(paper_a["pdf_path"])

    op_a = lib.execute_rename(
        lib.preview_rename([paper_a["id"]], "alpha_moved", folder="moved")
    )
    assert op_a["status"] == "COMPLETED"

    # Place a conflicting file at A's original path before rollback.
    orig_pdf.parent.mkdir(parents=True, exist_ok=True)
    orig_pdf.write_bytes(b"conflicting-newer-content")
    state_before = lib.state_path.read_bytes()

    rb_conflict = lib.rollback(op_a["id"])
    assert rb_conflict["status"] == "ROLLBACK_REQUIRED"
    assert orig_pdf.read_bytes() == b"conflicting-newer-content"
    assert Path(op_a["preview"]["items"][0]["new_path"]).is_file()
    assert lib.state_path.read_bytes() == state_before

    # Remove the conflicting file and retry rollback -> succeeds cleanly.
    orig_pdf.unlink()
    rb_ok = lib.rollback(op_a["id"])
    assert rb_ok["status"] == "ROLLED_BACK"
    assert orig_pdf.is_file()
    assert not Path(op_a["preview"]["items"][0]["new_path"]).exists()

    # Repeated rollback is strictly idempotent.
    state_after = lib.state_path.read_bytes()
    journal_path = lib._journal_path(op_a["id"])
    journal_after = journal_path.read_bytes()
    rb_repeat = lib.rollback(op_a["id"])
    assert rb_repeat["status"] == "ROLLED_BACK"
    assert lib.state_path.read_bytes() == state_after
    assert journal_path.read_bytes() == journal_after


def test_r1_03b_legacy_journal_with_absolute_paths_and_ambiguity_fail_closed(
    tmp_path: Path,
) -> None:
    """03-B: Legacy journals without attachment_moves normalize relative & absolute paths and fail closed on ambiguity."""
    lib, paper_a, paper_b = _make_pair(tmp_path)

    op_a = lib.execute_rename(
        lib.preview_rename([paper_a["id"]], "alpha_legacy", folder="alpha_dir")
    )
    assert op_a["status"] == "COMPLETED"
    op_b = lib.execute_rename(
        lib.preview_rename([paper_b["id"]], "beta_intact", folder="beta_dir")
    )
    assert op_b["status"] == "COMPLETED"

    # Rewrite op_a journal to simulate a pre-fix legacy journal:
    # - strip attachment_moves and paper_moves
    # - convert metadata_before["attachments"] paths for A to legacy absolute paths
    #   (with mixed slashes and drive-letter case variation on Windows)
    journal_path = lib._journal_path(op_a["id"])
    legacy_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    legacy_journal.pop("attachment_moves", None)
    legacy_journal.pop("paper_moves", None)

    def _to_legacy_abs(rel_or_abs: str | None) -> str | None:
        if not rel_or_abs:
            return rel_or_abs
        abs_str = str(lib.path(rel_or_abs))
        if len(abs_str) >= 2 and abs_str[1] == ":":
            abs_str = abs_str[0].lower() + abs_str[1:]
        return abs_str.replace("\\", "/")

    for att in legacy_journal["metadata_before"]["attachments"].values():
        if att.get("parent_id") == paper_a["id"]:
            att["path"] = _to_legacy_abs(att.get("path"))
            att["sidecar"] = _to_legacy_abs(att.get("sidecar"))
            att["source"] = _to_legacy_abs(att.get("source"))
    for move in legacy_journal["moves"]:
        move["source"] = _to_legacy_abs(move["source"])
        move["target"] = _to_legacy_abs(move["target"])
    _write(journal_path, legacy_journal)

    # First inject an ownership ambiguity in a copy of the journal and confirm fail-closed.
    ambiguous_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    first_a_att = next(
        att
        for att in ambiguous_journal["metadata_before"]["attachments"].values()
        if att.get("parent_id") == paper_a["id"]
    )
    first_a_att["parent_id"] = paper_b["id"]
    _write(journal_path, ambiguous_journal)
    state_before_fail = lib.state_path.read_bytes()
    rb_ambig = LibraryService(lib.root).rollback(op_a["id"])
    assert rb_ambig["status"] == "ROLLBACK_REQUIRED"
    assert lib.state_path.read_bytes() == state_before_fail

    # Restore valid legacy ownership and verify rollback succeeds cleanly while
    # preserving Paper B at beta_dir.
    _write(journal_path, legacy_journal)
    rb_ok = LibraryService(lib.root).rollback(op_a["id"])
    assert rb_ok["status"] == "ROLLED_BACK"

    reopened = LibraryService(lib.root)
    reopened_a = reopened.get(paper_a["id"])
    reopened_b = reopened.get(paper_b["id"])
    assert reopened_a is not None and reopened_b is not None
    assert reopened_a["pdf_path"] == paper_a["pdf_path"]
    assert reopened_b["folder"] == "beta_dir"
    for att in reopened_b["attachments"]:
        assert Path(att["path"]).is_file()
        assert Path(att["source"]).is_file()
    # Legacy absolute paths from metadata_before were preserved for A's attachments.
    state_after = reopened._load()
    for att_id, att in state_after["attachments"].items():
        if att.get("parent_id") == paper_a["id"]:
            assert (
                att["path"]
                == legacy_journal["metadata_before"]["attachments"][att_id]["path"]
            )


def test_r1_03b_interrupted_promotion_and_exfat_copy_fallback_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """03-B: Interrupted move recovery & exFAT copy fallback restore A without harming B."""
    import aletheia_nexus.services.library as lib_mod

    lib, paper_a, paper_b = _make_pair(tmp_path)

    # Simulate exFAT / cross-device link failure for both execute_rename and rollback.
    def exfat_link_denied(src, dst):
        exc = OSError(errno.EXDEV, "simulated exFAT no hardlinks")
        exc.winerror = 50
        raise exc

    monkeypatch.setattr(lib_mod.os, "link", exfat_link_denied)

    plan_a = lib.preview_rename([paper_a["id"]], "exfat_alpha", folder="alpha_dir")
    op_a = lib.execute_rename(plan_a)
    assert op_a["status"] == "COMPLETED"

    # Simulate an interrupted RUNNING move for Paper B where stage & target both exist
    # (crash between _link_or_verified_copy and stage.unlink()).
    plan_b = lib.preview_rename([paper_b["id"]], "interrupted_beta", folder="beta_dir")
    b_moves = []
    for m in plan_b["items"][0]["moves"]:
        src = Path(m["source"])
        stage = src.with_name(".an-move-interrupted-" + src.name)
        b_moves.append(
            {
                **m,
                "stage": str(stage),
                "state": "PROMOTING",
            }
        )
    interrupted_id = "rename_interrupted01"
    interrupted_journal = {
        "schema": "aletheia-nexus/file-operation/v1",
        "id": interrupted_id,
        "status": "RUNNING",
        "created_at": "2026-12-13T00:00:00+00:00",
        "root": str(lib.root),
        "preview": plan_b,
        "moves": b_moves,
        "metadata_before": lib._load(),
        "errors": [],
    }
    jpath = lib._journal_path(interrupted_id)
    _write(jpath, interrupted_journal)
    for m in b_moves:
        src = Path(m["source"])
        stage = Path(m["stage"])
        target = Path(m["target"])
        src.rename(stage)
        target.parent.mkdir(parents=True, exist_ok=True)
        lib_mod._link_or_verified_copy(stage, target, expected_sha256=m["sha256"])

    # operations() detects stale RUNNING journal -> marks ROLLBACK_REQUIRED.
    ops = lib.operations()
    marked = next(o for o in ops if o["id"] == interrupted_id)
    assert marked["status"] == "ROLLBACK_REQUIRED"

    # Recover interrupted B move via exFAT copy fallback, leaving A intact.
    rb_b = lib.rollback(interrupted_id)
    assert rb_b["status"] == "ROLLED_BACK"
    assert not list(lib.root.rglob(".an-move-*"))
    assert Path(paper_b["pdf_path"]).is_file()
    for att in paper_b["attachments"]:
        assert Path(att["path"]).is_file()
        assert sha256_file(Path(att["path"])) == att["sha256"]

    # Now rollback A via exFAT copy fallback as well.
    rb_a = lib.rollback(op_a["id"])
    assert rb_a["status"] == "ROLLED_BACK"
    assert Path(paper_a["pdf_path"]).is_file()
    for att in paper_a["attachments"]:
        assert Path(att["path"]).is_file()
        assert sha256_file(Path(att["path"])) == att["sha256"]
