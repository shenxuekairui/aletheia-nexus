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
    assert (
        "scanned_no_text_layer" in record["identity_validation"]["verification_reasons"]
    )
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


def test_image_only_pdf_with_matching_metadata_title_routes_to_human_verification_queue(
    tmp_path, monkeypatch
):
    from pypdf import PdfWriter
    from pypdf.generic import (
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
    )

    from aletheia_nexus.acquire.access.artifact import finalize_access_resource
    from aletheia_nexus.content.gate import sha256_file

    title = "Electrocatalytic Water Activation at Interfaces"
    pdf = tmp_path / "scanned.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=400)
    image = DecodedStreamObject()
    image.set_data(b"\x00\x00\x00")
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject(
                {NameObject("/Im0"): writer._add_object(image)}
            )
        }
    )
    content = DecodedStreamObject()
    content.set_data(b"q\n200 0 0 200 0 0 cm\n/Im0 Do\nQ\n")
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.add_metadata({"/Title": title})
    with pdf.open("wb") as handle:
        writer.write(handle)

    candidate = FullTextCandidate(
        doi="10.1000/scan-e2e",
        url="https://example.org/article.pdf",
        url_type=CandidateUrlType.PDF,
        provenance=(),
    )

    def fake_retrieve(url, **_kwargs):
        copy_path = tmp_path / "temp_scan.pdf"
        copy_path.write_bytes(pdf.read_bytes())
        return RetrievedResource(
            requested_url=url,
            final_url=url,
            http_status=200,
            content_type="application/pdf",
            size_bytes=copy_path.stat().st_size,
            sha256=sha256_file(copy_path),
            local_path=copy_path,
        )

    monkeypatch.setattr(service, "retrieve_to_temp", fake_retrieve)
    acquired = service.acquire_direct_pdf(
        candidate,
        output_dir=tmp_path / "library",
        expected_title=title,
        max_attempts=1,
    )
    assert acquired.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
    assert acquired.file_path is not None
    assert "needs_human_verification" in str(acquired.file_path)
    assert acquired.identity_validation is not None
    assert "scanned_no_text_layer" in acquired.identity_validation.verification_reasons
    sidecar = json.loads(acquired.sidecar_path.read_text(encoding="utf-8"))
    assert sidecar["status"] == "NEEDS_HUMAN_VERIFICATION"

    access_copy = tmp_path / "access_scan.pdf"
    access_copy.write_bytes(pdf.read_bytes())
    access_res = finalize_access_resource(
        candidate=candidate,
        resource=RetrievedResource(
            requested_url=candidate.url,
            final_url=candidate.url,
            http_status=200,
            content_type="application/pdf",
            size_bytes=access_copy.stat().st_size,
            sha256=sha256_file(access_copy),
            local_path=access_copy,
        ),
        output_dir=tmp_path / "access_library",
        expected_title=title,
        keep_unverified=False,
        transport="browser_session",
        access_details={"mode": "synthetic"},
    )
    assert access_res.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
    assert access_res.file_path is not None
    assert "needs_human_verification" in str(access_res.file_path)


def test_seed_landing_url_runs_before_discovered_pdf_within_shared_file_budget(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.discovery.models import DiscoveryResult
    from aletheia_nexus.acquire.fulltext.orchestration import service as orch
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        FullTextAcquisitionStatus,
    )
    from aletheia_nexus.acquire.fulltext.resolution.models import (
        DerivationMethod,
        DerivedFullTextCandidate,
        ResolutionStatus,
        RouteResolutionResult,
    )

    seed = "https://example.org/preferred-landing"
    seed_pdf = "https://example.org/preferred-from-seed.pdf"
    discovered = FullTextCandidate(
        doi="10.1000/seed-order",
        url="https://example.org/discovered.pdf",
        url_type=CandidateUrlType.PDF,
        provenance=(),
    )

    seen_a: list[tuple[str, str]] = []
    verified_file = tmp_path / "verified.pdf"
    verified_file.write_bytes(b"%PDF-1.4\n%%EOF\n")

    def resolve_seed_ok(candidate, **_kwargs):
        seen_a.append(("resolve", candidate.url))
        derived = DerivedFullTextCandidate(
            candidate=FullTextCandidate(
                doi=candidate.doi,
                url=seed_pdf,
                url_type=CandidateUrlType.PDF,
                provenance=(),
            ),
            parent_url=candidate.url,
            source_page_url=candidate.url,
            method=DerivationMethod.CITATION_PDF_URL,
        )
        return RouteResolutionResult(
            source_candidate=candidate,
            status=ResolutionStatus.RESOLVED,
            candidates=(derived,),
        )

    def download_a(candidate, **_kwargs):
        seen_a.append(("download", candidate.url))
        if candidate.url == seed_pdf:
            return service.AcquisitionResult(
                candidate=candidate,
                status=AcquisitionStatus.VERIFIED,
                file_path=verified_file,
            )
        return service.AcquisitionResult(
            candidate=candidate,
            status=AcquisitionStatus.INVALID_PDF,
        )

    monkeypatch.setattr(orch, "validate_safe_url", lambda url: url)
    monkeypatch.setattr(orch, "augment_with_pmc_cloud", lambda value, **_kw: value)
    monkeypatch.setattr(orch, "resolve_full_text_route", resolve_seed_ok)
    monkeypatch.setattr(orch, "acquire_direct_pdf", download_a)

    outcome_a = orch.acquire_from_discovery(
        DiscoveryResult(doi=discovered.doi, candidates=(discovered,), providers=()),
        output_dir=tmp_path / "out_a",
        expected_title="Seed Order Paper",
        seed_urls=(seed,),
        use_doi_resolver_fallback=False,
        max_file_attempts=1,
        max_route_attempts=4,
    )
    assert outcome_a.status == FullTextAcquisitionStatus.VERIFIED
    assert seen_a == [("resolve", seed), ("download", seed_pdf)]

    seen_b: list[tuple[str, str]] = []

    def resolve_seed_empty(candidate, **_kwargs):
        seen_b.append(("resolve", candidate.url))
        return RouteResolutionResult(
            source_candidate=candidate,
            status=ResolutionStatus.NO_FILE_CANDIDATES,
        )

    def download_b(candidate, **_kwargs):
        seen_b.append(("download", candidate.url))
        return service.AcquisitionResult(
            candidate=candidate,
            status=AcquisitionStatus.INVALID_PDF,
        )

    monkeypatch.setattr(orch, "resolve_full_text_route", resolve_seed_empty)
    monkeypatch.setattr(orch, "acquire_direct_pdf", download_b)

    outcome_b = orch.acquire_from_discovery(
        DiscoveryResult(doi=discovered.doi, candidates=(discovered,), providers=()),
        output_dir=tmp_path / "out_b",
        expected_title="Seed Order Paper",
        seed_urls=(seed,),
        use_doi_resolver_fallback=False,
        max_file_attempts=1,
        max_route_attempts=4,
    )
    assert outcome_b.status == FullTextAcquisitionStatus.LIMIT_REACHED
    assert seen_b == [("resolve", seed), ("download", discovered.url)]
    assert len(outcome_b.file_attempts) == 1


def test_nested_form_and_watermarked_scanned_pdfs_retained_in_human_queue_across_entries(
    tmp_path, monkeypatch
):
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
    )

    from aletheia_nexus.acquire.access.artifact import finalize_access_resource
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.paper_request import PaperRequest

    title = "Electrocatalytic Water Activation at Interfaces"

    def build_scanned(path, *, nested: bool, watermark: bool) -> str:
        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=400)
        image = DecodedStreamObject()
        image.set_data(b"\x00\x00\x00")
        image.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(1),
                NameObject("/Height"): NumberObject(1),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
            }
        )
        img_ref = writer._add_object(image)
        if nested:
            form = DecodedStreamObject()
            form.set_data(b"q 200 0 0 200 0 0 cm /Im0 Do Q")
            form.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Form"),
                    NameObject("/BBox"): ArrayObject(
                        [NumberObject(x) for x in [0, 0, 300, 400]]
                    ),
                    NameObject("/Resources"): DictionaryObject(
                        {
                            NameObject("/XObject"): DictionaryObject(
                                {NameObject("/Im0"): img_ref}
                            )
                        }
                    ),
                }
            )
            xobjs = DictionaryObject({NameObject("/Fm0"): writer._add_object(form)})
            cmds = b"q /Fm0 Do Q\n"
        else:
            xobjs = DictionaryObject({NameObject("/Im0"): img_ref})
            cmds = b"q 200 0 0 200 0 0 cm /Im0 Do Q\n"
        resources = DictionaryObject({NameObject("/XObject"): xobjs})
        if watermark:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            resources[NameObject("/Font")] = DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            )
            cmds += b"BT /F1 10 Tf 10 380 Td (Digitized by University Archives in December 2026) Tj ET\n"
        page[NameObject("/Resources")] = resources
        content = DecodedStreamObject()
        content.set_data(cmds)
        page[NameObject("/Contents")] = writer._add_object(content)
        writer.add_metadata({"/Title": title})
        with path.open("wb") as handle:
            writer.write(handle)
        return sha256_file(path)

    for variant, nested, watermark in (
        ("nested_form", True, False),
        ("watermark_header", False, True),
    ):
        src = tmp_path / f"{variant}.pdf"
        expected_sha = build_scanned(src, nested=nested, watermark=watermark)
        raw_bytes = src.read_bytes()
        candidate = FullTextCandidate(
            doi="10.1000/effect-scan",
            url="https://example.org/article.pdf",
            url_type=CandidateUrlType.PDF,
            provenance=(),
        )

        def fake_retrieve(url, *, _bytes=raw_bytes, _v=variant, **_kwargs):
            tmp_copy = tmp_path / f"dl_{_v}.pdf"
            tmp_copy.write_bytes(_bytes)
            return RetrievedResource(
                requested_url=url,
                final_url=url,
                http_status=200,
                content_type="application/pdf",
                size_bytes=tmp_copy.stat().st_size,
                sha256=sha256_file(tmp_copy),
                local_path=tmp_copy,
            )

        monkeypatch.setattr(service, "retrieve_to_temp", fake_retrieve)
        pub = service.acquire_direct_pdf(
            candidate,
            output_dir=tmp_path / f"pub_{variant}",
            expected_title=title,
            max_attempts=1,
        )
        assert pub.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
        assert pub.file_path is not None and pub.file_path.is_file()
        assert "needs_human_verification" in str(pub.file_path)
        assert sha256_file(pub.file_path) == expected_sha
        pub_sidecar = json.loads(pub.sidecar_path.read_text(encoding="utf-8"))
        assert pub_sidecar["status"] == "NEEDS_HUMAN_VERIFICATION"
        assert "scanned_no_text_layer" in pub.identity_validation.verification_reasons

        auth_tmp = tmp_path / f"auth_tmp_{variant}.pdf"
        auth_tmp.write_bytes(raw_bytes)
        target = PaperRequest(
            doi=candidate.doi,
            title=title,
            authors=("Alice Example",),
            journal="Synthetic Journal",
            year=2026,
        )
        auth = finalize_access_resource(
            candidate=candidate,
            resource=RetrievedResource(
                requested_url=candidate.url,
                final_url=candidate.url,
                http_status=200,
                content_type="application/pdf",
                size_bytes=auth_tmp.stat().st_size,
                sha256=sha256_file(auth_tmp),
                local_path=auth_tmp,
            ),
            output_dir=tmp_path / f"auth_{variant}",
            expected_title=title,
            keep_unverified=False,
            transport="browser_session",
            access_details={"mode": "synthetic"},
            target_identity=target,
            observed_identity=target,
        )
        assert auth.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
        assert auth.file_path is not None and auth.file_path.is_file()
        assert "needs_human_verification" in str(auth.file_path)
        assert sha256_file(auth.file_path) == expected_sha
        auth_sidecar = json.loads(auth.sidecar_path.read_text(encoding="utf-8"))
        assert auth_sidecar["status"] == "NEEDS_HUMAN_VERIFICATION"
        assert "scanned_no_text_layer" in auth.identity_validation.verification_reasons


def test_image_scan_depth_and_node_budget_limits_fail_closed_without_blocking_text_articles(
    tmp_path, monkeypatch
):
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
    )

    from aletheia_nexus.acquire.access.artifact import finalize_access_resource
    from aletheia_nexus.acquire.fulltext import validation
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.paper_request import PaperRequest

    title = "Electrocatalytic Water Activation at Interfaces"
    depth_limit = validation._MAX_IMAGE_XOBJECT_DEPTH
    node_limit = validation._MAX_IMAGE_XOBJECT_NODES

    def build_budget_pdf(
        path, *, forms: int = 0, empty_forms: int = 0, body_text: str | None = None
    ) -> bytes:
        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=400)
        image = DecodedStreamObject()
        image.set_data(b"\x00\x00\x00")
        image.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(1),
                NameObject("/Height"): NumberObject(1),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
            }
        )
        ref = writer._add_object(image)
        bbox = ArrayObject([NumberObject(x) for x in [0, 0, 300, 400]])
        for _ in range(forms):
            form = DecodedStreamObject()
            form.set_data(b"q /Child Do Q")
            form.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Form"),
                    NameObject("/BBox"): bbox,
                    NameObject("/Resources"): DictionaryObject(
                        {
                            NameObject("/XObject"): DictionaryObject(
                                {NameObject("/Child"): ref}
                            )
                        }
                    ),
                }
            )
            ref = writer._add_object(form)
        xobjs = DictionaryObject()
        for idx in range(empty_forms):
            empty = DecodedStreamObject()
            empty.set_data(b"q Q")
            empty.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Form"),
                    NameObject("/BBox"): bbox,
                    NameObject("/Resources"): DictionaryObject(),
                }
            )
            xobjs[NameObject(f"/Unused{idx}")] = writer._add_object(empty)
        xobjs[NameObject("/Actual")] = ref
        resources = DictionaryObject({NameObject("/XObject"): xobjs})
        cmds = b"q /Actual Do Q\n"
        if body_text is not None:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            resources[NameObject("/Font")] = DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            )
            safe_txt = body_text.replace("(", "\\(").replace(")", "\\)")
            cmds += f"BT /F1 10 Tf 20 260 Td ({safe_txt}) Tj ET\n".encode("latin-1")
        page[NameObject("/Resources")] = resources
        content = DecodedStreamObject()
        content.set_data(cmds)
        page[NameObject("/Contents")] = writer._add_object(content)
        writer.add_metadata({"/Title": title})
        with path.open("wb") as handle:
            writer.write(handle)
        return path.read_bytes()

    for case, forms, empty_forms, expect_incomplete in (
        ("depth_control", depth_limit, 0, False),
        ("depth_exceeded", depth_limit + 1, 0, True),
        ("node_control", 0, node_limit - 1, False),
        ("nodes_exceeded", 0, node_limit, True),
    ):
        src = tmp_path / f"{case}.pdf"
        original = build_budget_pdf(src, forms=forms, empty_forms=empty_forms)
        info = validation.inspect_pdf(src)
        if expect_incomplete:
            assert info.has_images is False
            assert info.image_scan_incomplete is True
            assert info.report.warning is not None
        else:
            assert info.has_images is True
            assert info.image_scan_incomplete is False
            assert info.report.warning is None

        candidate = FullTextCandidate(
            doi="10.1000/budget",
            url="https://example.org/article.pdf",
            url_type=CandidateUrlType.PDF,
            provenance=(),
        )

        def fake_retrieve(url, *, _raw=original, _c=case, **_kwargs):
            tmp_copy = tmp_path / f"pub_tmp_{_c}.pdf"
            tmp_copy.write_bytes(_raw)
            return RetrievedResource(
                requested_url=url,
                final_url=url,
                http_status=200,
                content_type="application/pdf",
                size_bytes=tmp_copy.stat().st_size,
                sha256=sha256_file(tmp_copy),
                local_path=tmp_copy,
            )

        monkeypatch.setattr(service, "retrieve_to_temp", fake_retrieve)
        pub = service.acquire_direct_pdf(
            candidate,
            output_dir=tmp_path / f"pub_{case}",
            expected_title=title,
            max_attempts=1,
        )
        assert pub.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
        assert pub.file_path is not None and pub.file_path.read_bytes() == original
        assert "needs_human_verification" in str(pub.file_path)
        assert json.loads(pub.sidecar_path.read_text("utf-8"))["status"] == (
            "NEEDS_HUMAN_VERIFICATION"
        )
        expected_reason = (
            "image_scan_incomplete" if expect_incomplete else "scanned_no_text_layer"
        )
        assert expected_reason in pub.identity_validation.verification_reasons

        auth_tmp = tmp_path / f"auth_tmp_{case}.pdf"
        auth_tmp.write_bytes(original)
        target = PaperRequest(
            doi=candidate.doi,
            title=title,
            authors=("Alice Example",),
            journal="Synthetic Journal",
            year=2026,
        )
        auth = finalize_access_resource(
            candidate=candidate,
            resource=RetrievedResource(
                requested_url=candidate.url,
                final_url=candidate.url,
                http_status=200,
                content_type="application/pdf",
                size_bytes=auth_tmp.stat().st_size,
                sha256=sha256_file(auth_tmp),
                local_path=auth_tmp,
            ),
            output_dir=tmp_path / f"auth_{case}",
            expected_title=title,
            keep_unverified=False,
            transport="browser_session",
            access_details={"mode": "synthetic"},
            target_identity=target,
            observed_identity=target,
        )
        assert auth.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
        assert auth.file_path is not None and auth.file_path.read_bytes() == original
        assert "needs_human_verification" in str(auth.file_path)
        assert json.loads(auth.sidecar_path.read_text("utf-8"))["status"] == (
            "NEEDS_HUMAN_VERIFICATION"
        )
        assert expected_reason in auth.identity_validation.verification_reasons

    # Positive control: ordinary text-layer article with >128 XObjects still verifies cleanly.
    rich_pdf = tmp_path / "rich_article_many_xobjects.pdf"
    rich_bytes = build_budget_pdf(
        rich_pdf,
        empty_forms=node_limit,
        body_text=f"{title} DOI: 10.1000/budget Abstract: We report electrocatalytic results.",
    )
    rich_info = validation.inspect_pdf(rich_pdf)
    assert rich_info.image_scan_incomplete is True
    monkeypatch.setattr(
        service,
        "retrieve_to_temp",
        lambda url, **_kw: RetrievedResource(
            requested_url=url,
            final_url=url,
            http_status=200,
            content_type="application/pdf",
            size_bytes=len(rich_bytes),
            sha256=sha256_file(rich_pdf),
            local_path=(
                (tmp_path / "rich_copy.pdf").write_bytes(rich_bytes)
                and (tmp_path / "rich_copy.pdf")
            ),
        ),
    )
    rich_res = service.acquire_direct_pdf(
        FullTextCandidate(
            doi="10.1000/budget",
            url="https://example.org/rich.pdf",
            url_type=CandidateUrlType.PDF,
            provenance=(),
        ),
        output_dir=tmp_path / "pub_rich",
        expected_title=title,
        max_attempts=1,
    )
    assert rich_res.status == AcquisitionStatus.VERIFIED
    assert (
        rich_res.file_path is not None and rich_res.file_path.read_bytes() == rich_bytes
    )
