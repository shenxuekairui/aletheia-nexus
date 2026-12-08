import hashlib
import json
from dataclasses import replace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    DiscoveryProvider,
    FullTextCandidate,
)
from aletheia_nexus.acquire.fulltext import service
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionAuthRequiredError
from aletheia_nexus.acquire.fulltext.models import (
    AcquisitionStatus,
    RedirectHop,
    RetrievedResource,
)


def _candidate(url_type=CandidateUrlType.PDF):
    return FullTextCandidate(
        doi="10.1000/xyz123",
        url="https://example.org/paper.pdf",
        provenance=(DiscoveryProvider.OPENALEX,),
        url_type=url_type,
    )


def _write_pdf(path, *, title=None):
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if title:
        writer.add_metadata({"/Title": title})
    with path.open("wb") as handle:
        writer.write(handle)


def _resource(path):
    data = path.read_bytes()
    return RetrievedResource(
        requested_url="https://example.org/paper.pdf",
        final_url="https://example.org/paper.pdf",
        http_status=200,
        content_type="application/pdf",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        local_path=path,
    )


def test_verified_pdf_is_promoted_and_sidecar_written(tmp_path, monkeypatch):
    temp = tmp_path / "download.part"
    _write_pdf(temp, title="Electrocatalytic Water Activation at Interfaces")
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    result = service.acquire_direct_pdf(
        _candidate(),
        output_dir=tmp_path / "out",
        expected_title="Electrocatalytic Water Activation at Interfaces",
    )

    assert result.status == AcquisitionStatus.VERIFIED
    assert result.file_path is not None and result.file_path.exists()
    assert result.sidecar_path is not None and result.sidecar_path.exists()
    assert result.retrieved is not None
    assert result.retrieved.local_path == result.file_path
    assert not temp.exists()

    record = json.loads(result.sidecar_path.read_text(encoding="utf-8"))
    assert record["status"] == "VERIFIED"
    assert record["retrieval"]["sha256"] == result.retrieved.sha256


def test_public_provenance_redacts_signed_urls_and_reuses_original_record(
    tmp_path, monkeypatch
):
    title = "A Traceable Article"
    temp = tmp_path / "download.part"
    _write_pdf(temp, title=title)
    body = temp.read_bytes()
    secret_url = "https://example.org/paper.pdf?token=private-secret#private-fragment"
    resource = replace(
        _resource(temp),
        requested_url=secret_url,
        final_url=secret_url,
        redirects=(RedirectHop(secret_url, 302, "?token=redirect-secret", secret_url),),
    )
    monkeypatch.setattr(service, "retrieve_to_temp", lambda *a, **kw: resource)
    candidate = replace(_candidate(), url=secret_url)
    first = service.acquire_direct_pdf(
        candidate, output_dir=tmp_path / "out", expected_title=title
    )
    original = first.sidecar_path.read_bytes()
    assert b"private-secret" not in original and b"redirect-secret" not in original
    assert b"private-fragment" not in original
    temp.write_bytes(body)
    second = service.acquire_direct_pdf(
        candidate, output_dir=tmp_path / "out", expected_title=title
    )
    assert second.file_path == first.file_path
    assert second.sidecar_path.read_bytes() == original


def test_auxiliary_pdf_is_not_promoted_as_verified(tmp_path, monkeypatch):
    temp = tmp_path / "download.part"
    _write_pdf(temp, title="Reporting Summary")
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    result = service.acquire_direct_pdf(_candidate(), output_dir=tmp_path / "out")

    assert result.status == AcquisitionStatus.SUPPLEMENT
    assert result.file_path is None
    assert result.retrieved is not None
    assert result.retrieved.local_path is None
    assert not temp.exists()


def test_unverified_pdf_is_not_persisted_by_default(tmp_path, monkeypatch):
    temp = tmp_path / "download.part"
    _write_pdf(temp)
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    result = service.acquire_direct_pdf(_candidate(), output_dir=tmp_path / "out")

    assert result.status == AcquisitionStatus.RETRIEVED_UNVERIFIED
    assert result.file_path is None
    assert result.retrieved is not None
    assert result.retrieved.local_path is None
    assert not temp.exists()


def test_unverified_pdf_can_be_kept_for_manual_review(tmp_path, monkeypatch):
    temp = tmp_path / "download.part"
    _write_pdf(temp)
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    result = service.acquire_direct_pdf(
        _candidate(),
        output_dir=tmp_path / "out",
        keep_unverified=True,
    )

    assert result.status == AcquisitionStatus.RETRIEVED_UNVERIFIED
    assert result.file_path is not None and result.file_path.exists()
    assert result.file_path.parent.name == "_unverified"
    assert result.sidecar_path is not None and result.sidecar_path.exists()
    assert result.retrieved is not None
    assert result.retrieved.local_path == result.file_path


def test_invalid_pdf_is_deleted_without_stale_local_path(tmp_path, monkeypatch):
    temp = tmp_path / "download.part"
    temp.write_text("<html>login</html>", encoding="utf-8")
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    result = service.acquire_direct_pdf(_candidate(), output_dir=tmp_path / "out")

    assert result.status == AcquisitionStatus.INVALID_PDF
    assert result.retrieved is not None
    assert result.retrieved.local_path is None
    assert not temp.exists()


def test_new_promoted_pdf_is_rolled_back_if_sidecar_write_fails(tmp_path, monkeypatch):
    temp = tmp_path / "download.part"
    _write_pdf(temp, title="Electrocatalytic Water Activation at Interfaces")
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    def fail_sidecar(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service, "write_json_sidecar", fail_sidecar)

    with pytest.raises(OSError, match="disk full"):
        service.acquire_direct_pdf(
            _candidate(),
            output_dir=tmp_path / "out",
            expected_title="Electrocatalytic Water Activation at Interfaces",
        )

    assert list((tmp_path / "out").glob("*.pdf")) == []


def test_existing_verified_pdf_survives_later_sidecar_failure(tmp_path, monkeypatch):
    output_dir = tmp_path / "out"
    title = "Electrocatalytic Water Activation at Interfaces"

    first_temp = tmp_path / "first.part"
    _write_pdf(first_temp, title=title)
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(first_temp)
    )
    first = service.acquire_direct_pdf(
        _candidate(),
        output_dir=output_dir,
        expected_title=title,
    )
    assert first.file_path is not None and first.file_path.exists()
    existing_path = first.file_path
    existing_bytes = existing_path.read_bytes()

    second_temp = tmp_path / "second.part"
    second_temp.write_bytes(existing_bytes)
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(second_temp)
    )

    def fail_sidecar(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service, "write_json_sidecar", fail_sidecar)

    with pytest.raises(OSError, match="disk full"):
        service.acquire_direct_pdf(
            _candidate(),
            output_dir=output_dir,
            expected_title=title,
        )

    assert existing_path.exists()
    assert existing_path.read_bytes() == existing_bytes
    assert not second_temp.exists()


def test_authorization_failure_is_returned_as_stable_status(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise AcquisitionAuthRequiredError("login required")

    monkeypatch.setattr(service, "retrieve_to_temp", fail)

    result = service.acquire_direct_pdf(_candidate(), output_dir=tmp_path)

    assert result.status == AcquisitionStatus.AUTH_REQUIRED
    assert result.attempts == 1
    assert result.error == "login required"


def test_non_pdf_candidate_is_rejected_before_network(tmp_path):
    with pytest.raises(ValueError, match="only accepts PDF candidates"):
        service.acquire_direct_pdf(
            _candidate(CandidateUrlType.LANDING_PAGE),
            output_dir=tmp_path,
        )


def test_needs_human_verification_always_retained_and_isolated_from_verified(
    tmp_path, monkeypatch
):
    from an_testkit.pdf import write_pdf

    from aletheia_nexus.acquire.fulltext.storage import is_verified_record

    temp = tmp_path / "scanned.part"
    write_pdf(temp, [[], []], title="", image_pages={0})
    monkeypatch.setattr(
        service, "retrieve_to_temp", lambda *args, **kwargs: _resource(temp)
    )

    result = service.acquire_direct_pdf(
        _candidate(),
        output_dir=tmp_path / "out",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        keep_unverified=False,
    )

    assert result.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
    assert result.file_path is not None and result.file_path.exists()
    assert result.file_path.parent.name == "needs_human_verification"
    assert result.file_path.parent.parent.name == "_unverified"
    assert result.sidecar_path is not None and result.sidecar_path.exists()
    record = json.loads(result.sidecar_path.read_text(encoding="utf-8"))
    assert record["status"] == "NEEDS_HUMAN_VERIFICATION"
    assert "scanned_no_text_layer" in record["identity_validation"]["verification_reasons"]
    assert not is_verified_record(record)
    assert list((tmp_path / "out").glob("*.pdf")) == []


def test_seed_urls_enforce_ssrf_before_transport_and_prioritize_safe_urls(
    tmp_path, monkeypatch
):
    from an_testkit.pdf import write_pdf

    from aletheia_nexus.acquire.discovery.models import DiscoveryResult
    from aletheia_nexus.acquire.fulltext.orchestration import service as orch
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        FullTextAcquisitionStatus,
    )
    from aletheia_nexus.acquire.fulltext.resolution.models import ResolutionStatus

    requested_urls: list[str] = []

    def safe_validate(url: str) -> str:
        from urllib.parse import urlsplit

        from aletheia_nexus.acquire.discovery.urls import normalize_candidate_url
        from aletheia_nexus.acquire.fulltext.exceptions import (
            AcquisitionUnsafeUrlError,
        )
        from aletheia_nexus.acquire.fulltext.safety import (
            _reject_local_hostname,
            _validate_public_ip,
        )

        try:
            normalized = normalize_candidate_url(url)
        except (TypeError, ValueError) as exc:
            raise AcquisitionUnsafeUrlError(str(exc)) from exc
        host = urlsplit(normalized).hostname or ""
        _reject_local_hostname(host)
        try:
            _validate_public_ip(host)
        except ValueError:
            pass
        return normalized

    monkeypatch.setattr(orch, "validate_safe_url", safe_validate)

    pdf_file = tmp_path / "seed.part"
    write_pdf(pdf_file, title="Seed Paper Title", doi="10.1000/seed")

    def fake_direct(candidate, **kwargs):
        requested_urls.append(candidate.url)
        return service.AcquisitionResult(
            candidate=candidate,
            status=AcquisitionStatus.VERIFIED,
            file_path=pdf_file,
        )

    monkeypatch.setattr(orch, "acquire_direct_pdf", fake_direct)
    monkeypatch.setattr(
        orch,
        "resolve_full_text_route",
        lambda candidate, **kw: requested_urls.append(candidate.url),
    )

    result = orch.acquire_from_discovery(
        DiscoveryResult(doi="10.1000/seed", candidates=(), providers=()),
        output_dir=tmp_path / "out",
        expected_title="Seed Paper Title",
        use_doi_resolver_fallback=False,
        seed_urls=(
            "http://127.0.0.1/secret.pdf",
            "http://localhost/local.pdf",
            "http://[::1]/v6.pdf",
            "http://10.0.0.1/priv.pdf",
            "http://169.254.169.254/meta.pdf",
            "file:///etc/passwd",
            "https://repo.example.org/paper.pdf",
        ),
    )

    assert result.status == FullTextAcquisitionStatus.VERIFIED
    assert requested_urls == ["https://repo.example.org/paper.pdf"]
    unsafe = [
        attempt
        for attempt in result.route_attempts
        if attempt.result.status == ResolutionStatus.UNSAFE_URL
    ]
    assert len(unsafe) == 6
