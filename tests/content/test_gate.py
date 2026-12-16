"""PDF identity and byte integrity, including request-local validation reuse."""

import hashlib
import json
import os
import shutil

import pytest
from pypdf import PdfWriter

from aletheia_nexus.content import (
    ParserInputError,
    ParserInputErrorCode,
    gate,
    validate_parser_input,
)


def _artifacts(
    tmp_path, *, schema="aletheia-nexus/acquisition-record/v1", doi="10.5555/gate"
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    pdf = tmp_path / "paper.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with pdf.open("wb") as handle:
        writer.write(handle)
    payload = {
        "schema": schema,
        "status": "VERIFIED",
        "target": {"doi": doi},
        "retrieval": {"sha256": hashlib.sha256(pdf.read_bytes()).hexdigest()},
        "pdf_validation": {"valid_pdf": True, "page_count": 1},
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
    }
    sidecar = pdf.with_suffix(".acquisition.json")
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    return pdf, sidecar, payload


@pytest.mark.parametrize(
    "schema",
    [
        "aletheia-nexus/acquisition-record/v1",
        "aletheia-nexus/access-acquisition-record/v1",
    ],
)
def test_gate_accepts_both_current_sidecar_variants(tmp_path, schema):
    pdf, sidecar, _ = _artifacts(tmp_path, schema=schema)
    result = validate_parser_input(pdf, "https://doi.org/10.5555/GATE")
    assert result.sidecar_path == sidecar
    assert result.doi == "10.5555/gate"
    assert result.page_count == 1


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (
            lambda item: item.update(schema="future/v2"),
            ParserInputErrorCode.UNKNOWN_SIDECAR_SCHEMA,
        ),
        (
            lambda item: item.update(schema=[]),
            ParserInputErrorCode.UNKNOWN_SIDECAR_SCHEMA,
        ),
        (
            lambda item: item.update(status="EXHAUSTED"),
            ParserInputErrorCode.STATUS_NOT_VERIFIED,
        ),
        (
            lambda item: item["pdf_validation"].update(valid_pdf=False),
            ParserInputErrorCode.PDF_VALIDATION_FAILED,
        ),
        (
            lambda item: item["identity_validation"].update(status="MISMATCH"),
            ParserInputErrorCode.IDENTITY_NOT_MATCHED,
        ),
        (
            lambda item: item["identity_validation"].update(document_role="SUPPLEMENT"),
            ParserInputErrorCode.DOCUMENT_NOT_ARTICLE,
        ),
        (
            lambda item: item["target"].update(doi="10.5555/other"),
            ParserInputErrorCode.DOI_MISMATCH,
        ),
        (
            lambda item: item["retrieval"].update(sha256="bad"),
            ParserInputErrorCode.INVALID_RECORDED_HASH,
        ),
        (
            lambda item: item["pdf_validation"].update(page_count=2),
            ParserInputErrorCode.PAGE_COUNT_MISMATCH,
        ),
    ],
)
def test_gate_fails_closed_for_invalid_evidence(tmp_path, mutation, expected):
    pdf, sidecar, payload = _artifacts(tmp_path)
    mutation(payload)
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ParserInputError) as exc:
        validate_parser_input(pdf, "10.5555/gate")
    assert exc.value.code == expected


def test_gate_detects_changed_and_corrupt_pdf(tmp_path):
    pdf, _, _ = _artifacts(tmp_path)
    pdf.write_bytes(pdf.read_bytes() + b"changed")
    with pytest.raises(ParserInputError) as exc:
        validate_parser_input(pdf, "10.5555/gate")
    assert exc.value.code == ParserInputErrorCode.PDF_HASH_MISMATCH

    pdf, sidecar, payload = _artifacts(tmp_path / "corrupt")
    pdf.write_bytes(b"not a pdf")
    payload["retrieval"]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ParserInputError) as exc:
        validate_parser_input(pdf, "10.5555/gate")
    assert exc.value.code == ParserInputErrorCode.PDF_UNREADABLE


def test_gate_rejects_unverified_directory(tmp_path):
    directory = tmp_path / "_unverified"
    directory.mkdir()
    pdf, _, _ = _artifacts(directory)
    with pytest.raises(ParserInputError) as exc:
        validate_parser_input(pdf, "10.5555/gate")
    assert exc.value.code == ParserInputErrorCode.UNVERIFIED_PATH


def _request_artifacts(tmp_path):
    return _artifacts(tmp_path, doi="10.5555/request-cache")


def test_identical_snapshot_reuses_structure_only_inside_one_request(
    tmp_path, monkeypatch
):
    pdf, sidecar, _ = _request_artifacts(tmp_path)
    snapshot = tmp_path / "snapshot.pdf"
    shutil.copyfile(pdf, snapshot)
    native_reader, readers = gate.PdfReader, []

    def counted(*args, **kwargs):
        readers.append(args[0])
        return native_reader(*args, **kwargs)

    monkeypatch.setattr(gate, "PdfReader", counted)
    with gate._pdf_validation_session():
        first = gate.validate_parser_input(pdf, sidecar_path=sidecar)
        second = gate.validate_parser_input(snapshot, sidecar_path=sidecar)
        assert first.pdf_sha256 == second.pdf_sha256
        assert len(readers) == 1
    gate.validate_parser_input(snapshot, sidecar_path=sidecar)
    assert len(readers) == 2


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("status", "EXHAUSTED", "STATUS_NOT_VERIFIED"),
        ("page_count", 2, "PAGE_COUNT_MISMATCH"),
        ("role", "SUPPLEMENT", "DOCUMENT_NOT_ARTICLE"),
        ("doi", "10.5555/other", "DOI_MISMATCH"),
    ],
)
def test_cached_pdf_does_not_cache_its_sidecar_identity(tmp_path, field, value, code):
    pdf, sidecar, payload = _request_artifacts(tmp_path)
    with gate._pdf_validation_session():
        gate.validate_parser_input(pdf, sidecar_path=sidecar)
        container, key = {
            "status": (payload, "status"),
            "page_count": (payload["pdf_validation"], "page_count"),
            "role": (payload["identity_validation"], "document_role"),
            "doi": (payload["target"], "doi"),
        }[field]
        container[key] = value
        sidecar.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(gate.ParserInputError, match=code):
            gate.validate_parser_input(
                pdf, "10.5555/request-cache", sidecar_path=sidecar
            )


def test_same_stat_mutation_and_mutation_during_structure_read_are_not_cached(
    tmp_path, monkeypatch
):
    pdf, sidecar, _ = _request_artifacts(tmp_path)
    with gate._pdf_validation_session():
        gate.validate_parser_input(pdf, sidecar_path=sidecar)
        old = pdf.stat()
        data = bytearray(pdf.read_bytes())
        data[len(data) // 2] ^= 1
        pdf.write_bytes(data)
        os.utime(pdf, ns=(old.st_atime_ns, old.st_mtime_ns))
        with pytest.raises(gate.ParserInputError, match="PDF_HASH_MISMATCH"):
            gate.validate_parser_input(pdf, sidecar_path=sidecar)

    pdf, sidecar, _ = _request_artifacts(tmp_path)
    native_reader = gate.PdfReader

    def changing_reader(*args, **kwargs):
        reader = native_reader(*args, **kwargs)
        pdf.write_bytes(pdf.read_bytes() + b" changed while reading")
        return reader

    monkeypatch.setattr(gate, "PdfReader", changing_reader)
    with gate._pdf_validation_session():
        with pytest.raises(gate.ParserInputError, match="PDF_HASH_MISMATCH"):
            gate.validate_parser_input(pdf, sidecar_path=sidecar)
        assert gate._PDF_PAGE_COUNTS.get() == {}


def test_structure_reuse_is_bounded_and_exception_clears_the_request(tmp_path):
    pdf, sidecar, _ = _request_artifacts(tmp_path)
    with pytest.raises(RuntimeError, match="request interrupted"):
        with gate._pdf_validation_session():
            page_counts = gate._PDF_PAGE_COUNTS.get()
            page_counts.update({f"{index:064x}": 1 for index in range(1024)})
            gate.validate_parser_input(pdf, sidecar_path=sidecar)
            assert len(page_counts) == 1024
            raise RuntimeError("request interrupted")
    assert gate._PDF_PAGE_COUNTS.get() is None


def test_a_b_a_file_race_cannot_seed_structure_proof_for_other_pdf_bytes(
    tmp_path, monkeypatch
):
    pdf, sidecar, _ = _request_artifacts(tmp_path)
    original = pdf.read_bytes()
    other = tmp_path / "different.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=333, height=444)
    writer.write(other)
    different = other.read_bytes()
    assert different != original
    native_reader = gate.PdfReader

    def changed_reader(*args, **kwargs):
        pdf.write_bytes(different)
        try:
            return native_reader(*args, **kwargs)
        finally:
            pdf.write_bytes(original)

    monkeypatch.setattr(gate, "PdfReader", changed_reader)
    with gate._pdf_validation_session():
        with pytest.raises(gate.ParserInputError, match="PDF_HASH_MISMATCH"):
            gate.validate_parser_input(pdf, sidecar_path=sidecar)
        assert gate._PDF_PAGE_COUNTS.get() == {}
    assert pdf.read_bytes() == original
