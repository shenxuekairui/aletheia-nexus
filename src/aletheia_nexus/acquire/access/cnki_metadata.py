"""Observed citation fields and stable CNKI identifiers, without opaque tokens."""

import re
from collections.abc import Iterable
from urllib.parse import parse_qs, urlsplit

from aletheia_nexus.core.identifiers.doi import extract_dois
from aletheia_nexus.core.paper_request import (
    PaperRequest,
    bibliographic_fields_match,
    compact_bibliography,
)

_AUTHOR_LABEL_RE = re.compile(r"^\s*(?:第一作者|通讯作者|作者)\s*[：:]\s*")
_AUTHOR_SPLIT_RE = re.compile(
    r"[;；、]+|(?<=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\d])\s*[,，]\s*|\s*[,，]\s*(?=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])"
)


def parse_cnki_authors(raw_values: Iterable[str]) -> tuple[str, ...]:
    """Parse CNKI author strings, stripping labels, affiliations, and footnotes."""
    parsed: list[str] = []
    for raw in raw_values:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        text = _AUTHOR_LABEL_RE.sub("", text)
        for _ in range(10):
            updated = re.sub(r"[（(][^()（）]*[）)]", " ", text)
            if updated == text:
                break
            text = updated
        text = re.sub(r"\[[^\]]*\]", " ", text)
        for piece in _AUTHOR_SPLIT_RE.split(text):
            cleaned = re.sub(r"^[\s,*＊†‡#;；、，]+", "", piece)
            cleaned = re.sub(r"[\d\s,*＊†‡#\[\];；、，]+$", "", cleaned)
            if cleaned:
                parsed.append(cleaned)
    return tuple(dict.fromkeys(parsed))


def cnki_record_id(url: str) -> str | None:
    parts = urlsplit(url)
    if not (
        parts.hostname == "cnki.net" or (parts.hostname or "").endswith(".cnki.net")
    ):
        return None
    query = {key.casefold(): values for key, values in parse_qs(parts.query).items()}
    database = (query.get("dbcode") or [""])[0]
    filename = (query.get("filename") or [""])[0]
    if re.fullmatch(r"[A-Za-z0-9_]+", database) and re.fullmatch(
        r"[A-Za-z0-9_.-]+", filename
    ):
        return f"cnki:{database}:{filename}".casefold()
    return None


def detail_dois(page) -> tuple[str, ...]:
    """Only citation fields or a DOI-labelled article metadata row, not references."""
    found = []
    for selector in (
        "meta[name='citation_doi']",
        "meta[name='dc.Identifier' i]",
        "meta[name='DC.Identifier.DOI' i]",
    ):
        nodes = page.locator(selector)
        for index in range(min(nodes.count(), 10)):
            found.extend(extract_dois(nodes.nth(index).get_attribute("content") or ""))
    nodes = page.locator(".row li")
    for index in range(min(nodes.count(), 40)):
        text = nodes.nth(index).inner_text().strip()
        if re.match(r"^DOI\s*[：:]", text, re.I):
            found.extend(extract_dois(text))
    return tuple(dict.fromkeys(found))


def detail_bibliography(page, *, fallback_title: str) -> PaperRequest:
    def values(selectors):
        found = []
        for selector in selectors:
            nodes = page.locator(selector)
            for index in range(min(nodes.count(), 30)):
                node = nodes.nth(index)
                value = node.get_attribute("content") or node.inner_text()
                if value and value.strip():
                    found.append(value.strip())
            if found:
                break
        return tuple(dict.fromkeys(found))

    def first(*selectors):
        found = values(selectors)
        return found[0] if found else None

    title = (
        first(
            "meta[name='citation_title']", "meta[name='dc.Title' i]", ".wx-tit h1", "h1"
        )
        or fallback_title
    )
    raw_authors = values(
        (
            "meta[name='citation_author']",
            "meta[name='dc.Creator' i]",
            "#authorpart span",
            ".author:first-of-type span a",
        )
    )
    authors = parse_cnki_authors(raw_authors)
    doi_values = detail_dois(page)
    date = (
        first(
            "meta[name='citation_publication_date']",
            "meta[name='citation_date']",
            "meta[name='dc.Date' i]",
        )
        or ""
    )
    year = re.search(r"\b(?:19|20)\d{2}\b", date)
    first_page = first("meta[name='citation_firstpage']")
    last_page = first("meta[name='citation_lastpage']")
    record = cnki_record_id(page.url)
    if not record:
        database, filename = (
            page.locator("#paramdbcode"),
            page.locator("#param-filename"),
        )
        if database.count() and filename.count():
            db, file = (
                database.first.get_attribute("value"),
                filename.first.get_attribute("value"),
            )
            if (
                db
                and file
                and re.fullmatch(r"[A-Za-z0-9_]+", db)
                and re.fullmatch(r"[A-Za-z0-9_.-]+", file)
            ):
                record = f"cnki:{db}:{file}".casefold()
    if not record:
        for selector in ("meta[name='citation_abstract_html_url']", "a#pdfDown"):
            nodes = page.locator(selector)
            if nodes.count():
                node = nodes.first
                record = cnki_record_id(
                    node.get_attribute("content") or node.get_attribute("href") or ""
                )
                if record:
                    break
    journal = first("meta[name='citation_journal_title']", "meta[name='dc.Source' i]")
    publication_type: str | None = None
    if record and record.startswith(("cnki:cmfd:", "cnki:cdfd:")):
        publication_type = "thesis"
    dissertation_name = first(
        "meta[name='citation_dissertation_institution' i]",
        "meta[name='citation_dissertation_name' i]",
    )
    if dissertation_name:
        publication_type = "thesis"
    thesis_rows = page.locator(".row li")
    for index in range(min(thesis_rows.count(), 40)):
        row_text = thesis_rows.nth(index).inner_text().strip()
        if not row_text:
            continue
        inst_match = re.match(r"^学位授予单位\s*[：:]\s*(.+)$", row_text)
        if inst_match:
            journal = journal or inst_match.group(1).strip()
            publication_type = "thesis"
        elif any(marker in row_text for marker in ("学位授予单位", "学位类型", "导师")):
            publication_type = "thesis"
    if publication_type == "thesis" and not journal and dissertation_name:
        journal = dissertation_name
    volume, issue = (
        first("meta[name='citation_volume']"),
        first("meta[name='citation_issue']"),
    )
    pages = first_page + "-" + last_page if first_page and last_page else first_page
    # Current kcms2 exposes publication data in its header, not citation metas.
    header = first(".top-tip") or ""
    publication = re.match(
        r"^(.+?)\s*[.。]\s*((?:19|20)\d{2})\s*[,，]?\s*(\d+)?\s*[（(]\s*(\d+)\s*[）)]\s*[:：]?\s*([\d]+(?:\s*[-–—]\s*[\d]+)?)?",
        header,
    )
    if publication:
        journal = journal or publication[1].strip()
        year = year or re.search(r"\d{4}", publication[2])
        volume, issue = volume or publication[3], issue or publication[4]
        pages = pages or publication[5]
    return PaperRequest(
        doi=doi_values[0] if len(doi_values) == 1 else None,
        title=title,
        authors=authors,
        journal=journal,
        year=int(year[0]) if year else None,
        volume=volume,
        issue=issue,
        pages=pages,
        cnki_id=record,
        publication_type=publication_type,
    )


def conflicting_fields(target: PaperRequest, observed: PaperRequest) -> tuple[str, ...]:
    fields = []
    # The DOI-less PDF gate requires the same exact bibliographic title. Reject
    # an already-known mismatch here instead of spending an institutional
    # download on a merely similar search result. DOI-backed translations still
    # use the DOI-first path and the shared final PDF identity gate.
    if not target.doi and compact_bibliography(
        observed.title or ""
    ) != compact_bibliography(target.title or ""):
        fields.append("title")
    for field in (
        "doi",
        "journal",
        "year",
        "volume",
        "issue",
        "pages",
        "cnki_id",
        "publication_type",
    ):
        wanted, actual = getattr(target, field), getattr(observed, field)
        if wanted and actual and not bibliographic_fields_match(field, wanted, actual):
            fields.append(field)
    if target.authors and observed.authors:
        actual = {compact_bibliography(a) for a in observed.authors}
        if not all(compact_bibliography(a) in actual for a in target.authors):
            fields.append("authors")
    return tuple(fields)
