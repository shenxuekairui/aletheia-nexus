"""Synthetic template coverage, kept distinct from real publisher acceptance."""

import io
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from pypdf import PdfWriter

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.supplement_formats import (
    resolve_extension,
    response_filename_suffix,
)
from aletheia_nexus.workbench.supplement_pages import expand_supplement_pages
from aletheia_nexus.workbench.supplement_plos import storage_url_allowed

DOI = "10.1000/coverage"
PAGE = "https://www.nature.com/articles/coverage"


def html(body, doi=DOI):
    return f'<meta name="citation_doi" content="{doi}">{body}'


def discover(body, page=PAGE):
    return supplements.discover_attachments(html(body), page, doi=DOI)


@pytest.mark.parametrize(
    "page",
    [
        PAGE,
        "https://independent-journal.example/article/x",
        "https://onlinelibrary.wiley.com/doi/x",
    ],
)
@pytest.mark.parametrize(
    "markup",
    [
        '<button data-download-url="/assets/s1.xlsx">Supplementary Data</button>',
        '<a href="javascript:;" data-download-href="/assets/s1.xlsx" aria-label="Supplementary Data">Download</a>',
        '<button data-url="/assets/s1.xlsx"><span>Supporting Information</span></button>',
    ],
)
def test_explicit_download_controls_work_without_a_publisher_adapter(page, markup):
    result = discover(markup, page)
    assert result["status"] == "DISCOVERED"
    assert len(result["items"]) == 1 and result["items"][0]["extension"] == ".xlsx"


def test_data_url_controls_without_si_semantics_are_not_attachments():
    assert not discover('<button data-url="/assets/user-guide.pdf">Help</button>')[
        "items"
    ]
    assert not discover(
        '<script><button data-url="/assets/x.pdf">Supplementary Data</button></script>'
    )["items"]


@pytest.mark.parametrize(
    "url,role",
    [
        ("/peer-review.pdf", "PEER_REVIEW"),
        ("/source-data.xlsx", "SOURCE_DATA"),
        ("/reporting-summary.pdf", "REPORTING_SUMMARY"),
    ],
)
def test_short_supplement_labels_do_not_override_more_specific_material_roles(
    url, role
):
    assert supplements.attachment_role("Supplementary 1", url) == role


def test_nested_encoding_requires_the_exact_parent_article_and_attachment_role():
    article = {
        "@type": "ScholarlyArticle",
        "identifier": DOI,
        "associatedMedia": {
            "name": "Supplementary dataset",
            "encoding": {
                "@type": "DataDownload",
                "contentUrl": "/assets/s1.csv",
                "encodingFormat": "text/csv",
            },
        },
    }
    body = '<script type="application/ld+json">' + json.dumps(article) + "</script>"
    result = discover(body)
    assert result["items"][0]["extension"] == ".csv"
    article["associatedMedia"]["name"] = "Ordinary article media"
    assert not discover(
        '<script type="application/ld+json">' + json.dumps(article) + "</script>"
    )["items"]


def test_explicit_supplement_directory_with_doi_is_a_page_but_its_binary_is_a_file():
    result = discover(
        '<a href="/suppl/10.1000/coverage">Supplementary Material</a><a href="/suppl/10.1000/coverage/s1.pdf">Supplementary PDF</a>'
    )
    assert [i["kind"] for i in result["items"]] == ["page", "file"]


@pytest.mark.parametrize("suffix", [".zip", ".xlsx", ".docx"])
def test_container_with_corrupt_payload_is_not_accepted_from_its_directory_alone(
    tmp_path, suffix
):
    data = bytearray(office(suffix))
    marker = b"<fixture/>" if suffix != ".zip" else b"name,value"
    index = data.index(marker)
    data[index] ^= 1
    path = tmp_path / ("corrupt" + suffix)
    path.write_bytes(data)
    with pytest.raises(ValueError, match="archive_member_crc_mismatch"):
        supplements._validate_attachment(path, suffix)


def test_truncated_or_failed_discovery_never_becomes_no_si():
    assert supplements.supplement_outcome([], [], truncated=True) == "PARTIAL"
    assert supplements.supplement_outcome([], [{"status": "PAGE_FAILED"}]) == "FAILED"
    assert supplements.supplement_outcome([], []) == "SI_NOT_FOUND"


def pdf(width=200):
    writer, output = PdfWriter(), io.BytesIO()
    writer.add_blank_page(width=width, height=200)
    writer.write(output)
    return output.getvalue()


def office(suffix):
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        member = {
            ".docx": "word/document.xml",
            ".xlsx": "xl/workbook.xml",
            ".pptx": "ppt/presentation.xml",
        }.get(suffix)
        if member:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr(member, "<fixture/>")
        elif suffix in {".odt", ".ods", ".odp"}:
            mime = {".odt": "text", ".ods": "spreadsheet", ".odp": "presentation"}[
                suffix
            ]
            archive.writestr("mimetype", "application/vnd.oasis.opendocument." + mime)
            archive.writestr("content.xml", "<fixture/>")
        else:
            archive.writestr("data.csv", "name,value\na,1\n")
    return output.getvalue()


@pytest.mark.parametrize(
    "page,target",
    [
        (
            "https://www.nature.com/articles/x",
            "https://static-content.springer-cdn.com/x.pdf",
        ),
        (
            "https://link.springer.com/article/x",
            "https://static-content.springer-cdn.com/x.pdf",
        ),
        ("https://pubs.acs.org/doi/x", "/assets/x.pdf"),
        ("https://pubs.rsc.org/en/content/articlehtml/x", "/suppdata/x/si.zip"),
        ("https://onlinelibrary.wiley.com/doi/x", "/assets/x.docx"),
        ("https://www.sciencedirect.com/science/article/x", "/assets/x.xlsx"),
        ("https://www.science.org/doi/x", "/assets/x.pdf"),
        ("https://journals.plos.org/plosone/article", "/assets/x.csv"),
        ("https://www.mdpi.com/article/x", "https://mdpi-res.com/files/x.pdf"),
        ("https://www.pnas.org/doi/x", "/assets/x.pdf"),
        ("https://www.frontiersin.org/articles/x", "/files/x.docx"),
        (
            "https://academic.oup.com/journal/x",
            "https://oup.silverchair-cdn.com/files/x.zip",
        ),
        ("https://www.cambridge.org/core/journals/x", "/core/services/aop/file/x.pdf"),
        ("https://www.tandfonline.com/doi/x", "/assets/x.pdf"),
        ("https://journals.sagepub.com/doi/x", "/assets/x.xlsx"),
        ("https://www.bmj.com/content/x", "/content/x/dc1.pdf"),
        ("https://ieeexplore.ieee.org/document/x", "/files/x.zip"),
        ("https://iopscience.iop.org/article/x", "/files/x.csv"),
        (
            "https://pubs.aip.org/journal/x",
            "https://aip.silverchair-cdn.com/files/x.pdf",
        ),
        ("https://journals.aps.org/prl/x", "/files/x.pdf"),
        ("https://elifesciences.org/articles/x", "/files/x.xlsx"),
        ("https://karger.com/journal/x", "/files/x.pdf"),
        ("https://independent-journal.example/article/x", "/assets/x.pdf"),
        (
            "https://royalsocietypublishing.org/doi/x",
            "https://royalsociety.silverchair-cdn.com/files/x.pdf",
        ),
        (
            "https://journals.biologists.com/journal/x",
            "https://biologists.silverchair-cdn.com/files/x.xlsx",
        ),
        ("https://peerj.com/articles/x", "/files/x.csv"),
        ("https://bg.copernicus.org/articles/x", "/files/x.zip"),
    ],
)
def test_generic_semantic_section_across_publisher_families(page, target):
    result = discover(
        f'<section aria-label="Supplementary materials"><a href="{target}">Download 1</a></section><a href="/main.pdf">Article</a>',
        page,
    )
    assert len(result["items"]) == 1
    assert result["items"][0]["role"] == "SUPPLEMENT"


def test_headings_repeated_urls_buttons_boundaries_and_hidden_navigation():
    result = discover("""<nav><a href="/nav.pdf">Supplementary material</a></nav>
    <h2>Supporting information</h2><a href="/one.pdf">S1</a>
    <a href="/one.pdf">Again</a><button data-href="/two.zip" aria-label="Supporting information">S2</button>
    <h3>References</h3><a href="/cited.pdf">Reference document</a>
    <script><a href="/hidden.zip">Supplementary material</a></script>
    <section class="supplementary-material"><a href="/three.csv">Additional file 3</a></section>""")
    assert [Path(i["url"]).name for i in result["items"]] == [
        "one.pdf",
        "two.zip",
        "three.csv",
    ]


def test_long_article_does_not_lose_late_si_but_limits_remain_visible():
    body = "".join(f'<a href="/reference/{i}">Citation</a>' for i in range(500))
    assert (
        len(discover(body + '<a href="/si.pdf">Supplementary material</a>')["items"])
        == 1
    )
    result = discover(
        "".join(f'<a href="/si{i}.csv">Supplementary data</a>' for i in range(260))
    )
    assert len(result["items"]) == 256 and result["truncated"]


@pytest.mark.parametrize(
    "field", ["associatedMedia", "hasPart", "supplementaryMaterial"]
)
def test_jsonld_article_binds_structured_attachments_without_using_citations(field):
    article = {
        "@type": "ScholarlyArticle",
        "identifier": {"propertyID": "doi", "value": DOI},
        field: [
            {
                "name": "Supplementary material",
                "contentUrl": "/download?id=si",
                "encodingFormat": "application/pdf",
            }
        ],
        "citation": {"@type": "ScholarlyArticle", "doi": "10.1000/cited"},
    }
    body = (
        '<script type="application/ld+json">'
        + json.dumps({"@graph": [article]})
        + "</script>"
    )
    result = supplements.discover_attachments(body, PAGE, doi=DOI)
    assert len(result["items"]) == 1 and result["items"][0]["extension"] == ".pdf"
    conflict = body + '<meta name="citation_doi" content="10.1000/other">'
    assert (
        supplements.discover_attachments(conflict, PAGE, doi=DOI)["status"]
        == "IDENTITY_NOT_CONFIRMED"
    )
    article[field][0]["name"] = "Main article PDF"
    if field != "supplementaryMaterial":
        assert not supplements.discover_attachments(
            '<script type="application/ld+json">' + json.dumps(article) + "</script>",
            PAGE,
            doi=DOI,
        )["items"]


@pytest.mark.parametrize(
    "query,accepted",
    [
        ("type=supplementary&id=10.1000/coverage.s001", True),
        ("type=supplementary&id=info:doi/10.1000/coverage.s012", True),
        ("type=supplementary&id=10.1000/wrong.s001", False),
        ("type=supplementary&id=10.1000/coverage.g001", False),
        ("type=manuscript&id=10.1000/coverage", False),
        ("type=supplementary&id=10.1000/coverage.s001&id=10.1000/other.s001", False),
    ],
)
def test_plos_extensionless_query_identity(query, accepted):
    result = discover(
        f'<a href="/plosone/article/file?{query}">File S1</a>',
        "https://journals.plos.org/plosone/article",
    )
    assert bool(result["items"]) == accepted


@pytest.mark.parametrize(
    "host", ["science.org", "pnas.org", "tandfonline.com", "journals.sagepub.com"]
)
def test_doi_supplement_routes_cannot_bind_another_article(host):
    page = f"https://{host}/doi/{DOI}"
    for target, accepted in [(DOI, True), ("10.1000/other", False)]:
        result = discover(
            f'<a href="/doi/suppl/{target}/suppl_file/x.pdf">Download</a>', page
        )
        assert bool(result["items"]) == accepted


@pytest.mark.parametrize(
    "suffix,body,mime",
    [
        (".pdf", pdf(), "application/octet-stream"),
        *(
            (s, office(s), "application/octet-stream")
            for s in (".xlsx", ".docx", ".pptx", ".zip", ".odt", ".ods", ".odp")
        ),
        (".rtf", b"{\\rtf1 fixture}", "application/octet-stream"),
        (".csv", b"name,value\na,1\n", "text/csv; charset=utf-8"),
        (
            ".xls",
            bytes.fromhex("d0cf11e0a1b11ae1") + b"fixture",
            "application/vnd.ms-excel",
        ),
        (".png", b"\x89PNG\r\n\x1a\nfixture", "image/png"),
        (".tiff", b"II*\x00fixture", "image/tiff"),
        (".gif", b"GIF89afixture", "image/gif"),
    ],
)
def test_extensionless_file_format_resolution_and_existing_validation(
    tmp_path, suffix, body, mime
):
    path = tmp_path / "download.part"
    path.write_bytes(body)
    assert resolve_extension(path, "", mime) == suffix
    checked = supplements._validate_attachment(path, suffix)
    assert checked["type"] == suffix[1:]


@pytest.mark.parametrize(
    "body,mime",
    [
        (b"<html>Login</html>", "application/pdf"),
        (b"arbitrary binary\x00", "application/octet-stream"),
        (b"not a spreadsheet", "application/vnd.ms-excel"),
    ],
)
def test_extensionless_responses_never_turn_login_or_unknown_bytes_into_si(
    tmp_path, body, mime
):
    path = tmp_path / "download.part"
    path.write_bytes(body)
    with pytest.raises(ValueError):
        supplements._validate_attachment(path, resolve_extension(path, "", mime))


@pytest.mark.parametrize(
    "case",
    ["success", "wrong_doi", "challenge", "outside", "nested", "truncated", "failed"],
)
def test_one_level_supplement_landing_page_gate(case):
    discovery = discover('<a href="/supplementary-material">Supplementary material</a>')
    # Generic /supplementary-material is an explicit landing route.
    assert discovery["items"][0]["kind"] == "page"
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        if case == "failed":
            raise OSError("fixture network")
        body = (
            '<a href="/si.pdf">Supplementary material</a>'
            if case != "nested"
            else '<a href="/s2">Supplementary material</a>'
        )
        if case == "challenge":
            body += " Verify you are human"
        return SimpleNamespace(
            text=html(body, "10.1000/other" if case == "wrong_doi" else DOI),
            final_url="https://untrusted.example/page" if case == "outside" else url,
            body_truncated=case == "truncated",
        )

    result = expand_supplement_pages(
        discovery, fetch=fetch, doi=DOI, title=None, timeout=2
    )
    assert len(calls) == 1
    assert bool(result["items"]) == (case == "success")
    assert bool(result["errors"]) == (case != "success")
    if case == "success":
        assert result["items"][0]["evidence"]["article_page"] == PAGE


@pytest.mark.parametrize("failure,max_files", [(False, 20), (True, 20), (False, 2)])
def test_multi_file_multi_format_save_reuse_and_main_immutability(
    tmp_path, failure, max_files
):
    library = LibraryService(tmp_path / "library")
    main = library.root / "main.pdf"
    main.write_bytes(pdf(200))
    register_local_pdf(main, output_dir=main.parent, title="Fixture main", doi=DOI)
    library.scan()
    sidecar = validate_parser_input(main).sidecar_path
    before = (main.read_bytes(), sidecar.read_bytes())
    bodies = {
        "pdf": (pdf(300), "application/pdf"),
        "xlsx": (office(".xlsx"), "application/octet-stream"),
        "docx": (office(".docx"), "application/octet-stream"),
        "zip": (office(".zip"), "application/zip"),
        "csv": (b"a,b\n1,2\n", "text/csv"),
    }
    article = html(
        "".join(
            f'<a href="/download?file={key}">Supplementary material {key}</a>'
            for key in bodies
        )
    )
    calls = []

    def fetch(url, output_dir, **kwargs):
        key = url.rsplit("=", 1)[1]
        calls.append(key)
        body, mime = bodies[key]
        if failure and key == "docx":
            body = b"<html>Login</html>"
        path = output_dir / "download.part"
        path.write_bytes(body)
        return SimpleNamespace(
            local_path=path, sha256=sha256_file(path), final_url=url, content_type=mime
        )

    kwargs = dict(
        library=library,
        page_urls=[PAGE],
        max_files=max_files,
        page_fetch=lambda *a, **k: SimpleNamespace(
            text=article, final_url=PAGE, body_truncated=False
        ),
        file_fetch=fetch,
    )
    result = supplements.acquire_supplements(main, **kwargs)
    assert result["status"] == ("PARTIAL" if failure or max_files < 5 else "COMPLETED")
    saved = [i for i in result["items"] if i["status"] == "SAVED"]
    assert len(saved) == min(max_files, 5) - int(failure)
    second = supplements.acquire_supplements(main, **kwargs)
    assert sum(i["status"] == "REUSED" for i in second["items"]) == len(saved)
    assert len(calls) == min(max_files, 5) + int(failure)
    assert (main.read_bytes(), sidecar.read_bytes()) == before
    rows = library.scan()["items"]
    assert len(rows) == 1 and len(rows[0]["attachments"]) == len(saved)
    for item in saved:
        receipt = json.loads(Path(item["source_record"]).read_text("utf-8"))
        assert receipt["sha256"] == sha256_file(Path(item["path"]))
        assert receipt["parent"]["doi"] == DOI
    assert not list((main.parent / "SI").glob("*.part"))


def test_known_pdf_source_candidates_recover_article_routes():
    for source, doi, expected in [
        (
            "https://link.springer.com/content/pdf/10.1000/coverage.pdf",
            DOI,
            "https://link.springer.com/article/" + DOI,
        ),
        (
            "https://pubs.rsc.org/en/content/articlepdf/2024/cc/d4cc01176g",
            "10.1039/d4cc01176g",
            "https://pubs.rsc.org/en/content/articlehtml/2024/cc/d4cc01176g",
        ),
    ]:
        assert (
            supplements._source_page_candidates({"candidate": {"url": source}}, doi)[0]
            == expected
        )


@pytest.mark.parametrize(
    "change,allowed",
    [
        ("", True),
        ("wrong_parent", False),
        ("wrong_file", False),
        ("wrong_host", False),
        ("other_cloud", False),
        ("http", False),
        ("traversal", False),
        ("unknown_format", False),
    ],
)
def test_plos_cloud_redirect_is_scoped_to_exact_article_and_supplement(change, allowed):
    source = "https://journals.plos.org/plosone/article/file?type=supplementary&id=10.1371/journal.pone.0039704.s001"
    target = (
        "https://corpus-prod."
        + "a" * 32
        + ".r2.cloudflarestorage.com/10.1371/journal.pone.0039704/1/pone.0039704.s001.xls?X-Amz-Signature=fixture"
    )
    if change == "wrong_parent":
        target = target.replace("/journal.pone.0039704/", "/journal.pone.9999999/")
    if change == "wrong_file":
        target = target.replace("s001.xls", "s002.xls")
    if change == "wrong_host":
        target = target.replace(".com/", ".com.attacker.example/")
    if change == "other_cloud":
        target = target.replace("corpus-prod.", "other.")
    if change == "http":
        target = target.replace("https:", "http:")
    if change == "traversal":
        target = target.replace("/1/", "/1/../")
    if change == "unknown_format":
        target = target.replace(".xls?", ".exe?")
    assert storage_url_allowed(source, target) == allowed
    assert (
        supplements._attachment_url_allowed(
            "https://journals.plos.org/plosone/article", target, {"url": source}
        )
        == allowed
    )


def test_unhandled_format_remains_visible_and_landing_page_budget_is_bounded():
    discovery = discover(
        '<a href="/code.exe">Supplementary material</a>'
        + "".join(f'<a href="/s{i}">Supplementary material</a>' for i in range(1, 5))
    )
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(
            text=html('<a href="/file.csv">Additional file</a>'),
            final_url=url,
            body_truncated=False,
        )

    result = expand_supplement_pages(
        discovery, fetch=fetch, doi=DOI, title=None, timeout=2
    )
    assert len(calls) == 2 and result["truncated"]
    assert any(e["status"] == "UNHANDLED_ATTACHMENT" for e in result["errors"])
    assert len(result["items"]) == 1


def test_client_challenge_is_not_reported_as_no_supplements():
    assert (
        discover("<title>Client Challenge</title>")["status"] == "INTERACTION_REQUIRED"
    )


def test_landing_page_redirect_is_blocked_before_untrusted_http_request(monkeypatch):
    discovery = discover('<a href="/s1">Supplementary material</a>')

    def forbidden(*args, **kwargs):
        pytest.fail("untrusted host must not be requested")

    monkeypatch.setattr(httpx.Client, "stream", forbidden)
    from aletheia_nexus.workbench import supplement_pages

    def fake_fetch(url, *, client, **kwargs):
        return client.stream("GET", "https://untrusted.example/data")

    monkeypatch.setattr(supplement_pages, "retrieve_page", fake_fetch)
    result = expand_supplement_pages(
        discovery, fetch=fake_fetch, doi=DOI, title=None, timeout=2
    )
    assert result["errors"][0]["status"] == "SUPPLEMENT_PAGE_FAILED"


@pytest.mark.parametrize(
    "case", ["resolver", "no_redirect", "wrong_doi", "explicit_untrusted"]
)
def test_unknown_publisher_uses_doi_authority_and_same_host_only(tmp_path, case):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf())
    register_local_pdf(main, output_dir=tmp_path, title="Local main", doi=DOI)
    resolver = "https://doi.org/" + DOI
    article = "https://independent-journal.example/article/coverage"

    def page_fetch(url, **kwargs):
        return SimpleNamespace(
            text=html(
                '<a href="/file.csv">Supplementary material</a>',
                "10.1000/other" if case == "wrong_doi" else DOI,
            ),
            requested_url=resolver,
            final_url=article,
            body_truncated=False,
            redirects=()
            if case == "no_redirect"
            else (SimpleNamespace(from_url=resolver, to_url=article),),
        )

    calls = []

    def file_fetch(url, output_dir, **kwargs):
        calls.append(url)
        path = output_dir / "file.part"
        path.write_bytes(b"key,value\na,1\n")
        return SimpleNamespace(local_path=path, sha256=sha256_file(path), final_url=url)

    result = supplements.acquire_supplements(
        main,
        page_urls=[article if case == "explicit_untrusted" else resolver],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert result["status"] == ("COMPLETED" if case == "resolver" else "FAILED")
    assert len(calls) == (1 if case == "resolver" else 0)


@pytest.mark.parametrize(
    "header,suffix",
    [
        (None, ""),
        ('attachment; filename="si.xlsx"', ".xlsx"),
        ("attachment; filename*=UTF-8''%E6%95%B0%E6%8D%AE.doc", ".doc"),
        ('attachment; filename="../../foreign.pdf"', ".pdf"),
    ],
)
def test_response_filename_is_only_a_type_hint(header, suffix):
    assert response_filename_suffix(header) == suffix


def test_extensionless_legacy_file_uses_header_without_saving_remote_filename(
    tmp_path, monkeypatch
):
    import socket

    main = tmp_path / "main.pdf"
    main.write_bytes(pdf())
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Main fixture")
    original_init = httpx.Client.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=bytes.fromhex("d0cf11e0a1b11ae1") + b"fixture",
                headers={
                    "content-type": "application/octet-stream",
                    "content-disposition": "attachment; filename*=UTF-8''%E6%95%B0%E6%8D%AE.doc",
                },
            )
        )
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", init)
    # HTTP is a local MockTransport; DNS must also be a local fixture.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    result = supplements.acquire_supplements(
        main,
        page_urls=[PAGE],
        page_fetch=lambda *a, **k: SimpleNamespace(
            text=html('<a href="/download">Supplementary material</a>'),
            final_url=PAGE,
            body_truncated=False,
        ),
    )
    assert result["status"] == "COMPLETED"
    item = result["items"][0]
    assert Path(item["path"]).name == "main__SI-01.doc"
    record = json.loads(Path(item["source_record"]).read_text("utf-8"))
    assert record["transport_diagnostics"][-1]["filename_extension"] == ".doc"
    assert "数据" not in json.dumps(record, ensure_ascii=False)
    inv_path = main.parent / "SI" / "json" / f"{main.stem}.si-inventory.json"
    assert inv_path.is_file()
    assert result["inventory_path"] == str(inv_path)


@pytest.mark.parametrize(
    "change,allowed",
    [
        ("", True),
        ("uppercase_host", True),
        ("wrong_parent", False),
        ("wrong_file", False),
        ("arbitrary_gcs_bucket", False),
        ("nested_gcs_host", False),
        ("http", False),
        ("traversal", False),
        ("unknown_format", False),
    ],
)
def test_plos_gcs_storage_url_allowed_and_rejects_arbitrary_buckets_or_paths(
    change, allowed
):
    source = "https://journals.plos.org/plosone/article/file?type=supplementary&id=10.1371/journal.pone.0293734.s001"
    target = (
        "https://plos-corpus-prod.storage.googleapis.com/"
        "10.1371/journal.pone.0293734/1/pone.0293734.s001.xls"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=fixture"
    )
    if change == "uppercase_host":
        target = target.replace(
            "plos-corpus-prod.storage.googleapis.com",
            "PLOS-CORPUS-PROD.STORAGE.GOOGLEAPIS.COM",
        )
    elif change == "wrong_parent":
        target = target.replace("/journal.pone.0293734/", "/journal.pone.9999999/")
    elif change == "wrong_file":
        target = target.replace("s001.xls", "s002.xls")
    elif change == "arbitrary_gcs_bucket":
        target = target.replace("plos-corpus-prod.", "other-bucket.")
    elif change == "nested_gcs_host":
        target = target.replace(
            "plos-corpus-prod.storage.googleapis.com",
            "plos-corpus-prod.storage.googleapis.com.evil.example",
        )
    elif change == "http":
        target = target.replace("https://", "http://")
    elif change == "traversal":
        target = target.replace("/1/", "/1/../")
    elif change == "unknown_format":
        target = target.replace(".xls?", ".exe?")
    assert storage_url_allowed(source, target) == allowed
    assert (
        supplements._attachment_url_allowed(
            "https://journals.plos.org/plosone/article", target, {"url": source}
        )
        == allowed
    )


def test_allow_fake_ip_forwarded_to_si_http_page_and_file_retrieval(
    tmp_path, monkeypatch
):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf())
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="FakeIP fixture")
    seen_page_flags: list[bool] = []
    seen_file_flags: list[bool] = []

    def fake_retrieve_page(url, *, allow_fake_ip=False, **kwargs):
        seen_page_flags.append(allow_fake_ip)
        return SimpleNamespace(
            text=html('<a href="/si.csv">Supplementary Data</a>'),
            requested_url=url,
            final_url=PAGE,
            body_truncated=False,
            redirects=(),
        )

    def fake_retrieve_to_temp(url, *, output_dir, allow_fake_ip=False, **kwargs):
        seen_file_flags.append(allow_fake_ip)
        part = Path(output_dir) / "dl.part"
        part.write_bytes(b"a,b\n1,2\n")
        return SimpleNamespace(
            local_path=part,
            sha256=sha256_file(part),
            final_url=url,
            content_type="text/csv",
            redirects=(),
        )

    monkeypatch.setattr(supplements, "retrieve_page", fake_retrieve_page)
    monkeypatch.setattr(supplements, "retrieve_to_temp", fake_retrieve_to_temp)

    # Default stays False
    res_default = supplements.acquire_supplements(main, page_urls=[PAGE])
    assert res_default["status"] == "COMPLETED"
    assert seen_page_flags == [False]
    assert seen_file_flags == [False]

    # Explicit allow_fake_ip=True propagates to both retrieve_page and retrieve_to_temp
    sub = tmp_path / "fakeip_dir"
    sub.mkdir()
    main2 = sub / "main2.pdf"
    main2.write_bytes(pdf())
    register_local_pdf(main2, output_dir=sub, doi=DOI, title="FakeIP fixture 2")
    seen_page_flags.clear()
    seen_file_flags.clear()
    res_fake = supplements.acquire_supplements(
        main2,
        page_urls=[PAGE],
        allow_fake_ip=True,
    )
    assert res_fake["status"] == "COMPLETED"
    assert seen_page_flags == [True]
    assert seen_file_flags == [True]


@pytest.mark.parametrize(
    "case,expected_status,expected_article_status",
    [
        ("failed", "FAILED", "PAGE_FAILED"),
        ("empty", "SI_NOT_FOUND", "NOT_FOUND"),
    ],
)
def test_failed_and_empty_discovery_persist_si_inventory_json(
    tmp_path, case, expected_status, expected_article_status
):
    main = tmp_path / "paper.pdf"
    main.write_bytes(pdf())
    register_local_pdf(main, output_dir=tmp_path, doi=DOI, title="Empty SI paper")

    def fake_page_fetch(url, **kwargs):
        if case == "failed":
            raise RuntimeError("network error")
        return SimpleNamespace(
            text=html("<p>No supplements listed</p>"),
            final_url=PAGE,
            body_truncated=False,
            redirects=(),
        )

    result = supplements.acquire_supplements(
        main,
        page_urls=[PAGE],
        page_fetch=fake_page_fetch,
        file_fetch=lambda *a, **k: pytest.fail("no files expected"),
    )
    assert result["status"] == expected_status
    inv_path = main.parent / "SI" / "json" / f"{main.stem}.si-inventory.json"
    assert result["inventory_path"] == str(inv_path)
    assert inv_path.is_file()
    payload = json.loads(inv_path.read_text(encoding="utf-8"))
    assert payload["schema"] == "aletheia-nexus/supplement-inventory/v1"
    article_source = next(s for s in payload["sources"] if s["id"] == "article")
    assert article_source["status"] == expected_article_status
    assert payload["counts"]["discovered_candidates"] == 0


def test_p1_01_discover_preserves_errors_across_all_four_fallback_branches(monkeypatch):
    """P1-01: all 4 error-dropping branches in discover_supplement_candidates preserve errors when partial findings exist."""
    from aletheia_nexus.services import supplement_figshare, supplement_repositories

    doi = "10.1000/all-four-branches"
    article_url = "https://www.nature.com/articles/all-four-branches"

    # Branch 1 & 2: native supplement discovery errors preserved when article succeeds
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda *_a, **_k: {
            "status": "FAILED",
            "items": [],
            "errors": [{"status": "REPO_FAILED", "error": "native_api_down"}],
            "attempts": [
                {
                    "url": "https://api.example/native",
                    "transport": "api",
                    "status": "ERROR",
                }
            ],
        },
    )
    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_FOUND", "items": [], "errors": []},
    )
    res_branch12 = supplements.discover_supplement_candidates(
        doi=doi,
        title="Branch Test",
        page_urls=None,
        page_fetch=lambda url, **_k: SimpleNamespace(
            text=f'<meta name="citation_doi" content="{doi}"><a href="/files/si1.csv">Supplementary Data 1</a>',
            requested_url=url,
            final_url=article_url,
            redirects=(SimpleNamespace(from_url=url, to_url=article_url),),
            body_truncated=False,
        ),
    )
    assert len(res_branch12["items"]) == 1
    assert any(e.get("error") == "native_api_down" for e in res_branch12["errors"])
    assert res_branch12["inventory"]["discovery"]["status"] == "INCOMPLETE"

    # Branch 3: browser fallback preserves prior UNHANDLED_ATTACHMENT / non-transport errors
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": [], "errors": []},
    )
    res_branch3 = supplements.discover_supplement_candidates(
        doi=doi,
        title="Branch 3",
        page_urls=[article_url],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=(
                f'<meta name="citation_doi" content="{doi}">'
                '<a href="https://cdn-untrusted.example/raw/extra.zip">Supplementary Data 2</a>'
                '<div class="paywall">Please purchase</div>'
            ),
            final_url=article_url,
            body_truncated=False,
        ),
        browser=SimpleNamespace(
            page_fetch=lambda *_a, **_k: SimpleNamespace(
                text=f'<meta name="citation_doi" content="{doi}"><a href="/files/si2.csv">Supplementary Data 1</a>',
                final_url=article_url,
                body_truncated=False,
            )
        ),
    )
    assert any(e.get("status") == "UNHANDLED_ATTACHMENT" for e in res_branch3["errors"])

    # Branch 4: repository_files_found preserves article/host errors instead of resetting to repository_errors
    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {
            "status": "DISCOVERED",
            "page_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC999/",
            "items": [
                {
                    "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC999/bin/s1.csv",
                    "role": "SUPPLEMENT",
                }
            ],
            "errors": [],
        },
    )
    res_branch4 = supplements.discover_supplement_candidates(
        doi=doi,
        title="Branch 4",
        page_urls=None,
        page_fetch=lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("article timeout")
        ),
    )
    assert len(res_branch4["items"]) == 1
    assert any(e.get("status") == "PAGE_FAILED" for e in res_branch4["errors"])
    assert res_branch4["inventory"]["discovery"]["status"] == "INCOMPLETE"


def test_p1_02_complete_si_force_recheck_si_allows_retry_and_inspect_job_evidence_bound(
    tmp_path,
):
    """P1-02: complete_si supports force_recheck_si=True -> can_retry=True and inspect_job_evidence reports degraded bound job."""
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.supplement_evidence import (
        inspect_job_evidence,
        verify_bound_supplements,
    )
    from aletheia_nexus.workbench.library import LibraryService

    lib = LibraryService(tmp_path / "lib")
    paper_dir = lib.root / "Topic"
    paper_dir.mkdir(parents=True, exist_ok=True)
    main_pdf = paper_dir / "paper.pdf"
    main_pdf.write_bytes(pdf())
    register_local_pdf(main_pdf, output_dir=paper_dir, doi=DOI, title="Bound Recheck")
    row = lib.scan()["items"][0]

    # complete_si (SI_NOT_FOUND with checked inventory) + force_recheck_si=True -> SI_INCOMPLETE, can_retry=True, needs_network=True, selected=False
    si_json_dir = paper_dir / "SI" / "json"
    si_json_dir.mkdir(parents=True, exist_ok=True)
    inv_path = si_json_dir / f"{main_pdf.stem}.si-inventory.json"
    inv_payload = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": DOI,
        "discovery": {"status": "CHECKED", "issues": []},
        "delivery": {
            "status": "NOT_DELIVERED",
            "all_selected_candidates_delivered": False,
        },
        "counts": {"discovered_candidates": 0, "unique_delivered_files": 0},
        "sources": [],
        "manifests": [],
        "entries": [],
    }
    inv_path.write_text(json.dumps(inv_payload), encoding="utf-8")
    main = validate_parser_input(main_pdf)
    ev_recheck = verify_bound_supplements(
        main,
        {
            "status": "SI_NOT_FOUND",
            "items": [],
            "errors": [],
            "inventory_path": str(inv_path),
            "inventory": inv_payload,
        },
        library=lib,
        root=lib.root,
        include_si=True,
        force_recheck_si=True,
    )
    assert ev_recheck["category"] == "COMPLETE"
    assert ev_recheck["can_retry"] is True
    assert ev_recheck["needs_network"] is True
    assert ev_recheck["selected"] is False

    # Job says COMPLETED with tampered/missing SI receipt on disk -> inspect_job_evidence degrades cleanly
    si_dir = paper_dir / "SI"
    si_dir.mkdir(parents=True, exist_ok=True)
    (si_dir / "paper__SI-01.csv").write_bytes(b"x,y\n1,2\n")
    job = {
        "job_id": "job-bound-1",
        "kind": "acquisition",
        "status": "COMPLETED",
        "paper_ids": [row["id"]],
        "result": {
            "items": [
                {
                    "paper_id": row["id"],
                    "status": "COMPLETED",
                    "supplements": {"status": "SI_NOT_FOUND", "items": []},
                }
            ]
        },
    }
    inspected = inspect_job_evidence(job, library=lib)
    assert inspected["status"] == "NEEDS_REVIEW"
    assert inspected["needs_review"] is True
    assert "MISSING_RECEIPT" in inspected["issue_codes"]


@pytest.mark.parametrize("doi_first", [True, False])
def test_plos_same_article_resolver_alias_is_evidence_not_another_file(doi_first):
    from aletheia_nexus.services.supplement_inventory import candidate_id, record_source

    doi = "10.1371/journal.pone.0123456"
    page = "https://journals.plos.org/plosone/article?id=" + doi
    file = f'<a href="/plosone/article/file?type=supplementary&amp;id=info:doi/{doi}.s001">File S1</a>'
    alias = f'<a href="https://doi.org/{doi}.s001">Supporting information</a>'
    markup = alias + file if doi_first else file + alias
    result = supplements.discover_attachments(html(markup, doi), page, doi=doi)
    assert not result["excluded"] and len(result["items"]) == 1
    sources = []
    record_source(sources, "article", "official_article", result)
    assert sources[0]["attempts"][0]["file_doi_aliases"] == [
        {
            "url": "https://doi.org/" + doi + ".s001",
            "candidate_id": candidate_id(result["items"][0]),
        }
    ]
    expanded = expand_supplement_pages(
        result, fetch=pytest.fail, doi=doi, title=None, timeout=1
    )
    assert not expanded["errors"] and len(expanded["items"]) == 1


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "other_parent",
        "other_id",
        "ambiguous",
        "query",
        "fragment",
        "mismatched_role",
        "wrong_host",
        "double_id",
        "unrelated_page",
        "wrong_path",
    ],
)
def test_plos_unconfirmed_resolver_alias_stays_unresolved(case):
    doi = "10.1371/journal.pone.0123456"
    page = "https://journals.plos.org/plosone/article?id=" + doi
    alias = "https://doi.org/" + doi + ".s001"
    link = "/plosone/article/file?type=supplementary&id=" + doi + ".s001"
    if case == "other_parent":
        alias = alias.replace("0123456", "0123457")
    if case == "other_id":
        alias = alias.replace("s001", "s002")
    if case == "query":
        alias += "?x=1"
    if case == "fragment":
        alias += "#other"
    if case == "wrong_host":
        alias = alias.replace("doi.org", "doi.org.example")
    if case == "double_id":
        link += "&id=" + doi + ".s002"
    if case == "unrelated_page":
        page = "https://www.nature.com/articles/example"
    if case == "wrong_path":
        link = "/other" + link
    link_label = "Peer review history" if case == "mismatched_role" else "File S1"
    markup = f'<a href="{alias}">Supporting information</a>'
    if case != "missing":
        markup += f'<a href="{link}">{link_label}</a>'
    if case == "ambiguous":
        markup += f'<a href="{link}&v=2">File S1</a>'
    result = supplements.discover_attachments(html(markup, doi), page, doi=doi)
    assert not result.get("file_doi_aliases")
    assert any(
        e["reason"] == "attachment_host_not_covered" and e["role"] == "SUPPLEMENT"
        for e in result["excluded"]
    )


def test_plos_doi_alias_does_not_prove_delivery_if_file_is_invalid(tmp_path):
    doi = "10.1371/journal.pone.0123456"
    page = "https://journals.plos.org/plosone/article?id=" + doi
    file = (
        "https://journals.plos.org/plosone/article/file?type=supplementary&id="
        + doi
        + ".s001"
    )
    library = LibraryService(tmp_path / "library")
    main = library.root / "main.pdf"
    main.write_bytes(pdf(200))
    register_local_pdf(main, output_dir=main.parent, title="Fixture main", doi=doi)
    library.scan()
    article = html(
        f'<a href="{file}">File S1</a><a href="https://doi.org/{doi}.s001">Supporting information</a>',
        doi,
    )
    calls = []

    def fetch(url, output_dir, **kwargs):
        calls.append(url)
        path = output_dir / "download.part"
        path.write_bytes(b"<html>Login</html>")
        return SimpleNamespace(
            local_path=path,
            sha256=sha256_file(path),
            final_url=url,
            content_type="application/pdf",
        )

    result = supplements.acquire_supplements(
        main,
        library=library,
        page_urls=[page],
        page_fetch=lambda *a, **k: SimpleNamespace(
            text=article, final_url=page, body_truncated=False
        ),
        file_fetch=fetch,
    )
    assert calls and set(calls) == {file}
    assert result["status"] == "FAILED"
    assert not library.scan()["items"][0]["attachments"]
    assert not list((main.parent / "SI").glob("*.part"))
