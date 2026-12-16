import pytest

import aletheia_nexus.acquire.fulltext as fulltext
from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    DiscoveryProvider,
    FullTextCandidate,
)
from aletheia_nexus.acquire.fulltext import (
    DerivationMethod,
    DerivedFullTextCandidate,
    FileAttempt,
    FileCandidateOrigin,
    FullTextAcquisitionStatus,
    MultiRouteAcquisitionResult,
    PageIdentityReport,
    PageType,
    ResolutionStatus,
    RetrievedPage,
    RouteAttempt,
    RouteCandidateOrigin,
    RouteResolutionResult,
    TitleSource,
    acquire_from_discovery,
    acquire_full_text,
    resolve_full_text_route,
)
from aletheia_nexus.acquire.fulltext import (
    service as fulltext_service,
)
from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionAccessBlockedError,
    AcquisitionNetworkError,
    AcquisitionRequestError,
)
from aletheia_nexus.acquire.fulltext.models import AcquisitionStatus
from aletheia_nexus.acquire.fulltext.retry import (
    AcquisitionRetryError,
    call_with_retry,
)


def test_public_api_exports_direct_acquisition_surface():
    assert callable(fulltext.acquire_direct_pdf)
    assert fulltext.AcquisitionStatus.VERIFIED.value == "VERIFIED"
    assert fulltext.IdentityStatus.UNKNOWN.value == "UNKNOWN"
    assert fulltext.DocumentRole.SUPPLEMENT.value == "SUPPLEMENT"


def test_transient_network_error_is_retried():
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AcquisitionNetworkError("temporary")
        return "ok"

    value, attempts, _ = call_with_retry(
        operation,
        max_attempts=3,
        backoff_base=0,
    )

    assert value == "ok"
    assert attempts == 2


def test_permanent_request_error_is_not_retried():
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        raise AcquisitionRequestError("bad request")

    with pytest.raises(AcquisitionRetryError) as caught:
        call_with_retry(operation, max_attempts=3, backoff_base=0)

    assert calls == 1
    assert caught.value.attempts == 1


def test_unknown_programming_error_propagates():
    def operation():
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        call_with_retry(operation, max_attempts=3, backoff_base=0)


def _blocked_candidate():
    return FullTextCandidate(
        doi="10.1000/blocked",
        url="https://example.org/paper.pdf",
        provenance=(DiscoveryProvider.OPENALEX,),
        url_type=CandidateUrlType.PDF,
    )


def test_access_blocked_failure_is_not_overstated_as_auth_required(
    tmp_path, monkeypatch
):
    def fail(*args, **kwargs):
        raise AcquisitionAccessBlockedError("access blocked")

    monkeypatch.setattr(fulltext_service, "retrieve_to_temp", fail)

    result = fulltext_service.acquire_direct_pdf(
        _blocked_candidate(), output_dir=tmp_path
    )

    assert result.status == AcquisitionStatus.ACCESS_BLOCKED
    assert result.attempts == 1
    assert result.error == "access blocked"


def test_v052_public_api_exports_are_importable():
    assert callable(acquire_full_text)
    assert callable(acquire_from_discovery)
    assert FullTextAcquisitionStatus.VERIFIED.value == "VERIFIED"
    assert FileCandidateOrigin.DISCOVERY.value == "DISCOVERY"
    assert RouteCandidateOrigin.DISCOVERY.value == "DISCOVERY"
    assert TitleSource.METADATA.value == "METADATA"
    assert MultiRouteAcquisitionResult.__name__ == "MultiRouteAcquisitionResult"
    assert FileAttempt.__name__ == "FileAttempt"
    assert RouteAttempt.__name__ == "RouteAttempt"


def test_resolution_symbols_are_exposed_from_fulltext_package():
    assert ResolutionStatus.RESOLVED.value == "RESOLVED"
    assert PageType.ARTICLE.value == "ARTICLE"
    assert DerivationMethod.CITATION_PDF_URL.value == "CITATION_PDF_URL"
    assert DerivedFullTextCandidate is not None
    assert PageIdentityReport is not None
    assert RetrievedPage is not None
    assert RouteResolutionResult is not None
    assert callable(resolve_full_text_route)
