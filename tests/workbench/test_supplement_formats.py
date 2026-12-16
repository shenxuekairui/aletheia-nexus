"""Actual format corrections preserve source bytes and never execute attachments."""

import io
import json
import socket
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from an_testkit.media import bmff_box as _bmff_box
from an_testkit.media import mp4_bytes
from pypdf import PdfWriter

from aletheia_nexus.content.errors import ParserInputError
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.acquisition import AcquisitionService
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.supplement_formats import resolve_extension
from aletheia_nexus.workbench.supplements import _validate_attachment


def _rar4_block(block_type: int, flags: int, extra: bytes = b"") -> bytes:
    size = 7 + len(extra)
    body = struct.pack("<BHH", block_type, flags, size) + extra
    crc = zlib.crc32(body) & 0xFFFF
    return struct.pack("<H", crc) + body


def rar4_bytes() -> bytes:
    main = _rar4_block(0x73, 0x0000, b"\x00" * 6)
    end = _rar4_block(0x7B, 0x4000)
    return b"Rar!\x1a\x07\x00" + main + end


def _rar5_vint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _rar5_block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
    body = _rar5_vint(head_type) + _rar5_vint(flags) + payload
    crc_region = _rar5_vint(len(body)) + body
    crc = zlib.crc32(crc_region) & 0xFFFFFFFF
    return struct.pack("<I", crc) + crc_region


def rar5_bytes() -> bytes:
    return b"Rar!\x1a\x07\x01\x00" + _rar5_block(1, 0, b"\x00") + _rar5_block(5, 0)


def _corrupt_byte(data: bytes, index: int) -> bytes:
    buf = bytearray(data)
    buf[index] ^= 0xFF
    return bytes(buf)


def archive(member):
    out = io.BytesIO()
    with ZipFile(out, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr(member, "<fixture/>")
    return out.getvalue()


@pytest.mark.parametrize(
    "declared,body,expected",
    [
        (".jpg", b"\x89PNG\r\n\x1a\nfixture", ".png"),
        (".doc", archive("word/document.xml"), ".docx"),
        (".doc", b"{\\rtf1 fixture}", ".rtf"),
        (".xlsx", archive("xl/workbook.xml"), ".xlsx"),
        (".jpeg", b"\xff\xd8\xfffixture", ".jpeg"),
        (".tif", b"II*\x00fixture", ".tif"),
        (".mpg", b"\x00\x00\x01\xbafixture", ".mpg"),
        (".mpeg", b"\x00\x00\x01\xb3fixture", ".mpeg"),
        (".rar", rar4_bytes(), ".rar"),
        (".rar", rar5_bytes(), ".rar"),
        (".pdf", mp4_bytes(), ".mp4"),
        (".mp4", mp4_bytes(), ".mp4"),
        (".mov", mp4_bytes(brand=b"qt  "), ".mov"),
        (".py", b'raise RuntimeError("must never execute")\n', ".py"),
    ],
)
def test_declared_and_actual_formats_are_resolved_without_modifying_bytes(
    tmp_path, declared, body, expected
):
    p = tmp_path / "download.part"
    p.write_bytes(body)
    assert resolve_extension(p, declared, "application/octet-stream") == expected
    report = supplements._validate_attachment(p, expected)
    assert report["parseable"] is False
    if expected == ".rar":
        assert report["integrity_depth"] == "header_verified_only"
    assert p.read_bytes() == body


@pytest.mark.parametrize(
    "suffix,body",
    [
        (".rar", b"not rar"),
        (".rar", b"Rar!\x1a\x07\x00fixture"),
        (".rar", b"Rar!\x1a\x07\x01\x00fixture"),
        (".rar", rar4_bytes()[:-2] + b"\x00\x00"),
        (".rar", _corrupt_byte(rar5_bytes(), 8)),
        (".rar", b"Rar!\x1a\x07\x00" + _rar4_block(0x73, 0x0000, b"\x00" * 6)),
        (".mp4", b"not an mp4 file at all"),
        (".mov", b"<!doctype html><html>Login</html>"),
        (".mp4", _bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isom")),
        (
            ".mp4",
            _bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isom")
            + struct.pack(">I4s", 64, b"moov")
            + b"\x00" * 4,
        ),
        (".mpg", b"not video"),
        (".py", b"bad\x00text"),
        (".docx", archive("unrelated.xml")),
        (".xlsx", b"<!doctype html><html>Login</html>"),
    ],
)
def test_format_expansion_does_not_accept_invalid_archives_login_or_binary_scripts(
    tmp_path, suffix, body
):
    p = tmp_path / "download.part"
    p.write_bytes(body)
    with pytest.raises((ValueError, OSError)):
        supplements._validate_attachment(
            p, resolve_extension(p, suffix, "application/octet-stream")
        )


def test_corrected_format_receipt_keeps_declared_type_parent_and_original_bytes(
    tmp_path,
):
    main = tmp_path / "main.pdf"
    w = PdfWriter()
    w.add_blank_page(width=100, height=100)
    w.write(main)
    register_local_pdf(
        main, output_dir=tmp_path, title="Main fixture", doi="10.1000/main"
    )
    gated = validate_parser_input(main)
    before = gated.sidecar_path.read_bytes()
    data = b"\x89PNG\r\n\x1a\nfixture"
    calls = []

    def fetch(url, output_dir, **kwargs):
        calls.append(url)
        p = output_dir / "file.part"
        p.write_bytes(data)
        return SimpleNamespace(local_path=p, sha256=sha256_file(p), final_url=url)

    options = dict(
        page_urls=["https://www.nature.com/articles/main"],
        page_fetch=lambda *a, **k: SimpleNamespace(
            text='<meta name="citation_doi" content="10.1000/main"><a href="/si.jpg">Supplementary material</a>',
            final_url="https://www.nature.com/articles/main",
            body_truncated=False,
        ),
        file_fetch=fetch,
    )
    first = supplements.acquire_supplements(main, **options)
    assert first["status"] == "COMPLETED"
    item = first["items"][0]
    record = json.loads(Path(item["source_record"]).read_text("utf-8"))
    assert (
        Path(item["path"]).suffix == ".png" and Path(item["path"]).read_bytes() == data
    )
    assert record["validation"]["declared_extension"] == ".jpg"
    assert record["validation"]["detected_extension"] == ".png"
    assert (
        record["validation"]["extension_corrected"]
        and not record["validation"]["executed"]
    )
    second = supplements.acquire_supplements(main, **options)
    assert second["items"][0]["status"] == "REUSED" and len(calls) == 1
    assert before == gated.sidecar_path.read_bytes()


def test_generic_native_fallback_does_not_treat_review_help_or_rss_as_files():
    page = "https://iopscience.iop.org/article/10.1000/main"
    html = """<meta name="citation_doi" content="10.1000/main"><h2>Peer review</h2>
    <a href="/about/peer-review">Peer review models</a><a href="/journal/rss/123">RSS</a>
    <a href="/review.pdf">Peer review file</a>
    <a href="/core/services/authors/publishing-supplementary-material">Publishing supplementary material</a>"""
    result = supplements.discover_attachments(html, page, doi="10.1000/main")
    assert [x["url"] for x in result["items"]] == [
        "https://iopscience.iop.org/review.pdf"
    ]


def test_explicit_download_hint_preserves_an_opaque_review_file_endpoint():
    result = supplements.discover_attachments(
        '<meta name="citation_doi" content="10.1000/main"><a href="/opaque/123" download>Peer review file</a><a href="/journal/rss/123" type="application/rss+xml">Peer review</a>',
        "https://iopscience.iop.org/article/10.1000/main",
        doi="10.1000/main",
    )
    assert [x["url"] for x in result["items"]] == [
        "https://iopscience.iop.org/opaque/123"
    ]


def test_corrupted_rar5_crc_and_large_moov_at_end_mp4_gate(tmp_path):
    bad_rar5 = bytearray(rar5_bytes())
    bad_rar5[8] ^= 0xFF
    bad_path = tmp_path / "bad.rar"
    bad_path.write_bytes(bytes(bad_rar5))
    with pytest.raises(ValueError, match="invalid_compressed_attachment"):
        supplements._validate_attachment(bad_path, ".rar")

    # Empty or header-only containers used to be saved and indefinitely reused.
    ftyp = _bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    for invalid in (
        _bmff_box(b"ftyp", b"isom") + _bmff_box(b"mdat", b""),
        ftyp + _bmff_box(b"mdat", b""),
        ftyp + _bmff_box(b"moov", b""),
        ftyp + _bmff_box(b"moov", bytes(16)) + _bmff_box(b"mdat", bytes(16)),
        mp4_bytes(mdat_padding=0),
        mp4_bytes()[:-1],
    ):
        bad_path.write_bytes(invalid)
        with pytest.raises(ValueError, match="invalid_media_attachment"):
            supplements._validate_attachment(bad_path, ".mp4")

    large_mp4 = tmp_path / "large.mp4"
    large_mp4.write_bytes(mp4_bytes(mdat_padding=128 * 1024))
    assert resolve_extension(large_mp4, "", "application/octet-stream") == ".mp4"
    assert supplements._validate_attachment(large_mp4, ".mp4")["parseable"] is False


def test_encrypted_and_zero_page_si_pdfs_are_saved_unparseable_without_crashing(
    tmp_path,
):
    library = LibraryService(tmp_path / "library")
    main = library.root / "main.pdf"
    w = PdfWriter()
    w.add_blank_page(width=100, height=100)
    w.write(main)
    register_local_pdf(
        main, output_dir=library.root, title="Main article", doi="10.1000/main"
    )
    library.scan()
    gated = validate_parser_input(main)
    before_main = (main.read_bytes(), gated.sidecar_path.read_bytes())

    enc_buf = io.BytesIO()
    enc_writer = PdfWriter()
    enc_writer.add_blank_page(width=100, height=100)
    enc_writer.encrypt("secret")
    enc_writer.write(enc_buf)

    empty_buf = io.BytesIO()
    empty_writer = PdfWriter()
    empty_writer.write(empty_buf)

    bodies = {
        "/encrypted.pdf": enc_buf.getvalue(),
        "/empty.pdf": empty_buf.getvalue(),
        "/archive.rar": rar5_bytes(),
    }

    def file_fetch(url, output_dir, **kwargs):
        key = "/" + url.rsplit("/", 1)[1]
        p = Path(output_dir) / "dl.part"
        p.write_bytes(bodies[key])
        return SimpleNamespace(local_path=p, sha256=sha256_file(p), final_url=url)

    result = supplements.acquire_supplements(
        main,
        library=library,
        page_urls=["https://www.nature.com/articles/main"],
        page_fetch=lambda *a, **k: SimpleNamespace(
            text=(
                '<meta name="citation_doi" content="10.1000/main">'
                '<a href="/encrypted.pdf">Supplementary Information 1</a>'
                '<a href="/empty.pdf">Supplementary Information 2</a>'
                '<a href="/archive.rar">Supplementary File Archive</a>'
            ),
            final_url="https://www.nature.com/articles/main",
            body_truncated=False,
        ),
        file_fetch=file_fetch,
    )
    assert result["status"] == "COMPLETED"
    assert len(result["items"]) == 3
    for pdf_item in result["items"][:2]:
        assert pdf_item["parseable"] is False
        assert pdf_item["unparseable_reason"] == "encrypted_or_empty_pdf"
        receipt = json.loads(Path(pdf_item["source_record"]).read_text("utf-8"))
        assert receipt["validation"]["parseable"] is False
        assert receipt["validation"]["unparseable_reason"] == "encrypted_or_empty_pdf"
        with pytest.raises(ParserInputError):
            validate_parser_input(pdf_item["path"])
    rar_item = result["items"][2]
    assert rar_item["integrity_depth"] == "header_verified_only"
    assert (main.read_bytes(), gated.sidecar_path.read_bytes()) == before_main

    # Also verify LibraryService.import_attachment preserves unparseable_reason & skips register_local_pdf
    paper = library.scan()["items"][0]
    local_enc = tmp_path / "local-encrypted.pdf"
    local_enc.write_bytes(enc_buf.getvalue())
    imported = library.import_attachment(paper["id"], local_enc, role="SUPPLEMENT")
    assert imported["sidecar"] is None
    imported_receipt = json.loads(Path(imported["source"]).read_text("utf-8"))
    assert imported_receipt["validation"]["parseable"] is False
    assert (
        imported_receipt["validation"]["unparseable_reason"] == "encrypted_or_empty_pdf"
    )


_SI_INT_DOI = "10.1000/si-integration"
_SI_INT_TITLE = "Synthetic article about catalytic material stability"
_SI_INT_PAGE = "https://www.nature.com/articles/material-stability"
_SI_INT_MAIN = _SI_INT_PAGE + ".pdf"


def _si_pdf_bytes(title):
    writer, output = PdfWriter(), io.BytesIO()
    writer.add_blank_page(width=600, height=800)
    writer.add_metadata({"/Title": title})
    writer.write(output)
    return output.getvalue()


def _si_spreadsheet_bytes():
    output = io.BytesIO()
    with ZipFile(output, "w") as archive_zip:
        archive_zip.writestr("[Content_Types].xml", "<Types/>")
        archive_zip.writestr("xl/workbook.xml", "<workbook/>")
    return output.getvalue()


@pytest.mark.parametrize(
    "case", ["complete", "one_failed", "limited", "main_mismatch", "disabled", "no_si"]
)
def test_main_engine_through_multi_format_si_and_checkpoint_resume(
    tmp_path, monkeypatch, case
):
    calls = []
    original_init = httpx.Client.__init__
    article = f'<meta name="citation_doi" content="{_SI_INT_DOI}"><meta name="citation_title" content="{_SI_INT_TITLE}"><a href="{_SI_INT_MAIN}">Article PDF</a><section aria-label="Supplementary material"><a href="/files/si.pdf">S1</a><a href="/download?file=table">S2</a><a href="/files/data.csv">S3</a></section>'
    if case == "no_si":
        article = article.split("<section")[0]
    work = {
        "DOI": _SI_INT_DOI,
        "title": [_SI_INT_TITLE],
        "type": "journal-article",
        "publisher": "Fixture publisher",
        "link": [
            {
                "URL": _SI_INT_MAIN,
                "content-type": "application/pdf",
                "content-version": "vor",
                "intended-application": "text-mining",
            }
        ],
        "resource": {"primary": {"URL": _SI_INT_PAGE}},
    }

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if request.url.host == "api.crossref.org":
            return httpx.Response(
                200, json={"status": "ok", "message-type": "work", "message": work}
            )
        if url == _SI_INT_MAIN:
            return httpx.Response(
                200,
                content=_si_pdf_bytes(
                    "An unrelated document"
                    if case == "main_mismatch"
                    else _SI_INT_TITLE
                ),
                headers={"content-type": "application/pdf"},
            )
        if request.url.host == "doi.org":
            return httpx.Response(302, headers={"location": _SI_INT_PAGE})
        if url == _SI_INT_PAGE:
            return httpx.Response(
                200, text=article, headers={"content-type": "text/html"}
            )
        if request.url.path == "/files/si.pdf":
            return httpx.Response(
                200,
                content=_si_pdf_bytes("Supplementary Information fixture"),
                headers={"content-type": "application/pdf"},
            )
        if request.url.path == "/download":
            return httpx.Response(
                200,
                content=b"<html>Login</html>"
                if case == "one_failed"
                else _si_spreadsheet_bytes(),
                headers={"content-type": "application/octet-stream"},
            )
        if request.url.path == "/files/data.csv":
            return httpx.Response(
                200,
                content=b"condition,value\na,1\n",
                headers={"content-type": "text/csv"},
            )
        return httpx.Response(
            404, json={"error": "fixture has no alternate repository"}
        )

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", init)
    # All HTTP is fulfilled above. Keep the real DNS safety gate deterministic
    # on machines whose proxy resolves publisher names to reserved fake IPs.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    for name in ("OPENALEX_API_KEY", "UNPAYWALL_EMAIL", "ELSEVIER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    library = LibraryService(tmp_path / "library")
    service = AcquisitionService(library.root, library=library)
    options = {
        "public_only": True,
        "include_si": case != "disabled",
        "timeout": 2,
        "max_si_files": 2 if case == "limited" else 20,
        "metadata_max_attempts": 1,
        "discovery_max_attempts": 1,
        "max_attempts_per_route": 1,
        "max_attempts_per_file": 1,
    }
    report = service.run([{"doi": _SI_INT_DOI, "title": _SI_INT_TITLE}], options)
    row = report["items"][0]
    if case == "main_mismatch":
        assert row["status"] != "VERIFIED" and report["success"] == 0
        assert not any("/files/" in url or "/download?" in url for url in calls)
        return
    assert row["status"] == "VERIFIED" and row["identity_verified"], (row, calls)
    main = validate_parser_input(row["pdf"])
    assert main.identity_basis == "acquisition_verified"
    before = main.pdf_sha256, main.sidecar_path.read_bytes()
    if case == "disabled":
        assert not any("/files/" in url or "/download?" in url for url in calls)
        assert report["status"] == "COMPLETED"
        return
    if case == "no_si":
        assert row["si_status"] == "SI_NOT_FOUND" and report["status"] == "COMPLETED", (
            row.get("si_error"),
            row.get("supplements"),
        )
        assert report["si_incomplete_count"] == 0 and not report["warnings"]
        assert not any("/files/" in url or "/download?" in url for url in calls)
        main_calls = calls.count(_SI_INT_MAIN)
        resumed = service.run(
            [{"doi": _SI_INT_DOI, "title": _SI_INT_TITLE}],
            options,
            checkpoint_path=report["checkpoint"],
        )
        assert (
            resumed["items"][0]["resumed"] and calls.count(_SI_INT_MAIN) == main_calls
        )
        assert resumed["items"][0]["si_status"] == "SI_NOT_FOUND"
        assert (sha256_file(main.pdf_path), main.sidecar_path.read_bytes()) == before
        return
    assert row["si_status"] == (
        "PARTIAL" if case in {"one_failed", "limited"} else "COMPLETED"
    )
    assert report["status"] == row["si_status"]
    saved = [i for i in row["supplements"]["items"] if i["status"] == "SAVED"]
    assert len(saved) == (3 if case == "complete" else 2)
    assert {Path(i["path"]).suffix for i in saved} == (
        {".pdf", ".csv"}
        if case == "one_failed"
        else {".pdf", ".xlsx"}
        if case == "limited"
        else {".pdf", ".xlsx", ".csv"}
    )
    for item in saved:
        receipt = json.loads(Path(item["source_record"]).read_text("utf-8"))
        assert receipt["parent"]["pdf_sha256"] == main.pdf_sha256
    main_calls = calls.count(_SI_INT_MAIN)
    result = service.run(
        [{"doi": _SI_INT_DOI, "title": _SI_INT_TITLE}],
        options,
        checkpoint_path=report["checkpoint"],
    )
    assert result["items"][0]["resumed"]
    assert calls.count(_SI_INT_MAIN) == main_calls
    assert sum(
        i["status"] == "REUSED" for i in result["items"][0]["supplements"]["items"]
    ) == len(saved)
    assert (sha256_file(main.pdf_path), main.sidecar_path.read_bytes()) == before
    assert len(library.scan()["items"]) == 1


_REFERENCE_POINTER = '<p>Supplemental material is hosted below by <a href="https://repository.example">the repository</a></p>'


@pytest.mark.parametrize("name", ["package.suppl", "index.html", "readme.txt"])
def test_external_reference_only_zip_is_not_a_delivered_si(tmp_path, name):
    path = tmp_path / "file.zip"
    with ZipFile(path, "w") as zip_file:
        zip_file.writestr(name, _REFERENCE_POINTER)
    with pytest.raises(
        ValueError, match="attachment_archive_contains_only_external_references"
    ):
        _validate_attachment(path, ".zip")


@pytest.mark.parametrize("payload", [b"a,b\n1,2\n", b"Scientific observations " * 100])
def test_archive_with_real_data_or_substantive_text_is_preserved(tmp_path, payload):
    path = tmp_path / "file.zip"
    with ZipFile(path, "w") as zip_file:
        zip_file.writestr("index.html", _REFERENCE_POINTER)
        zip_file.writestr("data.csv", payload)
    assert _validate_attachment(path, ".zip")["archive_crc_verified"]


def test_substantive_html_is_not_rejected_for_linking_to_more_material(tmp_path):
    path = tmp_path / "file.zip"
    with ZipFile(path, "w") as zip_file:
        zip_file.writestr(
            "data.html", _REFERENCE_POINTER + "<p>" + "Observation " * 100 + "</p>"
        )
    assert _validate_attachment(path, ".zip")["archive_crc_verified"]
