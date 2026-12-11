"""Tests for 43-code parse warning classification, schema consistency, and v2/v3 compatibility."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

from aletheia_nexus.content.backends import AdaptiveOcrBackend
from aletheia_nexus.content.backends.adaptive import AdaptiveOcrConfig
from aletheia_nexus.content.models import LayoutLine, PageLayout, PageObject
from aletheia_nexus.content.parser import (
    PARSER_VERSION,
    ParserConfig,
    compute_execution_fingerprint,
)
from aletheia_nexus.content.schema import (
    INCOMPLETE_WARNING_CODES,
    KNOWN_WARNING_CODES,
    PROCESS_WARNING_CODES,
    REVIEW_WARNING_CODES,
    SCOPED_WARNING_CODES,
    classify_parse_warning,
    compute_parsed_artifact_id,
    validate_parsed_document,
)
from aletheia_nexus.content.service import parse_document

ROOT = Path(__file__).resolve().parents[2]
CONTENT_DIR = ROOT / "src" / "aletheia_nexus" / "content"
FIXTURES = ROOT / "benchmarks" / "v07_fixtures"
SCHEMA_V08_DIR = ROOT / "tests" / "fixtures" / "schemas_v08"


def test_every_content_warning_code_is_explicitly_classified():
    pat = re.compile(r'["\']code["\']\s*:\s*["\']([A-Z0-9_]+)["\']')
    emitted: set[str] = set()
    for path in sorted(CONTENT_DIR.rglob("*.py")):
        emitted.update(pat.findall(path.read_text(encoding="utf-8")))
    assert len(KNOWN_WARNING_CODES) == 43
    assert emitted == KNOWN_WARNING_CODES
    assert not (INCOMPLETE_WARNING_CODES & REVIEW_WARNING_CODES)
    assert not (INCOMPLETE_WARNING_CODES & PROCESS_WARNING_CODES)
    assert not (REVIEW_WARNING_CODES & PROCESS_WARNING_CODES)
    assert not (
        SCOPED_WARNING_CODES
        & (INCOMPLETE_WARNING_CODES | REVIEW_WARNING_CODES | PROCESS_WARNING_CODES)
    )


def test_classify_parse_warning_handles_scoped_and_unknown_codes():
    for code in INCOMPLETE_WARNING_CODES:
        assert classify_parse_warning({"code": code, "detail": "x"}) == "incomplete"
    for code in REVIEW_WARNING_CODES:
        assert classify_parse_warning({"code": code, "detail": "x"}) == "review"
    for code in PROCESS_WARNING_CODES:
        assert classify_parse_warning({"code": code, "detail": "x"}) == "process"
    for code in SCOPED_WARNING_CODES:
        assert (
            classify_parse_warning({"code": code, "detail": "x", "scope": "local"})
            == "review"
        )
        assert (
            classify_parse_warning({"code": code, "detail": "x", "scope": "page"})
            == "incomplete"
        )
        assert classify_parse_warning({"code": code, "detail": "x"}) == "incomplete"
    # Unknown code fails closed as incomplete
    assert (
        classify_parse_warning({"code": "UNKNOWN_FUTURE_WARNING", "detail": "x"})
        == "incomplete"
    )


class _StaticBackend:
    name = "static-test"
    version = "1"

    def __init__(
        self, warnings: tuple[dict[str, object], ...], *, include_lines: bool = True
    ):
        self._warnings = warnings
        self._include_lines = include_lines

    def extract_page(self, page, page_number):
        del page
        lines = (
            (
                LayoutLine(
                    "Complete native experimental paragraph with sufficient characters for verification.",
                    54,
                    700,
                    500,
                    714,
                    12,
                ),
            )
            if self._include_lines
            else ()
        )
        return PageLayout(
            page=page_number,
            width=612,
            height=792,
            lines=lines,
            warnings=self._warnings if page_number == 1 else (),
        )


def test_process_review_and_incomplete_warning_combinations(tmp_path):
    pdf = FIXTURES / "native_article.pdf"

    # Process-only warnings -> PARSED, manual_review_required=False
    proc = parse_document(
        pdf,
        "10.5555/an.v07.native",
        output_path=tmp_path / "proc.parsed.json",
        backend=_StaticBackend(
            ({"code": "MARGIN_TEXT_OMITTED", "detail": "header", "page": 1},)
        ),
    )
    assert proc.status == "PARSED"
    assert proc.document["quality"]["manual_review_required"] is False

    # Review-only warnings -> PARSED, manual_review_required=True
    rev = parse_document(
        pdf,
        "10.5555/an.v07.native",
        output_path=tmp_path / "rev.parsed.json",
        backend=_StaticBackend(
            (
                {"code": "VECTOR_TEXT_UNVERIFIED", "detail": "vector", "page": 1},
                {
                    "code": "OCR_RECOMMENDED",
                    "detail": "local figure",
                    "page": 1,
                    "scope": "local",
                },
            )
        ),
    )
    assert rev.status == "PARSED"
    assert rev.document["quality"]["manual_review_required"] is True

    # Incomplete or unknown warning -> PARTIAL, manual_review_required=True
    for idx, warning in enumerate(
        (
            {
                "code": "OCR_RECOMMENDED",
                "detail": "page sparse",
                "page": 1,
                "scope": "page",
            },
            {"code": "OPTIONAL_BACKEND_FAILED", "detail": "unscoped", "page": 1},
            {"code": "UNKNOWN_FUTURE_CODE", "detail": "unknown", "page": 1},
        )
    ):
        inc = parse_document(
            pdf,
            "10.5555/an.v07.native",
            output_path=tmp_path / f"inc-{idx}.parsed.json",
            backend=_StaticBackend((warning,)),
        )
        assert inc.status == "PARTIAL"
        assert inc.document["quality"]["manual_review_required"] is True


def test_page_without_text_records_structured_page_and_adaptive_emits_scope(tmp_path):
    sparse = parse_document(
        FIXTURES / "sparse_scan.pdf",
        "10.5555/an.v07.sparse",
        output_path=tmp_path / "sparse.parsed.json",
    )
    pwt = [w for w in sparse.document["warnings"] if w["code"] == "PAGE_WITHOUT_TEXT"]
    assert pwt and all(w.get("page") == 1 for w in pwt)

    # Adaptive backend: rich native prose + unanchored image -> local scope
    rich_native = PageLayout(
        page=1,
        width=600,
        height=800,
        lines=(
            LayoutLine(
                "A sufficiently long native prose paragraph describing reaction conditions at 25 C for 2 h with detailed spectroscopic measurements.",
                20,
                700,
                550,
                720,
                12,
            ),
        ),
        objects=(PageObject("image", "Im1", bbox=(0.1, 0.1, 0.4, 0.3)),),
    )

    class _RichNative:
        name, version = "native", "1"

        def extract_page(self, page, page_number):
            return rich_native

    local_rec = AdaptiveOcrBackend(
        native_backend=_RichNative(),
        ocr_backends=(),
        config=AdaptiveOcrConfig(min_native_characters=80),
    ).extract_page(object(), 1)
    ocr_rec = next(w for w in local_rec.warnings if w["code"] == "OCR_RECOMMENDED")
    assert ocr_rec["page"] == 1
    assert ocr_rec["scope"] == "local"
    assert classify_parse_warning(ocr_rec) == "review"

    class _FailingRegionOcr:
        name, version = "broken-region", "1"

        def extract_regions(self, page, page_number, regions, *, native_layout=None):
            raise RuntimeError("local ocr unavailable")

        def extract_page(self, page, page_number):
            raise RuntimeError("page ocr unavailable")

    local_fail = AdaptiveOcrBackend(
        native_backend=_RichNative(),
        ocr_backends=(_FailingRegionOcr(),),
        config=AdaptiveOcrConfig(min_native_characters=80),
    ).extract_page(object(), 1)
    opt_fail = next(
        w for w in local_fail.warnings if w["code"] == "OPTIONAL_BACKEND_FAILED"
    )
    assert opt_fail["page"] == 1
    assert opt_fail["scope"] == "local"
    assert classify_parse_warning(opt_fail) == "review"

    # Sparse native text -> page scope -> incomplete
    sparse_native = PageLayout(
        page=1,
        width=600,
        height=800,
        lines=(LayoutLine("Short title", 20, 700, 150, 720, 12),),
    )

    class _SparseNative:
        name, version = "native", "1"

        def extract_page(self, page, page_number):
            return sparse_native

    page_fail = AdaptiveOcrBackend(
        native_backend=_SparseNative(),
        ocr_backends=(_FailingRegionOcr(),),
        config=AdaptiveOcrConfig(min_native_characters=80),
    ).extract_page(object(), 1)
    page_opt = next(
        w for w in page_fail.warnings if w["code"] == "OPTIONAL_BACKEND_FAILED"
    )
    assert page_opt["page"] == 1
    assert page_opt["scope"] == "page"
    assert classify_parse_warning(page_opt) == "incomplete"


def test_schema_validation_enforces_parsed_invariants_and_preserves_v2_v3_hashes(
    tmp_path,
):
    res = parse_document(
        FIXTURES / "native_article.pdf",
        "10.5555/an.v07.native",
        output_path=tmp_path / "base.parsed.json",
    )
    assert res.document["parser"]["version"] == PARSER_VERSION == "3.10.25"
    assert res.document["parser"][
        "execution_fingerprint"
    ] == compute_execution_fingerprint(ParserConfig())

    # Promoting an unknown/incomplete warning to PARSED must fail schema validation
    bad = copy.deepcopy(res.document)
    bad["warnings"] = [{"code": "UNKNOWN_CUSTOM_CODE", "detail": "unregistered"}]
    bad["status"] = "PARSED"
    bad["artifact_id"] = compute_parsed_artifact_id(bad)
    with pytest.raises(ValueError, match="PARSED status conflicts"):
        validate_parsed_document(bad)

    # Invalid warning scope rejected
    bad_scope = copy.deepcopy(res.document)
    bad_scope["warnings"] = [
        {"code": "OCR_RECOMMENDED", "detail": "x", "scope": "global"}
    ]
    bad_scope["status"] = "PARTIAL"
    bad_scope["artifact_id"] = compute_parsed_artifact_id(bad_scope)
    with pytest.raises(ValueError, match="scope"):
        validate_parsed_document(bad_scope)

    # Historical v2 and v3 fixtures remain byte-identical and valid
    for name in ("parsed_document_v2.json", "parsed_document_v3.json"):
        path = SCHEMA_V08_DIR / name
        before_bytes = path.read_bytes()
        before_hash = hashlib.sha256(before_bytes).hexdigest()
        doc = json.loads(before_bytes.decode("utf-8"))
        validate_parsed_document(doc)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hash


def test_local_ocr_backend_failed_and_extract_page_fallback_stay_review_not_partial(
    tmp_path,
):
    pdf = FIXTURES / "native_article.pdf"
    rich_native = PageLayout(
        page=1,
        width=612,
        height=792,
        lines=(
            LayoutLine(
                "A sufficiently long native prose paragraph describing reaction conditions at 25 C for 2 h with detailed spectroscopic measurements.",
                20,
                700,
                550,
                720,
                12,
            ),
        ),
        objects=(PageObject("image", "Im1", bbox=(0.1, 0.1, 0.4, 0.3)),),
    )

    class _RichNative:
        name, version = "native", "1"

        def extract_page(self, page, page_number):
            return replace_page(rich_native, page_number)

    def replace_page(layout: PageLayout, page_number: int) -> PageLayout:
        from dataclasses import replace

        return replace(layout, page=page_number)

    # Case A: Local extract_regions returns unscoped OCR_BACKEND_FAILED (e.g. local vector OCR)
    class _LocalWarnOcr:
        name, version = "local-warn-ocr", "1"

        def extract_regions(self, page, page_number, regions, *, native_layout=None):
            return PageLayout(
                page=page_number,
                width=612,
                height=792,
                lines=(),
                warnings=(
                    {
                        "code": "OCR_BACKEND_FAILED",
                        "page": page_number,
                        "detail": "Local vector OCR failed; native remains available",
                    },
                ),
            )

        def extract_page(self, page, page_number):
            raise AssertionError("should call extract_regions")

    adaptive_local_warn = AdaptiveOcrBackend(
        native_backend=_RichNative(),
        ocr_backends=(_LocalWarnOcr(),),
        config=AdaptiveOcrConfig(min_native_characters=80),
    )
    res_a = parse_document(
        pdf,
        "10.5555/an.v07.native",
        output_path=tmp_path / "local-ocr-warn.parsed.json",
        backend=adaptive_local_warn,
    )
    ocr_fails = [
        w for w in res_a.document["warnings"] if w["code"] == "OCR_BACKEND_FAILED"
    ]
    assert ocr_fails and all(w.get("scope") == "local" for w in ocr_fails)
    assert res_a.status == "PARSED"
    assert res_a.document["quality"]["manual_review_required"] is True

    # Case B: Backend WITHOUT extract_regions() fails during extract_page() on a rich-native
    # page whose trigger was local-only -> scope="local" -> PARSED + manual_review_required
    class _NoRegionsBrokenOcr:
        name, version = "no-regions-broken", "1"

        def extract_page(self, page, page_number):
            raise RuntimeError("local fallback ocr failed")

    adaptive_no_regions = AdaptiveOcrBackend(
        native_backend=_RichNative(),
        ocr_backends=(_NoRegionsBrokenOcr(),),
        config=AdaptiveOcrConfig(min_native_characters=80),
    )
    res_b = parse_document(
        pdf,
        "10.5555/an.v07.native",
        output_path=tmp_path / "no-regions-local.parsed.json",
        backend=adaptive_no_regions,
    )
    opt_fails = [
        w for w in res_b.document["warnings"] if w["code"] == "OPTIONAL_BACKEND_FAILED"
    ]
    assert opt_fails and all(w.get("scope") == "local" for w in opt_fails)
    assert res_b.status == "PARSED"
    assert res_b.document["quality"]["manual_review_required"] is True

    # Case C: Sparse page failing in extract_page() still gets scope="page" -> PARTIAL
    sparse_native = PageLayout(
        page=1,
        width=612,
        height=792,
        lines=(LayoutLine("Short", 20, 700, 120, 720, 12),),
    )

    class _SparseNative:
        name, version = "native", "1"

        def extract_page(self, page, page_number):
            return replace_page(sparse_native, page_number)

    res_c = parse_document(
        pdf,
        "10.5555/an.v07.native",
        output_path=tmp_path / "sparse-page-fail.parsed.json",
        backend=AdaptiveOcrBackend(
            native_backend=_SparseNative(),
            ocr_backends=(_NoRegionsBrokenOcr(),),
            config=AdaptiveOcrConfig(min_native_characters=80),
        ),
    )
    assert res_c.status == "PARTIAL"
    assert any(
        w["code"] == "OPTIONAL_BACKEND_FAILED" and w.get("scope") == "page"
        for w in res_c.document["warnings"]
    )
