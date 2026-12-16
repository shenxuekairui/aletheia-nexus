import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from aletheia_nexus import cli
from aletheia_nexus.acquire.access import BrowserSession, PaperRequest, service
from aletheia_nexus.acquire.access.batch import acquire_full_text_batch_maximized
from aletheia_nexus.acquire.fulltext.models import RetrievedResource
from aletheia_nexus.acquire.fulltext.storage import organized_output, promote_resource
from aletheia_nexus.core.organization import destination, filename_stem
from aletheia_nexus.library import scan_library


@pytest.mark.parametrize(
    "folder",
    [
        "../escape",
        "C:/papers",
        "/papers",
        "\\\\server\\papers",
        "a/../b",
        "a//b",
        "CON",
        "paper.",
        "paper ",
        "a:b",
        "_unverified",
        "_UNVERIFIED",
        "a\x00b",
        "a" * 81,
    ],
)
def test_unsafe_folders_are_rejected(folder):
    with pytest.raises(ValueError):
        PaperRequest(doi="10.1000/one", folder=folder)


def test_classification_does_not_change_scholarly_identity():
    base = PaperRequest(doi="10.1000/one", title="Paper")
    organized = replace(
        base,
        folder="化学/催化",
        filename="Selected paper.pdf",
        tags=("综述", "重点", "重点"),
    )
    assert base.key == organized.key and base.article_id == organized.article_id
    assert base.batch_key != organized.batch_key
    assert organized.tags == ("综述", "重点")
    assert organized.filename == "Selected paper"
    assert organized.batch_key != replace(organized, folder="材料").batch_key


@pytest.mark.parametrize("value", [1, False, {"x": "tag"}])
def test_invalid_input_tags_rejected(tmp_path, value):
    path = tmp_path / "input.json"
    path.write_text(json.dumps([{"doi": "10.1000/one", "tags": value}]))
    with pytest.raises(ValueError):
        cli._load_inputs(path)


def test_csv_classification_is_loaded(tmp_path):
    path = tmp_path / "input.csv"
    path.write_text(
        "doi,folder,filename,tags\n10.1000/one,化学/综述,我的论文,重点;待阅读\n",
        encoding="utf-8",
    )
    values, _ = cli._load_inputs(path)
    assert values == [
        PaperRequest(
            doi="10.1000/one",
            folder="化学/综述",
            filename="我的论文",
            tags=("重点", "待阅读"),
        )
    ]


def test_symlink_folder_cannot_escape_root(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(ValueError, match="outside"):
        destination(root, "linked")


def test_readable_names_are_portable_bounded_and_collision_safe(tmp_path):
    assert filename_stem("CON") == "paper_CON"
    assert len(filename_stem("中文" * 300).encode()) <= 140
    paths = []
    for index in range(2):
        original = tmp_path / f"{index}.tmp"
        original.write_bytes(b"verified fixture")
        resource = RetrievedResource(
            "",
            "",
            200,
            "application/pdf",
            original.stat().st_size,
            hashlib.sha256(original.read_bytes()).hexdigest(),
            original,
        )
        with organized_output(
            PaperRequest(doi=f"10.1000/{index}", filename="相同标题?")
        ):
            path, _ = promote_resource(
                resource, doi=f"10.1000/{index}", output_dir=tmp_path
            )
        paths.append(path)
    assert paths[0] != paths[1] and all(p.is_file() for p in paths)
    assert all(p.name.startswith("相同标题_--") for p in paths)


def test_one_doi_can_target_two_folders_and_resume_requires_provenance(
    monkeypatch, tmp_path
):
    def forbidden(*args, **kwargs):
        pytest.fail("must use local files")

    monkeypatch.setattr(service, "acquire_full_text", forbidden)
    monkeypatch.setattr(BrowserSession, "_ensure_started", forbidden)
    source = Path(__file__).parents[1] / "benchmarks/v07_fixtures/native_article.pdf"
    doi = "10.5555/an.v07.native"
    requests = [PaperRequest(doi=doi, folder=name) for name in ("主题A", "主题B")]
    checkpoint = tmp_path / "checkpoint.json"
    kwargs = dict(local_pdfs={doi: source}, checkpoint_path=checkpoint)
    first = acquire_full_text_batch_maximized(
        requests, output_dir=tmp_path / "out", **kwargs
    )
    assert first.verified_count == 2
    assert first.items[0].request_key != first.items[1].request_key
    assert first.items[0].verified_path.parent != first.items[1].verified_path.parent
    resumed = acquire_full_text_batch_maximized(
        requests, output_dir=tmp_path / "out", **kwargs
    )
    assert all(item.resumed for item in resumed.items)
    pdf = first.items[0].verified_path
    (pdf.parent / "json" / pdf.with_suffix(".acquisition.json").name).unlink()
    repaired = acquire_full_text_batch_maximized(
        requests, output_dir=tmp_path / "out", **kwargs
    )
    assert not repaired.items[0].resumed and repaired.items[1].resumed
    relocated = acquire_full_text_batch_maximized(
        requests, output_dir=tmp_path / "new", **kwargs
    )
    assert relocated.verified_count == 2 and not any(
        item.resumed for item in relocated.items
    )
    assert all(
        item.verified_path.is_relative_to(tmp_path / "new") for item in relocated.items
    )
    assert all(item.verified_path.is_file() for item in first.items)


@pytest.mark.parametrize("folder", ["公开文献", None])
def test_public_only_organization_reaches_shared_storage(monkeypatch, tmp_path, folder):
    calls = []
    request = PaperRequest(
        doi="10.1000/public", folder=folder, year=2024, journal="Test Journal"
    )

    def acquire(doi, *, output_dir, **kwargs):
        calls.append((doi, output_dir))
        original = tmp_path / "public.tmp"
        original.write_bytes(b"fixture")
        resource = RetrievedResource(
            "",
            "",
            200,
            "application/pdf",
            7,
            hashlib.sha256(b"fixture").hexdigest(),
            original,
        )
        return promote_resource(
            resource, doi=doi, title="Public Article", output_dir=output_dir
        )[0]

    monkeypatch.setattr(cli, "acquire_full_text", acquire)
    path = cli._acquire_public_organized(
        request.doi, request=request, output_dir=tmp_path / "root"
    )
    assert calls[0][1] == tmp_path / "root" / (folder or "")
    assert path.name.startswith("2024-Test Journal-Public Article--")


def test_real_local_import_classification_resume_parse_and_catalog(
    monkeypatch, tmp_path, capsys
):
    def forbidden(*args, **kwargs):
        pytest.fail("local import/resume must not request network or browser")

    monkeypatch.setattr(service, "acquire_full_text", forbidden)
    monkeypatch.setattr(BrowserSession, "_ensure_started", forbidden)
    source = Path(__file__).parents[1] / "benchmarks/v07_fixtures/native_article.pdf"
    root = tmp_path / "library"
    command = [
        "acquire",
        "10.5555/an.v07.native",
        "--title",
        "A Self-Authored Study of Traceable Parsing",
        "--folder",
        "方法/解析",
        "--filename",
        "文献解析研究",
        "--tag",
        "重点",
        "--local-pdf",
        f"10.5555/an.v07.native={source}",
        "--output-dir",
        str(root),
        "--non-interactive",
        "--fail-on-unverified",
    ]
    assert cli.entrypoint(command) == 0
    pdf = next((root / "方法/解析").glob("*.pdf"))
    assert pdf.name.startswith("文献解析研究--")
    assert pdf.read_bytes() == source.read_bytes()
    sidecar = pdf.parent / "json" / pdf.with_suffix(".acquisition.json").name
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    assert record["organization"]["tags"] == ["重点"]
    assert record["retrieval"]["sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest()
    assert cli.entrypoint(command) == 0
    report = json.loads(
        (root / "json" / "batch-report.json").read_text(encoding="utf-8")
    )
    assert report["items"][0]["resumed"]
    assert Path(report["items"][0]["verified_path"]) == pdf
    assert (
        cli.entrypoint(
            ["parse", str(pdf), "--doi", "10.5555/an.v07.native", "--fail-on-partial"]
        )
        == 0
    )
    assert len(scan_library(root, folder="方法", tag="重点")["items"]) == 1
    assert not scan_library(root, tag="非重点")["items"]
    capsys.readouterr()
    assert cli.entrypoint(["library", str(root), "--query", "解析", "--json"]) == 0
    catalog = json.loads(capsys.readouterr().out)
    assert catalog["items"][0]["integrity"] == "verified"
    before = {
        p: p.read_bytes() for p in (pdf, sidecar, pdf.with_suffix(".parsed.json"))
    }
    assert (
        cli.entrypoint(
            ["library", "tag", str(pdf), "--add", "已阅读", "--remove", "重点"]
        )
        == 0
    )
    assert scan_library(root, tag="已阅读")["items"][0]["tags"] == ["已阅读"]
    assert not scan_library(root, tag="重点")["items"]
    assert (pdf.parent / "json" / pdf.with_suffix(".library.json").name).is_file()
    assert not pdf.with_suffix(".library.json").exists()
    assert all(p.read_bytes() == data for p, data in before.items())
    # Re-acquiring identical bytes must not invalidate already-parsed evidence.
    assert cli.entrypoint([*command, "--no-resume"]) == 0
    assert all(p.read_bytes() == data for p, data in before.items())
    pdf.unlink()
    assert cli.entrypoint([*command, "--no-resume"]) == 0
    assert all(p.read_bytes() == data for p, data in before.items())
    pdf.write_bytes(b"changed")
    assert scan_library(root)["items"][0]["integrity"] == "hash_mismatch"


@pytest.mark.parametrize(
    "schema",
    [
        "aletheia-nexus/acquisition-record/v1",
        "aletheia-nexus/access-acquisition-record/v1",
    ],
)
@pytest.mark.parametrize("layout", ["legacy", "json"])
def test_catalog_omits_unverified_and_reports_missing_and_bad_records(
    tmp_path, schema, layout
):
    records_dir = tmp_path / "json" if layout == "json" else tmp_path
    records_dir.mkdir(exist_ok=True)
    for status in ("VERIFIED", "RETRIEVED_UNVERIFIED"):
        (records_dir / f"{status}.acquisition.json").write_text(
            json.dumps(
                {
                    "schema": schema,
                    "status": status,
                    "target": {
                        "doi": None,
                        "article_id": "cnki:cjfd:test",
                        "expected_title": "无 DOI 文献",
                    },
                    "retrieval": {"sha256": "a" * 64},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            )
        )
    (records_dir / "broken.acquisition.json").write_text("{")
    catalog = scan_library(tmp_path)
    assert len(catalog["items"]) == 1 and len(catalog["warnings"]) == 1
    assert catalog["items"][0]["doi"] is None
    assert catalog["items"][0]["integrity"] == "missing"
    assert Path(catalog["items"][0]["pdf_path"]) == tmp_path / "VERIFIED.pdf"


def test_malformed_labels_do_not_hide_verified_papers(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    record = {
        "schema": "aletheia-nexus/acquisition-record/v1",
        "status": "VERIFIED",
        "target": {"doi": "10.1000/test"},
        "retrieval": {"sha256": hashlib.sha256(pdf.read_bytes()).hexdigest()},
        "pdf_validation": {"valid_pdf": True, "page_count": 1},
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
        "organization": {"tags": ["待读"]},
    }
    pdf.with_suffix(".acquisition.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    pdf.with_suffix(".library.json").write_text("{", encoding="utf-8")
    catalog = scan_library(tmp_path)
    assert len(catalog["items"]) == 1 and len(catalog["warnings"]) == 1
    assert catalog["items"][0]["tags"] == ["待读"]
    assert catalog["items"][0]["integrity"] == "verified"
    record["identity_validation"]["status"] = "MISMATCH"
    pdf.with_suffix(".acquisition.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    assert not scan_library(tmp_path)["items"]


def test_library_attachment_bindings_snapshot_and_register_attachment_json_validation(
    tmp_path,
):
    from aletheia_nexus.content.local import register_local_pdf
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.services.library import LibraryService

    lib = LibraryService(tmp_path / "library")
    src_pdf = Path(__file__).parents[1] / "benchmarks/v07_fixtures/native_article.pdf"
    folder = lib.root / "分类"
    folder.mkdir(parents=True, exist_ok=True)
    main_pdf = folder / "paper.pdf"
    main_pdf.write_bytes(src_pdf.read_bytes())
    register_local_pdf(
        main_pdf, output_dir=folder, title="Library Test", doi="10.1000/lib-test"
    )
    sidecar = acquisition_sidecar_path(main_pdf)
    assert sidecar.is_file()
    assert not list(folder.glob("*.part"))
    assert not list((folder / "json").glob("*.part"))
    sc_payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert sc_payload["schema"] == "aletheia-nexus/local-document/v1"

    lib.scan()
    si_dir = folder / "SI"
    si_json = si_dir / "json"
    si_json.mkdir(parents=True, exist_ok=True)
    si_file = si_dir / "paper__SI-01.csv"
    si_file.write_text("k,v\n1,2\n", encoding="utf-8")

    # Reject truncated 15-byte JSON, empty object, array JSON, and invalid UTF-8
    truncated_rec = si_json / "paper__SI-01.csv.attachment.json"
    truncated_rec.write_text('{\n  "schema": ', encoding="utf-8")
    with pytest.raises(ValueError, match="valid non-empty JSON"):
        lib.register_attachment(
            main_pdf, si_file, role="SUPPLEMENT", source_record=truncated_rec
        )

    truncated_rec.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty JSON object"):
        lib.register_attachment(
            main_pdf, si_file, role="SUPPLEMENT", source_record=truncated_rec
        )

    truncated_rec.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty JSON object"):
        lib.register_attachment(
            main_pdf, si_file, role="SUPPLEMENT", source_record=truncated_rec
        )

    truncated_rec.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ValueError, match="valid non-empty JSON"):
        lib.register_attachment(
            main_pdf, si_file, role="SUPPLEMENT", source_record=truncated_rec
        )

    # Valid receipt succeeds and snapshot returns isolated deep copy
    truncated_rec.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-source/v1",
                "role": "SUPPLEMENT",
                "sha256": hashlib.sha256(si_file.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    reg = lib.register_attachment(
        main_pdf, si_file, role="SUPPLEMENT", source_record=truncated_rec
    )
    snap = lib.attachment_bindings_snapshot()
    assert reg["id"] in snap
    snap[reg["id"]]["sha256"] = "mutated"
    assert lib.attachment_bindings_snapshot()[reg["id"]]["sha256"] != "mutated"

    # Corrupt library.json causes attachment_bindings_snapshot() to raise
    lib.state_path.write_text("{", encoding="utf-8")
    with pytest.raises((ValueError, json.JSONDecodeError)):
        lib.attachment_bindings_snapshot()


def test_r4_scan_and_get_verify_attachment_sha_receipt_and_inventory(tmp_path):
    import hashlib

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.library import LibraryService

    lib = LibraryService(tmp_path / "library")
    paper = make_verified_paper(
        lib, doi="10.1000/r4-lib-scan", title="Lib Scan Integrity", folder="测试"
    )
    main_pdf = Path(paper["pdf_path"])
    main_meta = validate_parser_input(main_pdf)
    si_dir = main_pdf.parent / "SI"
    si_json = si_dir / "json"
    si_json.mkdir(parents=True, exist_ok=True)
    s1 = si_dir / f"{main_pdf.stem}__SI-01.csv"
    s1.write_text("k,v\n1,2\n", encoding="utf-8")
    rc1 = si_json / f"{s1.name}.attachment.json"
    s1_sha = hashlib.sha256(s1.read_bytes()).hexdigest()
    rc1.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-source/v1",
                "role": "SUPPLEMENT",
                "sha256": s1_sha,
                "parent": {
                    "doi": "10.1000/r4-lib-scan",
                    "pdf_sha256": main_meta.pdf_sha256,
                    "article_id": main_meta.article_id,
                    "sidecar_sha256": main_meta.sidecar_sha256,
                },
            }
        ),
        encoding="utf-8",
    )
    lib.register_attachment(main_pdf, s1, role="SUPPLEMENT", source_record=rc1)
    inv_path = si_json / f"{main_pdf.stem}.si-inventory.json"
    inv_path.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/supplement-inventory/v1",
                "doi": "10.1000/r4-lib-scan",
                "parent_sha256": main_meta.pdf_sha256,
                "discovery": {"status": "CHECKED", "issues": []},
                "delivery": {
                    "status": "COMPLETED",
                    "all_selected_candidates_delivered": True,
                },
                "counts": {"discovered_candidates": 1, "unique_delivered_files": 1},
                "entries": [
                    {
                        "id": "e1",
                        "role": "SUPPLEMENT",
                        "delivery": {
                            "status": "SAVED",
                            "path": str(s1),
                            "sha256": s1_sha,
                            "source_record": str(rc1),
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    clean = lib.scan()
    assert clean["warnings"] == []
    row_clean = clean["items"][0]
    assert row_clean["attachments"][0]["integrity_status"] == "VERIFIED"
    assert row_clean["attachments"][0]["valid"] is True

    # 1. CORRUPT_FILE
    orig_bytes = s1.read_bytes()
    s1.write_bytes(b"tampered,999\n")
    targeted = lib.get(row_clean["id"])
    assert targeted["attachments"][0]["integrity_status"] == "CORRUPT_FILE"
    assert targeted["attachments"][0]["valid"] is False
    corrupt_scan = lib.scan()
    assert (
        corrupt_scan["items"][0]["attachments"][0]["integrity_status"] == "CORRUPT_FILE"
    )
    assert corrupt_scan["items"][0]["attachments"][0]["valid"] is False
    assert corrupt_scan["warnings"]

    # 2. MISSING_FILE
    s1.unlink()
    miss_scan = lib.scan()
    assert miss_scan["items"][0]["attachments"][0]["integrity_status"] == "MISSING_FILE"
    assert miss_scan["items"][0]["attachments"][0]["valid"] is False

    # 3. Restore file, test PARENT_MISMATCH receipt
    s1.write_bytes(orig_bytes)
    rec_data = json.loads(rc1.read_text("utf-8"))
    rec_data["parent"]["doi"] = "10.1000/wrong-parent"
    rc1.write_text(json.dumps(rec_data), encoding="utf-8")
    parent_scan = lib.scan()
    assert (
        parent_scan["items"][0]["attachments"][0]["integrity_status"]
        == "PARENT_MISMATCH"
    )
    assert parent_scan["items"][0]["attachments"][0]["valid"] is False

    # 4. Restore receipt, test INVALID_INVENTORY
    rec_data["parent"]["doi"] = "10.1000/r4-lib-scan"
    rc1.write_text(json.dumps(rec_data), encoding="utf-8")
    inv_path.write_text("{corrupt", encoding="utf-8")
    inv_scan = lib.scan()
    assert any("清单" in str(w.get("error") or "") for w in inv_scan["warnings"])


def test_r4_challenger1_cross_folder_rename_relocates_attachment_receipt_and_rollback(
    tmp_path,
):
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements

    lib = LibraryService(tmp_path / "library")
    paper = make_verified_paper(
        lib, doi="10.1000/r4-cross-reloc", title="Cross Reloc", folder="src_dir"
    )
    old_pdf = Path(paper["pdf_path"])
    main_meta = validate_parser_input(old_pdf)
    old_si = old_pdf.parent / "SI" / f"{old_pdf.stem}__SI-01.csv"
    old_si.parent.mkdir(parents=True, exist_ok=True)
    old_si.write_text("a,b\n1,2\n", encoding="utf-8")
    si_sha = sha256_file(old_si)
    old_rc = old_pdf.parent / "SI" / "json" / f"{old_si.name}.attachment.json"
    old_rc.parent.mkdir(parents=True, exist_ok=True)
    old_rc.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-source/v1",
                "role": "SUPPLEMENT",
                "sha256": si_sha,
                "parent": {
                    "doi": "10.1000/r4-cross-reloc",
                    "pdf_sha256": main_meta.pdf_sha256,
                    "article_id": main_meta.article_id,
                    "sidecar_sha256": main_meta.sidecar_sha256,
                },
            }
        ),
        encoding="utf-8",
    )
    before_rc_bytes = old_rc.read_bytes()
    lib.register_attachment(old_pdf, old_si, role="SUPPLEMENT", source_record=old_rc)
    old_inv = old_pdf.parent / "SI" / "json" / f"{old_pdf.stem}.si-inventory.json"
    old_inv.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/supplement-inventory/v1",
                "doi": "10.1000/r4-cross-reloc",
                "parent_sha256": main_meta.pdf_sha256,
                "discovery": {"status": "CHECKED", "issues": []},
                "delivery": {
                    "status": "COMPLETED",
                    "all_selected_candidates_delivered": True,
                },
                "counts": {"discovered_candidates": 1, "unique_delivered_files": 1},
                "sources": [{"id": "article", "status": "DISCOVERED"}],
                "entries": [
                    {
                        "id": "e1",
                        "role": "SUPPLEMENT",
                        "delivery": {
                            "status": "SAVED",
                            "path": str(old_si),
                            "sha256": si_sha,
                            "source_record": str(old_rc),
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    preview = lib.preview_rename([paper["id"]], "moved_paper", folder="dst_dir")
    assert any(
        m["role"] == "ATTACHMENT_RECORD" and m.get("preserve_source") is True
        for m in preview["items"][0]["moves"]
    )
    exec_res = lib.execute_rename(preview)
    assert exec_res["status"] == "COMPLETED"

    moved_row = lib.scan(ids=[paper["id"]])["items"][0]
    new_pdf = Path(moved_row["pdf_path"])
    new_rc = Path(moved_row["attachments"][0]["source"])
    assert new_rc.parent == new_pdf.parent / "SI" / "json"
    assert new_rc.is_file() and new_rc.read_bytes() == before_rc_bytes
    assert old_rc.is_file() and old_rc.read_bytes() == before_rc_bytes

    # Cross-folder library=None check passes COMPLETE without relying on state["attachments"]!
    ev_no_lib = verify_bound_supplements(
        validate_parser_input(new_pdf),
        {"status": "COMPLETED", "items": []},
        library=None,
        root=new_pdf.parent,
    )
    assert ev_no_lib["category"] == "COMPLETE", ev_no_lib

    rb = lib.rollback(exec_res["id"])
    assert rb["status"] == "ROLLED_BACK"
    assert not new_rc.exists()
    restored_row = lib.scan(ids=[paper["id"]])["items"][0]
    assert Path(restored_row["attachments"][0]["source"]).resolve() == old_rc.resolve()
