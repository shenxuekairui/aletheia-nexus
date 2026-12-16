"""Local imports, parsing and read-only access to the original page."""

import hashlib
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.research import app as app

from aletheia_nexus.content.corpus import load_corpus
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.research_app import ResearchApplication, read_json


def test_declared_import_and_new_parser_version_are_corpus_visible(app, monkeypatch):
    service, original = app
    original_hash = sha256_file(original)
    imported = service.import_local_document(
        str(original), "Explicit local title", doi="10.1234/local-test"
    )
    document = imported["document"]
    assert imported["status"] == "REGISTERED"
    assert imported["source"]["identity_basis"] == "local_declared"
    assert imported["source"]["doi"] == "10.1234/local-test"
    assert imported["original_filename"] == original.name
    assert not acquisition_sidecar_path(original).exists()

    first = service.parse_document(document)
    old = Path(first["document"]["artifact"])
    before = {p: sha256_file(p) for p in (original, old, Path(document["sidecar"]))}
    import aletheia_nexus.content.parser as parser

    monkeypatch.setattr(parser, "PARSER_VERSION", "test-next-parser")
    second = service.parse_document(first["document"])
    new = Path(second["document"]["artifact"])
    assert new != old and new.name.endswith(".parsed.json")
    assert second["previous_artifact"] == str(old)
    assert second["parser"]["version"] == "test-next-parser"
    assert {p: sha256_file(p) for p in before} == before
    assert sha256_file(original) == original_hash
    assert second["network_access"] is False
    assert second["options"]["ocr"] is False
    corpus = load_corpus(service.workspace)
    assert len(corpus.documents) == 1
    assert corpus.documents[0].document["source"]["title"] == "Explicit local title"
    listed = service.list_documents(str(new.parent))["documents"][0]
    assert listed["status"] == "SOURCE_AVAILABLE"
    assert set(listed["parsed_artifacts"]) == {str(old), str(new)}


def test_prepare_reuses_legacy_name_even_when_parser_has_changed(app, monkeypatch):
    service, original = app
    first = service.prepare_documents([str(original)])["documents"][0]
    artifact = Path(first["artifact"])
    legacy = artifact.with_name("parsed-legacy.json")
    artifact.rename(legacy)
    old_hash = sha256_file(legacy)
    import aletheia_nexus.content.parser as parser
    import aletheia_nexus.research_app as module

    monkeypatch.setattr(parser, "PARSER_VERSION", "test-newer-version")
    monkeypatch.setattr(
        module, "parse_document", lambda *a, **k: pytest.fail("reparse")
    )
    reused = service.prepare_documents([str(original)])["documents"][0]
    assert reused["artifact"] == str(legacy)
    assert sha256_file(legacy) == old_hash
    assert service.search_documents([reused], "measured")["hits"]


def test_existing_supplement_identity_preserved_and_no_model_role_parameter(app):
    service, original = app
    main = register_local_pdf(
        original, output_dir=original.parent / "registered", title="Main"
    )
    supplement = original.parent / "support.pdf"
    write_pdf(
        supplement,
        [[(50, 700, 12, "Supplementary experimental context.")]],
        title="Support",
    )
    si = register_local_pdf(
        supplement,
        output_dir=original.parent / "registered-si",
        title="Support",
        role="SUPPLEMENT",
        parent_pdf=main,
    )
    before = {p: sha256_file(p) for p in (si, acquisition_sidecar_path(si))}
    with pytest.raises(ProcessingError, match="already_registered"):
        service.import_local_document(str(si), "Misdeclared main")
    with pytest.raises(TypeError):
        service.import_local_document(
            str(supplement), "SI", role="SUPPLEMENT", confirmed=True
        )
    prepared = service.prepare_documents([str(si)])["documents"][0]
    parsed = service.parse_document(prepared)
    source = validate_parser_input(
        parsed["document"]["pdf"], sidecar_path=parsed["document"]["sidecar"]
    )
    assert source.document_role == "SUPPLEMENT"
    assert source.parent["pdf_sha256"] == sha256_file(main)
    assert {p: sha256_file(p) for p in before} == before
    assert load_corpus(service.workspace).documents


def test_local_boundaries_precede_hash_copy_and_parse(app, tmp_path, monkeypatch):
    service, original = app
    import aletheia_nexus.research_app as module

    monkeypatch.setattr(
        module, "acquisition_sidecar_path", lambda _: tmp_path / "private.json"
    )
    monkeypatch.setattr(
        module, "sha256_file", lambda _: pytest.fail("hashed before path check")
    )
    for invoke in (
        lambda: service.import_local_document(str(original), "Title"),
        lambda: service.prepare_documents([str(original)]),
        lambda: service.parse_document({"id": "p", "pdf": str(original)}),
    ):
        with pytest.raises(ProcessingError, match="path_outside"):
            invoke()
    assert not (service.workspace / "materials").exists()


def test_parse_resource_status_and_prepare_bad_file_isolation(app):
    service, original = app
    two = original.parent / "two.pdf"
    write_pdf(
        two,
        [
            [(50, 700, 12, "First page, complete native experimental description.")],
            [(50, 700, 12, "Second page, further experimental description.")],
        ],
        title="Two pages",
    )
    imported = service.import_local_document(str(two), "Two pages")
    result = service.parse_document(imported["document"], max_pages=1)
    saved = read_json(Path(result["document"]["artifact"]))
    assert result["status"] == saved["status"] == "PARTIAL"
    assert result["warnings"] == saved["warnings"]
    bad = original.parent / "broken.pdf"
    bad.write_bytes(b"not a pdf")
    prepared = service.prepare_documents([str(original), str(bad)])
    assert len(prepared["documents"]) == len(prepared["failures"]) == 1
    assert Path(prepared["documents"][0]["artifact"]).name.endswith(".parsed.json")


def test_optional_ocr_failure_is_visible_and_preserves_native_parse(app, monkeypatch):
    service, original = app
    document = service.prepare_documents([str(original)])["documents"][0]
    old = Path(document["artifact"])
    old_hash = sha256_file(old)
    import aletheia_nexus.content.backends.tesseract as tesseract

    def unavailable(*args, **kwargs):
        raise RuntimeError("OCR executable is unavailable: tesseract")

    # Exercise the actual adaptive backend and parse pipeline without launching OCR.
    monkeypatch.setattr(tesseract, "_run", unavailable)
    result = service.parse_document(document, ocr=True)
    data = read_json(Path(result["document"]["artifact"]))
    assert result["status"] == "PARTIAL"
    assert any(w["code"] == "OPTIONAL_BACKEND_FAILED" for w in result["warnings"])
    assert "measured at 25 C" in " ".join(b["text"] for b in data["blocks"])
    assert result["options"]["ocr"] is True
    assert sha256_file(old) == old_hash


def test_original_text_layout_without_parse_key_or_renderer(tmp_path, monkeypatch):
    papers = tmp_path / "论文"
    papers.mkdir()
    pdf = papers / "条件.PDF"
    write_pdf(
        pdf,
        [
            [
                (50, 700, 12, "Object"),
                (230, 700, 12, "Condition"),
                (50, 680, 12, "Sample A"),
                (230, 680, 12, "12 ms"),
                (50, 660, 12, "Sample B"),
                (230, 660, 12, "7 ms"),
            ]
        ],
        title="Self-authored layout fixture",
    )
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("PATH", "")
    with closing(ResearchApplication([papers], tmp_path / "results")) as app:
        document = app.import_local_document(str(pdf), "Self-authored layout fixture")[
            "document"
        ]
        assert "artifact" not in document
        before = {p: sha256_file(p) for p in papers.rglob("*") if p.is_file()}
        full = app.read_original_page_text(document, 1)
        repeated = app.read_original_page_text(document, 1)
        assert full == repeated
        assert full["source"]["pdf_sha256"] == sha256_file(pdf)
        assert full["reading"] == "derived_native_layout_not_scientifically_verified"
        assert full["network_access"] is full["text_truncated"] is False
        assert full["has_native_text"]
        lines = full["text"].splitlines()
        a = next(line for line in lines if "Sample A" in line)
        b = next(line for line in lines if "Sample B" in line)
        assert "12 ms" in a and "7 ms" not in a
        assert "7 ms" in b and "12 ms" not in b
        assert full["text_sha256"] == hashlib.sha256(full["text"].encode()).hexdigest()
        clipped = app.read_original_page_text(document, 1, 8)
        assert clipped["text_truncated"] and clipped["text"] == full["text"][:8]
        assert clipped["artifact_id"] != full["artifact_id"]
        assert clipped["total_characters"] == len(full["text"])
        assert before == {p: sha256_file(p) for p in papers.rglob("*") if p.is_file()}
        assert not list(app.workspace.rglob("*.parsed.json"))
        for page in (0, 2, True):
            with pytest.raises(ProcessingError, match="page_out_of_bounds"):
                app.read_original_page_text(document, page)
        outside = tmp_path / "private.pdf"
        write_pdf(outside, [[(50, 700, 12, "Private text")]], title="Private")
        escaped = deepcopy(document)
        escaped["pdf"] = str(outside)
        with pytest.raises(ProcessingError, match="path_outside"):
            app.read_original_page_text(escaped, 1)


def test_blank_text_layer_is_not_scientific_absence(tmp_path):
    papers = tmp_path / "papers"
    papers.mkdir()
    pdf = papers / "blank.pdf"
    write_pdf(pdf, [[]], title="Blank fixture")
    with closing(ResearchApplication([papers], tmp_path / "results")) as app:
        document = app.import_local_document(str(pdf), "Blank fixture")["document"]
        result = app.read_original_page_text(document, 1)
        assert result["text"] == "" and not result["has_native_text"]
        assert result["text_truncated"] is False
        assert any(
            "does not establish scientific absence" in s for s in result["limitations"]
        )
