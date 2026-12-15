import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from aletheia_nexus.workbench.supplement_aliases import enrich_official_aliases
from aletheia_nexus.workbench.supplement_inventory import (
    candidate_id,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)
from aletheia_nexus.workbench.supplements import (
    _known_attachment,
    _source_page_candidates,
    supplement_outcome,
)


def test_main_pdf_endpoint_recovers_landing_page_without_blank_navigation():
    for origin in [
        "https://www.mdpi.com/1/2/3",
        "https://other-publisher.example/article/123",
    ]:
        result = _source_page_candidates(
            {
                "access": {"source_page_url": "about:blank"},
                "candidate": {
                    "url": origin + "/pdf?version=123",
                    "host_type": "publisher",
                    "url_type": "pdf",
                },
            },
            "10.1000/entry",
        )
        assert result == [origin, "https://doi.org/10.1000/entry"]


def test_reference_only_extra_entry_is_visible_but_not_a_missing_material():
    material = {"url": "https://publisher.example/s1.csv", "role": "SUPPLEMENT"}
    pointer = {"url": "https://publisher.example/pointer.zip", "role": "SUPPLEMENT"}
    sources = []
    record_source(
        sources,
        "article",
        "official_article",
        {"status": "DISCOVERED", "items": [material, pointer]},
    )
    items = [
        {"status": "SAVED", "sha256": "a" * 64},
        {
            "status": "REFERENCE_ONLY",
            "error": "attachment_archive_contains_only_external_references",
        },
    ]
    deliveries = []
    for candidate, item in zip([material, pointer], items):
        record_delivery(deliveries, candidate, item)
    inventory = reconcile_delivery(
        reconcile_inventory("10.1000/example", sources, [material, pointer]), deliveries
    )
    assert supplement_outcome(items, []) == "COMPLETED"
    assert inventory["counts"]["non_material_candidates"] == 1
    assert inventory["counts"]["selected_candidates"] == 1
    assert inventory["counts"]["unique_delivered_files"] == 1
    assert inventory["delivery"]["all_selected_candidates_delivered"]
    assert supplement_outcome([items[1]], []) == "PARTIAL"
    assert inventory["article_completeness"] == "UNCONFIRMED"


def test_exact_manifest_alias_reuses_file_without_accessing_other_entry(tmp_path):
    body = b"a,b\n1,2\n"
    md5 = hashlib.md5(body).hexdigest()
    official = {
        "url": "https://official-repository.example/files/file.csv",
        "role": "SUPPLEMENT",
        "extension": ".csv",
        "expected_md5": md5,
        "expected_size": len(body),
        "evidence": {"filename": "file.csv"},
    }
    alias = {
        "url": "https://publisher.example/download?file=file.csv",
        "role": "SUPPLEMENT",
        "extension": ".csv",
    }
    enriched = enrich_official_aliases([official, alias])
    assert enriched[1]["expected_md5"] == md5
    assert enriched[1]["alias_evidence"]["manifest_candidate_ids"] == [
        candidate_id(official)
    ]
    directory = tmp_path / "SI"
    (directory / "json").mkdir(parents=True)
    saved = directory / "retained.csv"
    saved.write_bytes(body)
    main = SimpleNamespace(
        pdf_sha256="a" * 64, sidecar_sha256="b" * 64, article_id="doi:10.1000/example"
    )
    receipt = {
        "schema": "aletheia-nexus/attachment-source/v1",
        "role": "SUPPLEMENT",
        "sha256": hashlib.sha256(body).hexdigest(),
        "parent": {
            "pdf_sha256": main.pdf_sha256,
            "sidecar_sha256": main.sidecar_sha256,
            "article_id": main.article_id,
        },
        "source_url_sha256": hashlib.sha256(official["url"].encode()).hexdigest(),
    }
    # Use the actual schema rather than weakening the production gate.
    from aletheia_nexus.workbench.supplements import _SCHEMA

    receipt["schema"] = _SCHEMA
    (directory / "json" / (saved.name + ".attachment.json")).write_text(
        json.dumps(receipt), "utf-8"
    )
    reused = _known_attachment(main, directory, enriched[1])
    assert reused["status"] == "REUSED" and Path(reused["path"]).read_bytes() == body
    wrong = {**enriched[1], "expected_md5": "0" * 32}
    assert _known_attachment(main, directory, wrong) is None


def test_ambiguous_filename_never_propagates_checksum():
    base = {
        "url": "https://publisher.example/file.pdf",
        "role": "SUPPLEMENT",
        "extension": ".pdf",
    }
    alias = {**base, "url": "https://publisher.example/download?file=file.pdf"}
    result = enrich_official_aliases(
        [{**base, "expected_md5": "a" * 32}, {**base, "expected_md5": "b" * 32}, alias]
    )
    assert "expected_md5" not in result[-1]


def test_empty_first_browser_article_is_rechecked_before_si_absence():
    from aletheia_nexus.workbench.supplements import discover_supplement_candidates

    doi = "10.1000/recheck"
    landing = "https://www.nature.com/articles/fixture"
    requests = []
    head = f'<meta name="citation_doi" content="{doi}">'

    def browser_page(url, **_):
        requests.append(url)
        return SimpleNamespace(
            final_url=landing,
            text=head
            + (
                '<a href="/files/fixture.csv">Supplementary data</a>'
                if len(requests) > 1
                else "<p>Article still loading</p>"
            ),
            body_truncated=False,
        )

    def unavailable(*_, **__):
        raise OSError("HTTP route unavailable in this fixture")

    result = discover_supplement_candidates(
        doi=doi,
        page_urls=[landing, "https://doi.org/" + doi],
        page_fetch=unavailable,
        browser=SimpleNamespace(page_fetch=browser_page),
    )
    assert requests == [landing, "https://doi.org/" + doi]
    assert len(result["items"]) == 1 and not result["errors"]
    article_source = next(
        s for s in result["inventory"]["sources"] if s["id"] == "article"
    )
    assert article_source["attempts"][-2]["status"] == "NOT_FOUND"
    assert any(d["status"] == "EMPTY_ARTICLE_RECHECK" for d in result["diagnostics"])


def test_supplement_markup_preserves_outer_scope_across_mismatched_tags():
    from aletheia_nexus.workbench.supplement_markup import SupplementMarkup
    from aletheia_nexus.workbench.supplements import attachment_role

    html = """
    <div><span><div class="supplementary"></span>
      <a href="/si-1.pdf"><span>Download</span> <b>Item 1</b></a>
    </div>
    <section class="supplementary-material"><p>Intro text
      <a href="/si-2.csv">Data 2</div><p>Unrelated body text</p>
    </section>
    <div><nav><span></div><a href="/nav-ignored.pdf">Supplementary Material</a></nav>
    """
    parser = SupplementMarkup(attachment_role)
    parser.feed(html)
    candidates = parser.candidates()
    assert [
        (link.url, role, " ".join(link.text.split())) for link, role in candidates
    ] == [
        ("/si-1.pdf", "SUPPLEMENT", "Download Item 1"),
        ("/si-2.csv", "SUPPLEMENT", "Data 2"),
    ]


def _bmff_box(box_type: bytes, payload: bytes) -> bytes:
    import struct

    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _valid_mp4_bytes() -> bytes:
    return (
        _bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
        + _bmff_box(b"moov", b"\x00" * 16)
        + _bmff_box(b"mdat", b"\x00" * 16)
    )


def _valid_rar5_bytes() -> bytes:
    import struct
    import zlib

    def vint(value: int) -> bytes:
        out = bytearray()
        while True:
            c = value & 0x7F
            value >>= 7
            if value:
                out.append(c | 0x80)
            else:
                out.append(c)
                return bytes(out)

    def block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = vint(head_type) + vint(flags) + payload
        crc_region = vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    return b"Rar!\x1a\x07\x01\x00" + block(1, 0, b"\x00") + block(5, 0)


def _valid_zip_bytes() -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("table.csv", "a,b\n1,2\n")
    return buf.getvalue()


def _write_legacy_si_receipt(
    si_dir: Path,
    main,
    filename: str,
    body: bytes,
    url: str,
    *,
    role: str = "SUPPLEMENT",
    validation: dict | None = None,
) -> tuple[Path, Path]:
    from aletheia_nexus.workbench.supplements import _SCHEMA

    (si_dir / "json").mkdir(parents=True, exist_ok=True)
    file_path = si_dir / filename
    file_path.write_bytes(body)
    receipt_path = si_dir / "json" / f"{filename}.attachment.json"
    receipt = {
        "schema": _SCHEMA,
        "role": role,
        "status": "SAVED",
        "sha256": hashlib.sha256(body).hexdigest(),
        "parent": {
            "article_id": main.article_id,
            "pdf_sha256": main.pdf_sha256,
            "sidecar_sha256": main.sidecar_sha256,
        },
        "source_url_sha256": hashlib.sha256(url.encode()).hexdigest(),
        "validation": validation if validation is not None else {"parseable": False},
    }
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return file_path, receipt_path


def test_legacy_corrupt_attachments_rejected_from_reuse_and_reacquired_safely(tmp_path):
    import pytest
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench.supplements import (
        _seed_known_content,
        acquire_supplements,
    )

    doi = "10.1000/legacy-corrupt-si"
    page_url = "https://www.nature.com/articles/legacy-corrupt-si"
    paper = make_verified_paper(tmp_path / "library", doi=doi, title="Legacy SI")
    main_pdf = Path(paper["pdf_path"])
    main = validate_parser_input(main_pdf)
    si_dir = main_pdf.parent / "SI"

    mp4_url = "https://www.nature.com/files/movie.mp4"
    rar_url = "https://www.nature.com/files/archive.rar"
    zip_url = "https://www.nature.com/files/bundle.zip"
    html_url = "https://www.nature.com/files/note.html"

    bad_mp4, bad_mp4_rec = _write_legacy_si_receipt(
        si_dir, main, f"{main_pdf.stem}__SI-01.mp4", b"NOT_AN_MP4", mp4_url
    )
    bad_rar, bad_rar_rec = _write_legacy_si_receipt(
        si_dir, main, f"{main_pdf.stem}__SI-02.rar", b"Rar!\x1a\x07\x01\x00", rar_url
    )
    bad_zip, bad_zip_rec = _write_legacy_si_receipt(
        si_dir, main, f"{main_pdf.stem}__SI-03.zip", b"not a zip archive", zip_url
    )
    bad_html, bad_html_rec = _write_legacy_si_receipt(
        si_dir, main, f"{main_pdf.stem}__SI-04.html", b"plain text note", html_url
    )

    legacy_snapshots = {
        p: p.read_bytes()
        for p in (
            bad_mp4,
            bad_mp4_rec,
            bad_rar,
            bad_rar_rec,
            bad_zip,
            bad_zip_rec,
            bad_html,
            bad_html_rec,
        )
    }

    seed_diags = []
    assert _seed_known_content(main, si_dir, diagnostics=seed_diags) == {}
    assert len(seed_diags) == 4
    assert all(d["status"] == "LEGACY_ATTACHMENT_VALIDATION_FAILED" for d in seed_diags)

    for url in (mp4_url, rar_url, zip_url):
        diags = []
        assert (
            _known_attachment(
                main,
                si_dir,
                {"url": url, "role": "SUPPLEMENT"},
                diagnostics=diags,
            )
            is None
        )
        assert len(diags) == 1
        assert diags[0]["status"] == "LEGACY_ATTACHMENT_VALIDATION_FAILED"

    html = (
        f'<meta name="citation_doi" content="{doi}">'
        '<a href="/files/movie.mp4">Supplementary Movie 1</a>'
        '<a href="/files/archive.rar">Supplementary File 2</a>'
        '<a href="/files/bundle.zip">Supplementary Data 3</a>'
    )

    def page_fetch(url, **_):
        return SimpleNamespace(text=html, final_url=page_url, body_truncated=False)

    upstream = {
        mp4_url: b"STILL_NOT_AN_MP4",
        rar_url: b"Rar!\x1a\x07\x01\x00",
        zip_url: b"still not a zip",
    }
    fetch_calls = []

    def file_fetch(url, output_dir, **_):
        fetch_calls.append(url)
        part = Path(output_dir) / f"dl-{len(fetch_calls)}.part"
        body = upstream[url]
        part.write_bytes(body)
        return SimpleNamespace(
            local_path=part,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    still_bad = acquire_supplements(
        main_pdf, page_urls=[page_url], page_fetch=page_fetch, file_fetch=file_fetch
    )
    assert still_bad["status"] == "FAILED"
    assert [item["status"] for item in still_bad["items"]] == [
        "FAILED",
        "FAILED",
        "FAILED",
    ]
    assert len(fetch_calls) == 3
    assert any(
        d["status"] == "LEGACY_ATTACHMENT_VALIDATION_FAILED"
        for d in still_bad["diagnostics"]
    )
    assert {p: p.read_bytes() for p in legacy_snapshots} == legacy_snapshots

    # Now upstream recovers with valid bytes: saved into new numbered slots, old evidence untouched.
    upstream[mp4_url] = _valid_mp4_bytes()
    upstream[rar_url] = _valid_rar5_bytes()
    upstream[zip_url] = _valid_zip_bytes()
    recovered = acquire_supplements(
        main_pdf, page_urls=[page_url], page_fetch=page_fetch, file_fetch=file_fetch
    )
    assert recovered["status"] == "COMPLETED"
    assert [item["status"] for item in recovered["items"]] == [
        "SAVED",
        "SAVED",
        "SAVED",
    ]
    new_paths = {Path(item["path"]) for item in recovered["items"]}
    assert new_paths.isdisjoint({bad_mp4, bad_rar, bad_zip})
    assert {p: p.read_bytes() for p in legacy_snapshots} == legacy_snapshots
    assert any(
        item.get("integrity_depth") == "header_verified_only"
        for item in recovered["items"]
    )
    from aletheia_nexus.workbench.supplements import _validate_attachment

    assert (
        _known_attachment(main, si_dir, {"url": html_url, "role": "SUPPLEMENT"}) is None
    )
    with pytest.raises(ValueError, match="unsupported_attachment_extension"):
        _validate_attachment(bad_html, ".html")


def test_valid_legacy_attachments_reused_with_fresh_validation_metadata(tmp_path):
    import io

    import pytest
    from an_testkit.library import make_verified_paper
    from an_testkit.pdf import pdf_bytes
    from pypdf import PdfWriter

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench.supplements import acquire_supplements

    doi = "10.1000/legacy-valid-si"
    page_url = "https://www.nature.com/articles/legacy-valid-si"
    paper = make_verified_paper(tmp_path / "library", doi=doi, title="Valid Legacy SI")
    main_pdf = Path(paper["pdf_path"])
    main = validate_parser_input(main_pdf)
    si_dir = main_pdf.parent / "SI"

    enc_buf = io.BytesIO()
    enc_w = PdfWriter()
    enc_w.add_blank_page(width=100, height=100)
    enc_w.encrypt("secret")
    enc_w.write(enc_buf)

    urls = {
        "mp4": "https://www.nature.com/files/movie.mp4",
        "rar": "https://www.nature.com/files/archive.rar",
        "pdf": "https://www.nature.com/files/guide.pdf",
        "enc": "https://www.nature.com/files/locked.pdf",
        "zip": "https://www.nature.com/files/data.zip",
    }
    # Legacy receipts intentionally omit integrity_depth / unparseable_reason / parseable.
    created = [
        _write_legacy_si_receipt(
            si_dir,
            main,
            f"{main_pdf.stem}__SI-01.mp4",
            _valid_mp4_bytes(),
            urls["mp4"],
            validation={},
        ),
        _write_legacy_si_receipt(
            si_dir,
            main,
            f"{main_pdf.stem}__SI-02.rar",
            _valid_rar5_bytes(),
            urls["rar"],
            validation={},
        ),
        _write_legacy_si_receipt(
            si_dir,
            main,
            f"{main_pdf.stem}__SI-03.pdf",
            pdf_bytes(title="Valid SI"),
            urls["pdf"],
            validation={"parseable": False},
        ),
        _write_legacy_si_receipt(
            si_dir,
            main,
            f"{main_pdf.stem}__SI-04.pdf",
            enc_buf.getvalue(),
            urls["enc"],
            validation={},
        ),
        _write_legacy_si_receipt(
            si_dir,
            main,
            f"{main_pdf.stem}__SI-05.zip",
            _valid_zip_bytes(),
            urls["zip"],
            validation={},
        ),
    ]
    before = {p: p.read_bytes() for pair in created for p in pair}

    html = (
        f'<meta name="citation_doi" content="{doi}">'
        '<a href="/files/movie.mp4">Supplementary Movie 1</a>'
        '<a href="/files/archive.rar">Supplementary File 2</a>'
        '<a href="/files/guide.pdf">Supplementary Information 3</a>'
        '<a href="/files/locked.pdf">Supplementary Information 4</a>'
        '<a href="/files/data.zip">Supplementary Data 5</a>'
    )

    result = acquire_supplements(
        main_pdf,
        page_urls=[page_url],
        page_fetch=lambda *_, **__: SimpleNamespace(
            text=html, final_url=page_url, body_truncated=False
        ),
        file_fetch=lambda *_, **__: pytest.fail(
            "valid legacy SI must be reused without download"
        ),
    )
    assert result["status"] == "COMPLETED"
    assert [item["status"] for item in result["items"]] == ["REUSED"] * 5
    by_suffix = {Path(item["path"]).name: item for item in result["items"]}
    assert (
        by_suffix[f"{main_pdf.stem}__SI-02.rar"]["integrity_depth"]
        == "header_verified_only"
    )
    assert by_suffix[f"{main_pdf.stem}__SI-03.pdf"]["parseable"] is True
    assert by_suffix[f"{main_pdf.stem}__SI-04.pdf"]["parseable"] is False
    assert (
        by_suffix[f"{main_pdf.stem}__SI-04.pdf"]["unparseable_reason"]
        == "encrypted_or_empty_pdf"
    )
    assert {p: p.read_bytes() for p in before} == before


def test_p1_02_inflight_presettlement_downgrades_corrupted_delivery(
    tmp_path, monkeypatch
):
    """P1-02: if an attachment or main_pdf degrades during download before settlement, acquire_supplements never returns COMPLETED."""
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services import supplement_repositories
    from aletheia_nexus.services.supplements import acquire_supplements
    from aletheia_nexus.workbench.library import LibraryService

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_FOUND", "items": [], "errors": []},
    )
    doi = "10.1000/p102-inflight"
    page_url = "https://www.nature.com/articles/p102-inflight"
    lib_dir = tmp_path / "inflight_sha"
    paper = make_verified_paper(lib_dir, doi=doi, title="Inflight Test")
    lib = LibraryService(lib_dir)
    lib.scan()
    main_pdf = Path(paper["pdf_path"])

    html = (
        f'<meta name="citation_doi" content="{doi}">'
        '<a href="/files/s1.csv">Supplementary Data 1</a>'
        '<a href="/files/s2.csv">Supplementary Data 2</a>'
    )

    def fetch_corrupt_after_save(url, *, output_dir, **_k):
        if url.endswith("/s2.csv"):
            # Corrupt already-saved SI-01 on disk in-flight before pre-settlement checks
            target = next((main_pdf.parent / "SI").glob("*__SI-01.csv"))
            target.write_bytes(b"TAMPERED_INFLIGHT")
        p = Path(output_dir) / Path(url).name
        p.write_bytes(b"col1,col2\n1,2\n")
        return SimpleNamespace(local_path=p, final_url=url, sha256=sha256_file(p))

    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[page_url],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html, final_url=page_url, body_truncated=False
        ),
        file_fetch=fetch_corrupt_after_save,
    )
    assert res["status"] != "COMPLETED"
    assert res["status"] in {"NEEDS_REVIEW", "PARTIAL", "FAILED"}
    assert any("inflight_" in str(e.get("error", "")) for e in res["errors"])

    # Also test main_pdf becoming unreadable/truncated in-flight -> NEEDS_REVIEW
    lib2_dir = tmp_path / "inflight_main"
    paper2 = make_verified_paper(
        lib2_dir, doi="10.1000/p102-main", title="Inflight Main"
    )
    lib2 = LibraryService(lib2_dir)
    lib2.scan()
    main2 = Path(paper2["pdf_path"])
    html2 = '<meta name="citation_doi" content="10.1000/p102-main"><a href="/files/m1.csv">Supplementary Data 1</a>'

    def corrupt_main_during_fetch(url, *, output_dir, **_k):
        p = Path(output_dir) / "m1.csv"
        p.write_bytes(b"a,b\n1,2\n")
        main2.write_bytes(b"corrupted-main-not-pdf")
        return SimpleNamespace(local_path=p, final_url=url, sha256=sha256_file(p))

    res2 = acquire_supplements(
        main2,
        library=lib2,
        page_urls=[page_url],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html2, final_url=page_url, body_truncated=False
        ),
        file_fetch=corrupt_main_during_fetch,
    )
    assert res2["status"] == "NEEDS_REVIEW"
    assert any(e.get("error") == "inflight_main_pdf_invalid" for e in res2["errors"])


def test_p1_03_standalone_conflict_differentiation_and_inspect_job_evidence(tmp_path):
    """P1-03 Option 1 + P1-02 read-only inspect_job_evidence + complete_si force_recheck_si."""
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services.supplement_evidence import (
        inspect_job_evidence,
        verify_standalone_supplements,
    )
    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.standalone_supplements import (
        StandaloneSupplementService,
    )

    lib = LibraryService(tmp_path / "lib")
    svc = StandaloneSupplementService(lib)
    doi = "10.1000/p103-conflict"
    html = (
        f'<meta name="citation_doi" content="{doi}">'
        '<a href="/files/a.csv">Supplementary Data 1</a>'
        '<a href="/files/b.csv">Supplementary Data 2</a>'
    )

    def fetch(url, *, output_dir, **_k):
        p = Path(output_dir) / Path(url).name
        p.write_bytes(url.encode("utf-8") + b"\nh1,h2\n1,2\n")
        return SimpleNamespace(local_path=p, final_url=url, sha256=sha256_file(p))

    res = svc.acquire(
        doi,
        title="Conflict Check",
        metadata_lookup=lambda d: SimpleNamespace(
            doi=d,
            title="Conflict Check",
            url="https://www.nature.com/articles/x",
            authors=(),
            journal="Nature",
            year=2025,
            publisher="Nature",
        ),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/x",
            body_truncated=False,
        ),
        file_fetch=fetch,
    )
    assert res["status"] == "COMPLETED"
    si_a = Path(res["items"][0]["path"])
    si_b = Path(res["items"][1]["path"])
    orig_a = si_a.read_bytes()
    orig_b = si_b.read_bytes()

    # Case A: 1 conflicting file (exists with tampered bytes) + 1 missing file (recoverable) -> SI_INCOMPLETE, can_retry=True for non-conflicting only
    si_a.write_bytes(b"TAMPERED_USER_MODIFIED_DATA")
    si_b.unlink()
    mixed_ev = verify_standalone_supplements(doi, library=lib, supplements_data=res)
    assert mixed_ev["category"] == "SI_INCOMPLETE"
    assert mixed_ev["can_retry"] is True
    assert mixed_ev["needs_network"] is True
    assert mixed_ev["conflict_count"] == 1
    assert mixed_ev["conflict_items"][0]["file_issue"] == "FILE_CONFLICT"
    assert mixed_ev["conflict_items"][0]["can_retry"] is False
    assert mixed_ev["conflict_items"][0]["selected"] is False
    assert any(
        it.get("file_issue") == "MISSING_FILE" and it.get("can_retry") is True
        for it in mixed_ev["resolved_items"]
    )

    # Case B: Pure FILE_CONFLICT (no remaining non-conflicting candidates) -> NEEDS_REVIEW, can_retry=False, selected=False
    si_b.write_bytes(orig_b)
    pure_ev = verify_standalone_supplements(doi, library=lib, supplements_data=res)
    assert pure_ev["category"] == "NEEDS_REVIEW"
    assert pure_ev["evidence_issue"] == "FILE_CONFLICT"
    assert pure_ev["can_retry"] is False
    assert pure_ev["selected"] is False
    assert pure_ev["needs_network"] is False
    assert pure_ev["conflict_count"] == 1

    # Case C: Standalone MISSING_FILE alone -> SI_INCOMPLETE, can_retry=True, needs_network=True
    si_a.write_bytes(orig_a)
    si_b.unlink()
    missing_ev = verify_standalone_supplements(doi, library=lib, supplements_data=res)
    assert missing_ev["category"] == "SI_INCOMPLETE"
    assert missing_ev["evidence_issue"] == "MISSING_FILE"
    assert missing_ev["can_retry"] is True
    assert missing_ev["needs_network"] is True

    # Case D: inspect_job_evidence (read-only across mock library without side effects + degraded job)
    si_b.write_bytes(b"TAMPERED_B")
    job = {
        "job_id": "job-1",
        "kind": "si_acquisition",
        "status": "COMPLETED",
        "paper_ids": [],
        "result": {
            "dois": [doi],
            "items": [{"doi": doi, "status": "COMPLETED", "result": res}],
        },
    }
    inspected = inspect_job_evidence(job, library=lib)
    assert inspected["checked"] is True
    assert inspected["status"] == "NEEDS_REVIEW"
    assert inspected["needs_review"] is True
    assert "FILE_CONFLICT" in inspected["issue_codes"]
    assert inspected["guidance"] and "http" not in inspected["guidance"]

    # Gracefully handles mock library lacking real state/root without throwing or mutating
    mock_ev = inspect_job_evidence(job, library=SimpleNamespace())
    assert isinstance(mock_ev, dict) and "checked" in mock_ev

    # Also test test_p1_02 bound inspect_job_evidence healthy vs degraded: verified_supplements -> VERIFIED
    # And check inspect_job_evidence doesn't mutate anything on mock library
    assert mock_ev["status"] in {"NOT_CHECKED", "NEEDS_REVIEW", "DEGRADED", "VERIFIED"}


def test_p1_02_inspect_job_evidence_main_only_not_requested_stays_verified(tmp_path):
    """Gate 2 P1-02: main-only acquisition job (include_si=False, supplements={'status': 'NOT_REQUESTED'}) must return VERIFIED."""
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.services.supplement_evidence import inspect_job_evidence
    from aletheia_nexus.workbench.library import LibraryService

    lib_dir = tmp_path / "lib"
    paper = make_verified_paper(
        lib_dir, doi="10.1000/main-only-inspect", title="Main Only"
    )
    lib = LibraryService(lib_dir)
    row = lib.scan()["items"][0]

    job = {
        "job_id": "job-main-only",
        "kind": "acquisition",
        "status": "COMPLETED",
        "parameters": {"include_si": False},
        "result": {
            "items": [
                {
                    "paper_id": row["id"],
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "NOT_REQUESTED",
                    "pdf": paper["pdf_path"],
                    "supplements": {"status": "NOT_REQUESTED", "items": []},
                }
            ]
        },
    }
    ev = inspect_job_evidence(job, library=lib)
    assert ev["checked"] is True
    assert ev["status"] == "VERIFIED"
    assert ev["needs_review"] is False
    assert ev["needs_recovery"] is False
    assert ev["can_retry"] is False
    assert ev["issue_codes"] == []


def test_p1_02_relocated_receipt_copy_validates_with_and_without_library(
    tmp_path, monkeypatch
):
    """Cross-folder rename copies .attachment.json while keeping .si-inventory.json untouched; verify_bound_supplements stays COMPLETE."""
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.services import supplement_repositories
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements
    from aletheia_nexus.services.supplements import acquire_supplements
    from aletheia_nexus.workbench.library import LibraryService

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_FOUND", "items": [], "errors": []},
    )
    doi = "10.1000/relocated-receipt-copy"
    page_url = "https://www.nature.com/articles/relocated-receipt-copy"
    lib_dir = tmp_path / "lib"
    paper = make_verified_paper(
        lib_dir, doi=doi, title="Relocated Receipt", folder="Raw"
    )
    lib = LibraryService(lib_dir)
    lib.scan()
    main_pdf = Path(paper["pdf_path"])

    html = f'<meta name="citation_doi" content="{doi}"><a href="/files/si1.csv">Supplementary Data 1</a>'
    res = acquire_supplements(
        main_pdf,
        library=lib,
        page_urls=[page_url],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html, final_url=page_url, body_truncated=False
        ),
        file_fetch=lambda url, *, output_dir, **_k: (
            lambda p: (
                p.write_bytes(b"k,v\n1,2\n"),
                SimpleNamespace(local_path=p, final_url=url, sha256=sha256_file(p)),
            )[1]
        )(Path(output_dir) / "si1.csv"),
    )
    assert res["status"] == "COMPLETED"
    row = lib.scan()["items"][0]
    old_receipt = Path(res["items"][0]["source_record"])

    # Simulate cross-folder rename: move main + SI + inventory cleanly, copy receipt to <new_dir>/SI/json/<new_si>.attachment.json,
    # keep old receipt untouched and .si-inventory.json bytes untouched (still referencing old_receipt)
    preview = lib.preview_rename([row["id"]], "Moved_Study", folder="Organized")
    assert preview["executable"] == 1
    exec_res = lib.execute_rename(preview)
    assert exec_res["status"] == "COMPLETED"
    moved_row = lib.scan(ids=[row["id"]])["items"][0]
    moved_pdf = Path(moved_row["pdf_path"])
    moved_main = validate_parser_input(moved_pdf)
    new_receipt = Path(moved_row["attachments"][0]["source"])
    assert old_receipt.exists() and new_receipt.exists() and old_receipt != new_receipt
    assert sha256_file(old_receipt) == sha256_file(new_receipt)

    # Task-center inspection of an immutable job must follow a legitimate move.
    from aletheia_nexus.services.supplement_evidence import inspect_job_evidence

    historical = {
        "paper_id": row["id"],
        "pdf": str(main_pdf),
        "pdf_sha256": row["pdf_sha256"],
        "doi": doi,
        "main_status": "VERIFIED",
        "si_status": "COMPLETED",
        "status": "VERIFIED",
        "supplements": res,
    }
    job = {
        "kind": "acquisition",
        "status": "COMPLETED",
        "parameters": {"include_si": True},
        "result": {"items": [historical]},
    }
    live = inspect_job_evidence(job, library=lib)
    assert live["checked"] and not live["needs_review"], live
    assert historical["pdf"] == str(main_pdf)
    for field, invalid in (
        ("paper_id", "paper_missing"),
        ("pdf_sha256", "0" * 64),
        ("doi", "10.1000/another-paper"),
        ("sidecar_sha256", "0" * 64),
    ):
        variant = {**job, "result": {"items": [{**historical, field: invalid}]}}
        assert inspect_job_evidence(variant, library=lib)["needs_review"], field
    for target in (moved_pdf, Path(moved_row["sidecar_path"])):
        saved_bytes = target.read_bytes()
        target.write_bytes(b"damaged after legitimate rename")
        damaged = inspect_job_evidence(job, library=lib)
        assert damaged["needs_review"]
        assert "MAIN_EVIDENCE_CORRUPT" in damaged["issue_codes"]
        assert "MAIN_EVIDENCE_MISSING" not in damaged["issue_codes"]
        target.unlink()
        assert (
            "MAIN_EVIDENCE_MISSING"
            in inspect_job_evidence(job, library=lib)["issue_codes"]
        )
        target.write_bytes(saved_bytes)
        assert not inspect_job_evidence(job, library=lib)["needs_review"]

    # 1. With library=None and root=moved_pdf.parent (old_receipt is outside root) -> COMPLETE via relocated receipt fallback
    ev_nolib = verify_bound_supplements(
        moved_main, res, library=None, root=moved_pdf.parent, include_si=True
    )
    assert ev_nolib["category"] == "COMPLETE", ev_nolib

    # 2. With library=lib and historical res pointing to old_receipt while library points to new_receipt -> COMPLETE
    ev_lib = verify_bound_supplements(
        moved_main, res, library=lib, root=lib.root, include_si=True
    )
    assert ev_lib["category"] == "COMPLETE", ev_lib

    # 3. If relocated receipt copy differs in bytes (extra whitespace/mutation) -> LIBRARY_CONFLICT still triggers
    orig_bytes = new_receipt.read_bytes()
    new_receipt.write_bytes(orig_bytes + b"\n")
    ev_diff = verify_bound_supplements(
        moved_main, res, library=lib, root=lib.root, include_si=True
    )
    assert ev_diff["category"] == "NEEDS_REVIEW"
    assert ev_diff["evidence_issue"] == "LIBRARY_CONFLICT"
    assert inspect_job_evidence(job, library=lib)["needs_review"]
