import json
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access import batch
from aletheia_nexus.acquire.access.cache import VerifiedArticleCache
from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.workbench.acquisition import AcquisitionService

DOI = "10.1000/cached-article"


def article(root, name="renamed-by-researcher.pdf", doi=DOI):
    pdf = root / name
    pdf.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(pdf)
    sidecar = acquisition_sidecar_path(pdf)
    sidecar.parent.mkdir(exist_ok=True)
    record = {
        "schema": "aletheia-nexus/access-acquisition-record/v1",
        "status": "VERIFIED",
        "acquired_at": "2026-01-01T00:00:00+00:00",
        "target": {"doi": doi, "expected_title": "Verified cached article"},
        "retrieval": {"sha256": sha256_file(pdf)},
        "pdf_validation": {"valid_pdf": True, "page_count": 1},
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
    }
    sidecar.write_text(json.dumps(record), "utf-8")
    return pdf, sidecar


def forbidden(*_, **__):
    pytest.fail("a valid cached main article must not enter network acquisition")


def test_new_tasks_reuse_renamed_verified_article_and_leave_provenance_unchanged(
    tmp_path, monkeypatch
):
    pdf, sidecar = article(tmp_path / "category")
    original = (pdf.read_bytes(), sidecar.read_bytes())
    monkeypatch.setattr(batch, "acquire_full_text_maximized", forbidden)
    service = AcquisitionService(tmp_path)
    results = [service.run([DOI], {"include_si": False}) for _ in range(2)]
    assert results[0]["checkpoint"] != results[1]["checkpoint"]
    for result in results:
        row = result["items"][0]
        assert row["status"] == "VERIFIED" and row["reused"]
        assert row["pdf"] == str(pdf) and not row["resumed"]
    assert original == (pdf.read_bytes(), sidecar.read_bytes())


@pytest.mark.parametrize(
    "defect",
    ["bytes", "missing_pdf", "missing_record", "role", "declared", "schema", "doi"],
)
def test_invalid_or_untrusted_cache_falls_back_to_acquisition(
    tmp_path, monkeypatch, defect
):
    pdf, sidecar = article(tmp_path)
    record = json.loads(sidecar.read_text("utf-8"))
    if defect == "bytes":
        pdf.write_bytes(b"changed")
    elif defect == "missing_pdf":
        pdf.unlink()
    elif defect == "missing_record":
        sidecar.unlink()
    else:
        if defect == "role":
            record["identity_validation"]["document_role"] = "SUPPLEMENT"
        if defect == "declared":
            record.update(
                schema="aletheia-nexus/local-document/v1", status="REGISTERED"
            )
        if defect == "schema":
            record["schema"] = "unknown"
        if defect == "doi":
            record["target"]["doi"] = "10.1000/another"
        sidecar.write_text(json.dumps(record), "utf-8")
    calls = []

    def fetch(*args, **kwargs):
        calls.append(True)
        return SimpleNamespace(
            doi=DOI,
            status=MaximizedAcquisitionStatus.EXHAUSTED,
            verified_path=None,
            browser_attempts=(),
        )

    monkeypatch.setattr(batch, "acquire_full_text_maximized", fetch)
    result = batch.acquire_full_text_batch_maximized([DOI], output_dir=tmp_path)
    assert calls == [True] and result.items[0].status == "EXHAUSTED"


def test_explicit_refresh_bypasses_both_library_and_existing_checkpoint(
    tmp_path, monkeypatch
):
    article(tmp_path)
    checkpoint = tmp_path / "run.json"
    monkeypatch.setattr(batch, "acquire_full_text_maximized", forbidden)
    batch.acquire_full_text_batch_maximized(
        [DOI], output_dir=tmp_path, checkpoint_path=checkpoint
    )
    calls = []
    monkeypatch.setattr(
        batch,
        "acquire_full_text_maximized",
        lambda *a, **kw: (
            calls.append(True)
            or SimpleNamespace(
                doi=DOI,
                status=MaximizedAcquisitionStatus.EXHAUSTED,
                verified_path=None,
                browser_attempts=(),
            )
        ),
    )
    result = batch.acquire_full_text_batch_maximized(
        [DOI], output_dir=tmp_path, checkpoint_path=checkpoint, refresh=True
    )
    assert calls == [True] and not result.items[0].reused


def test_cache_rechecks_files_after_its_metadata_index_was_built(tmp_path):
    pdf, _ = article(tmp_path)
    cache = VerifiedArticleCache(tmp_path)
    assert cache.find(DOI) is not None
    pdf.write_bytes(b"changed since the last lookup")
    assert cache.find(DOI) is None


def test_cached_request_can_add_mutable_tags_without_rewriting_source(
    tmp_path, monkeypatch
):
    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.library import scan_library

    _, source = article(tmp_path)
    before = source.read_bytes()
    monkeypatch.setattr(batch, "acquire_full_text_maximized", forbidden)
    result = batch.acquire_full_text_batch_maximized(
        [PaperRequest(doi=DOI, tags=("new-tag",))],
        output_dir=tmp_path,
    )
    assert result.items[0].reused
    assert scan_library(tmp_path)["items"][0]["tags"] == ["new-tag"]
    assert source.read_bytes() == before


def test_batch_cache_includes_newly_acquired_article_for_later_placements(
    tmp_path, monkeypatch
):
    from aletheia_nexus.core.paper_request import PaperRequest

    calls = []

    def fetch(*_, **__):
        calls.append(True)
        pdf, _ = article(tmp_path)
        return SimpleNamespace(
            doi=DOI,
            status=MaximizedAcquisitionStatus.VERIFIED,
            verified_path=pdf,
            browser_attempts=(),
            verified_result=None,
        )

    monkeypatch.setattr(batch, "acquire_full_text_maximized", fetch)
    result = batch.acquire_full_text_batch_maximized(
        [
            PaperRequest(doi=DOI, tags=("first",)),
            PaperRequest(doi=DOI, tags=("second",)),
        ],
        output_dir=tmp_path,
    )
    assert calls == [True] and result.items[1].reused
