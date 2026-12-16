"""P3 regressions: schema-scoped storage relocation and MCP standalone SI binding."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.research import save_fixture_result
from an_testkit.workbench import wait_job

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.models import PaperMetadata
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.research_app import ResearchApplication
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.services.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.storage_paths import (
    PathPreferences,
    StoragePaths,
    relocate_path,
    relocate_values,
)
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.research import WorkbenchResearch

REPO_ROOT = Path(__file__).resolve().parents[2]


def _close_ctx(ctx) -> None:
    ctx.jobs.close(wait=True)
    ctx.research.close()


def _snapshot_tree(roots: list[Path]) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for root in roots:
        if not root.exists():
            continue
        for entry in sorted(root.rglob("*")):
            if entry.is_file() and entry.name not in {
                "library.lock",
                ".owner.lock",
                ".owner",
            }:
                snapshot[str(entry)] = sha256_file(entry)
    return snapshot


def _make_verified_paper(
    library_root: Path,
    filename: str,
    *,
    doi: str,
    title: str,
    body_text: str,
    status: str = "VERIFIED",
    identity_status: str = "MATCH",
) -> Path:
    pdf = library_root / filename
    write_pdf(
        pdf,
        [[(50, 730, 14, title), (50, 680, 12, doi), (50, 640, 12, body_text)]],
        title=title,
    )
    register_local_pdf(pdf, output_dir=library_root, doi=doi, title=title)
    sidecar = acquisition_sidecar_path(pdf)
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    record["schema"] = "aletheia-nexus/acquisition-record/v1"
    record["status"] = status
    record["target"]["doi"] = doi
    record["target"]["article_id"] = f"doi:{doi}"
    record["identity_validation"]["status"] = identity_status
    sidecar.write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return pdf


def _pool_standalone_si(
    library: LibraryService,
    *,
    doi: str,
    title: str,
    files: dict[str, tuple[str, bytes]],
    page_url: str = "https://www.nature.com/articles/p3-standalone-fixture",
) -> dict:
    service = StandaloneSupplementService(library)
    links = "".join(
        f'<a href="/{fname}">{label}</a>' for fname, (label, _body) in files.items()
    )
    html_body = f'<meta name="citation_doi" content="{doi}">{links}'
    bodies = {fname: body for fname, (_label, body) in files.items()}

    def fetch(url: str, *, output_dir, **_):
        fname = url.rsplit("/", 1)[-1].split("?", 1)[0]
        part = Path(output_dir) / (uuid4().hex + ".part")
        part.write_bytes(bodies[fname])
        return SimpleNamespace(
            local_path=part,
            final_url=url,
            sha256=sha256_file(part),
            content_type="application/octet-stream",
        )

    meta = PaperMetadata(
        doi,
        title,
        (),
        None,
        (),
        None,
        None,
        None,
        "journal-article",
        None,
        None,
        None,
        page_url,
    )
    return service.acquire(
        doi,
        metadata_lookup=lambda _: meta,
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html_body,
            final_url=page_url,
            body_truncated=False,
            redirects=(),
        ),
        file_fetch=fetch,
    )


def _pdf_bytes_with_text(tmp_path: Path, name: str, title: str, text: str) -> bytes:
    path = tmp_path / name
    write_pdf(path, [[(50, 720, 14, title), (50, 670, 12, text)]], title=title)
    return path.read_bytes()


# ---------------------------------------------------------------------------
# Section 3.E: Schema-scoped storage migration projection
# ---------------------------------------------------------------------------


def test_relocate_values_schema_scoped_projection_preserves_narrative_and_unknown_fields(
    tmp_path: Path,
):
    old_ws = tmp_path / "workspace"
    new_ws = tmp_path / "relocated-workspace"
    old_file = old_ws / "baseline.txt"
    new_file = new_ws / "baseline.txt"
    raw = str(old_file)
    relocated = str(new_file)
    relocations = {str(old_ws): str(new_ws)}

    # Top-level bare absolute path string still relocates cleanly.
    assert relocate_values(raw, relocations) == relocated
    assert relocate_values("relative/path.txt", relocations) == "relative/path.txt"

    receipt = {
        "schema": "aletheia-nexus/workbench-task/v1",
        "id": "job123",
        "kind": "research",
        "label": raw,
        "items": [
            {"id": raw, "pdf": raw, "sidecar": raw, "artifact": raw, "notes": [raw]},
            raw,
        ],
        "parameters": {
            "objective": raw,
            "goal": raw,
            "title": raw,
            "title_zh": raw,
            "title_original": raw,
            "tags": [raw],
            "query": raw,
            "library": raw,
            "root": raw,
            "checkpoint": raw,
            "unknown_text": raw,
            "unknown_list": [raw],
            "unknown_nested": {"path": raw},
        },
        "result": {
            "outputs": [raw],
            "run_directory": raw,
            "quote": raw,
            "note": "record = " + raw,
            "summary": raw,
            "reason": raw,
            "message": raw,
            "response": {
                "records": [{"path": raw, "quote": raw, "literal_value": raw}],
                "claims": [{"text": raw}],
                "issues": [{"detail": raw}],
            },
            "records": [{"path": raw, "value": raw}],
            "unknown_output": raw,
        },
        "records": [
            {"item_id": raw, "status": "COMPLETED", "pdf_path": raw, "quote": raw}
        ],
    }
    original_snapshot = deepcopy(receipt)
    projected = relocate_values(receipt, relocations)

    # Caller's dict must never be mutated in place.
    assert receipt == original_snapshot

    # Known locator fields relocate.
    assert projected["result"]["outputs"] == [relocated]
    assert projected["result"]["run_directory"] == relocated
    assert projected["parameters"]["library"] == relocated
    assert projected["parameters"]["root"] == relocated
    assert projected["parameters"]["checkpoint"] == relocated
    assert projected["items"][0]["pdf"] == relocated
    assert projected["items"][0]["sidecar"] == relocated
    assert projected["items"][0]["artifact"] == relocated
    assert projected["records"][0]["pdf_path"] == relocated

    # Narrative, scientific, identity, and unknown fields stay byte-identical.
    assert projected["label"] == raw
    assert projected["items"][0]["id"] == raw
    assert projected["items"][0]["notes"] == [raw]
    assert projected["items"][1] == raw
    for key in (
        "objective",
        "goal",
        "title",
        "title_zh",
        "title_original",
        "query",
        "unknown_text",
    ):
        assert projected["parameters"][key] == raw, key
    assert projected["parameters"]["tags"] == [raw]
    assert projected["parameters"]["unknown_list"] == [raw]
    assert projected["parameters"]["unknown_nested"] == {"path": raw}
    for key in ("quote", "summary", "reason", "message", "unknown_output"):
        assert projected["result"][key] == raw, key
    assert projected["result"]["note"] == "record = " + raw
    assert projected["result"]["response"] == original_snapshot["result"]["response"]
    assert projected["result"]["records"] == original_snapshot["result"]["records"]
    assert projected["records"][0]["item_id"] == raw
    assert projected["records"][0]["quote"] == raw

    # Path-map dict under outputs and source-pair indexes relocate cleanly.
    mapped = relocate_values(
        {"outputs": {"markdown": raw, "csv": raw}, "quote": raw}, relocations
    )
    assert mapped["outputs"] == {"markdown": relocated, "csv": relocated}
    assert mapped["quote"] == raw

    pair_key = ("a" * 64) + ":" + ("b" * 64)
    active_map = relocate_values({pair_key: raw}, relocations)
    assert active_map == {pair_key: relocated}

    doc_index = relocate_values(
        {
            pair_key: [
                {
                    "document": {
                        "id": "p1",
                        "pdf": raw,
                        "sidecar": raw,
                        "artifact": raw,
                        "notes": [raw],
                    },
                    "options": {"custom": raw},
                }
            ]
        },
        relocations,
    )
    entry = doc_index[pair_key][0]
    assert entry["document"]["pdf"] == relocated
    assert entry["document"]["sidecar"] == relocated
    assert entry["document"]["artifact"] == relocated
    assert entry["document"]["notes"] == [raw]
    assert entry["options"]["custom"] == raw


def test_workspace_migration_repro_preserves_narrative_fields_and_disk_bytes(
    tmp_path: Path,
):
    prefs = PathPreferences(tmp_path / "user-config")
    paths = StoragePaths(
        tmp_path / "lib",
        tmp_path / "lib" / ".an-workbench",
        tmp_path / "workspace",
    )
    prefs.save(paths)
    ctx = create_context(
        paths.library, paths.workspace, paths.library_state_dir, preferences=prefs
    )
    baseline = paths.workspace / "baseline.txt"
    baseline.write_text("original fixture", encoding="utf-8")
    raw = str(baseline)
    job = ctx.jobs.submit(
        "research",
        "历史复核",
        [],
        lambda _: {
            "outputs": [raw],
            "quote": raw,
            "note": "record = " + raw,
        },
        parameters={"objective": raw, "title": raw, "tags": [raw]},
    )
    completed = wait_job(ctx.jobs, job["id"])
    assert completed["status"] == "COMPLETED"
    receipt_file = paths.workspace / "tasks" / (completed["id"] + ".json")
    prior_bytes = receipt_file.read_bytes()

    target = tmp_path / "relocated"
    report = ctx.storage.change("workspace", target)
    _close_ctx(ctx)
    assert report["restart_required"] is True
    assert prefs.resolve().workspace == target

    reopened_paths = prefs.resolve()
    reopened = create_context(
        reopened_paths.library,
        reopened_paths.workspace,
        reopened_paths.library_state_dir,
        preferences=prefs,
    )
    try:
        viewed = reopened.jobs.get(completed["id"])
        assert viewed["result"]["outputs"] == [str(target / baseline.name)]
        assert viewed["parameters"] == completed["parameters"]
        assert viewed["result"]["quote"] == raw
        assert viewed["result"]["note"] == "record = " + raw
        assert receipt_file.read_bytes() == prior_bytes
        assert (target / "tasks" / receipt_file.name).read_bytes() == prior_bytes
    finally:
        _close_ctx(reopened)


def test_sequential_nested_migrations_and_research_result_citation_preservation(
    tmp_path: Path,
):
    prefs = PathPreferences(tmp_path / "user-config")
    paths = StoragePaths(
        tmp_path / "lib-v1",
        tmp_path / "lib-v1" / ".an-workbench",
        tmp_path / "ws-v1",
    )
    prefs.save(paths)
    ctx = create_context(
        paths.library, paths.workspace, paths.library_state_dir, preferences=prefs
    )
    incoming = tmp_path / "incoming.pdf"
    write_pdf(
        incoming,
        [[(50, 680, 12, "Catalyst measured at 25 C for 2 h in batch reactor.")]],
        title="Sequential Migration Study",
    )
    paper = ctx.library.import_pdf(
        incoming, title="Sequential Migration Study", tags=["迁移测试"], folder="催化"
    )
    att = Path(paper["pdf_path"]).parent / "SI" / "notes.csv"
    att.parent.mkdir(exist_ok=True)
    att.write_text("sample,value\nA1,245.17\n", encoding="utf-8")
    ctx.library.register_attachment(paper["pdf_path"], att)
    parsed = ctx.research.parse([paper["id"]], include_si=False)
    assert parsed["status"] == "COMPLETED"
    result_path, result = save_fixture_result(ctx.research.app, Path(paper["pdf_path"]))
    original_result_bytes = result_path.read_bytes()

    raw_result = str(result_path)
    raw_pdf = paper["pdf_path"]
    task = ctx.jobs.submit(
        "research",
        "多级迁移任务",
        [],
        lambda _: {
            "outputs": [raw_result],
            "quote": raw_pdf,
            "note": "original=" + raw_result,
        },
        parameters={"objective": raw_result, "title": raw_pdf, "tags": [raw_pdf]},
    )
    finished = wait_job(ctx.jobs, task["id"])
    assert finished["status"] == "COMPLETED"
    orig_task_bytes = (
        paths.workspace / "tasks" / (finished["id"] + ".json")
    ).read_bytes()

    # 1) Migrate library
    lib_v2 = tmp_path / "lib-v2"
    ctx.storage.change("library", lib_v2)
    _close_ctx(ctx)
    paths.library.rename(tmp_path / "lib-v1-offline")

    # 2) Reopen and migrate library_state_dir independently
    p2 = prefs.resolve()
    assert p2.library == lib_v2
    ctx2 = create_context(
        p2.library, p2.workspace, p2.library_state_dir, preferences=prefs
    )
    state_v2 = tmp_path / "state-v2"
    ctx2.storage.change("library_state_dir", state_v2)
    _close_ctx(ctx2)
    p2.library_state_dir.rename(tmp_path / "state-v1-offline")

    # 3) Reopen and migrate workspace
    p3 = prefs.resolve()
    assert p3.library_state_dir == state_v2
    ctx3 = create_context(
        p3.library, p3.workspace, p3.library_state_dir, preferences=prefs
    )
    ws_v2 = tmp_path / "ws-v2"
    ctx3.storage.change("workspace", ws_v2)
    _close_ctx(ctx3)
    paths.workspace.rename(tmp_path / "ws-v1-offline")

    # 4) Reopen with all three original roots offline
    final_paths = prefs.resolve()
    assert final_paths == StoragePaths(lib_v2, state_v2, ws_v2)
    reopened = create_context(
        final_paths.library,
        final_paths.workspace,
        final_paths.library_state_dir,
        preferences=prefs,
    )
    try:
        row = reopened.library.get(paper["id"])
        assert row["tags"] == ["迁移测试"]
        assert Path(row["pdf_path"]).is_relative_to(lib_v2)
        assert row["attachments"][0]["exists"] is True

        versions = reopened.research.versions(paper["id"])[0]
        assert versions["versions"]
        assert Path(versions["active_artifact"]).is_relative_to(ws_v2)
        reopened.research.app.check_document(
            versions["versions"][0]["document"], "parsed"
        ).verify()

        viewed = reopened.jobs.get(finished["id"])
        expected_relocated = str(
            relocate_path(result_path, prefs.read()["relocations"])
        )
        assert viewed["result"]["outputs"] == [expected_relocated]
        assert Path(expected_relocated).is_relative_to(ws_v2)
        assert Path(expected_relocated).read_bytes() == original_result_bytes
        assert viewed["parameters"] == {
            "objective": raw_result,
            "title": raw_pdf,
            "tags": [raw_pdf],
        }
        assert viewed["result"]["quote"] == raw_pdf
        assert viewed["result"]["note"] == "original=" + raw_result
        assert (
            ws_v2 / "tasks" / (finished["id"] + ".json")
        ).read_bytes() == orig_task_bytes

        loaded = reopened.research.app.read_research_result(raw_result)
        assert loaded["artifact_id"] == result["artifact_id"]
        assert loaded["response"] == result["response"]
        exported = reopened.research.app.export_research_results(
            [raw_result], "nested-after-move"
        )
        assert exported["outputs"]
        citation = {
            "id": result["package"]["documents"][0]["id"],
            **result["package"]["documents"][0]["locators"],
        }
        reopened.research.app.check_document(citation, "parsed").verify()
    finally:
        _close_ctx(reopened)


def test_migration_then_selective_rollback_preserves_other_paper_and_tables(
    tmp_path: Path,
):
    prefs = PathPreferences(tmp_path / "user-config")
    paths = StoragePaths(
        tmp_path / "lib-a",
        tmp_path / "lib-a" / ".an-workbench",
        tmp_path / "ws-a",
    )
    prefs.save(paths)
    ctx = create_context(
        paths.library, paths.workspace, paths.library_state_dir, preferences=prefs
    )

    in_a = tmp_path / "a.pdf"
    in_b = tmp_path / "b.pdf"
    write_pdf(in_a, [[(50, 680, 12, "Paper A content")]], title="Paper Alpha")
    write_pdf(in_b, [[(50, 680, 12, "Paper B content")]], title="Paper Beta")
    paper_a = ctx.library.import_pdf(in_a, title="Paper Alpha")
    paper_b = ctx.library.import_pdf(in_b, title="Paper Beta")

    csv_path = tmp_path / "beta_data.csv"
    csv_path.write_text("sample,yield\nB1,88.4\n", encoding="utf-8")
    ctx.library.import_attachment(
        paper_b["id"], csv_path, role="SOURCE_DATA", title="Beta Data Table"
    )

    # Migrate library to lib-b, take lib-a offline, reopen
    lib_b = tmp_path / "lib-b"
    ctx.storage.change("library", lib_b)
    _close_ctx(ctx)
    paths.library.rename(tmp_path / "lib-a-offline")

    p2 = prefs.resolve()
    reopened = create_context(
        p2.library, p2.workspace, p2.library_state_dir, preferences=prefs
    )
    try:
        # After migration: move Paper A to 分类A, then Paper B to 分类B
        preview_a = reopened.library.preview_rename(
            [paper_a["id"]], template="原始标题", folder="分类A"
        )
        op_a = reopened.library.execute_rename(preview_a)
        assert op_a["status"] == "COMPLETED"

        preview_b = reopened.library.preview_rename(
            [paper_b["id"]], template="原始标题", folder="分类B"
        )
        op_b = reopened.library.execute_rename(preview_b)
        assert op_b["status"] == "COMPLETED"

        # Roll back ONLY Paper A's move
        rolled = reopened.library.rollback(op_a["id"])
        assert rolled["status"] == "ROLLED_BACK"
    finally:
        _close_ctx(reopened)

    # Restart again and verify Paper A reverted while Paper B + its CSV table remain usable
    reopened2 = create_context(
        p2.library, p2.workspace, p2.library_state_dir, preferences=prefs
    )
    try:
        row_a = reopened2.library.get(paper_a["id"])
        row_b = reopened2.library.get(paper_b["id"])
        assert row_a["folder"] == ""
        assert Path(row_a["pdf_path"]).is_file()
        assert row_b["folder"] == "分类B"
        assert Path(row_b["pdf_path"]).is_file()
        assert len(row_b["attachments"]) == 1
        assert row_b["attachments"][0]["exists"] is True
        assert Path(row_b["attachments"][0]["path"]).is_file()

        prepared_b = reopened2.research.prepare([paper_b["id"]], include_si=True)
        assert prepared_b["documents"]
        tab_sources = prepared_b["documents"][0].get("tabular_sources") or []
        assert len(tab_sources) == 1
        assert any(
            "88.4" in note for note in (prepared_b["documents"][0].get("notes") or [])
        )
    finally:
        _close_ctx(reopened2)


# ---------------------------------------------------------------------------
# Section 3.F: Real stdio MCP standalone SI discovery, security, bind & parity
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _stdio_session(params, tmp_path: Path, *, read_timeout_seconds: int):
    # The SDK default can point at a closed capture stream from an earlier test.
    from mcp import Client, stdio_client

    with (tmp_path / "mcp-stderr.log").open("a", encoding="utf-8") as errlog:
        async with Client(
            stdio_client(params, errlog=errlog),
            read_timeout_seconds=read_timeout_seconds,
        ) as client:
            yield client


@pytest.mark.mcp
@pytest.mark.slow
def test_mcp_readonly_server_omits_and_rejects_standalone_si_bind_without_side_effects(
    tmp_path: Path,
):
    pytest.importorskip("mcp")
    from mcp import StdioServerParameters

    lib_root = tmp_path / "lib"
    ws_root = tmp_path / "ws"
    lib_root.mkdir()
    lib = LibraryService(lib_root)
    doi_a = "10.5555/readonly-paper-a"
    title_a = "Readonly Paper A"
    paper_a = _make_verified_paper(
        lib_root, "paper_a.pdf", doi=doi_a, title=title_a, body_text="Main A text."
    )
    lib.scan()
    pooled = _pool_standalone_si(
        lib,
        doi=doi_a,
        title=title_a,
        files={
            "si_a.pdf": (
                "Supplementary Information",
                _pdf_bytes_with_text(tmp_path, "src_si.pdf", "SI A", "SI body text"),
            )
        },
    )
    si_id = pooled["items"][0]["id"]

    # Python layer read-only app rejects directly with zero side effects.
    before = _snapshot_tree([lib_root, ws_root])
    ro_app = ResearchApplication([lib_root], ws_root, network=False)
    ro_app.library = lib
    try:
        with pytest.raises(ProcessingError, match="network_disabled"):
            ro_app.attach_standalone_supplement(
                str(paper_a), [si_id], confirm_attach=True
            )
    finally:
        ro_app.close()
    assert _snapshot_tree([lib_root, ws_root]) == before

    # Real stdio server WITHOUT --enable-acquisition omits the bind tool.
    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-B",
                "-m",
                "aletheia_nexus.mcp_server",
                "serve",
                "--library",
                str(lib_root),
                "--allow-dir",
                str(lib_root),
                "--workspace",
                str(ws_root),
            ],
            env={
                **os.environ,
                "PYTHONPATH": str(REPO_ROOT / "src"),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        async with _stdio_session(params, tmp_path, read_timeout_seconds=30) as client:
            tool_names = {t.name for t in (await client.list_tools()).tools}
            assert "attach_standalone_supplement" not in tool_names
            assert "list_standalone_supplements" not in tool_names
            try:
                reply = await client.call_tool(
                    "attach_standalone_supplement",
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [si_id],
                        "confirm_attach": True,
                    },
                )
            except Exception:
                pass
            else:
                assert reply.is_error or (
                    reply.structured_content
                    and reply.structured_content.get("ok") is False
                )

    asyncio.run(run())
    assert _snapshot_tree([lib_root, ws_root]) == before


@pytest.mark.mcp
@pytest.mark.slow
def test_mcp_stdio_standalone_si_bind_e2e_security_idempotency_and_cross_entrypoint(
    tmp_path: Path,
):
    pytest.importorskip("mcp")
    from mcp import StdioServerParameters

    lib_root = tmp_path / "lib"
    ws_mcp = tmp_path / "ws-mcp"
    ws_wb = tmp_path / "ws-wb"
    lib_root.mkdir()
    outside_pdf = tmp_path / "outside.pdf"
    write_pdf(outside_pdf, [[(50, 700, 12, "Outside paper")]], title="Outside")

    lib = LibraryService(lib_root)
    doi_a = "10.5555/e2e-paper-a"
    title_a = "Paper A Catalyst Kinetics"
    doi_b = "10.5555/e2e-paper-b"
    title_b = "Paper B Polymer Synthesis"

    paper_a = _make_verified_paper(
        lib_root,
        "paper_a.pdf",
        doi=doi_a,
        title=title_a,
        body_text="Main catalyst study measured at 300 K.",
    )
    paper_b = _make_verified_paper(
        lib_root,
        "paper_b.pdf",
        doi=doi_b,
        title=title_b,
        body_text="Polymer study with unrelated DOI.",
    )
    paper_unverified = _make_verified_paper(
        lib_root,
        "paper_unverified.pdf",
        doi=doi_a,
        title=title_a,
        body_text="Unverified candidate PDF.",
        status="UNVERIFIED",
        identity_status="MISMATCH",
    )
    lib.scan()
    paper_a_id = next(
        row["id"] for row in lib.scan()["items"] if row["pdf_path"] == str(paper_a)
    )
    paper_a_before = (
        sha256_file(paper_a),
        sha256_file(acquisition_sidecar_path(paper_a)),
    )

    si_pdf_bytes = _pdf_bytes_with_text(
        tmp_path,
        "si_catalyst.pdf",
        "Supporting Information for Paper A",
        "Measured turnover frequency was 42.5 s-1 under steady flow.",
    )
    si_csv_bytes = b"sample,value\nA1,245.17\n"
    si_tamper_file_bytes = _pdf_bytes_with_text(
        tmp_path,
        "si_tamper_file.pdf",
        "Supporting Information Extra 1",
        "Will have file bytes tampered.",
    )
    si_tamper_receipt_bytes = _pdf_bytes_with_text(
        tmp_path,
        "si_tamper_receipt.pdf",
        "Supporting Information Extra 2",
        "Will have receipt tampered.",
    )
    pooled = _pool_standalone_si(
        lib,
        doi=doi_a,
        title=title_a,
        files={
            "si_catalyst.pdf": ("Supplementary Information PDF", si_pdf_bytes),
            "si_table.csv": ("Supplementary Table CSV", si_csv_bytes),
            "si_extra1.pdf": (
                "Supplementary Information Extra 1",
                si_tamper_file_bytes,
            ),
            "si_extra2.pdf": (
                "Supplementary Information Extra 2",
                si_tamper_receipt_bytes,
            ),
        },
    )
    assert pooled["status"] == "COMPLETED" and len(pooled["items"]) == 4
    by_suffix_or_label = {
        item["filename"].split("__")[1].split("-")[0]
        + ":"
        + Path(item["path"]).suffix
        + ":"
        + str(idx): item
        for idx, item in enumerate(pooled["items"])
    }
    pdf_si = pooled["items"][0]
    csv_si = pooled["items"][1]
    tamper_file_si = pooled["items"][2]
    tamper_receipt_si = pooled["items"][3]
    assert len(by_suffix_or_label) == 4

    # Tamper SI #3 file bytes and SI #4 receipt SHA-256 on disk before testing
    Path(tamper_file_si["path"]).write_bytes(si_tamper_file_bytes + b"\n%tampered")
    tamper_receipt_path = Path(tamper_receipt_si["source_record"])
    tamper_receipt_data = json.loads(tamper_receipt_path.read_text(encoding="utf-8"))
    tamper_receipt_data["sha256"] = "0" * 64
    tamper_receipt_path.write_text(
        json.dumps(tamper_receipt_data, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-B",
            "-m",
            "aletheia_nexus.mcp_server",
            "serve",
            "--library",
            str(lib_root),
            "--allow-dir",
            str(lib_root),
            "--workspace",
            str(ws_mcp),
            "--enable-acquisition",
        ],
        env={
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )

    bound_pdf_path_holder: dict[str, str] = {}

    async def session_one():
        async with _stdio_session(
            server_params, tmp_path, read_timeout_seconds=45
        ) as client:
            tools = (await client.list_tools()).tools
            tool_map = {t.name: t for t in tools}
            assert "attach_standalone_supplement" in tool_map
            assert "list_standalone_supplements" in tool_map
            assert {"main_pdf", "attachment_ids", "confirm_attach"} <= set(
                tool_map["attach_standalone_supplement"].input_schema["properties"]
            )

            # Inspect pooled standalone SIs
            listed = (
                await client.call_tool(
                    "list_standalone_supplements", {"pending_only": True, "doi": doi_a}
                )
            ).structured_content
            assert listed["ok"] is True
            assert listed["network_access"] is False
            assert {item["id"] for item in listed["items"]} == {
                pdf_si["id"],
                csv_si["id"],
            }
            assert listed["pending"] == 2
            assert len(listed["warnings"]) == 2

            # All negative calls must fail cleanly with zero file side effects
            snap_before_negatives = _snapshot_tree([lib_root, ws_mcp])
            negative_cases = [
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": False,
                    },
                    "attach_confirmation_required",
                ),
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [],
                        "confirm_attach": True,
                    },
                    "standalone_attachment_selection_required",
                ),
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [pdf_si["id"], pdf_si["id"]],
                        "confirm_attach": True,
                    },
                    "ambiguous_standalone_attachment_selection",
                ),
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [str(paper_b)],
                        "confirm_attach": True,
                    },
                    "invalid_standalone_attachment_id",
                ),
                (
                    {
                        "main_pdf": str(outside_pdf),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                    },
                    "path_outside_allowed_directories",
                ),
                (
                    {
                        "main_pdf": str(lib_root / "nested" / ".." / paper_a.name),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                    },
                    "path_outside_allowed_directories",
                ),
                (
                    {
                        "main_pdf": str(paper_b),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                    },
                    "standalone_parent_mismatch",
                ),
                (
                    {
                        "main_pdf": str(paper_unverified),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                    },
                    "main_paper_not_verified",
                ),
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [tamper_file_si["id"]],
                        "confirm_attach": True,
                    },
                    "standalone_integrity_mismatch",
                ),
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [tamper_receipt_si["id"]],
                        "confirm_attach": True,
                    },
                    "standalone_integrity_mismatch",
                ),
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                        "expected_receipt_sha256": {pdf_si["id"]: "f" * 64},
                    },
                    "standalone_integrity_mismatch",
                ),
                # Partial-bad batch (1 good + 1 tampered) must fail atomically
                (
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [pdf_si["id"], tamper_file_si["id"]],
                        "confirm_attach": True,
                    },
                    "standalone_integrity_mismatch",
                ),
            ]
            for args, expected_error in negative_cases:
                res = (
                    await client.call_tool("attach_standalone_supplement", args)
                ).structured_content
                assert res["ok"] is False, (args, res)
                assert res["error"] == expected_error, (args, res)
            assert _snapshot_tree([lib_root, ws_mcp]) == snap_before_negatives

            # Bind ONLY user-selected PDF SI first (with pinned receipt SHA-256)
            first_bind = (
                await client.call_tool(
                    "attach_standalone_supplement",
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                        "expected_receipt_sha256": {
                            pdf_si["id"]: pdf_si["source_record_sha256"]
                        },
                    },
                )
            ).structured_content
            assert first_bind["ok"] is True, first_bind
            assert first_bind["status"] == "COMPLETED"
            assert first_bind["idempotent_reuse"] is False
            assert first_bind["main_unchanged"] is True
            assert first_bind["network_access"] is False
            assert first_bind["parent"]["paper_id"] == paper_a_id
            assert first_bind["parent"]["identity_verified"] is True
            assert len(first_bind["items"]) == 1
            bound_pdf_path_holder["path"] = first_bind["items"][0]["path"]

            # Only selected PDF SI was bound; CSV SI remains pending
            pending_after_one = (
                await client.call_tool(
                    "list_standalone_supplements", {"pending_only": True, "doi": doi_a}
                )
            ).structured_content
            assert [item["id"] for item in pending_after_one["items"]] == [csv_si["id"]]

            # Idempotent second call for the exact same (paper_a, pdf_si) creates no duplicate
            si_dir_before = _snapshot_tree([lib_root / "SI"])
            second_bind = (
                await client.call_tool(
                    "attach_standalone_supplement",
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [pdf_si["id"]],
                        "confirm_attach": True,
                    },
                )
            ).structured_content
            assert second_bind["ok"] is True, second_bind
            assert second_bind["status"] == "COMPLETED"
            assert second_bind["idempotent_reuse"] is True
            assert second_bind["items"][0]["import_status"] == "ALREADY_PRESENT"
            assert _snapshot_tree([lib_root / "SI"]) == si_dir_before

            # Bind CSV SI too so both PDF and tabular SI are attached
            csv_bind = (
                await client.call_tool(
                    "attach_standalone_supplement",
                    {
                        "main_pdf": str(paper_a),
                        "attachment_ids": [csv_si["id"]],
                        "confirm_attach": True,
                    },
                )
            ).structured_content
            assert csv_bind["ok"] is True and csv_bind["status"] == "COMPLETED"

    asyncio.run(session_one())

    # Originals (paper A + pooled standalone files/receipts) remain untouched
    assert (
        sha256_file(paper_a),
        sha256_file(acquisition_sidecar_path(paper_a)),
    ) == paper_a_before
    assert sha256_file(Path(pdf_si["path"])) == pdf_si["sha256"]
    assert sha256_file(Path(pdf_si["source_record"])) == pdf_si["source_record_sha256"]
    assert sha256_file(Path(csv_si["path"])) == csv_si["sha256"]

    # Restart a BRAND NEW MCP server process and verify MCP sees bound SI cleanly
    async def session_two():
        async with _stdio_session(
            server_params, tmp_path, read_timeout_seconds=45
        ) as client:
            catalog = (
                await client.call_tool("get_library_catalog", {})
            ).structured_content
            assert catalog["ok"] is True
            row_a = next(
                item for item in catalog["catalog"]["items"] if item["id"] == paper_a_id
            )
            assert len(row_a["attachments"]) == 2
            assert {a["sha256"] for a in row_a["attachments"]} == {
                pdf_si["sha256"],
                csv_si["sha256"],
            }
            assert all(a["exists"] for a in row_a["attachments"])

            pool_after = (
                await client.call_tool(
                    "list_standalone_supplements", {"pending_only": False, "doi": doi_a}
                )
            ).structured_content
            assert pool_after["pending"] == 0
            assert all(
                item["bound_paper_ids"] == [paper_a_id] for item in pool_after["items"]
            )

            # Bound PDF SI appears in recursive catalog and is searchable via MCP
            docs_catalog = (
                await client.call_tool(
                    "list_documents",
                    {"directory": str(lib_root), "recursive": True, "catalog": True},
                )
            ).structured_content
            assert docs_catalog["ok"] is True
            si_doc = next(
                d
                for d in docs_catalog["documents"]
                if d["document_role"] == "SUPPLEMENT"
            )
            assert si_doc["parent"]["pdf_sha256"] == paper_a_before[0]

            prepared_mcp = (
                await client.call_tool(
                    "prepare_documents",
                    {"paths": [str(paper_a), bound_pdf_path_holder["path"]]},
                )
            ).structured_content
            assert prepared_mcp["ok"] is True and not prepared_mcp["failures"]
            assert len(prepared_mcp["documents"]) == 2

            searched = (
                await client.call_tool(
                    "search_documents",
                    {
                        "documents": prepared_mcp["documents"],
                        "query": "turnover frequency",
                    },
                )
            ).structured_content
            assert searched["ok"] is True and searched["hits"]
            assert any("42.5" in hit["text"] for hit in searched["hits"])

    asyncio.run(session_two())

    # Verify the actual CLI, including its option parsing, exit status and JSON.
    # A fresh LibraryService alone would miss routing or state-directory errors.
    from contextlib import redirect_stdout
    from io import StringIO

    from aletheia_nexus.cli import entrypoint

    output = StringIO()
    with redirect_stdout(output):
        code = entrypoint(
            [
                "si",
                "list",
                "--library",
                str(lib_root),
                "--library-state-dir",
                str(lib.state_dir),
            ]
        )
    assert code == 0
    listed = {item["id"]: item for item in json.loads(output.getvalue())["items"]}
    for original in (pdf_si, csv_si):
        entry = listed[original["id"]]
        assert entry["doi"] == doi_a
        assert entry["sha256"] == original["sha256"]
        assert entry["bound_paper_ids"] == [paper_a_id]
        assert entry["source_record_sha256"] == sha256_file(
            Path(entry["source_record"])
        )

    # Reopen the library independently for workbench preparation.
    fresh_lib = LibraryService(lib_root)
    cli_paper = fresh_lib.get(paper_a_id)
    assert len(cli_paper["attachments"]) == 2
    assert {a["sha256"] for a in cli_paper["attachments"]} == {
        pdf_si["sha256"],
        csv_si["sha256"],
    }
    bound_pdf_source = validate_parser_input(Path(bound_pdf_path_holder["path"]))
    assert bound_pdf_source.document_role == "SUPPLEMENT"
    assert bound_pdf_source.parent["pdf_sha256"] == paper_a_before[0]

    wb_research = WorkbenchResearch(fresh_lib, ws_wb)
    try:
        prepared_wb = wb_research.prepare([paper_a_id], include_si=True)
        assert len(prepared_wb["documents"]) == 2
        roles = {
            wb_research.app.check_document(doc, "parsed").identity["document_role"]
            for doc in prepared_wb["documents"]
        }
        assert roles == {"ARTICLE", "SUPPLEMENT"}
        main_doc = next(
            doc
            for doc in prepared_wb["documents"]
            if wb_research.app.check_document(doc, "parsed").identity["document_role"]
            == "ARTICLE"
        )
        assert any("245.17" in note for note in (main_doc.get("notes") or []))
    finally:
        wb_research.close()


def test_attach_standalone_supplement_rejects_reparse_points_without_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aletheia_nexus import research_acquisition

    lib_root = tmp_path / "lib"
    ws_root = tmp_path / "ws"
    lib_root.mkdir()
    lib = LibraryService(lib_root)
    doi_a = "10.5555/reparse-guard"
    title_a = "Reparse Guard Study"
    paper_a = _make_verified_paper(
        lib_root, "paper_a.pdf", doi=doi_a, title=title_a, body_text="Main text."
    )
    lib.scan()
    pooled = _pool_standalone_si(
        lib,
        doi=doi_a,
        title=title_a,
        files={
            "si.pdf": (
                "Supplementary Information",
                _pdf_bytes_with_text(tmp_path, "si_rep.pdf", "SI", "SI content"),
            )
        },
    )
    si_id = pooled["items"][0]["id"]
    before = _snapshot_tree([lib_root, ws_root])

    app = ResearchApplication([lib_root], ws_root, network=True)
    app.library = lib
    try:
        monkeypatch.setattr(
            research_acquisition,
            "is_reparse_point",
            lambda p: Path(p).name == paper_a.name,
        )
        with pytest.raises(ProcessingError, match="path_outside_allowed_directories"):
            app.attach_standalone_supplement(str(paper_a), [si_id], confirm_attach=True)
    finally:
        app.close()
    assert _snapshot_tree([lib_root, ws_root]) == before


# ---------------------------------------------------------------------------
# Headless NiceGUI-free import verification
# ---------------------------------------------------------------------------


def test_headless_imports_without_nicegui_for_p3_modules():
    script = """
import sys
sys.modules["nicegui"] = None

import aletheia_nexus.storage_paths as sp
import aletheia_nexus.research_acquisition as ra
import aletheia_nexus.research_app as rapp
import aletheia_nexus.mcp_server as mcp_srv

assert hasattr(sp, "relocate_values")
assert hasattr(ra, "attach_standalone_supplement")
assert hasattr(ra, "list_standalone_supplements")
assert hasattr(rapp.ResearchApplication, "attach_standalone_supplement")
assert hasattr(mcp_srv, "create_server")
assert sys.modules["nicegui"] is None
assert "aletheia_nexus.workbench.web" not in sys.modules
print("HEADLESS_P3_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
        timeout=30,
        check=True,
    )
    assert "HEADLESS_P3_OK" in proc.stdout
