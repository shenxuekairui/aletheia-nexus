import html
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from aletheia_nexus.acquire.fulltext.models import (
    DocumentRole,
    IdentityStatus,
    IdentityValidationReport,
)
from aletheia_nexus.acquire.fulltext.validation import PdfInspection
from aletheia_nexus.core.identifiers.doi import extract_pdf_dois, normalize_doi

_SUPPLEMENT_TERMS = (
    "supporting information",
    "supplementary information",
    "supplemental information",
    "supplementary material",
    "supplemental material",
)
_AUXILIARY_TERMS = (
    "reporting summary",
    "peer review file",
    "transparent peer review",
    "peer review information",
    "source data",
    "editorial decision",
    "decision letter",
    "author checklist",
    "reviewer comments",
)
_AUXILIARY_TEXT_LEAD_TERMS = (
    "reporting summary",
    "peer review file",
    "transparent peer review",
    "peer review information",
    "editorial decision",
    "decision letter",
    "author checklist",
    "reviewer comments",
)
_SUPPLEMENT_FILENAME = re.compile(
    r"(?:^|[_.-])(si|supp|supplement|supplementary)(?:[_.-]|$)",
    re.IGNORECASE,
)
_NON_MAIN_TEXT_LEAD_CHARS = 400
_TITLE_TEXT_LEAD_TOKENS = 200
_TITLE_TEXT_WINDOW_THRESHOLD = 0.85
_TITLE_TEXT_MIN_TOKENS = 8
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_SI_SEQUENCE_MARKER = re.compile(
    r"\b(?:Table|Figure|Fig\.?|Scheme|Section)\s+(S(\d+))\b",
    re.IGNORECASE,
)
_SI_PREFIXED_LINE_RE = re.compile(
    r"(?i)^\s*(?:section\s+s\d+\b|s\d+\s*[.:]|si\b|supporting\b|supplementary\b|supplemental\b)"
)
_STANDALONE_SECTION_HEADING_RE = re.compile(
    r"(?i)^\s*(?:(?:\d+(?:\.\d+)?|[IVX]+)\.?\s+)?(?:abstract|introduction|摘\s*要|引\s*言)\s*[:：.]?\s*$"
)
_RUNIN_SECTION_HEADING_RE = re.compile(
    r"(?i)^\s*(?:(?:(?:\d+(?:\.\d+)?|[IVX]+)\.?\s+)?(?:introduction|引\s*言)|(?:abstract|摘\s*要))\s*[:：.—–-]\s+\S"
)
_NUMBERED_RUNIN_INTRO_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)?|[IVX]+)\.?\s+(?:Introduction|INTRODUCTION|引\s*言)\s+[A-Z\u4e00-\u9fff]"
)
_ALLCAPS_SECTION_HEADING_RE = re.compile(
    r"(?:^|\s)(?:ABSTRACT|INTRODUCTION)(?:\s*[:：.—–-]|\s+[A-Z])"
)
_CJK_COLON_SECTION_HEADING_RE = re.compile(r"(?:^|\s)(?:摘\s*要|引\s*言)\s*[:：]")
_WATERMARK_OR_STAMP_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:downloaded\s+(?:from|by|on)|digitized\s+by|scanned\s+by|"
    r"accessed\s+(?:on|from|via)|provided\s+by|brought\s+to\s+you\s+by|"
    r"courtesy\s+of|copy\s+made\s+by|for\s+personal\s+use\s+only|"
    r"all\s+rights\s+reserved|terms\s+(?:and|&)\s+conditions|"
    r"open\s+access\s+repository|institutional\s+repository|"
    r"electronic\s+copy\s+available\s+at|authenticated\s+download|"
    r"this\s+content\s+downloaded\s+from|watermark)\b|"
    r"(?:下载自|仅供个人|中国知网|版权所有|数字图书馆|扫描件)|"
    r"^\s*https?://\S+\s*$|"
    r"^\s*(?:page\s*)?\d+(?:\s*(?:/|of)\s*\d+)?\s*$"
    r")"
)
_COVER_PAGE_MARKERS = (
    "researchgate",
    "see discussions, stats, and author profiles for this publication",
    "archives-ouvertes.fr",
    "hal.science",
    "to cite this version",
    "ssrn.com",
    "electronic copy available at",
    "institutional repository",
    "downloaded from",
    "open access repository",
    "cover page",
    "deposited in",
)
_STRONG_COLLECTION_INDICATORS = (
    "entire issue",
    "论文集",
    "合订本",
    "期目录",
)
_PROCEEDINGS_INDICATORS = (
    "proceedings of",
    "conference proceedings",
)
_TOC_INDICATOR_RE = re.compile(
    r"\btable of contents\b(?!\s*(?:graphic|entry|image))",
    re.IGNORECASE,
)
_CORRECTION_HEADING = re.compile(
    r"^\s*(?:corrigendum|erratum|correction)\s+to\b",
    re.IGNORECASE | re.MULTILINE,
)
_ORIGINAL_ARTICLE_DOI_LABEL = re.compile(
    r"\bdoi\s+of\s+(?:the\s+)?original\s+article\s*:",
    re.IGNORECASE,
)


def _normalize_title(value: str) -> str:
    # Metadata providers may return either literal HTML or escaped markup.
    # Decode first, then remove only tag-shaped fragments so mathematical
    # comparisons containing angle brackets are not discarded wholesale.
    value = re.sub(r"</?[A-Za-z][^>]*>", "", html.unescape(value))
    value = unicodedata.normalize("NFKC", value).lower()
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def _compact_title(value: str) -> str:
    # Treat chemical subscript notation (CO_2 / CO₂ / CO 2) as typography.
    # Keep other underscores, which can be meaningful identifier characters.
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"(?<=[A-Za-z])_(?=\d)", "", value)
    return _normalize_title(value).replace(" ", "")


def _semantic_context(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).lower()
    value = re.sub(r"[_.-]+", " ", value)
    return " ".join(value.split())


def _contains_cjk(value: str) -> bool:
    return bool(_CJK_RE.search(value))


def _is_repository_cover_page(first_page_text: str) -> bool:
    if not first_page_text:
        return False
    lowered = " ".join(unicodedata.normalize("NFKC", first_page_text).lower().split())
    return any(marker in lowered for marker in _COVER_PAGE_MARKERS) or bool(
        re.search(r"\bhal-", lowered)
    )


def _match_title_on_page(
    expected_title: str,
    page_text: str,
    *,
    location_label: str,
) -> tuple[float, str, bool] | None:
    expected = _normalize_title(expected_title)
    if not expected or not page_text:
        return None
    normalized_page = _normalize_title(page_text)
    observed_tokens = normalized_page.split()[:_TITLE_TEXT_LEAD_TOKENS]
    text_lead = " ".join(observed_tokens)
    if expected in text_lead or expected in normalized_page:
        return 1.0, f"Expected title found on {location_label}", True

    compact_expected = _compact_title(expected_title)
    cjk_characters = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", compact_expected))
    specific_compact_title = len(compact_expected) >= 40 or (
        len(compact_expected) >= 12 and cjk_characters >= 8
    )
    if specific_compact_title and compact_expected in _compact_title(page_text):
        return 1.0, f"Expected title found on {location_label}", True

    expected_tokens = expected.split()
    if len(expected_tokens) >= _TITLE_TEXT_MIN_TOKENS:
        best = 0.0
        for length in range(
            max(1, len(expected_tokens) - 4),
            len(expected_tokens) + 7,
        ):
            for start in range(max(0, len(observed_tokens) - length + 1)):
                window = " ".join(observed_tokens[start : start + length])
                best = max(best, SequenceMatcher(None, expected, window).ratio())
        if best >= _TITLE_TEXT_WINDOW_THRESHOLD:
            return (
                best,
                f"Expected title closely matched {location_label} text lead (similarity={best:.3f})",
                True,
            )
    return None


def _title_score(
    expected_title: str, inspection: PdfInspection
) -> tuple[float, str | None, bool]:
    """Return conservative title evidence for identity fallback.

    Exact normalized title occurrence in inspected text is strong evidence. If
    that is absent, only the dedicated PDF metadata title is compared. General
    token overlap across whole pages is intentionally not used for verification
    because scientific vocabulary can recur outside the actual title.
    """

    expected = _normalize_title(expected_title)
    if not expected:
        return 0.0, None, False

    if inspection.page_texts:
        page1_text = inspection.page_texts[0] or inspection.first_page_text
        page1_match = _match_title_on_page(
            expected_title,
            page1_text,
            location_label="PDF first page",
        )
        if page1_match is not None:
            return page1_match

        if _is_repository_cover_page(page1_text) and len(inspection.page_texts) >= 2:
            page2_match = _match_title_on_page(
                expected_title,
                inspection.page_texts[1],
                location_label="PDF page 2 after repository cover page",
            )
            if page2_match is not None:
                return page2_match

        if inspection.metadata_title:
            metadata_title = _normalize_title(inspection.metadata_title)
            score = SequenceMatcher(None, expected, metadata_title).ratio()
            return score, f"PDF metadata title similarity={score:.3f}", False
        return 0.0, None, False

    text = _normalize_title(inspection.extracted_text)
    observed_tokens = text.split()[:_TITLE_TEXT_LEAD_TOKENS]
    text_lead = " ".join(observed_tokens)
    if expected in text_lead:
        return 1.0, "Expected title found in inspected PDF text", True

    # Some older publisher PDFs extract their first-page columns out of visual
    # order, putting the actual title hundreds of tokens after the body text.
    # An exact title on page one is still front-matter evidence; do not extend
    # this fallback to later pages, where a reference title could be mistaken
    # for the article's own title.
    if expected in _normalize_title(inspection.first_page_text):
        return 1.0, "Expected title found on PDF first page", True
    # Some ACS PDFs fuse every word of the heading during text extraction.
    # A long exact compact match on page one is still strong front-matter
    # evidence, unlike loose token overlap elsewhere in the document.
    compact_expected = _compact_title(expected_title)
    # CJK PDFs often insert a space between EACH ideograph. Eight or more CJK
    # characters in a title of at least twelve characters are sufficiently
    # specific for an exact compact first-page match; short generic headings
    # still cannot verify a document. No fuzzy matching is added here.
    cjk_characters = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", compact_expected))
    specific_compact_title = len(compact_expected) >= 40 or (
        len(compact_expected) >= 12 and cjk_characters >= 8
    )
    if specific_compact_title and compact_expected in _compact_title(
        inspection.first_page_text
    ):
        return 1.0, "Expected title found on PDF first page", True

    # PDF text extraction often separates chemical subscripts/superscripts and
    # inserts line-break tokens inside an otherwise exact article title. Search
    # only the beginning of the document (where the title belongs), using a
    # bounded near-length window. This avoids matching a cited paper title deep
    # in the references while recovering typography-heavy chemistry titles.
    expected_tokens = expected.split()
    if len(expected_tokens) >= _TITLE_TEXT_MIN_TOKENS:
        best = 0.0
        for length in range(
            max(1, len(expected_tokens) - 4),
            len(expected_tokens) + 7,
        ):
            for start in range(max(0, len(observed_tokens) - length + 1)):
                window = " ".join(observed_tokens[start : start + length])
                best = max(best, SequenceMatcher(None, expected, window).ratio())
        if best >= _TITLE_TEXT_WINDOW_THRESHOLD:
            return (
                best,
                f"Expected title closely matched PDF text lead (similarity={best:.3f})",
                True,
            )

    if inspection.metadata_title:
        metadata_title = _normalize_title(inspection.metadata_title)
        score = SequenceMatcher(None, expected, metadata_title).ratio()
        return score, f"PDF metadata title similarity={score:.3f}", False

    return 0.0, None, False


def _has_main_article_front_matter(text: str) -> bool:
    """Detect genuine main-article Abstract/Introduction section headings, not prose words."""
    if not text:
        return False
    normalized = unicodedata.normalize("NFKC", text)
    for raw_line in normalized.splitlines():
        line = raw_line.strip()
        if not line or _SI_PREFIXED_LINE_RE.match(line):
            continue
        if (
            _STANDALONE_SECTION_HEADING_RE.match(line)
            or _RUNIN_SECTION_HEADING_RE.match(line)
            or _NUMBERED_RUNIN_INTRO_RE.match(line)
            or _ALLCAPS_SECTION_HEADING_RE.search(line)
            or _CJK_COLON_SECTION_HEADING_RE.search(line)
        ):
            return True
    return False


def _extract_body_text(inspection: PdfInspection) -> str:
    """Exclude positioned margin headers/footers and archive/download watermark lines."""
    margin_lines: set[str] = set()
    for margin in inspection.page_margins:
        for block in (margin.header, margin.footer):
            for raw_line in block.splitlines():
                collapsed = " ".join(
                    unicodedata.normalize("NFKC", raw_line).split()
                ).casefold()
                if collapsed:
                    margin_lines.add(collapsed)

    source_blocks = (
        inspection.page_texts if inspection.page_texts else (inspection.extracted_text,)
    )
    body_lines: list[str] = []
    for block in source_blocks:
        for raw_line in block.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            collapsed = " ".join(
                unicodedata.normalize("NFKC", stripped).split()
            ).casefold()
            if collapsed in margin_lines:
                continue
            if (
                len(stripped) <= 200
                and _WATERMARK_OR_STAMP_LINE_RE.search(stripped)
                and not _has_main_article_front_matter(stripped)
                and not re.search(r"(?i)\bdoi\s*:\s*10\.", stripped)
            ):
                continue
            body_lines.append(stripped)
    return "\n".join(body_lines)


def _headerless_multipages_si_evidence(inspection: PdfInspection) -> str | None:
    if (inspection.report.page_count or 0) < 2:
        return None
    if inspection.page_texts:
        lead_pages = [p for p in inspection.page_texts[:3] if p and p.strip()]
    else:
        lead_pages = [
            p
            for p in dict.fromkeys(
                (inspection.first_page_text, inspection.extracted_text)
            )
            if p and p.strip()
        ]
    if not lead_pages:
        return None
    combined = "\n".join(lead_pages)
    if _has_main_article_front_matter(combined):
        return None
    pages_with_markers = 0
    has_s1_anchor = False
    distinct_labels: set[str] = set()
    for page_text in lead_pages:
        matches = list(_SI_SEQUENCE_MARKER.finditer(page_text))
        if matches:
            pages_with_markers += 1
        for match in matches:
            label = re.sub(r"\s+", " ", match.group(0).lower()).replace("fig.", "fig")
            distinct_labels.add(label)
            if match.group(2) == "1":
                has_s1_anchor = True
    if pages_with_markers >= 2 or (has_s1_anchor and len(distinct_labels) >= 2):
        return (
            "SUPPLEMENT_DETECTED: Headerless multi-page SI markers "
            "(Table/Figure/Fig./Scheme/Section S1+) without main-article abstract/introduction"
        )
    return None


def _non_main_evidence(
    source_url: str,
    inspection: PdfInspection,
    *,
    expected_title: str | None = None,
) -> str | None:
    basename = PurePosixPath(unquote(urlsplit(source_url).path)).name.lower()
    normalized_basename = _semantic_context(basename)
    if _SUPPLEMENT_FILENAME.search(basename) or any(
        term in normalized_basename for term in _SUPPLEMENT_TERMS
    ):
        return f"Supplement-like source filename: {basename}"
    if any(term in normalized_basename for term in _AUXILIARY_TERMS):
        return f"Auxiliary-document source filename: {basename}"

    metadata_title = _semantic_context(inspection.metadata_title or "")
    if any(term in metadata_title for term in _SUPPLEMENT_TERMS):
        return "Supplement marker found in PDF metadata title"
    if any(term in metadata_title for term in _AUXILIARY_TERMS):
        return "Auxiliary-document marker found in PDF metadata title"

    text_lead = _semantic_context(inspection.extracted_text[:_NON_MAIN_TEXT_LEAD_CHARS])
    if any(term in text_lead for term in _SUPPLEMENT_TERMS):
        # Some publisher article PDFs render navigation labels such as
        # "Supporting Information" in the first-page header. Do not let that
        # one label override complete main-article front matter: the expected
        # title plus an Abstract section. Filename and metadata supplement
        # signals above remain authoritative.
        article_lead = _semantic_context(inspection.extracted_text[:2_000])
        expected = _normalize_title(expected_title or "")
        compact_expected = _compact_title(expected_title or "")
        lead_title = _normalize_title(inspection.extracted_text[:2_000])
        main_article_front_matter = bool(
            expected
            and (
                expected in lead_title
                or (
                    len(compact_expected) >= 40
                    and compact_expected in lead_title.replace(" ", "")
                )
            )
            and re.search(r"\babstract\b", article_lead)
        )
        if not main_article_front_matter:
            return "Supplement marker found at the beginning of the PDF"
    if any(term in text_lead for term in _AUXILIARY_TEXT_LEAD_TERMS):
        return "Auxiliary-document marker found at the beginning of the PDF"

    return _headerless_multipages_si_evidence(inspection)


def _correction_to_target_evidence(
    target_doi: str, inspection: PdfInspection
) -> str | None:
    """Reject a corrigendum that cites the requested original article DOI."""

    heading = inspection.metadata_title or ""
    if not _CORRECTION_HEADING.search(heading):
        heading = inspection.first_page_text[:400]
        if not _CORRECTION_HEADING.search(heading):
            return None

    for match in _ORIGINAL_ARTICLE_DOI_LABEL.finditer(inspection.first_page_text):
        labeled_dois = extract_pdf_dois(
            inspection.first_page_text[match.end() : match.end() + 200]
        )
        if labeled_dois and target_doi == labeled_dois[0]:
            return "PDF is a correction to the requested original article"
    return None


def declared_pdf_dois(first_page_text: str) -> tuple[str, ...]:
    """Only labelled front-matter DOIs, never identifiers in references."""
    front_matter = re.split(
        r"(?im)^\s*(?:references\b|参考文献)",
        unicodedata.normalize("NFKC", first_page_text),
        maxsplit=1,
    )[0]
    values = set()
    for label in re.finditer(
        # Publisher links such as /lookup/suppl/doi:10.../-/DCSupplemental
        # contain a URL path component, not an article DOI declaration. Do not
        # strip arbitrary suffixes from legitimate DOIs to accommodate them.
        r"(?im)(?:(?<![\w/])doi\s*:\s*|^\s*doi\s+(?=10\s*\.))",
        front_matter,
    ):
        dois = extract_pdf_dois(front_matter[label.end() : label.end() + 200])
        if dois:
            values.add(dois[0])
    return tuple(sorted(values))


def validate_paper_identity(
    *,
    target_doi: str,
    source_url: str,
    inspection: PdfInspection,
    expected_title: str | None = None,
    allow_missing_doi: bool = False,
) -> IdentityValidationReport:
    """Conservatively validate scholarly identity and document role."""

    normalized_doi = (
        normalize_doi(target_doi) if target_doi or not allow_missing_doi else ""
    )
    evidence: list[str] = []
    extracted_dois = tuple(extract_pdf_dois(inspection.extracted_text))
    doi_match = normalized_doi in extracted_dois
    first_page_doi_match = normalized_doi in extract_pdf_dois(
        inspection.first_page_text
    )
    declared_dois = declared_pdf_dois(inspection.first_page_text)
    locked_encrypted = (
        inspection.report.encrypted and inspection.report.page_count is None
    )

    if doi_match:
        evidence.append("Target DOI found in inspected PDF text")

    title_similarity: float | None = None
    title_match = False
    title_from_text = False
    if expected_title is not None:
        if not isinstance(expected_title, str):
            raise TypeError("expected_title must be a string or None")
        if expected_title.strip():
            title_similarity, title_evidence, title_from_text = _title_score(
                expected_title,
                inspection,
            )
            title_threshold = _TITLE_TEXT_WINDOW_THRESHOLD if title_from_text else 0.92
            title_match = title_similarity >= title_threshold and not locked_encrypted
            if title_evidence:
                evidence.append(title_evidence)

    non_main_evidence = _non_main_evidence(
        source_url,
        inspection,
        expected_title=expected_title,
    )
    if non_main_evidence:
        evidence.append(non_main_evidence)
    correction_evidence = _correction_to_target_evidence(normalized_doi, inspection)
    if correction_evidence:
        evidence.append(correction_evidence)

    if locked_encrypted:
        identity_status = IdentityStatus.UNKNOWN
        evidence.append(
            "Encrypted PDF could not be opened; metadata alone is insufficient "
            "for scholarly identity verification"
        )
    elif normalized_doi and declared_dois and normalized_doi not in declared_dois:
        identity_status = IdentityStatus.MISMATCH
        evidence.append("Explicit article DOI on PDF first page conflicts with target")
    elif len(declared_dois) > 1:
        identity_status = IdentityStatus.UNKNOWN
        evidence.append("Multiple declared article DOIs require review")
    elif first_page_doi_match or title_match:
        identity_status = IdentityStatus.MATCH
    else:
        identity_status = IdentityStatus.UNKNOWN
        if doi_match:
            evidence.append(
                "Target DOI appears outside PDF first page without matching title"
            )
        if (
            extracted_dois
            and expected_title
            and inspection.metadata_title
            and title_similarity is not None
            and title_similarity < 0.25
        ):
            identity_status = IdentityStatus.MISMATCH
            evidence.append(
                "Different DOI evidence plus strongly conflicting PDF metadata title"
            )

    if correction_evidence:
        identity_status = IdentityStatus.MISMATCH

    verification_reasons: list[str] = []
    if (
        not locked_encrypted
        and not non_main_evidence
        and identity_status != IdentityStatus.MISMATCH
    ):
        compact_text = "".join(inspection.extracted_text.split())
        compact_body = "".join(_extract_body_text(inspection).split())
        no_verifiable_body_text = bool(
            inspection.report.valid_pdf
            and (inspection.report.page_count or 0) >= 1
            and not first_page_doi_match
            and not title_from_text
            and len(compact_body) < 80
        )
        is_image_only_no_text = bool(no_verifiable_body_text and inspection.has_images)
        is_incomplete_image_scan_no_text = bool(
            no_verifiable_body_text
            and not inspection.has_images
            and inspection.image_scan_incomplete
        )
        is_multipage_no_text = bool(
            inspection.report.valid_pdf
            and (inspection.report.page_count or 0) >= 2
            and len(compact_text) < 20
        )
        if is_image_only_no_text or (
            identity_status == IdentityStatus.UNKNOWN and is_multipage_no_text
        ):
            verification_reasons.append("scanned_no_text_layer")
            if is_image_only_no_text and identity_status == IdentityStatus.MATCH:
                identity_status = IdentityStatus.UNKNOWN
                evidence.append(
                    "Image-only or watermark-only scanned PDF without body text layer "
                    "requires human verification; metadata title alone cannot verify identity"
                )
        elif is_incomplete_image_scan_no_text:
            verification_reasons.append("image_scan_incomplete")
            if identity_status == IdentityStatus.MATCH:
                identity_status = IdentityStatus.UNKNOWN
                evidence.append(
                    "PDF image inspection hit XObject traversal limit without verifiable "
                    "body text; metadata title alone cannot verify identity"
                )

        if expected_title and expected_title.strip() and not doi_match:
            prose_text = re.sub(
                r"https?://\S+", " ", inspection.extracted_text, flags=re.IGNORECASE
            )
            prose_text = re.sub(r"\b10\s*\.\s*\d{4,9}\s*/\S+", " ", prose_text)
            title_is_cjk = _contains_cjk(expected_title)
            prose_is_cjk = _contains_cjk(prose_text)
            if title_is_cjk != prose_is_cjk:
                opposite_count = (
                    len(re.findall(r"[A-Za-z]", prose_text))
                    if title_is_cjk
                    else len(_CJK_RE.findall(prose_text))
                )
                if opposite_count >= 20 and (
                    identity_status == IdentityStatus.UNKNOWN
                    or (not first_page_doi_match and not title_from_text)
                ):
                    verification_reasons.append("cross_language_title")
                    if identity_status == IdentityStatus.MATCH:
                        identity_status = IdentityStatus.UNKNOWN
                        evidence.append(
                            "Cross-language body text without matching text title "
                            "or DOI requires human verification"
                        )

        front_text = (
            inspection.first_page_text
            or (inspection.page_texts[0] if inspection.page_texts else "")
            or inspection.extracted_text[:4000]
        )
        front_lower = " ".join(
            unicodedata.normalize("NFKC", front_text).lower().split()
        )
        has_strong_collection = any(
            term in front_lower for term in _STRONG_COLLECTION_INDICATORS
        ) or bool(_TOC_INDICATOR_RE.search(front_lower))
        has_proceedings_heading = any(
            term in front_lower for term in _PROCEEDINGS_INDICATORS
        )
        has_multi_doi_collection = len(declared_dois) >= 3 or (
            len(declared_dois) > 1 and (inspection.report.page_count or 0) >= 3
        )
        if (
            has_strong_collection
            or has_multi_doi_collection
            or (
                has_proceedings_heading
                and (
                    identity_status == IdentityStatus.UNKNOWN
                    or (
                        not first_page_doi_match
                        and not _has_main_article_front_matter(front_text)
                    )
                )
            )
        ):
            verification_reasons.append("collection_or_proceedings")
            if identity_status == IdentityStatus.MATCH:
                identity_status = IdentityStatus.UNKNOWN
                evidence.append(
                    "Table of contents or proceedings compilation requires human verification"
                )

    if non_main_evidence:
        # DocumentRole.SUPPLEMENT is the existing v0.5 umbrella for a valid
        # scholarly PDF that is clearly not the main article. This includes
        # supplementary information and auxiliary files such as reporting
        # summaries, peer-review files and source-data documents.
        document_role = DocumentRole.SUPPLEMENT
    elif identity_status == IdentityStatus.MATCH:
        document_role = DocumentRole.ARTICLE
    else:
        document_role = DocumentRole.UNKNOWN

    return IdentityValidationReport(
        status=identity_status,
        document_role=document_role,
        doi_match=doi_match,
        title_similarity=title_similarity,
        evidence=tuple(evidence),
        declared_dois=tuple(sorted(declared_dois)),
        verification_reasons=tuple(verification_reasons),
    )
