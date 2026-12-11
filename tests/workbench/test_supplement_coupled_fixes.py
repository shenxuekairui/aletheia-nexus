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
