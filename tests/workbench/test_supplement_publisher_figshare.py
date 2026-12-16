"""Shared Figshare rules retain publisher and file boundaries across portals."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.workbench import supplement_figshare as module
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService


def _build_portal(publisher, monkeypatch):
    from an_testkit.pdf import pdf_bytes

    prefix, host, _ = module.PUBLISHERS[publisher]
    doi, title = prefix + "fixture.01234", "Independent publisher fixture"
    supplement = (
        "10.60893/figshare.apl.123.v1"
        if publisher == "AIP"
        else "10.6084/m9.figshare.123.v2"
    )
    body = pdf_bytes()
    record = {
        "id": 123,
        "doi": supplement,
        "resource_doi": doi,
        "resource_title": title,
        "title": "Supplement Number 1",
        "url_public_html": f"https://{host}/articles/journal_contribution/SI/123",
        "is_public": True,
        "is_confidential": False,
        "is_embargoed": False,
        "status": "public",
        "version": 1,
        "files": [
            {
                "id": 456,
                "name": "Supporting Information.pdf",
                "size": len(body),
                "is_link_only": False,
                "computed_md5": hashlib.md5(body).hexdigest(),
                "download_url": "https://ndownloader.figshare.com/files/456",
            }
        ],
    }
    state = dict(publisher=publisher, doi=doi, title=title, record=record, body=body)

    def read(url, *, search=None, **_):
        assert search is None or search["resource_doi"] == doi
        value = [record] if search else record
        return deepcopy(value), hashlib.sha256(json.dumps(value).encode()).hexdigest()

    monkeypatch.setattr(module, "_read_json", read)

    article_host = {
        "AIP": "pubs.aip.org",
        "Royal_Society": "royalsocietypublishing.org",
        "Taylor_Francis": "www.tandfonline.com",
    }[publisher]

    def clean_article(*_a, **_k):
        return SimpleNamespace(
            text=f'<meta name="citation_doi" content="{doi}"><p>No extra SI</p>',
            final_url=f"https://{article_host}/doi/{doi}",
            body_truncated=False,
            redirects=(),
        )

    monkeypatch.setattr(supplements, "retrieve_page", clean_article)
    return state


@pytest.fixture
def portal(monkeypatch):
    return _build_portal("AIP", monkeypatch)


def discover(portal):
    return module.discover_publisher_attachments(
        doi=portal["doi"], title=None, allow_publisher_title=True
    )


@pytest.mark.parametrize("publisher", ["AIP", "Royal_Society", "Taylor_Francis"])
def test_storage_sanitized_filename_still_requires_manifest_hash_size_bucket_and_file_id(
    publisher, monkeypatch, tmp_path
):
    portal = _build_portal(publisher, monkeypatch)
    portal["record"]["files"][0]["name"] = "Supporting-Information.pdf"
    item = discover(portal)["items"][0]
    bucket = {
        "AIP": "figshare-production-eu-aip-storage5262-eu-west-1",
        "Royal_Society": "pstorage-rs-123",
        "Taylor_Francis": "pstorage-tf-abc",
    }[portal["publisher"]]
    final = f"https://s3-eu-west-1.amazonaws.com/{bucket}/456/SupportingInformation.pdf"
    assert module.file_url_allowed(final, item)
    assert not module.file_url_allowed(final.replace("/456/", "/999/"), item)
    assert not module.file_url_allowed(final.replace(bucket, "other-bucket"), item)
    for field in ("expected_md5", "expected_size"):
        unbound = deepcopy(item)
        unbound.pop(field)
        assert not module.file_url_allowed(final, unbound)
    path = tmp_path / "delivered.pdf"
    path.write_bytes(portal["body"])
    resource = SimpleNamespace(local_path=path, final_url=final, redirects=())
    assert (
        supplements.validate_downloaded_attachment(resource, item, max_bytes=1024**2)[
            "detected_extension"
        ]
        == ".pdf"
    )
    corrupted = bytearray(portal["body"])
    corrupted[-2] ^= 1
    path.write_bytes(corrupted)
    with pytest.raises(ValueError, match="official_attachment_checksum_mismatch"):
        supplements.validate_downloaded_attachment(resource, item, max_bytes=1024**2)


@pytest.mark.parametrize("publisher", ["AIP", "Royal_Society", "Taylor_Francis"])
def test_publisher_manifest_preserves_parent_checksum_and_file_scope(
    publisher, monkeypatch
):
    portal = _build_portal(publisher, monkeypatch)
    result = discover(portal)
    assert result["status"] == "DISCOVERED" and not result["errors"]
    item = result["items"][0]
    assert result["parent_title"] == portal["title"]
    assert item["evidence"]["publisher"] == portal["publisher"]
    assert item["expected_md5"] == hashlib.md5(portal["body"]).hexdigest()
    buckets = {
        "AIP": "figshare-production-eu-aip-storage5262-eu-west-1",
        "Royal_Society": "pstorage-rs-4828782598",
        "Taylor_Francis": "pstorage-tf-iopjsd8797887",
    }
    name = item["evidence"]["filename"]
    if portal["publisher"] == "AIP":
        name = name.replace(" ", "")
    url = (
        f"https://s3-eu-west-1.amazonaws.com/{buckets[portal['publisher']]}/456/{name}"
    )
    assert supplements._attachment_url_allowed(item["page"], url, item)
    for bad in [
        url.replace("/456/", "/457/"),
        url.replace(buckets[portal["publisher"]], "other-bucket"),
        url.replace(name, "other.pdf"),
    ]:
        assert not supplements._attachment_url_allowed(item["page"], bad, item)


def test_browser_file_dispatch_requires_exact_manifest_and_parent_without_article_tab(
    portal, monkeypatch, tmp_path
):
    from aletheia_nexus.workbench.supplements_browser import SupplementBrowserTransport

    item = discover(portal)["items"][0]
    browser = SupplementBrowserTransport(object(), doi=portal["doi"])
    calls = []
    monkeypatch.setattr(
        browser, "_native_file", lambda *a, **k: calls.append((a, k)) or "file"
    )
    options = dict(
        source_page=item["page"],
        extension=item["extension"],
        output_dir=tmp_path,
        max_bytes=10000,
        timeout=1,
        attachment=item,
    )
    assert browser.file_fetch(item["url"], **options) == "file"
    assert calls[0][1]["attachment"] == item
    with pytest.raises(ValueError, match="attachment_host_not_covered"):
        browser.file_fetch(item["url"].replace("/456", "/457"), **options)
    item["evidence"]["resource_doi"] = "10.1000/other"
    with pytest.raises(ValueError, match="attachment_host_not_covered"):
        browser.file_fetch(item["url"], **options)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "publisher,field,value",
    [
        ("AIP", "resource_doi", "10.1063/wrong"),
        ("AIP", "resource_title", "A different article"),
        ("AIP", "is_public", False),
        ("AIP", "is_embargoed", True),
        ("AIP", "doi", "10.6084/m9.figshare.124.v1"),
        ("Royal_Society", "doi", "10.6084/m9.figshare.124.v1"),
        ("AIP", "url_public_html", "https://figshare.com/articles/SI/123"),
        ("Royal_Society", "url_public_html", "https://figshare.com/articles/SI/123"),
        ("Taylor_Francis", "url_public_html", "https://figshare.com/articles/SI/123"),
    ],
)
def test_publisher_conflicts_do_not_authorize_files(
    monkeypatch, publisher, field, value
):
    portal_state = _build_portal(publisher, monkeypatch)
    if field == "resource_title":
        result = module.discover_publisher_attachments(
            doi=portal_state["doi"], title=value
        )
    else:
        portal_state["record"][field] = value
        result = discover(portal_state)
    assert not result["items"] and result["errors"]


def test_review_role_uses_record_title_even_for_numeric_filenames(portal):
    portal["record"]["title"] = "Peer review history"
    portal["record"]["files"][0]["name"] = "123.pdf"
    assert discover(portal)["items"][0]["role"] == "PEER_REVIEW"


def test_independent_publisher_saves_and_reuses_without_a_main(monkeypatch, tmp_path):
    portal = _build_portal("Royal_Society", monkeypatch)

    def fetch(url, *, output_dir, **_):
        path = output_dir / "file.part"
        path.write_bytes(portal["body"])
        return SimpleNamespace(local_path=path, final_url=url, sha256=sha256_file(path))

    library = LibraryService(tmp_path / "library")
    service = StandaloneSupplementService(library)
    options = dict(
        metadata_lookup=lambda *_: (_ for _ in ()).throw(RuntimeError("unavailable")),
        pmc_lookup=lambda *_: None,
        file_fetch=fetch,
    )
    first = service.acquire(portal["doi"], **options)
    assert first["status"] == "COMPLETED" and first["si_count"] == 1
    assert not library.scan()["items"]
    item = service.get(first["items"][0]["id"])
    original = Path(item["source_record"]).read_bytes()
    second = service.acquire(portal["doi"], **options)
    assert second["items"][0]["status"] == "REUSED"
    assert Path(item["source_record"]).read_bytes() == original


def test_doi_only_prefers_exact_official_parent_metadata(tmp_path, monkeypatch):
    from aletheia_nexus.workbench import standalone_supplements as independent

    portal = _build_portal("Taylor_Francis", monkeypatch)

    monkeypatch.setattr(
        independent,
        "get_metadata",
        lambda *_: pytest.fail(
            "Official parent metadata must bootstrap DOI-only acquisition"
        ),
    )

    def fetch(url, *, output_dir, **_):
        path = output_dir / "official.part"
        path.write_bytes(portal["body"])
        return SimpleNamespace(local_path=path, final_url=url, sha256=sha256_file(path))

    result = StandaloneSupplementService(LibraryService(tmp_path / "empty")).acquire(
        portal["doi"],
        pmc_lookup=lambda *_: None,
        file_fetch=fetch,
    )
    assert result["status"] == "COMPLETED"
    assert result["title"] == portal["title"]


def test_unknown_publisher_does_not_query_repository(monkeypatch):
    monkeypatch.setattr(
        module, "_read_json", lambda *_a, **_k: pytest.fail("unsupported")
    )
    assert (
        module.discover_publisher_attachments(doi="10.9999/fixture", title="A")[
            "status"
        ]
        == "NOT_SUPPORTED"
    )


def test_review_only_repository_still_discovers_actual_si(portal, monkeypatch):
    from aletheia_nexus.workbench import supplement_repositories

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {
            "status": "DISCOVERED",
            "page_url": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/",
            "items": [
                {
                    "role": "PEER_REVIEW",
                    "association_basis": supplement_repositories._BASIS,
                    "url": "https://www.ncbi.nlm.nih.gov/review.pdf",
                }
            ],
        },
    )
    result = supplements.discover_supplement_candidates(
        doi=portal["doi"],
        title=portal["title"],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=f'<meta name="citation_doi" content="{portal["doi"]}"><a href="/s2.csv">Supplementary Table</a>',
            final_url="https://pubs.aip.org/article",
            body_truncated=False,
        ),
    )
    assert [item["role"] for item in result["items"]] == [
        "SUPPLEMENT",
        "SUPPLEMENT",
        "PEER_REVIEW",
    ]
    assert result["inventory"]["counts"]["discovered_candidates"] == 3


def test_portal_article_failure_keeps_partial_discovery_incomplete(
    portal, monkeypatch, tmp_path
):
    def failing_article(*_a, **_k):
        raise OSError("article route unavailable")

    def fetch(url, *, output_dir, **_):
        path = output_dir / "file.part"
        path.write_bytes(portal["body"])
        return SimpleNamespace(local_path=path, final_url=url, sha256=sha256_file(path))

    monkeypatch.setattr(supplements, "retrieve_page", failing_article)
    result = StandaloneSupplementService(LibraryService(tmp_path / "library")).acquire(
        portal["doi"],
        pmc_lookup=lambda *_: None,
        file_fetch=fetch,
    )
    assert result["status"] == "PARTIAL"
    assert result["inventory"]["discovery"]["status"] == "INCOMPLETE"
    assert any(err.get("status") == "PAGE_FAILED" for err in result["errors"])
