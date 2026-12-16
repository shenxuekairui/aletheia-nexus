import pytest

from aletheia_nexus.acquire.discovery.hosts import refine_host_type
from aletheia_nexus.acquire.discovery.models import HostType
from aletheia_nexus.acquire.discovery.openalex import discover_openalex
from aletheia_nexus.acquire.discovery.unpaywall import discover_unpaywall
from aletheia_nexus.acquire.discovery.urls import normalize_candidate_url


def test_normalize_candidate_url_unwraps_markdown_link():
    value = "[https://doi.org/10.1038/nphys1170](https://doi.org/10.1038/nphys1170)"

    assert normalize_candidate_url(value) == "https://doi.org/10.1038/nphys1170"


def test_normalize_candidate_url_removes_fragment_and_normalizes_host():
    value = "HTTPS://Example.ORG/paper.pdf#page=2"

    assert normalize_candidate_url(value) == "https://example.org/paper.pdf"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "http://hdl.handle.net/21.11116/0000-0001-B9B9-E",
            "https://hdl.handle.net/21.11116/0000-0001-B9B9-E",
        ),
        (
            "https://dx.doi.org/10.1000/Example",
            "https://doi.org/10.1000/Example",
        ),
        (
            "http://www.doi.org/10.1000/Example",
            "https://doi.org/10.1000/Example",
        ),
    ],
)
def test_normalize_candidate_url_canonicalizes_known_resolvers(value, expected):
    assert normalize_candidate_url(value) == expected


def test_normalize_candidate_url_does_not_force_https_for_ordinary_hosts():
    value = "http://example.org/paper.pdf"

    assert normalize_candidate_url(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "example.org/paper.pdf",
        "ftp://example.org/paper.pdf",
        "https://",
        "https://user:secret@example.org/paper.pdf",
        "https://example.org/a paper.pdf",
    ],
)
def test_normalize_candidate_url_rejects_unsafe_or_incomplete_values(value):
    with pytest.raises(ValueError):
        normalize_candidate_url(value)


def test_doi_and_handle_routes_are_resolvers():
    assert (
        refine_host_type("https://doi.org/10.1000/test", HostType.PUBLISHER)
        == HostType.RESOLVER
    )
    assert (
        refine_host_type("https://hdl.handle.net/10379/15835", HostType.REPOSITORY)
        == HostType.RESOLVER
    )
    assert (
        refine_host_type(
            "https://www.chndoi.org/Resolution/Handler?doi=10.19585/j.zjdl.202512007",
            HostType.PUBLISHER,
        )
        == HostType.RESOLVER
    )
    assert (
        refine_host_type("https://chndoi.org/Resolution/Handler", HostType.UNKNOWN)
        == HostType.RESOLVER
    )


def test_bibliographic_indexes_are_distinct_from_repositories():
    assert (
        refine_host_type(
            "https://pubmed.ncbi.nlm.nih.gov/18669820",
            HostType.REPOSITORY,
        )
        == HostType.INDEX
    )
    assert (
        refine_host_type(
            "https://doaj.org/article/example",
            HostType.REPOSITORY,
        )
        == HostType.INDEX
    )


def test_pmc_routes_are_repositories():
    assert (
        refine_host_type(
            "https://pmc.ncbi.nlm.nih.gov/articles/PMC11192878/",
            HostType.UNKNOWN,
        )
        == HostType.REPOSITORY
    )
    assert (
        refine_host_type(
            "https://www.ncbi.nlm.nih.gov/pmc/articles/11192878",
            HostType.UNKNOWN,
        )
        == HostType.REPOSITORY
    )


def test_openalex_refines_resolver_and_index_routes(monkeypatch):
    payload = {
        "doi": "10.1000/test",
        "best_oa_location": None,
        "locations": [
            {
                "is_oa": False,
                "landing_page_url": "https://doi.org/10.1000/test",
                "pdf_url": None,
                "version": "publishedVersion",
                "source": {"display_name": "Example Journal", "type": "journal"},
            },
            {
                "is_oa": False,
                "landing_page_url": "https://pubmed.ncbi.nlm.nih.gov/12345",
                "pdf_url": None,
                "version": "publishedVersion",
                "source": {"display_name": "PubMed", "type": "repository"},
            },
        ],
    }
    monkeypatch.setattr(
        "aletheia_nexus.acquire.discovery.openalex.get_json",
        lambda *args, **kwargs: payload,
    )

    result = discover_openalex("10.1000/test")

    assert result[0].host_type == HostType.RESOLVER
    assert result[1].host_type == HostType.INDEX


def test_unpaywall_refines_handle_route_to_resolver(monkeypatch):
    payload = {
        "doi": "10.1000/test",
        "oa_locations": [
            {
                "url_for_pdf": "https://hdl.handle.net/10379/15835",
                "url_for_landing_page": None,
                "version": "submittedVersion",
                "host_type": "repository",
                "is_best": True,
            }
        ],
    }
    monkeypatch.setattr(
        "aletheia_nexus.acquire.discovery.unpaywall.get_json",
        lambda *args, **kwargs: payload,
    )

    result = discover_unpaywall("10.1000/test", email="person@example.org")

    assert result[0].host_type == HostType.RESOLVER


def test_unknown_hosts_preserve_provider_reported_type():
    assert (
        refine_host_type("https://repo.example.org/item/1", HostType.REPOSITORY)
        == HostType.REPOSITORY
    )
    assert (
        refine_host_type("https://publisher.example.org/article", HostType.PUBLISHER)
        == HostType.PUBLISHER
    )
