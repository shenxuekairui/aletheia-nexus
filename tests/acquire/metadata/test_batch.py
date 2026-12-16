import httpx
import pytest

import aletheia_nexus.acquire.metadata.batch as batch_module
import aletheia_nexus.acquire.metadata.retry as retry_module
from aletheia_nexus.acquire.metadata.batch import (
    MetadataStatus,
    get_metadata_batch,
)
from aletheia_nexus.acquire.metadata.exceptions import MetadataNotFoundError
from aletheia_nexus.core.models import PaperMetadata


def _paper(doi: str) -> PaperMetadata:
    """Create simple metadata for batch tests."""

    return PaperMetadata(
        doi=doi,
        title=f"Test paper for {doi}",
        authors=("Test Author",),
        journal="Test Journal",
        issn=(),
        published_date="2026",
        year=2026,
        publisher="Test Publisher",
        work_type="journal-article",
        volume=None,
        issue=None,
        pages=None,
        url=f"https://doi.org/{doi}",
    )


def test_batch_handles_mixed_inputs_and_preserves_order(monkeypatch):
    calls = []

    def lookup(doi, **kwargs):
        calls.append(doi)
        if doi == "10.9999/not-real-doi":
            raise MetadataNotFoundError("Not found")
        return _paper(doi)

    monkeypatch.setattr(batch_module, "get_metadata_with_retry", lookup)
    original = "https://doi.org/10.9999/NOT-REAL-DOI"
    results = get_metadata_batch(
        [
            "10.1038/nphys1170",
            "not a doi",
            original,
            None,
            "https://doi.org/10.1038/NPHYS1170",
            "https://doi.org/10.5281/ZENODO.31780",
        ]
    )
    assert calls == [
        "10.1038/nphys1170",
        "10.9999/not-real-doi",
        "10.5281/zenodo.31780",
    ]
    assert [item.status for item in results] == [
        MetadataStatus.SUCCESS,
        MetadataStatus.INVALID_DOI,
        MetadataStatus.NOT_FOUND,
        MetadataStatus.INVALID_DOI,
        MetadataStatus.SUCCESS,
    ]
    assert [item.doi for item in results] == [calls[0], None, calls[1], None, calls[2]]
    assert results[0].metadata == _paper(calls[0])
    assert results[0].error is None
    assert results[1].metadata is results[3].metadata is None
    assert results[2].input_value == original
    assert results[2].error == "Not found"
    assert all(item.elapsed_seconds >= 0 for item in results)


def test_batch_can_keep_duplicates(
    monkeypatch,
):
    """deduplicate=False should preserve repeated DOI requests."""

    calls = []

    def fake_get_metadata_with_retry(
        doi,
        *,
        mailto=None,
        max_attempts=3,
        backoff_base=1.0,
    ):
        calls.append(doi)
        return _paper(doi)

    monkeypatch.setattr(
        batch_module,
        "get_metadata_with_retry",
        fake_get_metadata_with_retry,
    )

    results = get_metadata_batch(
        [
            "10.1038/nphys1170",
            "10.1038/NPHYS1170",
        ],
        deduplicate=False,
    )

    assert len(results) == 2

    assert calls == [
        "10.1038/nphys1170",
        "10.1038/nphys1170",
    ]


@pytest.mark.parametrize(
    "response,expected_status,diagnostic,attempts",
    [
        pytest.param(
            httpx.Response(404), MetadataStatus.NOT_FOUND, "not found", 1, id="missing"
        ),
        pytest.param(
            httpx.Response(200, json={"message": {"agency": {"id": "other"}}}),
            MetadataStatus.UNSUPPORTED_AGENCY,
            "Unsupported DOI registration agency",
            1,
            id="agency",
        ),
        pytest.param(
            httpx.Response(403),
            MetadataStatus.REQUEST_ERROR,
            "HTTP 403",
            1,
            id="forbidden",
        ),
        pytest.param(
            httpx.ConnectError("offline"),
            MetadataStatus.NETWORK_ERROR,
            "Network error",
            3,
            id="offline",
        ),
        pytest.param(
            httpx.Response(429),
            MetadataStatus.RATE_LIMITED,
            "Rate limit",
            3,
            id="limited",
        ),
        pytest.param(
            httpx.Response(503),
            MetadataStatus.SERVICE_ERROR,
            "service returned HTTP 503",
            3,
            id="unavailable",
        ),
        pytest.param(
            httpx.Response(200, content=b"not valid json"),
            MetadataStatus.PARSE_ERROR,
            "invalid JSON",
            1,
            id="malformed",
        ),
    ],
)
def test_batch_maps_metadata_errors_to_statuses(
    monkeypatch, response, expected_status, diagnostic, attempts
):
    """Exercise HTTP classification, retry policy and the final per-item status together."""
    calls, delays = [], []

    def request(url, **kwargs):
        calls.append(url)
        if isinstance(response, httpx.RequestError):
            raise response
        return response

    monkeypatch.setattr(httpx, "get", request)
    monkeypatch.setattr(retry_module.time, "sleep", delays.append)
    (result,) = get_metadata_batch(
        ["10.1038/nphys1170"], max_attempts=3, backoff_base=0.5
    )
    assert result.status == expected_status
    assert result.metadata is None
    assert diagnostic in result.error
    assert result.elapsed_seconds >= 0
    assert len(calls) == attempts
    assert delays == ([0.5, 1.0] if attempts == 3 else [])


@pytest.mark.parametrize(
    "invalid_batch",
    [
        "10.1038/nphys1170",
        b"10.1038/nphys1170",
        None,
    ],
)
def test_batch_rejects_non_collection_input(
    invalid_batch,
):
    """The batch itself must be a collection, not one DOI value."""

    with pytest.raises(TypeError):
        get_metadata_batch(invalid_batch)


def test_batch_forwards_retry_configuration(
    monkeypatch,
):
    """Batch settings should reach the retry layer unchanged."""

    received = []

    def fake_get_metadata_with_retry(
        doi,
        *,
        mailto=None,
        max_attempts=3,
        backoff_base=1.0,
    ):
        received.append(
            (
                doi,
                mailto,
                max_attempts,
                backoff_base,
            )
        )

        return _paper(doi)

    monkeypatch.setattr(
        batch_module,
        "get_metadata_with_retry",
        fake_get_metadata_with_retry,
    )

    get_metadata_batch(
        [
            "10.1038/nphys1170",
            "10.5281/zenodo.31780",
        ],
        mailto="test@example.com",
        max_attempts=5,
        backoff_base=0.5,
    )

    assert received == [
        (
            "10.1038/nphys1170",
            "test@example.com",
            5,
            0.5,
        ),
        (
            "10.5281/zenodo.31780",
            "test@example.com",
            5,
            0.5,
        ),
    ]


def test_batch_validates_retry_config_before_processing():
    with pytest.raises(ValueError):
        get_metadata_batch(
            [],
            max_attempts=0,
        )


def test_batch_rejects_non_boolean_deduplicate():
    with pytest.raises(TypeError):
        get_metadata_batch(
            [],
            deduplicate="yes",
        )
