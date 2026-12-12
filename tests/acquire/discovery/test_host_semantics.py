from aletheia_nexus.acquire.discovery.hosts import refine_host_type
from aletheia_nexus.acquire.discovery.models import HostType
from aletheia_nexus.acquire.discovery.openalex import discover_openalex
from aletheia_nexus.acquire.discovery.unpaywall import discover_unpaywall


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
