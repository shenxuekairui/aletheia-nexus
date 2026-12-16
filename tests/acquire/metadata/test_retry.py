import pytest

import aletheia_nexus.acquire.metadata.retry as retry_module
from aletheia_nexus.acquire.metadata.exceptions import (
    MetadataNetworkError,
    MetadataServiceError,
    RateLimitError,
)
from aletheia_nexus.acquire.metadata.retry import (
    get_metadata_with_retry,
)
from aletheia_nexus.core.models import PaperMetadata


def _paper(doi: str) -> PaperMetadata:
    """Create simple metadata for retry tests."""

    return PaperMetadata(
        doi=doi,
        title="Test Paper",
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


def test_success_returns_without_retry(
    monkeypatch,
):
    """A successful first attempt should return immediately."""

    attempts = []

    def fake_get_metadata(
        doi,
        *,
        mailto=None,
    ):
        attempts.append(doi)
        return _paper(doi)

    monkeypatch.setattr(
        retry_module,
        "get_metadata",
        fake_get_metadata,
    )

    paper = get_metadata_with_retry("10.1038/nphys1170")

    assert paper.doi == "10.1038/nphys1170"
    assert len(attempts) == 1


def test_retry_forwards_mailto(monkeypatch):
    """One lookup can encounter different temporary failures before recovering."""
    received, delays = [], []
    failures = iter(
        [
            MetadataNetworkError("offline"),
            RateLimitError("busy"),
            MetadataServiceError("unavailable"),
        ]
    )

    def lookup(doi, *, mailto=None):
        received.append((doi, mailto))
        if failure := next(failures, None):
            raise failure
        return _paper(doi)

    monkeypatch.setattr(retry_module, "get_metadata", lookup)
    monkeypatch.setattr(retry_module.time, "sleep", delays.append)
    doi = "10.1038/nphys1170"
    assert get_metadata_with_retry(
        doi, mailto="test@example.com", max_attempts=4, backoff_base=0.5
    ) == _paper(doi)
    assert received == [(doi, "test@example.com")] * 4
    assert delays == [0.5, 1.0, 2.0]


@pytest.mark.parametrize(
    "max_attempts,expected_exception",
    [(0, ValueError), (1.5, TypeError), (True, TypeError)],
)
def test_retry_rejects_invalid_max_attempts(max_attempts, expected_exception):
    with pytest.raises(expected_exception):
        get_metadata_with_retry("10.1038/nphys1170", max_attempts=max_attempts)


@pytest.mark.parametrize(
    "backoff_base,expected_exception", [(-1.0, ValueError), ("1.0", TypeError)]
)
def test_retry_rejects_invalid_backoff_base(backoff_base, expected_exception):
    with pytest.raises(expected_exception):
        get_metadata_with_retry("10.1038/nphys1170", backoff_base=backoff_base)


@pytest.mark.parametrize(
    "backoff_base",
    [
        True,
        float("nan"),
        float("inf"),
    ],
)
def test_retry_rejects_unsafe_backoff_values(
    backoff_base,
):
    expected_exception = TypeError if isinstance(backoff_base, bool) else ValueError

    with pytest.raises(expected_exception):
        get_metadata_with_retry(
            "10.1038/nphys1170",
            backoff_base=backoff_base,
        )
