import pytest

from aletheia_nexus.acquire.discovery.exceptions import DiscoveryParseError
from aletheia_nexus.acquire.discovery.models import (
    AccessType,
    CandidateUrlType,
    FullTextVersion,
    HostType,
)
from aletheia_nexus.acquire.discovery.openalex import discover_openalex
from aletheia_nexus.acquire.discovery.unpaywall import discover_unpaywall


def _stub_provider(monkeypatch, provider, payload):
    monkeypatch.setattr(
        f"aletheia_nexus.acquire.discovery.{provider}.get_json",
        lambda *args, **kwargs: payload,
    )


def test_discover_openalex_parses_locations(monkeypatch):
    payload = {
        "doi": "https://doi.org/10.1000/test",
        "best_oa_location": {
            "id": "pmh:repo:1",
            "pdf_url": "https://repo.example.org/paper.pdf",
        },
        "locations": [
            {
                "id": "pmh:repo:1",
                "is_oa": True,
                "landing_page_url": "https://repo.example.org/item/1",
                "pdf_url": "https://repo.example.org/paper.pdf",
                "license": "cc-by",
                "version": "acceptedVersion",
                "source": {
                    "display_name": "Example Repository",
                    "type": "repository",
                },
            }
        ],
    }

    _stub_provider(monkeypatch, "openalex", payload)

    result = discover_openalex("10.1000/test")

    assert len(result) == 2
    assert result[0].url_type == CandidateUrlType.PDF
    assert result[0].access_type == AccessType.OPEN_ACCESS
    assert result[0].version == FullTextVersion.ACCEPTED
    assert result[0].host_type == HostType.REPOSITORY
    assert result[0].source_name == "Example Repository"
    assert result[0].is_best is True


def test_discover_openalex_normalizes_wrapped_candidate_url(monkeypatch):
    clean_url = "https://doi.org/10.1038/nphys1170"
    payload = {
        "doi": "10.1038/nphys1170",
        "best_oa_location": None,
        "locations": [
            {
                "is_oa": False,
                "landing_page_url": f"[{clean_url}]({clean_url})",
                "pdf_url": None,
                "license": None,
                "version": "publishedVersion",
                "source": {
                    "display_name": "Nature Physics",
                    "type": "journal",
                },
            }
        ],
    }

    _stub_provider(monkeypatch, "openalex", payload)

    result = discover_openalex("10.1038/nphys1170")

    assert result[0].url == clean_url


def test_discover_openalex_rejects_invalid_candidate_url(monkeypatch):
    payload = {
        "doi": "10.1000/test",
        "best_oa_location": None,
        "locations": [
            {
                "is_oa": False,
                "landing_page_url": "not-a-url",
                "pdf_url": None,
                "version": "publishedVersion",
                "source": {"display_name": "Example Journal", "type": "journal"},
            }
        ],
    }

    _stub_provider(monkeypatch, "openalex", payload)

    with pytest.raises(DiscoveryParseError):
        discover_openalex("10.1000/test")


def test_discover_openalex_rejects_identity_mismatch(monkeypatch):
    payload = {
        "doi": "https://doi.org/10.1000/other",
        "best_oa_location": None,
        "locations": [],
    }

    _stub_provider(monkeypatch, "openalex", payload)

    with pytest.raises(DiscoveryParseError):
        discover_openalex("10.1000/test")


def test_discover_unpaywall_parses_pdf_and_landing_page(monkeypatch):
    payload = {
        "doi": "10.1000/test",
        "oa_locations": [
            {
                "url_for_pdf": "https://example.org/paper.pdf",
                "url_for_landing_page": "https://example.org/article",
                "url": "https://example.org/paper.pdf",
                "version": "publishedVersion",
                "host_type": "publisher",
                "license": "cc-by",
                "is_best": True,
            }
        ],
    }

    _stub_provider(monkeypatch, "unpaywall", payload)

    result = discover_unpaywall("10.1000/TEST", email="person@example.org")

    assert len(result) == 2
    assert result[0].url_type == CandidateUrlType.PDF
    assert result[0].version == FullTextVersion.PUBLISHED
    assert result[0].host_type == HostType.PUBLISHER
    assert result[0].license == "cc-by"
    assert result[0].is_best is True
    assert result[1].url_type == CandidateUrlType.LANDING_PAGE


def test_discover_unpaywall_normalizes_wrapped_candidate_url(monkeypatch):
    clean_url = "https://example.org/paper.pdf"
    payload = {
        "doi": "10.1000/test",
        "oa_locations": [
            {
                "url_for_pdf": f"[{clean_url}]({clean_url})",
                "url_for_landing_page": None,
                "url": clean_url,
                "version": "publishedVersion",
                "host_type": "publisher",
                "is_best": True,
            }
        ],
    }

    _stub_provider(monkeypatch, "unpaywall", payload)

    result = discover_unpaywall("10.1000/test", email="person@example.org")

    assert result[0].url == clean_url


def test_discover_unpaywall_rejects_invalid_candidate_url(monkeypatch):
    payload = {
        "doi": "10.1000/test",
        "oa_locations": [
            {
                "url_for_pdf": "javascript:alert(1)",
                "url_for_landing_page": None,
                "version": "publishedVersion",
                "host_type": "publisher",
            }
        ],
    }

    _stub_provider(monkeypatch, "unpaywall", payload)

    with pytest.raises(DiscoveryParseError):
        discover_unpaywall("10.1000/test", email="person@example.org")
