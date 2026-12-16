"""Explicit official-page attachments, independent of main-PDF verification.

Only DOI-bound scholarly pages and explicit attachment links are considered.
Generic site crawling, authentication escalation, archive extraction and guessing
article identity from filenames are deliberately absent.
"""

from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
import random
import re
import shutil
import sys
import time
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock, local
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urljoin, urlsplit
from uuid import uuid4

import httpx
from pypdf import PdfReader
from pypdf.errors import LimitReachedError, PdfReadError

from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionCancelledError,
    AcquisitionTooLargeError,
)
from aletheia_nexus.acquire.fulltext.resolution.identity import (
    classify_page_type,
    validate_page_identity,
)
from aletheia_nexus.acquire.fulltext.resolution.parser import HtmlLink, parse_html
from aletheia_nexus.acquire.fulltext.resolution.transport import retrieve_page
from aletheia_nexus.acquire.fulltext.transport import retrieve_to_temp
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.urls import redact_url_for_record

from .settings import atomic_json
from .supplement_evidence import (
    discovery_allows_completion,
    finalize_si_outcome,
    only_discovery_pending,
    validate_inventory_payload,
    verified_delivery_fields,
    verify_attachment_receipt_file,
    verify_bound_supplements,
)
from .supplement_interaction import SIInteraction, SIWaitStopped
from .supplement_inventory import (
    SCHEMA as INVENTORY_SCHEMA,
)
from .supplement_inventory import (
    candidate_id,
    incomplete_discovery_errors,
    inventory_result_fields,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)

_SCHEMA = "aletheia-nexus/attachment-source/v1"
_LOCAL_ATTACHMENT_SCHEMA = "aletheia-nexus/local-attachment/v1"
_INVENTORY_SCHEMA = "aletheia-nexus/supplement-inventory/v1"
_COMMIT_SCHEMA = "aletheia-nexus/attachment-commit/v1"
_TEMP_REGISTRY_SCHEMA = "aletheia-nexus/si-temp-registry/v1"
_KNOWN_AN_JSON_SCHEMAS = frozenset(
    {
        _SCHEMA,
        _LOCAL_ATTACHMENT_SCHEMA,
        "aletheia-nexus/standalone-attachment-source/v1",
        "aletheia-nexus/local-document/v1",
        "aletheia-nexus/acquisition-record/v1",
        "aletheia-nexus/access-acquisition-record/v1",
        _INVENTORY_SCHEMA,
        _COMMIT_SCHEMA,
        _TEMP_REGISTRY_SCHEMA,
    }
)
_ORIG_ATOMIC_JSON = atomic_json
_TEMP_REGISTRY_LOCK = RLock()
_JOURNAL_LOCK_THREAD_STATE = local()
_ACTIVE_THREAD_TOKENS = local()
_ACTIVE_STAGING_TOKENS: dict[str, set[str]] = {}
_ACTIVE_INVENTORY_STAGING: set[str] = set()
_ACTIVE_JOURNAL_PARTS: set[str] = set()
_SCHEMA_HEADER_RE = re.compile(r'"schema"\s*:\s*"aletheia-nexus/')


def _records_dir_key(records_dir: Path) -> str:
    try:
        resolved = _normalize_resolved(records_dir.resolve())
    except OSError:
        resolved = _normalize_resolved(records_dir.absolute())
    return str(resolved).casefold()


_SUFFIXES = {
    ".pdf",
    ".xlsx",
    ".xls",
    ".csv",
    ".tsv",
    ".txt",
    ".docx",
    ".pptx",
    ".zip",
    ".cif",
    ".mol",
    ".sdf",
    ".json",
    ".xml",
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".mp4",
    ".mov",
    ".doc",
    ".ppt",
    ".mp3",
    ".rtf",
    ".odt",
    ".ods",
    ".odp",
    ".gif",
    ".gz",
    ".mpg",
    ".mpeg",
    ".rar",
    ".py",
}
_OFFICIAL_GROUPS = (
    (
        "nature.com",
        "springer.com",
        "springeropen.com",
        "springernature.com",
        "springer-cdn.com",
    ),
    ("acs.org", "acs.figshare.com"),
    ("rsc.org",),
    ("wiley.com", "hindawi.com"),
    ("sciencedirect.com", "elsevier.com", "els-cdn.com", "cell.com"),
    ("science.org", "sciencemag.org"),
    ("plos.org",),
    ("mdpi.com", "mdpi-res.com"),
    ("pnas.org",),
    ("frontiersin.org",),
    ("oup.com", "silverchair-cdn.com"),
    ("cambridge.org", "cambridgecore.org"),
    ("tandfonline.com", "taylorfrancis.com", "tandf.co.uk"),
    ("sagepub.com",),
    ("bmj.com",),
    ("ieee.org", "ieeecontent.com"),
    ("iop.org",),
    ("aip.org", "scitation.org", "silverchair-cdn.com"),
    ("aps.org",),
    ("elifesciences.org",),
    ("karger.com", "silverchair-cdn.com"),
    ("royalsocietypublishing.org", "royalsociety.org", "silverchair-cdn.com"),
    ("biologists.com", "silverchair-cdn.com"),
    ("peerj.com",),
    ("copernicus.org", "copernicus.eu"),
    ("pmc.ncbi.nlm.nih.gov", "pmc-oa-opendata.s3.amazonaws.com"),
)


def _under(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _official_link(page: str, link: str) -> bool:
    origin = (urlsplit(page).hostname or "").casefold()
    target = (urlsplit(link).hostname or "").casefold()
    if origin == target:
        return True
    return any(
        any(_under(origin, d) for d in group) and any(_under(target, d) for d in group)
        for group in _OFFICIAL_GROUPS
    )


def attachment_role(label: str, url: str = "") -> str | None:
    """Keep peer-review, reporting and source data distinct from actual SI."""
    text = " ".join((label, unquote(urlsplit(url).path))).casefold()
    if re.search(r"peer[\s_-]*review|review[\s_-]*(?:file|history)|审稿", text):
        return "PEER_REVIEW"
    if re.search(r"reporting[\s_-]*summary|reporting[\s_-]*checklist", text):
        return "REPORTING_SUMMARY"
    if re.search(r"source[\s_-]*data|原始数据", text):
        return "SOURCE_DATA"
    if re.fullmatch(
        r"(?:electronic\s+)?supplement(?:ary|al)?(?:\s*(?:[s#]?\d+|\(?\s*(?:pdf|zip|docx?|xlsx?)\s*\)?))*",
        label.strip(),
        re.I,
    ):
        return "SUPPLEMENT"
    if re.search(
        r"supplement(?:ary|al)?[\s_-]*(?:information|materials?|data|files?|appendi(?:x|ces)|tables?|figures?|content|methods?|videos?|movies?|code)|supporting[\s_-]*(?:information|materials?|data)|additional[\s_-]*(?:files?|materials?|information)|补充(?:信息|材料)|(?:^|[/_])(?:moesm\d+[_-]esm|suppinfo|supporting_info|suppdata)",
        text,
    ):
        return "SUPPLEMENT"
    return None


def _attachment_details(link, url, *, page_url, doi, section_role):
    """Recognize documented publisher routes only after the parent DOI gate."""
    label = " ".join(filter(None, (link.text, link.title_attr)))
    role = attachment_role(label, url)
    direct_role = role
    parts, page = urlsplit(url), urlsplit(page_url)
    # TOC links may use an absolute article URL plus a fragment. They are
    # document navigation, even when labelled "Supplementary information".
    if (parts.scheme, parts.netloc, parts.path, parts.query) == (
        page.scheme,
        page.netloc,
        page.path,
        page.query,
    ):
        return None, None
    suffix = Path(unquote(parts.path)).suffix.lower()
    host = (parts.hostname or "").casefold()
    page_host = (page.hostname or "").casefold()
    if _under(host, "plos.org") and parts.path.endswith("/article/file"):
        query = parse_qs(parts.query, keep_blank_values=True)
        ids, types = query.get("id", []), query.get("type", [])
        if types != ["supplementary"]:
            return None, None
        if (
            len(ids) != 1
            or types != ["supplementary"]
            or not re.fullmatch(
                re.escape(doi) + r"\.s\d+", ids[0].removeprefix("info:doi/"), re.I
            )
        ):
            return None, "publisher_attachment_identity_mismatch"
        suffix, role = "", role or section_role or "SUPPLEMENT"
    elif _under(host, "wiley.com") and parts.path == "/action/downloadSupplement":
        query = parse_qs(parts.query, keep_blank_values=True)
        try:
            matched_doi = (
                len(query.get("doi", [])) == 1 and normalize_doi(query["doi"][0]) == doi
            )
        except (TypeError, ValueError):
            matched_doi = False
        names = query.get("file", [])
        if not matched_doi or len(names) != 1 or re.search(r"[/\\]", names[0]):
            return None, "publisher_attachment_identity_mismatch"
        suffix, role = Path(names[0]).suffix.lower(), role or "SUPPLEMENT"
    elif (
        host == page_host
        and (
            typed := re.fullmatch(
                r"/([^/]+)/article-supplement/(\d+)/([a-z]+)/([^/]+)/?", parts.path
            )
        )
        and typed[4].casefold() == doi.split("/", 1)[1].casefold()
    ):
        # Typed bundle endpoints identify their format in a path segment.
        # Require the exact parent article ID, journal and DOI token.
        parent = re.match(
            r"/([^/]+)/article(?:-abstract)?/(?:\d+/){3}(\d+)(?:/|$)", page.path
        )
        if not parent or (typed[1], typed[2]) != (parent[1], parent[2]):
            return None, "publisher_attachment_identity_mismatch"
        suffix, role = "." + typed[3], role or "SUPPLEMENT"
    elif (
        any(_under(host, domain) for domain in ("acs.org", "rsc.org"))
        and "/article-supplement/" in parts.path
    ):
        target = re.fullmatch(
            r"/([^/]+)/article-supplement/(\d+)/pdf/([^/]+)/?", parts.path
        )
        parent = re.match(
            r"/([^/]+)/article(?:-abstract)?/(?:\d+/){3}(\d+)(?:/|$)", page.path
        )
        token_pattern = r"_si_\d+" if _under(host, "acs.org") else r"\d+_suppl"
        token = (
            re.fullmatch(
                re.escape(doi.split("/", 1)[1]) + token_pattern, target[3], re.I
            )
            if target
            else None
        )
        if (
            not target
            or not parent
            or (target[1], target[2]) != (parent[1], parent[2])
            or not token
        ):
            return None, "publisher_attachment_identity_mismatch"
        suffix, role = ".pdf", role or "SUPPLEMENT"
    elif (
        any(
            _under(host, domain)
            for domain in (
                "science.org",
                "acs.org",
                "wiley.com",
                "pnas.org",
                "tandfonline.com",
                "sagepub.com",
            )
        )
        and "/doi/suppl/" in parts.path
    ):
        decoded = unquote(parts.path)
        prefixes = (
            f"/doi/suppl/{doi}/suppl_file/",
            f"/doi/suppl/{doi}/supinfo/",
            f"/doi/suppl/{doi}/",
        )
        prefix = next(
            (p for p in prefixes if decoded.casefold().startswith(p.casefold())), None
        )
        if not prefix or "/" in decoded[len(prefix) :]:
            return None, "publisher_attachment_identity_mismatch"
        suffix, role = Path(decoded).suffix.lower(), role or "SUPPLEMENT"
    elif _under(page_host, "sciencedirect.com") and _under(host, "els-cdn.com"):
        component = re.fullmatch(
            r"/content/image/1-s2\.0-(S(?:\d+|\d{7}X\d{8}))-mmc\d+(\.[A-Za-z0-9]+)",
            parts.path,
        )
        if component:
            parent = re.search(r"/pii/(S(?:\d+|\d{7}X\d{8}))(?:/|$)", page.path)
            if not parent or parent[1] != component[1]:
                return None, "publisher_attachment_identity_mismatch"
            role = (
                role
                or section_role
                or ("SUPPLEMENT" if re.search(r"\bdownload\b", label, re.I) else None)
            )
    elif role is None:
        role = (
            "SUPPLEMENT"
            if set(link.rel) & {"supplement", "supplementary", "supplemental"}
            else section_role
        )
    if role is None:
        return None, None
    # Site-wide review/help pages are not file evidence. Explicit file suffixes,
    # typed/download links, metadata and actual download endpoints still qualify.
    from .supplement_formats import MIME_SUFFIXES

    file_hint = (
        suffix in _SUFFIXES
        or (link.type_attr or "").split(";", 1)[0].strip().lower() in MIME_SUFFIXES
        or link.download
        or bool(re.search(r"^\s*(?:download|save)\b", label, re.I))
        or link.tag in {"jsonld", "meta", "button"}
        or bool(set(link.rel) & {"supplement", "supplementary", "supplemental"})
        or bool(
            re.search(
                r"(?:^|[/_-])(?:download|file|files|media|attachment)(?:[/_.?-]|$)",
                parts.path,
                re.I,
            )
        )
    )
    if not file_hint and (
        role == "PEER_REVIEW"
        or re.search(
            r"\b(?:how to|publishing|guidelines?|faqs?|policies)\b", label, re.I
        )
    ):
        return None, None
    # Explicit supplementary landing pages are followed once with a fresh DOI
    # gate. Extensionless binary endpoints are validated from delivered bytes.
    kind = (
        "page"
        if suffix in {".html", ".htm"}
        or (
            not file_hint
            and re.search(
                r"/(?:s\d+|supplements?|supplementary-materials?|supplementary-information|suppl)(?:/|$)",
                parts.path,
                re.I,
            )
        )
        else "file"
    )
    if (
        kind == "file"
        and not file_hint
        and suffix in {"", ".php", ".aspx", ".ashx", ".cgi"}
    ):
        # Section context cannot turn sign-in, purchase or citation controls
        # into binary files. An explicitly labelled SI resource may still be a
        # landing page and is checked with the bounded page/file probe.
        if direct_role is None:
            return None, None
        kind = "page"
    if kind == "file" and suffix not in _SUFFIXES:
        from .supplement_formats import MIME_SUFFIXES

        suggested = Path(label).suffix.lower()
        if not suffix or suffix in {".php", ".aspx", ".ashx", ".cgi"}:
            suffix = MIME_SUFFIXES.get(
                (link.type_attr or "").lower(),
                suggested if suggested in _SUFFIXES else "",
            )
        else:
            return None, "attachment_extension_not_supported"
    if parts.scheme not in {"http", "https"}:
        return None, "attachment_extension_not_supported"
    return {
        "url": url,
        "role": role,
        "label": label,
        "extension": suffix,
        "kind": kind,
    }, None


def discover_attachments(
    html: str,
    page_url: str,
    *,
    doi: str,
    title: str | None = None,
    visible_text=None,
    browser_access_clear=False,
) -> dict:
    from .supplement_markup import (
        SupplementMarkup,
        structured_articles,
        structured_links,
    )

    parsed = parse_html(html)
    if (parsed.title or "").strip().casefold() == "client challenge":
        return {"status": "INTERACTION_REQUIRED", "items": [], "page_type": "CHALLENGE"}
    articles = structured_articles(parsed)
    structured_dois = (
        set().union(*(identifiers for _, identifiers in articles))
        if articles
        else set()
    )
    if structured_dois:
        parsed = replace(
            parsed,
            metadata=(
                *parsed.metadata,
                *(("citation_doi", value) for value in sorted(structured_dois)),
            ),
        )
    identity = validate_page_identity(
        target_doi=doi, parsed=parsed, expected_title=title
    )
    page_type = classify_page_type(
        replace(parsed, visible_text=visible_text)
        if visible_text is not None
        else parsed,
        identity,
    )
    if (
        page_type.value in {"LOGIN", "ACCESS_DENIED", "CHALLENGE"}
        and browser_access_clear
        and identity.metadata_dois == (doi,)
        and identity.doi_match
    ):
        # The shared rendered browser gate is more specific than broad words
        # in article text, licensing dialogs or footer widgets. HTTP-only pages
        # still use the conservative gate above; real browser challenges never
        # supply this clearance flag. This does not certify file delivery.
        page_type = None
    if page_type is not None and page_type.value in {
        "CHALLENGE",
        "LOGIN",
        "ACCESS_DENIED",
    }:
        return {
            "status": "INTERACTION_REQUIRED",
            "items": [],
            "page_type": page_type.value,
        }
    # A title-only match is insufficient for automatic parent association.
    if identity.metadata_dois != (doi,) or not identity.doi_match:
        return {"status": "IDENTITY_NOT_CONFIRMED", "items": []}
    contexts = SupplementMarkup(attachment_role)
    contexts.feed(html)
    found: list[Any] = []
    seen: set[Any] = set()
    excluded: list[dict[str, Any]] = []
    resolver_links: dict[int, str] = {}
    # Explicit publisher metadata can carry files absent from visible anchors.
    # It is considered only after the same sole-parent-DOI gate above.
    links = contexts.candidates()
    structured, truncated = structured_links(articles, doi, attachment_role)
    links.extend(structured)
    links.extend((link, None) for link in parsed.links if link.tag == "script")
    for key, value in parsed.metadata:
        if key in {
            "citation_supplementary_material",
            "citation_supplementary_material_url",
        }:
            links.append(
                (
                    HtmlLink(
                        tag="meta", url=value, title_attr="Supplementary material"
                    ),
                    None,
                )
            )
    base = urljoin(page_url, parsed.base_href) if parsed.base_href else page_url
    if not _official_link(page_url, base):
        base = page_url
    for link, section_role in links:
        url = urljoin(base, link.url)
        attachment, problem = _attachment_details(
            link,
            url,
            page_url=page_url,
            doi=doi,
            section_role=section_role,
        )
        observation = (url, attachment["role"] if attachment else problem)
        if (attachment is None and problem is None) or observation in seen:
            continue
        seen.add(observation)
        if not _official_link(page_url, url):
            excluded_role = (
                attachment["role"]
                if attachment
                else (
                    attachment_role(
                        " ".join(filter(None, (link.text, link.title_attr))), url
                    )
                    or section_role
                )
            )
            if excluded_role == "SUPPLEMENT" and url.startswith("https://doi.org/"):
                # Compare the original URL, not a redacted or shortened variant.
                resolver_links[len(excluded)] = url.casefold()
            excluded.append(
                {
                    "url": redact_url_for_record(url),
                    "reason": "attachment_host_not_covered",
                    "role": excluded_role,
                }
            )
            continue
        if problem:
            excluded.append(
                {
                    "url": redact_url_for_record(url),
                    "reason": problem,
                    "role": attachment_role(
                        " ".join(filter(None, (link.text, link.title_attr))), url
                    )
                    or section_role,
                }
            )
            continue
        if len(found) >= 256:
            truncated = True
            break
        found.append(attachment)
    aliases = []
    if resolver_links and found:
        from .supplement_plos import file_doi_aliases

        confirmed = file_doi_aliases(page_url, doi, found)
        for index, url in resolver_links.items():
            if url in confirmed:
                aliases.append({"url": url, "candidate_id": confirmed[url]})
        if aliases:
            excluded = [
                item
                for index, item in enumerate(excluded)
                if resolver_links.get(index) not in confirmed
            ]
    return {
        **({"file_doi_aliases": aliases} if aliases else {}),
        "status": "DISCOVERED" if found else "NOT_FOUND",
        "items": found,
        "excluded": excluded,
        "page_url": redact_url_for_record(page_url),
        "parent_identity": "sole_scholarly_doi",
        "truncated": truncated or contexts.truncated,
    }


def _validate_attachment(path: Path, suffix: str) -> dict:
    if suffix not in _SUFFIXES:
        raise ValueError("unsupported_attachment_extension")
    if path.stat().st_size == 0:
        raise ValueError("empty_attachment")
    with path.open("rb") as handle:
        prefix = handle.read(1024).lstrip().lower()
    if prefix.startswith((b"<!doctype html", b"<html", b"<script")):
        raise ValueError("attachment_is_html_or_login_page")
    if suffix == ".pdf":
        if b"%pdf-" not in prefix:
            raise ValueError("invalid_supplement_pdf")
        try:
            reader = PdfReader(str(path), strict=False)
            encrypted = bool(reader.is_encrypted)
            if encrypted:
                try:
                    unlocked = bool(reader.decrypt(""))
                except Exception:
                    unlocked = False
                if not unlocked:
                    return {
                        "type": "pdf",
                        "page_count": 0,
                        "encrypted": True,
                        "parseable": False,
                        "unparseable_reason": "encrypted_or_empty_pdf",
                    }
            page_count = len(reader.pages)
        except (
            LimitReachedError,
            PdfReadError,
            KeyError,
            TypeError,
            ValueError,
            NotImplementedError,
        ):
            return {
                "type": "pdf",
                "page_count": 0,
                "parseable": False,
                "unparseable_reason": "encrypted_or_empty_pdf",
            }
        if page_count < 1:
            return {
                "type": "pdf",
                "page_count": 0,
                "encrypted": encrypted,
                "parseable": False,
                "unparseable_reason": "encrypted_or_empty_pdf",
            }
        return {"type": "pdf", "page_count": page_count, "parseable": True}
    if suffix in {".zip", ".xlsx", ".docx", ".pptx", ".odt", ".ods", ".odp"}:
        if suffix == ".zip":
            from .supplement_formats import reject_reference_only_archive

            reject_reference_only_archive(path)
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if (
                len(names) > 10000
                or sum(i.file_size for i in archive.infolist()) > 2 * 1024**3
            ):
                raise ValueError("archive_declared_contents_exceed_limit")
            if any(i.flag_bits & 1 for i in archive.infolist()):
                raise ValueError("encrypted_attachment_archive")
            expected = {
                ".xlsx": "xl/workbook.xml",
                ".docx": "word/document.xml",
                ".pptx": "ppt/presentation.xml",
            }.get(suffix)
            if expected and (
                expected not in names or "[Content_Types].xml" not in names
            ):
                raise ValueError("invalid_office_attachment")
            if suffix in {".odt", ".ods", ".odp"}:
                if not {"content.xml", "mimetype"} <= names:
                    raise ValueError("invalid_office_attachment")
                member = archive.getinfo("mimetype")
                mime = {".odt": "text", ".ods": "spreadsheet", ".odp": "presentation"}[
                    suffix
                ]
                if (
                    member.file_size > 256
                    or archive.read(member).strip()
                    != ("application/vnd.oasis.opendocument." + mime).encode()
                ):
                    raise ValueError("invalid_office_attachment")
            if archive.testzip() is not None:
                raise ValueError("archive_member_crc_mismatch")
        return {
            "type": suffix[1:],
            "parseable": False,
            "archive_extracted": False,
            "archive_crc_verified": True,
        }
    if suffix in {
        ".txt",
        ".csv",
        ".tsv",
        ".json",
        ".xml",
        ".cif",
        ".mol",
        ".sdf",
        ".py",
    }:
        # Check text plausibility without promising a domain-specific parser.
        if b"\x00" in prefix:
            raise ValueError("binary_content_in_text_attachment")
    elif suffix == ".xls" and not prefix.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        raise ValueError("invalid_legacy_excel_attachment")
    elif suffix in {".doc", ".ppt"} and not prefix.startswith(
        bytes.fromhex("d0cf11e0a1b11ae1")
    ):
        raise ValueError("invalid_legacy_office_attachment")
    elif suffix == ".png" and not prefix.startswith(b"\x89png\r\n\x1a\n"):
        raise ValueError("invalid_png_attachment")
    elif suffix in {".jpg", ".jpeg"} and not prefix.startswith(b"\xff\xd8\xff"):
        raise ValueError("invalid_jpeg_attachment")
    elif suffix == ".rtf" and not prefix.startswith(b"{\\rtf"):
        raise ValueError("invalid_rtf_attachment")
    elif suffix == ".gif" and not prefix.startswith((b"gif87a", b"gif89a")):
        raise ValueError("invalid_image_attachment")
    elif suffix in {".tif", ".tiff"} and not prefix.startswith(
        (b"ii*\x00", b"mm\x00*")
    ):
        raise ValueError("invalid_image_attachment")
    elif suffix == ".gz" and not prefix.startswith(b"\x1f\x8b"):
        raise ValueError("invalid_compressed_attachment")
    elif suffix in {".mpg", ".mpeg"} and not prefix.startswith(
        (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")
    ):
        raise ValueError("invalid_media_attachment")
    elif suffix in {".mp4", ".mov"}:
        from .supplement_formats import validate_isobmff_container

        validate_isobmff_container(path)
    elif suffix == ".rar":
        from .supplement_formats import validate_rar_archive

        rar_info = validate_rar_archive(path)
        return {
            "type": "rar",
            "parseable": False,
            "opened": False,
            "integrity_depth": rar_info["integrity_depth"],
        }
    return {"type": suffix[1:], "parseable": False, "opened": False}


def _is_symlink_or_junction(path: Path) -> bool:
    return bool(
        path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    )


def _normalize_resolved(path: Path) -> Path:
    resolved = path.resolve()
    raw = str(resolved)
    if (
        os.name == "nt"
        and raw.startswith("\\\\?\\")
        and not raw.startswith("\\\\?\\UNC\\")
    ):
        return Path(raw[4:])
    return resolved


def _safe_within(path: Path, root: Path) -> bool:
    try:
        root_resolved = _normalize_resolved(root)
        if _is_symlink_or_junction(path):
            return False
        resolved = _normalize_resolved(path)
        if not resolved.is_relative_to(root_resolved):
            return False
        walk = root_resolved
        for part in resolved.relative_to(root_resolved).parts:
            walk = walk / part
            if _is_symlink_or_junction(walk):
                return False
        return True
    except OSError:
        return False


def _doi_key(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return normalize_doi(value)
    except (TypeError, ValueError):
        return value.strip().casefold() or None


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non_finite_json_constant:{token}")


def _is_transient_windows_lock_error(exc: OSError) -> bool:
    return (
        isinstance(exc, PermissionError)
        or getattr(exc, "winerror", None) in {5, 32}
        or exc.errno in {errno.EACCES, errno.EBUSY}
    )


def _is_lock_unsupported_error(exc: OSError) -> bool:
    unsupported = {errno.EINVAL, errno.ENOLCK}
    for name in ("ENOTSUP", "EOPNOTSUPP", "ENOSYS"):
        code = getattr(errno, name, None)
        if isinstance(code, int):
            unsupported.add(code)
    return exc.errno in unsupported


def _is_fsync_unsupported_error(exc: OSError) -> bool:
    unsupported = {errno.EINVAL}
    for name in ("ENOTSUP", "EOPNOTSUPP", "EROFS"):
        code = getattr(errno, name, None)
        if isinstance(code, int):
            unsupported.add(code)
    return exc.errno in unsupported


def _fsync_handle(handle, diagnostics: list[dict[str, Any]] | None = None) -> None:
    try:
        os.fsync(handle.fileno())
    except OSError as exc:
        if _is_fsync_unsupported_error(exc):
            if diagnostics is not None:
                diagnostics.append(
                    {
                        "status": "FSYNC_UNSUPPORTED",
                        "error": type(exc).__name__,
                    }
                )
            return
        raise


def _acquire_journal_file(lock_path: Path, *, defer_on_busy: bool):
    # A group of writers can repeatedly acquire the journal between polls.
    # Give mandatory writes time to drain the queue, while best-effort cleanup
    # yields promptly. Never enter the critical section on a busy lock.
    deadline = time.monotonic() + (0.8 if defer_on_busy else 8.0)
    backoff = 0.002
    while True:
        if _is_symlink_or_junction(lock_path):
            raise ValueError("journal lock must not be a symbolic link")
        handle = None
        try:
            handle = lock_path.open("a+b")
            if handle.seek(0, 2) == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A previous holder may have unlinked the file while we
                # opened it. Closing the stale descriptor releases its flock.
                if os.fstat(handle.fileno()).st_ino != lock_path.stat().st_ino:
                    raise BlockingIOError(errno.EAGAIN, "journal lock replaced")
            return handle
        except OSError as exc:
            if handle is not None:
                handle.close()
            if not (
                isinstance(exc, (BlockingIOError, FileNotFoundError))
                or _is_transient_windows_lock_error(exc)
            ):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            # Spread retries across clock ticks rather than keeping processes
            # in lockstep after a simultaneous batch start.
            time.sleep(min(remaining, random.uniform(backoff / 2, backoff)))
            backoff = min(0.025, backoff * 2)


@contextmanager
def _journal_lock(
    records_dir: Path,
    *,
    create: bool = False,
    diagnostics: list[dict[str, Any]] | None = None,
    defer_on_busy: bool = False,
):
    with _TEMP_REGISTRY_LOCK:
        depths = getattr(_JOURNAL_LOCK_THREAD_STATE, "depths", None)
        if depths is None:
            depths = {}
            _JOURNAL_LOCK_THREAD_STATE.depths = depths
        key = str(records_dir.absolute()).casefold()
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        handle = None
        lock_path: Path | None = None
        acquired = True
        try:
            if depth == 0:
                if create:
                    records_dir.mkdir(parents=True, exist_ok=True)
                if records_dir.is_dir() and not _is_symlink_or_junction(records_dir):
                    lock_path = records_dir / ".journal.lock"
                    try:
                        handle = _acquire_journal_file(
                            lock_path, defer_on_busy=defer_on_busy
                        )
                    except OSError as exc:
                        if _is_lock_unsupported_error(exc):
                            if diagnostics is not None:
                                diagnostics.append(
                                    {
                                        "status": "JOURNAL_LOCK_DEGRADED",
                                        "path": str(lock_path),
                                        "error": type(exc).__name__,
                                    }
                                )
                        elif defer_on_busy:
                            if diagnostics is not None:
                                diagnostics.append(
                                    {
                                        "status": "TEMP_CLEANUP_DEFERRED",
                                        "path": str(lock_path),
                                        "error": type(exc).__name__,
                                    }
                                )
                            acquired = False
                        else:
                            raise
            yield acquired
        finally:
            if handle is not None:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        try:
                            handle.seek(0)
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                    else:
                        import fcntl

                        if lock_path is not None:
                            try:
                                lock_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        try:
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
                finally:
                    handle.close()
                if sys.platform == "win32" and lock_path is not None:
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if depth == 0:
                depths.pop(key, None)
            else:
                depths[key] = depth


def _read_journal_json(path: Path) -> Any:
    """Read strict JSON, retrying only transient file access failures.

    On Windows a newly replaced inventory can briefly be held by another
    process. A retry must not rewrite the file or accept an unsafe new path.
    """
    from aletheia_nexus.core.logging_utils import is_reparse_point

    for attempt in range(12):
        try:
            if attempt and (is_reparse_point(path) or is_reparse_point(path.parent)):
                raise ValueError("journal path changed to a link during retry")
            return json.loads(
                path.read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
            )
        except OSError as exc:
            if attempt + 1 >= 12 or not _is_transient_windows_lock_error(exc):
                raise
            time.sleep(min(0.05, 0.005 * (attempt + 1)))


def _unlink_journal_file(path: Path) -> None:
    for attempt in range(12):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError as exc:
            if attempt + 1 >= 12 or not _is_transient_windows_lock_error(exc):
                raise
            time.sleep(min(0.05, 0.005 * (attempt + 1)))


def _get_thread_active_token(records_dir: Path) -> str | None:
    mapping = getattr(_ACTIVE_THREAD_TOKENS, "tokens", None)
    if not isinstance(mapping, dict):
        return None
    return mapping.get(_records_dir_key(records_dir))


def _set_thread_active_token(records_dir: Path, run_token: str | None) -> None:
    mapping = getattr(_ACTIVE_THREAD_TOKENS, "tokens", None)
    if mapping is None:
        mapping = {}
        _ACTIVE_THREAD_TOKENS.tokens = mapping
    rkey = _records_dir_key(records_dir)
    if run_token is None:
        mapping.pop(rkey, None)
    else:
        mapping[rkey] = run_token


def _resolve_records_dir_for_atomic_json(path: Path) -> Path:
    parent = path.parent
    if parent.name == ".commits":
        return parent.parent
    if parent.name == "json":
        return parent
    if parent.name == ".staging":
        return parent.parent
    if parent.parent.name == ".staging":
        return parent.parent.parent
    if path.name.endswith(".standalone.json") or (parent / "json").is_dir():
        return parent / "json"
    return parent


def register_temp_artifact(
    records_dir: Path,
    temp_path: Path,
    *,
    run_token: str | None = None,
) -> tuple[str, Any, Path | None, bool]:
    """Mandatorily register a `.part` temp path in `.si-temps.json` before write."""
    effective_token = run_token or _get_thread_active_token(records_dir)
    if effective_token is not None and _record_staging_temp_path(
        records_dir, effective_token, temp_path
    ):
        return effective_token, None, None, False
    op_token = uuid4().hex
    staging_dir = records_dir / ".staging" / op_token
    staging_dir.mkdir(parents=True, exist_ok=True)
    owner_lock_path = staging_dir / ".owner.lock"
    owner_lock_handle = _acquire_owner_lock(owner_lock_path)
    _register_staging_dir(records_dir, op_token, staging_dir, owner_lock_path)
    _record_staging_temp_path(records_dir, op_token, temp_path)
    return op_token, owner_lock_handle, owner_lock_path, True


def unregister_temp_artifact(
    records_dir: Path,
    temp_path: Path,
    run_token: str,
    owner_lock_handle: Any = None,
    owner_lock_path: Path | None = None,
    *,
    owns_token: bool = False,
) -> None:
    """Release temporary registration once the `.part` file is replaced or unlinked."""
    if owns_token:
        staging_dir = records_dir / ".staging" / run_token
        _unregister_staging_dir(
            records_dir,
            run_token,
            staging_dir,
            owner_lock_handle,
            owner_lock_path or (staging_dir / ".owner.lock"),
        )
    else:
        _remove_staging_temp_path(records_dir, run_token, temp_path)


def _schema_first_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if "schema" not in payload:
        return payload
    return {
        "schema": payload["schema"],
        **{k: v for k, v in payload.items() if k != "schema"},
    }


def _write_verified_atomic_json(
    path: Path,
    payload: dict[str, Any],
    *,
    allow_overwrite: bool = False,
    validator: Callable[[dict[str, Any]], None] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
    records_dir: Path | None = None,
    run_token: str | None = None,
) -> None:
    if _is_symlink_or_junction(path):
        if not allow_overwrite:
            raise FileExistsError(path)
        raise ValueError("target path cannot be a symbolic link or junction")
    if any(_is_symlink_or_junction(p) for p in path.parents):
        raise ValueError("target directory cannot contain a symbolic link or junction")
    if not allow_overwrite and path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_junction(path.parent):
        raise ValueError("target parent cannot be a symbolic link or junction")
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.part")
    temp_key = str(_normalize_resolved(temporary)).casefold()
    ordered_payload = (
        _schema_first_payload(payload) if isinstance(payload, dict) else payload
    )
    is_temp_registry = path.name == ".si-temps.json"
    eff_records_dir = (
        records_dir
        if records_dir is not None
        else _resolve_records_dir_for_atomic_json(path)
    )
    already_in_staging = False
    if not is_temp_registry:
        staging_root = eff_records_dir / ".staging"
        if staging_root.is_dir():
            already_in_staging = _safe_within(temporary, staging_root)
    reg_info: tuple[str, Any, Path | None, bool] | None = None
    with _TEMP_REGISTRY_LOCK:
        _ACTIVE_JOURNAL_PARTS.add(temp_key)
    try:
        if not is_temp_registry and not already_in_staging:
            reg_info = register_temp_artifact(
                eff_records_dir, temporary, run_token=run_token
            )
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(
                ordered_payload, handle, ensure_ascii=False, indent=2, allow_nan=False
            )
            handle.write("\n")
            handle.flush()
            _fsync_handle(handle, diagnostics=diagnostics)
        parsed = _read_journal_json(temporary)
        if not isinstance(parsed, dict):
            raise ValueError("atomic_json_payload_must_be_object")
        if validator is not None:
            validator(parsed)
        if not allow_overwrite and (path.exists() or _is_symlink_or_junction(path)):
            raise FileExistsError(path)
        for attempt in range(12):
            try:
                os.replace(temporary, path)
                break
            except OSError as exc:
                if (
                    attempt + 1 >= 12
                    or not _is_transient_windows_lock_error(exc)
                    or not temporary.exists()
                ):
                    raise
                time.sleep(min(0.05, 0.005 * (attempt + 1)))
        if _is_symlink_or_junction(path) or not path.is_file():
            raise OSError(f"verified_json_missing_after_replace:{path}")
        reloaded = _read_journal_json(path)
        if not isinstance(reloaded, dict):
            raise ValueError("verified_json_reloaded_not_object")
        if validator is not None:
            validator(reloaded)
    finally:
        with _TEMP_REGISTRY_LOCK:
            _ACTIVE_JOURNAL_PARTS.discard(temp_key)
        try:
            _unlink_journal_file(temporary)
        except OSError:
            pass
        if reg_info is not None:
            reg_token, lock_h, lock_p, owns_tok = reg_info
            if not temporary.exists() or owns_tok:
                try:
                    unregister_temp_artifact(
                        eff_records_dir,
                        temporary,
                        reg_token,
                        lock_h,
                        lock_p,
                        owns_token=owns_tok,
                    )
                except OSError:
                    pass


def _write_journal_json(
    path: Path,
    payload: dict[str, Any],
    *,
    records_dir: Path | None = None,
    run_token: str | None = None,
) -> None:
    _write_verified_atomic_json(
        path,
        payload,
        allow_overwrite=True,
        records_dir=records_dir,
        run_token=run_token,
    )


def _acquire_owner_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_junction(lock_path):
        raise ValueError("staging owner lock must not be a symbolic link")
    try:
        handle = lock_path.open("a+b")
    except OSError as exc:
        if _is_lock_unsupported_error(exc):
            return None
        raise
    try:
        if handle.seek(0, 2) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        handle.close()
        if _is_lock_unsupported_error(exc):
            return None
        raise
    except Exception:
        handle.close()
        raise


def _release_owner_lock(handle, lock_path: Path | None = None) -> None:
    if handle is not None:
        try:
            if sys.platform == "win32":
                import msvcrt

                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            handle.close()
    if lock_path is not None:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _is_owner_lock_held(lock_path: Path) -> bool:
    if not lock_path.exists() or _is_symlink_or_junction(lock_path):
        return False
    handle = None
    try:
        handle = lock_path.open("a+b")
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    except OSError as exc:
        return not _is_lock_unsupported_error(exc)
    finally:
        if handle is not None:
            handle.close()


def _register_staging_dir(
    records_dir: Path,
    run_token: str,
    staging_dir: Path,
    owner_lock_path: Path,
) -> None:
    temps_path = records_dir / ".si-temps.json"
    rkey = _records_dir_key(records_dir)
    with _journal_lock(records_dir, create=True):
        _ACTIVE_STAGING_TOKENS.setdefault(rkey, set()).add(run_token)
        if _get_thread_active_token(records_dir) is None:
            _set_thread_active_token(records_dir, run_token)
        data: dict[str, Any] = {"schema": _TEMP_REGISTRY_SCHEMA, "entries": {}}
        if temps_path.is_file() and not _is_symlink_or_junction(temps_path):
            try:
                loaded = _read_journal_json(temps_path)
                if (
                    isinstance(loaded, dict)
                    and loaded.get("schema") == _TEMP_REGISTRY_SCHEMA
                    and isinstance(loaded.get("entries"), dict)
                ):
                    data = loaded
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                pass
        data["entries"][run_token] = {
            "run_token": run_token,
            "pid": os.getpid(),
            "staging_dir": str(staging_dir),
            "owner_lock": str(owner_lock_path),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "temp_paths": [],
        }
        _write_journal_json(temps_path, data)


def _record_staging_temp_path(
    records_dir: Path, run_token: str, temp_path: Path
) -> bool:
    temps_path = records_dir / ".si-temps.json"
    with _journal_lock(records_dir):
        if not temps_path.is_file() or _is_symlink_or_junction(temps_path):
            return False
        try:
            data = _read_journal_json(temps_path)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return False
        entry = data["entries"].get(run_token)
        if not isinstance(entry, dict):
            return False
        paths = entry.setdefault("temp_paths", [])
        raw = str(temp_path)
        if raw not in paths:
            paths.append(raw)
            _write_journal_json(temps_path, data)
        return True


def _remove_staging_temp_path(
    records_dir: Path, run_token: str, temp_path: Path
) -> None:
    temps_path = records_dir / ".si-temps.json"
    with _journal_lock(records_dir):
        if not temps_path.is_file() or _is_symlink_or_junction(temps_path):
            return
        try:
            data = _read_journal_json(temps_path)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return
        entry = data["entries"].get(run_token)
        if not isinstance(entry, dict):
            return
        paths = entry.get("temp_paths")
        if not isinstance(paths, list):
            return
        raw = str(temp_path)
        if raw in paths:
            entry["temp_paths"] = [p for p in paths if p != raw]
            _write_journal_json(temps_path, data)


def _unregister_staging_dir(
    records_dir: Path,
    run_token: str,
    staging_dir: Path,
    owner_lock_handle,
    owner_lock_path: Path,
) -> None:
    try:
        _release_owner_lock(owner_lock_handle, owner_lock_path)
        staging_root = records_dir / ".staging"
        if staging_dir.is_dir() and _safe_within(staging_dir, staging_root):
            for child in sorted(
                staging_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True
            ):
                if child.is_dir():
                    try:
                        child.rmdir()
                    except OSError:
                        pass
                elif not _is_symlink_or_junction(child):
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
            try:
                staging_dir.rmdir()
            except OSError:
                pass
        if staging_root.is_dir() and not any(staging_root.iterdir()):
            try:
                staging_root.rmdir()
            except OSError:
                pass
    finally:
        rkey = _records_dir_key(records_dir)
        with _journal_lock(records_dir):
            if _get_thread_active_token(records_dir) == run_token:
                _set_thread_active_token(records_dir, None)
            tokens = _ACTIVE_STAGING_TOKENS.get(rkey)
            if tokens is not None:
                tokens.discard(run_token)
                if not tokens:
                    _ACTIVE_STAGING_TOKENS.pop(rkey, None)
            temps_path = records_dir / ".si-temps.json"
            if temps_path.is_file() and not _is_symlink_or_junction(temps_path):
                try:
                    data = _read_journal_json(temps_path)
                    if (
                        isinstance(data, dict)
                        and isinstance(data.get("entries"), dict)
                        and run_token in data["entries"]
                    ):
                        data["entries"].pop(run_token, None)
                        if data["entries"]:
                            _write_journal_json(temps_path, data)
                        else:
                            _unlink_journal_file(temps_path)
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                    pass


def _is_an_json_part_content(path: Path) -> bool:
    """Verify an unregistered candidate ``.part`` file proves AN JSON ownership."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(64 * 1024)
    except OSError:
        return False
    if not raw:
        return False
    text = raw[:8192].decode("utf-8", errors="ignore")
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return False
    if len(raw) < 64 * 1024:
        try:
            full_text = raw.decode("utf-8")
            parsed = json.loads(full_text, parse_constant=_reject_json_constant)
            return (
                isinstance(parsed, dict)
                and isinstance(parsed.get("schema"), str)
                and (
                    parsed["schema"] in _KNOWN_AN_JSON_SCHEMAS
                    or parsed["schema"].startswith("aletheia-nexus/")
                )
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            pass
    return bool(
        '"schema"' in stripped
        and '"aletheia-nexus/' in stripped
        and _SCHEMA_HEADER_RE.search(stripped)
    )


def _try_cleanup_file(
    path: Path, diagnostics: list[dict[str, Any]] | None = None
) -> bool:
    for attempt in range(4):
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            if attempt + 1 >= 4 or not _is_transient_windows_lock_error(exc):
                if diagnostics is not None:
                    diagnostics.append(
                        {
                            "status": "TEMP_CLEANUP_DEFERRED",
                            "path": str(path),
                            "error": type(exc).__name__,
                        }
                    )
                return False
            time.sleep(min(0.02, 0.005 * (attempt + 1)))
    return False


_STAGING_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
_TEMPS_PART_RE = re.compile(r"^\.si-temps\.json\.[0-9a-f]{32}\.part$")
_COMMIT_PART_RE = re.compile(r"^[0-9a-f]{32}\.commit\.json\.[0-9a-f]{32}\.part$")
_STANDALONE_PART_RE = re.compile(
    r"^si_[0-9a-f]{24}\.standalone\.json\.[0-9a-f]{32}\.part$"
)
_ATTACHMENT_PART_RE = re.compile(r"^.+?\.attachment\.json\.[0-9a-f]{32}\.part$")
_SIDECAR_PART_RE = re.compile(r"^.+?\.acquisition\.json\.[0-9a-f]{32}\.part$")
_STAGING_OWNED_PART_RE = re.compile(r"^.*\.part$")


def _cleanup_stale_temps(
    directory: Path,
    records_dir: Path,
    *,
    active_commit_temps: set[str] | None = None,
    inventory_stem: str | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
) -> None:
    protected = {
        str(_normalize_resolved(Path(p))).casefold()
        for p in (active_commit_temps or ())
        if isinstance(p, str)
    }
    temps_path = records_dir / ".si-temps.json"
    staging_root = records_dir / ".staging"
    rkey = _records_dir_key(records_dir)
    with _journal_lock(
        records_dir, diagnostics=diagnostics, defer_on_busy=True
    ) as lock_acquired:
        if not lock_acquired:
            return
        active_staging_tokens_on_disk: set[str] = set()
        with _TEMP_REGISTRY_LOCK:
            local_active_tokens = set(_ACTIVE_STAGING_TOKENS.get(rkey, ()))
        has_any_active_owner = bool(local_active_tokens)

        if staging_root.is_dir() and _safe_within(staging_root, records_dir):
            for sdir in list(staging_root.iterdir()):
                if (
                    not sdir.is_dir()
                    or _is_symlink_or_junction(sdir)
                    or not _STAGING_TOKEN_RE.fullmatch(sdir.name)
                ):
                    continue
                lock_p = sdir / ".owner.lock"
                if sdir.name in local_active_tokens or _is_owner_lock_held(lock_p):
                    active_staging_tokens_on_disk.add(sdir.name)
                    has_any_active_owner = True

        if temps_path.is_file() and not _is_symlink_or_junction(temps_path):
            try:
                data = _read_journal_json(temps_path)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                data = None
            if (
                isinstance(data, dict)
                and data.get("schema") == _TEMP_REGISTRY_SCHEMA
                and isinstance(data.get("entries"), dict)
            ):
                kept: dict[str, Any] = {}
                for token, info in data["entries"].items():
                    if not isinstance(info, dict):
                        continue
                    lock_raw = info.get("owner_lock")
                    if (
                        token in local_active_tokens
                        or token in active_staging_tokens_on_disk
                        or (
                            isinstance(lock_raw, str)
                            and _is_owner_lock_held(Path(lock_raw))
                        )
                    ):
                        kept[token] = info
                        has_any_active_owner = True
                        continue
                    sdir_raw = info.get("staging_dir")
                    entry_sdir = Path(sdir_raw) if isinstance(sdir_raw, str) else None
                    has_protected_in_sdir = False
                    if (
                        entry_sdir is not None
                        and entry_sdir.is_dir()
                        and _safe_within(entry_sdir, staging_root)
                    ):
                        for child in sorted(
                            entry_sdir.rglob("*"),
                            key=lambda p: len(p.parts),
                            reverse=True,
                        ):
                            if child.is_dir():
                                try:
                                    child.rmdir()
                                except OSError:
                                    pass
                                continue
                            if _is_symlink_or_junction(child):
                                continue
                            if str(_normalize_resolved(child)).casefold() in protected:
                                has_protected_in_sdir = True
                                continue
                            if (
                                child.name == ".owner.lock"
                                or _STAGING_OWNED_PART_RE.fullmatch(child.name)
                            ):
                                _try_cleanup_file(child, diagnostics)
                            else:
                                has_protected_in_sdir = True
                        if not has_protected_in_sdir:
                            try:
                                entry_sdir.rmdir()
                            except OSError:
                                pass
                    deferred_paths: list[str] = []
                    for raw_tp in info.get("temp_paths") or ():
                        if not isinstance(raw_tp, str):
                            continue
                        tp = Path(raw_tp)
                        if not _safe_within(tp, directory):
                            continue
                        try:
                            if str(_normalize_resolved(tp)).casefold() in protected:
                                deferred_paths.append(raw_tp)
                                has_protected_in_sdir = True
                                continue
                            if tp.is_file() and not _is_symlink_or_junction(tp):
                                if not _try_cleanup_file(tp, diagnostics):
                                    deferred_paths.append(raw_tp)
                                    has_protected_in_sdir = True
                        except OSError:
                            deferred_paths.append(raw_tp)
                            has_protected_in_sdir = True
                    if has_protected_in_sdir:
                        kept_info = dict(info)
                        kept_info["temp_paths"] = deferred_paths
                        kept[token] = kept_info
                if kept:
                    data["entries"] = kept
                    _write_journal_json(temps_path, data)
                else:
                    try:
                        _unlink_journal_file(temps_path)
                    except OSError as exc:
                        if diagnostics is not None:
                            diagnostics.append(
                                {
                                    "status": "TEMP_CLEANUP_DEFERRED",
                                    "path": str(temps_path),
                                    "error": type(exc).__name__,
                                }
                            )

        # Clean orphaned inactive .staging/<32hex> dirs (e.g. crash before .si-temps.json written)
        if staging_root.is_dir() and _safe_within(staging_root, records_dir):
            for sdir in list(staging_root.iterdir()):
                if (
                    not sdir.is_dir()
                    or _is_symlink_or_junction(sdir)
                    or not _STAGING_TOKEN_RE.fullmatch(sdir.name)
                ):
                    continue
                if (
                    sdir.name in local_active_tokens
                    or sdir.name in active_staging_tokens_on_disk
                ):
                    continue
                if _is_owner_lock_held(sdir / ".owner.lock"):
                    has_any_active_owner = True
                    continue
                has_protected_in_sdir = False
                for child in sorted(
                    sdir.rglob("*"), key=lambda p: len(p.parts), reverse=True
                ):
                    if child.is_dir():
                        try:
                            child.rmdir()
                        except OSError:
                            pass
                        continue
                    if _is_symlink_or_junction(child):
                        continue
                    if str(_normalize_resolved(child)).casefold() in protected:
                        has_protected_in_sdir = True
                        continue
                    if child.name == ".owner.lock" or _STAGING_OWNED_PART_RE.fullmatch(
                        child.name
                    ):
                        _try_cleanup_file(child, diagnostics)
                    else:
                        has_protected_in_sdir = True
                if not has_protected_in_sdir:
                    try:
                        sdir.rmdir()
                    except OSError:
                        pass
            if not any(staging_root.iterdir()):
                try:
                    staging_root.rmdir()
                except OSError:
                    pass

        with _TEMP_REGISTRY_LOCK:
            active_parts = set(_ACTIVE_JOURNAL_PARTS)
            active_invs = set(_ACTIVE_INVENTORY_STAGING)

        # If any concurrent owner lock is active on this records_dir, do not reclaim
        # unbound .part files that could belong to the active worker.
        if has_any_active_owner:
            return

        if records_dir.is_dir() and _safe_within(records_dir, directory):
            inv_part_re = (
                re.compile(
                    re.escape(f"{inventory_stem}.si-inventory.json.")
                    + r"[0-9a-f]{32}\.part$"
                )
                if inventory_stem
                else re.compile(r"^.+?\.si-inventory\.json\.[0-9a-f]{32}\.part$")
            )
            inv_key = (
                str(
                    _normalize_resolved(
                        records_dir / f"{inventory_stem}.si-inventory.json"
                    )
                ).casefold()
                if inventory_stem
                else None
            )
            for p in list(records_dir.iterdir()):
                if not p.is_file() or _is_symlink_or_junction(p):
                    continue
                p_key = str(_normalize_resolved(p)).casefold()
                if p_key in protected or p_key in active_parts:
                    continue
                is_target_part = False
                if inv_part_re.fullmatch(p.name):
                    if inv_key is None or (
                        inv_key not in protected and inv_key not in active_invs
                    ):
                        is_target_part = True
                elif _TEMPS_PART_RE.fullmatch(p.name):
                    is_target_part = True
                elif _ATTACHMENT_PART_RE.fullmatch(p.name):
                    is_target_part = True
                elif _SIDECAR_PART_RE.fullmatch(p.name):
                    is_target_part = True
                if is_target_part and _is_an_json_part_content(p):
                    _try_cleanup_file(p, diagnostics)
                elif p.name.endswith(".part"):
                    if not is_target_part and _is_an_json_part_content(p):
                        continue
                    if diagnostics is not None:
                        diagnostics.append(
                            {
                                "status": "FOREIGN_PART_RETAINED",
                                "filename": p.name,
                                "reason": "unowned_or_foreign_part",
                            }
                        )

        commits_dir = records_dir / ".commits"
        if commits_dir.is_dir() and _safe_within(commits_dir, records_dir):
            for p in list(commits_dir.iterdir()):
                if not p.is_file() or _is_symlink_or_junction(p):
                    continue
                p_key = str(_normalize_resolved(p)).casefold()
                if p_key in protected or p_key in active_parts:
                    continue
                if _COMMIT_PART_RE.fullmatch(p.name) and _is_an_json_part_content(p):
                    _try_cleanup_file(p, diagnostics)
                elif p.name.endswith(".part") and diagnostics is not None:
                    diagnostics.append(
                        {
                            "status": "FOREIGN_PART_RETAINED",
                            "filename": p.name,
                            "reason": "unowned_or_foreign_part",
                        }
                    )

        if directory.is_dir():
            for p in list(directory.iterdir()):
                if not p.is_file() or _is_symlink_or_junction(p):
                    continue
                p_key = str(_normalize_resolved(p)).casefold()
                if p_key in protected or p_key in active_parts:
                    continue
                if (
                    _STANDALONE_PART_RE.fullmatch(p.name)
                    or _SIDECAR_PART_RE.fullmatch(p.name)
                ) and _is_an_json_part_content(p):
                    _try_cleanup_file(p, diagnostics)
                elif p.name.endswith(".part") and diagnostics is not None:
                    diagnostics.append(
                        {
                            "status": "FOREIGN_PART_RETAINED",
                            "filename": p.name,
                            "reason": "unowned_or_foreign_part",
                        }
                    )


def _collect_commit_temp_paths(commits_dir: Path, records_dir: Path) -> set[str]:
    temps: set[str] = set()
    with _journal_lock(records_dir):
        if not commits_dir.is_dir() or not _safe_within(commits_dir, records_dir):
            return temps
        for commit_file in list(commits_dir.glob("*.commit.json")):
            if _is_symlink_or_junction(commit_file):
                continue
            try:
                cdata = _read_journal_json(commit_file)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                continue
            if isinstance(cdata, dict):
                for key in ("temp_path", "staged_receipt_path"):
                    val = cdata.get(key)
                    if isinstance(val, str) and val:
                        temps.add(val)
    return temps


def _commit_receipt_matches(
    receipt: dict[str, Any],
    *,
    main,
    role: str,
    expected_sha: str,
) -> bool:
    if receipt.get("schema") not in {_SCHEMA, _LOCAL_ATTACHMENT_SCHEMA}:
        return False
    if receipt.get("role") != role or receipt.get("sha256") != expected_sha:
        return False
    parent = receipt.get("parent")
    if not isinstance(parent, dict):
        return False
    if (
        parent.get("pdf_sha256") != main.pdf_sha256
        or parent.get("article_id") != main.article_id
        or parent.get("sidecar_sha256") != main.sidecar_sha256
    ):
        return False
    if (
        "doi" in parent
        and parent["doi"] is not None
        and not isinstance(parent["doi"], str)
    ):
        return False
    if receipt.get("schema") == _SCHEMA:
        if (main.doi or parent.get("doi")) and _doi_key(parent.get("doi")) != _doi_key(
            main.doi
        ):
            return False
    elif isinstance(parent.get("doi"), str) and parent["doi"].strip() and main.doi:
        if _doi_key(parent["doi"]) != _doi_key(main.doi):
            return False
    return True


def _recover_incomplete_commits(
    main,
    directory: Path,
    records_dir: Path,
    library,
    diagnostics: list[dict[str, Any]],
) -> None:
    commits_dir = records_dir / ".commits"
    active_commit_temps = _collect_commit_temp_paths(commits_dir, records_dir)
    snapshots: list[tuple[Path, dict[str, Any]]] = []
    with _journal_lock(records_dir, diagnostics=diagnostics):
        if commits_dir.is_dir() and _safe_within(commits_dir, records_dir):
            for commit_file in sorted(commits_dir.glob("*.commit.json")):
                if _is_symlink_or_junction(commit_file):
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "commit_file_is_symlink",
                            "needs_review": True,
                        }
                    )
                    continue
                try:
                    cdata = _read_journal_json(commit_file)
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "corrupt_commit_journal",
                            "needs_review": True,
                        }
                    )
                    continue
                if not isinstance(cdata, dict) or cdata.get("schema") != _COMMIT_SCHEMA:
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "invalid_commit_schema",
                            "needs_review": True,
                        }
                    )
                    continue
                parent = cdata.get("parent")
                if not isinstance(parent, dict):
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_path": str(commit_file),
                            "reason": "missing_commit_parent",
                            "needs_review": True,
                        }
                    )
                    continue
                # Strictly scope recovery to commits owned by `main`.
                if (
                    parent.get("pdf_sha256") != main.pdf_sha256
                    or parent.get("article_id") != main.article_id
                    or parent.get("sidecar_sha256") != main.sidecar_sha256
                    or (
                        (main.doi or parent.get("doi"))
                        and (
                            not isinstance(parent.get("doi"), (str, type(None)))
                            or _doi_key(parent.get("doi")) != _doi_key(main.doi)
                        )
                    )
                ):
                    continue
                snapshots.append((commit_file, cdata))

    dir_root = _normalize_resolved(directory.resolve())
    rec_root = _normalize_resolved(records_dir.resolve())
    commit_roots = (dir_root, rec_root)

    for commit_file, cdata in snapshots:
        if cdata.get("stage") in {"CONFLICT_PRESERVED", "UNPROVEN_COMMIT_ARTIFACT"}:
            diagnostics.append(
                {
                    "status": "UNPROVEN_COMMIT_ARTIFACT",
                    "commit_id": cdata.get("commit_id"),
                    "target_path": cdata.get("target_path"),
                    "reason": "conflict_preserved",
                    "needs_review": True,
                }
            )
            continue

        raw_target = cdata.get("target_path")
        raw_record = cdata.get("receipt_path")
        raw_temp = cdata.get("temp_path")
        expected_sha = cdata.get("sha256")
        role = cdata.get("role")
        receipt = cdata.get("receipt")
        if (
            not isinstance(raw_target, str)
            or not isinstance(raw_record, str)
            or not isinstance(raw_temp, str)
            or not isinstance(expected_sha, str)
            or not isinstance(role, str)
            or not isinstance(receipt, dict)
        ):
            diagnostics.append(
                {
                    "status": "UNPROVEN_COMMIT_ARTIFACT",
                    "commit_path": str(commit_file),
                    "reason": "incomplete_commit_fields",
                    "needs_review": True,
                }
            )
            continue

        target_path = Path(raw_target)
        record_path = Path(raw_record)
        temp_path = Path(raw_temp)
        if (
            not _safe_within(target_path, directory)
            or not _safe_within(record_path, records_dir)
            or not _safe_within(temp_path, directory)
        ):
            diagnostics.append(
                {
                    "status": "UNPROVEN_COMMIT_ARTIFACT",
                    "commit_id": cdata.get("commit_id"),
                    "target_path": raw_target,
                    "reason": "unsafe_commit_paths",
                    "needs_review": True,
                }
            )
            cdata["stage"] = "CONFLICT_PRESERVED"
            with _journal_lock(records_dir, diagnostics=diagnostics):
                _write_journal_json(commit_file, cdata)
            continue

        if target_path.exists() or _is_symlink_or_junction(target_path):
            valid_target = False
            if (
                not _is_symlink_or_junction(target_path)
                and target_path.is_file()
                and sha256_file(target_path) == expected_sha
            ):
                suffix = target_path.suffix.lower()
                if suffix in _SUFFIXES:
                    try:
                        _validate_attachment(target_path, suffix)
                        valid_target = True
                    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                        valid_target = False
            if not valid_target:
                # NEVER overwrite or delete target_path on conflict!
                if temp_path.is_file() and _safe_within(
                    temp_path, records_dir / ".staging"
                ):
                    _try_cleanup_file(temp_path, diagnostics)
                active_commit_temps.discard(raw_temp)
                cdata["stage"] = "CONFLICT_PRESERVED"
                with _journal_lock(records_dir, diagnostics=diagnostics):
                    _write_journal_json(commit_file, cdata)
                diagnostics.append(
                    {
                        "status": "UNPROVEN_COMMIT_ARTIFACT",
                        "commit_id": cdata.get("commit_id"),
                        "target_path": str(target_path),
                        "reason": "target_hash_or_format_mismatch",
                        "needs_review": True,
                    }
                )
                continue

            # Case 1: target exists with exact verified SHA and valid format -> verify/recover sidecar, receipt, library
            conflict_reason: str | None = None
            raw_pdf_sidecar = cdata.get("pdf_sidecar_path")
            if isinstance(raw_pdf_sidecar, str) and raw_pdf_sidecar:
                sidecar_p = Path(raw_pdf_sidecar)
                if not _safe_within(sidecar_p, records_dir) or _is_symlink_or_junction(
                    sidecar_p
                ):
                    conflict_reason = "unsafe_pdf_sidecar_path"
                else:
                    sidecar_valid = False
                    sidecar_conflict = False
                    if sidecar_p.exists():
                        try:
                            gated_sidecar = validate_parser_input(
                                target_path, sidecar_path=sidecar_p
                            )
                            if (
                                gated_sidecar.document_role == "SUPPLEMENT"
                                and gated_sidecar.parent
                                and gated_sidecar.parent.get("pdf_sha256")
                                == main.pdf_sha256
                                and gated_sidecar.parent.get("article_id")
                                == main.article_id
                            ):
                                sidecar_valid = True
                            else:
                                sidecar_conflict = True
                        except (OSError, ValueError):
                            try:
                                raw_sc = json.loads(
                                    sidecar_p.read_text(encoding="utf-8"),
                                    parse_constant=_reject_json_constant,
                                )
                                if isinstance(raw_sc, dict) and raw_sc.get("schema"):
                                    sidecar_conflict = True
                            except (
                                OSError,
                                UnicodeError,
                                json.JSONDecodeError,
                                ValueError,
                            ):
                                # Incomplete/corrupt sidecar from interrupted commit: safe to unlink and rebuild
                                sidecar_conflict = False
                    if sidecar_conflict:
                        conflict_reason = "pdf_sidecar_conflict"
                    elif not sidecar_valid:
                        with _journal_lock(records_dir, diagnostics=diagnostics):
                            if sidecar_p.exists():
                                _unlink_journal_file(sidecar_p)
                            register_local_pdf(
                                target_path,
                                output_dir=directory,
                                title=f"{main.title or main.doi} — Supplementary Information",
                                role="SUPPLEMENT",
                                parent_pdf=main.pdf_path,
                                parent_sidecar=main.sidecar_path,
                            )
                            validate_parser_input(target_path, sidecar_path=sidecar_p)

            if conflict_reason is None:
                rc_check = verify_attachment_receipt_file(
                    record_path,
                    expected_parent=main,
                    expected_role=role,
                    expected_sha256=expected_sha,
                    file_path=target_path,
                    roots=commit_roots,
                    standalone=False,
                )
                if not rc_check["valid"]:
                    if rc_check["issue"] in {"MISSING_RECEIPT", "INVALID_RECEIPT"}:
                        # Only overwrite missing or genuinely incomplete/unparseable receipt when commit proves ownership
                        existing_valid_conflict = False
                        if record_path.exists() and not _is_symlink_or_junction(
                            record_path
                        ):
                            try:
                                existing_json = json.loads(
                                    record_path.read_text(encoding="utf-8"),
                                    parse_constant=_reject_json_constant,
                                )
                                if isinstance(
                                    existing_json, dict
                                ) and existing_json.get("schema") in {
                                    _SCHEMA,
                                    _LOCAL_ATTACHMENT_SCHEMA,
                                }:
                                    existing_valid_conflict = True
                            except (
                                OSError,
                                UnicodeError,
                                json.JSONDecodeError,
                                ValueError,
                            ):
                                existing_valid_conflict = False
                        if existing_valid_conflict:
                            conflict_reason = "conflicting_receipt_preserved"
                        elif not _commit_receipt_matches(
                            receipt, main=main, role=role, expected_sha=expected_sha
                        ):
                            conflict_reason = "commit_receipt_invalid"
                        else:
                            _write_verified_atomic_json(
                                record_path,
                                receipt,
                                allow_overwrite=True,
                                diagnostics=diagnostics,
                            )
                            recheck = verify_attachment_receipt_file(
                                record_path,
                                expected_parent=main,
                                expected_role=role,
                                expected_sha256=expected_sha,
                                file_path=target_path,
                                roots=commit_roots,
                                standalone=False,
                            )
                            if not recheck["valid"]:
                                conflict_reason = str(
                                    recheck["issue"] or "receipt_reverify_failed"
                                )
                    else:
                        conflict_reason = str(
                            rc_check["issue"] or "conflicting_receipt_preserved"
                        )

            if conflict_reason is not None:
                if temp_path.is_file() and _safe_within(
                    temp_path, records_dir / ".staging"
                ):
                    _try_cleanup_file(temp_path, diagnostics)
                active_commit_temps.discard(raw_temp)
                cdata["stage"] = "CONFLICT_PRESERVED"
                with _journal_lock(records_dir, diagnostics=diagnostics):
                    _write_journal_json(commit_file, cdata)
                diagnostics.append(
                    {
                        "status": "UNPROVEN_COMMIT_ARTIFACT",
                        "commit_id": cdata.get("commit_id"),
                        "target_path": str(target_path),
                        "reason": conflict_reason,
                        "needs_review": True,
                    }
                )
                continue

            if library is not None:
                library_unavailable_error: str | None = None
                try:
                    library.register_attachment(
                        main.pdf_path,
                        target_path,
                        role=role,
                        source_record=record_path,
                    )
                    if hasattr(library, "attachment_bindings_snapshot"):
                        bindings = library.attachment_bindings_snapshot()
                        rec_resolved_key = str(
                            _normalize_resolved(record_path.resolve())
                        ).casefold()
                        tgt_resolved_key = str(
                            _normalize_resolved(target_path.resolve())
                        ).casefold()
                        lib_root_p = (
                            Path(library.root)
                            if getattr(library, "root", None) is not None
                            else None
                        )
                        verified_binding = False
                        for b in bindings.values():
                            if not isinstance(b, dict):
                                continue
                            bp_raw = b.get("path")
                            bs_raw = b.get("source")
                            bp = (
                                (lib_root_p / bp_raw)
                                if isinstance(bp_raw, str)
                                and not Path(bp_raw).is_absolute()
                                and lib_root_p is not None
                                else (Path(bp_raw) if isinstance(bp_raw, str) else None)
                            )
                            bs = (
                                (lib_root_p / bs_raw)
                                if isinstance(bs_raw, str)
                                and not Path(bs_raw).is_absolute()
                                and lib_root_p is not None
                                else (Path(bs_raw) if isinstance(bs_raw, str) else None)
                            )
                            if (
                                bp is not None
                                and str(_normalize_resolved(bp.resolve())).casefold()
                                == tgt_resolved_key
                                and b.get("sha256") == expected_sha
                                and b.get("role") == role
                                and (
                                    bs is None
                                    or str(_normalize_resolved(bs.resolve())).casefold()
                                    == rec_resolved_key
                                )
                            ):
                                verified_binding = True
                                break
                        if not verified_binding:
                            raise ValueError(
                                "library_attachment_binding_verification_failed"
                            )
                except ValueError as lib_val_exc:
                    msg = str(lib_val_exc)
                    msg_cf = msg.casefold()
                    is_conflict = (
                        "不能重复登记" in msg
                        or "different parent" in msg_cf
                        or "conflict" in msg_cf
                        or "library_attachment_binding_verification_failed" in msg_cf
                    )
                    if is_conflict:
                        conflict_reason = "library_binding_conflict"
                    else:
                        library_unavailable_error = type(lib_val_exc).__name__
                except (
                    OSError,
                    UnicodeError,
                    json.JSONDecodeError,
                    TypeError,
                    KeyError,
                    AttributeError,
                ) as lib_exc:
                    library_unavailable_error = type(lib_exc).__name__

                if library_unavailable_error is not None:
                    diagnostics.append(
                        {
                            "status": "LIBRARY_UNAVAILABLE",
                            "commit_id": cdata.get("commit_id"),
                            "path": str(target_path),
                            "error": library_unavailable_error,
                            "needs_review": True,
                        }
                    )
                    continue

                if conflict_reason is not None:
                    if temp_path.is_file() and _safe_within(
                        temp_path, records_dir / ".staging"
                    ):
                        _try_cleanup_file(temp_path, diagnostics)
                    active_commit_temps.discard(raw_temp)
                    cdata["stage"] = "CONFLICT_PRESERVED"
                    with _journal_lock(records_dir, diagnostics=diagnostics):
                        _write_journal_json(commit_file, cdata)
                    diagnostics.append(
                        {
                            "status": "UNPROVEN_COMMIT_ARTIFACT",
                            "commit_id": cdata.get("commit_id"),
                            "target_path": str(target_path),
                            "reason": conflict_reason,
                            "needs_review": True,
                        }
                    )
                    continue

            # Step 7: unlink temp & staged_receipt BEFORE unlinking commit_file
            if temp_path.is_file() and _safe_within(temp_path, directory):
                _unlink_journal_file(temp_path)
            raw_staged_rec = cdata.get("staged_receipt_path")
            if isinstance(raw_staged_rec, str) and raw_staged_rec:
                srp = Path(raw_staged_rec)
                if _safe_within(srp, directory) and srp.is_file():
                    _unlink_journal_file(srp)
            active_commit_temps.discard(raw_temp)
            with _journal_lock(records_dir, diagnostics=diagnostics):
                _unlink_journal_file(commit_file)
            diagnostics.append(
                {
                    "status": "RECOVERED_INCOMPLETE_COMMIT",
                    "commit_id": cdata.get("commit_id"),
                    "path": str(target_path),
                    "source_record": str(record_path),
                }
            )
        else:
            # Case 2: target missing -> clean temp_path & staged_receipt first, then unlink commit_file
            if temp_path.is_file() and _safe_within(temp_path, directory):
                _unlink_journal_file(temp_path)
            raw_staged_rec = cdata.get("staged_receipt_path")
            if isinstance(raw_staged_rec, str) and raw_staged_rec:
                srp = Path(raw_staged_rec)
                if _safe_within(srp, directory) and srp.is_file():
                    _unlink_journal_file(srp)
            active_commit_temps.discard(raw_temp)
            with _journal_lock(records_dir, diagnostics=diagnostics):
                _unlink_journal_file(commit_file)

    with _journal_lock(records_dir, diagnostics=diagnostics):
        if commits_dir.is_dir() and not any(commits_dir.iterdir()):
            try:
                commits_dir.rmdir()
            except OSError:
                pass

    _cleanup_stale_temps(
        directory,
        records_dir,
        active_commit_temps=active_commit_temps,
        inventory_stem=main.pdf_path.stem,
        diagnostics=diagnostics,
    )


def _load_historical_inventory_and_deliveries(
    main,
    directory: Path,
    records_dir: Path,
    library,
    diagnostics: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    historical_inventory: dict[str, Any] | None = None
    inv_path = records_dir / f"{main.pdf_path.stem}.si-inventory.json"
    if inv_path.exists() or _is_symlink_or_junction(inv_path):
        if _safe_within(inv_path, records_dir) and inv_path.is_file():
            try:
                parsed = json.loads(
                    inv_path.read_text(encoding="utf-8"),
                    parse_constant=_reject_json_constant,
                )
                validated_inv, _ = validate_inventory_payload(
                    parsed, expected_doi=main.doi
                )
                if validated_inv is not None:
                    historical_inventory = validated_inv
                else:
                    diagnostics.append(
                        {
                            "status": "HISTORICAL_INVENTORY_INVALID",
                            "path": str(inv_path),
                        }
                    )
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                diagnostics.append(
                    {
                        "status": "HISTORICAL_INVENTORY_INVALID",
                        "path": str(inv_path),
                    }
                )

    hist_id_by_url_role: dict[tuple[str, str], str] = {}
    hist_id_by_sha_role: dict[tuple[str, str], str] = {}
    if isinstance(historical_inventory, dict):
        for e in historical_inventory.get("entries") or ():
            if not isinstance(e, dict) or not isinstance(e.get("id"), str):
                continue
            role = e.get("role")
            url_sha = e.get("source_url_sha256")
            if isinstance(role, str) and isinstance(url_sha, str) and url_sha:
                hist_id_by_url_role.setdefault((role, url_sha), e["id"])
            deliv = e.get("delivery")
            if (
                isinstance(deliv, dict)
                and isinstance(deliv.get("sha256"), str)
                and isinstance(role, str)
            ):
                hist_id_by_sha_role.setdefault((role, deliv["sha256"]), e["id"])

    verified: list[dict[str, Any]] = []
    seen_receipts: set[str] = set()
    receipts: list[tuple[Path, Path]] = []
    if records_dir.is_dir() and _safe_within(records_dir, directory):
        for receipt_path in sorted(records_dir.glob("*.attachment.json")):
            receipts.append(
                (
                    receipt_path,
                    directory / receipt_path.name.removesuffix(".attachment.json"),
                )
            )
    if library is not None and hasattr(library, "scan"):
        try:
            scan_items = (library.scan() or {}).get("items") or ()
        except Exception:
            scan_items = ()
        for paper in scan_items:
            if not isinstance(paper, dict):
                continue
            if paper.get("pdf_sha256") != main.pdf_sha256:
                continue
            if paper.get("article_id") and paper.get("article_id") != main.article_id:
                continue
            if (
                isinstance(paper.get("sidecar_path"), str)
                and Path(paper["sidecar_path"]).resolve() != main.sidecar_path.resolve()
            ):
                continue
            for item in paper.get("attachments", []):
                if not isinstance(item, dict):
                    continue
                source = item.get("source")
                if isinstance(source, str) and isinstance(item.get("path"), str):
                    try:
                        receipt_path = library.path(source, existing=True)
                        candidate = library.path(item["path"], existing=True)
                        receipts.append((receipt_path, candidate))
                    except (OSError, ValueError):
                        continue
            break

    dir_root = _normalize_resolved(directory.resolve())
    lib_root_resolved = (
        _normalize_resolved(Path(library.root).resolve())
        if library is not None and getattr(library, "root", None) is not None
        else None
    )
    containment_roots = (
        (dir_root, lib_root_resolved)
        if lib_root_resolved is not None and lib_root_resolved != dir_root
        else (dir_root,)
    )
    for receipt_path, candidate in receipts:
        try:
            rp_key = str(receipt_path.resolve()).casefold()
        except OSError:
            continue
        if rp_key in seen_receipts:
            continue
        try:
            if _is_symlink_or_junction(receipt_path) or _is_symlink_or_junction(
                candidate
            ):
                continue
            in_dir = _safe_within(candidate, directory) and _safe_within(
                receipt_path, records_dir
            )
            in_lib = (
                lib_root_resolved is not None
                and _safe_within(candidate, lib_root_resolved)
                and _safe_within(receipt_path, lib_root_resolved)
            )
            if not (in_dir or in_lib):
                continue
            rv = verify_attachment_receipt_file(
                receipt_path,
                expected_parent=main,
                file_path=candidate,
                roots=containment_roots,
                standalone=False,
            )
            if not rv["valid"] or not isinstance(rv["data"], dict):
                continue
            receipt = rv["data"]
            role = rv["role"]
            expected_sha = rv["sha256"]
            if not isinstance(role, str) or not isinstance(expected_sha, str):
                continue
            validation_meta = rv.get("validation") or {}
            seen_receipts.add(rp_key)
            url_sha = receipt.get("source_url_sha256")
            cid = (
                receipt.get("candidate_id")
                or (
                    hist_id_by_url_role.get((role, url_sha))
                    if isinstance(url_sha, str)
                    else None
                )
                or hist_id_by_sha_role.get((role, expected_sha))
            )
            vh_item: dict[str, Any] = {
                "candidate_id": cid,
                "role": role,
                "sha256": expected_sha,
                "path": str(candidate),
                "source_record": str(receipt_path),
                "source_url": receipt.get("source_url"),
                "source_url_sha256": url_sha,
                "label": receipt.get("link_label"),
                "size_bytes": candidate.stat().st_size,
                "parseable": bool(validation_meta.get("parseable")),
            }
            if "unparseable_reason" in validation_meta:
                vh_item["unparseable_reason"] = validation_meta["unparseable_reason"]
            if "integrity_depth" in validation_meta:
                vh_item["integrity_depth"] = validation_meta["integrity_depth"]
            verified.append(vh_item)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
    return historical_inventory, verified


def _receipt_path(path: Path) -> Path:
    return path.parent / "json" / (path.name + ".attachment.json")


def _write_new_json(
    path: Path,
    payload: dict,
    *,
    records_dir: Path | None = None,
    run_token: str | None = None,
) -> None:
    _write_verified_atomic_json(
        path,
        payload,
        allow_overwrite=False,
        records_dir=records_dir,
        run_token=run_token,
    )


def _known_attachment(
    main, directory: Path, attachment: dict, library=None, *, diagnostics=None
):
    if not directory.is_dir():
        return None
    url_key = hashlib.sha256(attachment["url"].encode()).hexdigest()
    receipts: list[tuple[Path, Path]] = []
    # Library locators remain valid after safe rename/category moves, while the
    # original attachment-source receipt stays immutable at its historical path.
    if library is not None and hasattr(library, "scan"):
        try:
            scan_items = (library.scan() or {}).get("items") or ()
        except Exception:
            scan_items = ()
        for paper in scan_items:
            if not isinstance(paper, dict):
                continue
            if paper.get("pdf_sha256") != main.pdf_sha256:
                continue
            if paper.get("article_id") and paper.get("article_id") != main.article_id:
                continue
            if (
                isinstance(paper.get("sidecar_path"), str)
                and Path(paper["sidecar_path"]).resolve() != main.sidecar_path.resolve()
            ):
                continue
            for item in paper.get("attachments", []):
                if not isinstance(item, dict):
                    continue
                source = item.get("source")
                if isinstance(source, str) and isinstance(item.get("path"), str):
                    try:
                        receipt_path = library.path(source, existing=True)
                        candidate = library.path(item["path"], existing=True)
                        receipts.append((receipt_path, candidate))
                    except (OSError, ValueError):
                        continue
            break
    receipts.extend(
        (receipt_path, directory / receipt_path.name.removesuffix(".attachment.json"))
        for receipt_path in (directory / "json").glob("*.attachment.json")
    )

    records_dir = directory / "json"
    dir_root = _normalize_resolved(directory.resolve())
    lib_root = (
        _normalize_resolved(Path(library.root).resolve())
        if library is not None and getattr(library, "root", None) is not None
        else None
    )
    containment_roots = (
        (dir_root, lib_root)
        if lib_root is not None and lib_root != dir_root
        else (dir_root,)
    )
    for receipt_path, candidate in receipts:
        try:
            in_dir = _safe_within(candidate, directory) and _safe_within(
                receipt_path, records_dir
            )
            in_lib = (
                lib_root is not None
                and _safe_within(candidate, lib_root)
                and _safe_within(receipt_path, lib_root)
            )
            if not (in_dir or in_lib):
                continue
            rv = verify_attachment_receipt_file(
                receipt_path,
                expected_parent=main,
                expected_role=attachment["role"],
                file_path=candidate,
                roots=containment_roots,
                standalone=False,
            )
            if not rv["valid"] or not isinstance(rv["data"], dict):
                rv_data = rv.get("data")
                if (
                    rv.get("file_issue") in {"CORRUPT_FILE", "MISSING_FILE"}
                    and diagnostics is not None
                    and isinstance(rv_data, dict)
                    and (
                        rv_data.get("source_url_sha256") == url_key
                        or bool(attachment.get("expected_md5"))
                    )
                ):
                    diagnostics.append(
                        {
                            "status": "LEGACY_ATTACHMENT_VALIDATION_FAILED",
                            "path": str(candidate),
                            "source_record": str(receipt_path),
                            "error": str(rv.get("file_issue")),
                        }
                    )
                continue
            receipt = rv["data"]
            if receipt.get("schema") != _SCHEMA:
                continue
            if not (
                receipt.get("source_url_sha256") == url_key
                or bool(attachment.get("expected_md5"))
            ):
                continue
            if (
                attachment.get("expected_size") is not None
                and candidate.stat().st_size != attachment["expected_size"]
            ):
                continue
            if attachment.get("expected_md5"):
                with candidate.open("rb") as handle:
                    if (
                        hashlib.file_digest(handle, "md5").hexdigest()
                        != attachment["expected_md5"]
                    ):
                        continue
            validation_meta = rv.get("validation") or {}
            known_item = {
                "status": "REUSED",
                "path": str(candidate),
                "role": receipt["role"],
                "sha256": receipt["sha256"],
                "source_record": str(receipt_path),
                "parseable": bool(validation_meta.get("parseable")),
            }
            if "unparseable_reason" in validation_meta:
                known_item["unparseable_reason"] = validation_meta["unparseable_reason"]
            if "integrity_depth" in validation_meta:
                known_item["integrity_depth"] = validation_meta["integrity_depth"]
            return known_item
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
    return None


def _seed_known_content(
    main, directory: Path, library=None, *, diagnostics=None
) -> dict:
    """Index already-verified attachments for this main article by (role, sha256)."""
    if not directory.is_dir():
        return {}
    receipts = [
        (receipt_path, directory / receipt_path.name.removesuffix(".attachment.json"))
        for receipt_path in (directory / "json").glob("*.attachment.json")
    ]
    if library is not None and hasattr(library, "scan"):
        try:
            scan_items = (library.scan() or {}).get("items") or ()
        except Exception:
            scan_items = ()
        for paper in scan_items:
            if not isinstance(paper, dict):
                continue
            if paper.get("pdf_sha256") != main.pdf_sha256:
                continue
            if paper.get("article_id") and paper.get("article_id") != main.article_id:
                continue
            if (
                isinstance(paper.get("sidecar_path"), str)
                and Path(paper["sidecar_path"]).resolve() != main.sidecar_path.resolve()
            ):
                continue
            for item in paper.get("attachments", []):
                if not isinstance(item, dict):
                    continue
                source = item.get("source")
                if isinstance(source, str) and isinstance(item.get("path"), str):
                    try:
                        receipts.append(
                            (
                                library.path(source, existing=True),
                                library.path(item["path"], existing=True),
                            )
                        )
                    except (OSError, ValueError):
                        continue
            break

    records_dir = directory / "json"
    dir_root = _normalize_resolved(directory.resolve())
    lib_root = (
        _normalize_resolved(Path(library.root).resolve())
        if library is not None and getattr(library, "root", None) is not None
        else None
    )
    containment_roots = (
        (dir_root, lib_root)
        if lib_root is not None and lib_root != dir_root
        else (dir_root,)
    )
    by_content = {}
    for receipt_path, candidate in receipts:
        try:
            in_dir = _safe_within(candidate, directory) and _safe_within(
                receipt_path, records_dir
            )
            in_lib = (
                lib_root is not None
                and _safe_within(candidate, lib_root)
                and _safe_within(receipt_path, lib_root)
            )
            if not (in_dir or in_lib):
                continue
            rv = verify_attachment_receipt_file(
                receipt_path,
                expected_parent=main,
                file_path=candidate,
                roots=containment_roots,
                standalone=False,
            )
            if not rv["valid"] or not isinstance(rv["data"], dict):
                if (
                    rv.get("file_issue") in {"CORRUPT_FILE", "MISSING_FILE"}
                    and diagnostics is not None
                ):
                    diagnostics.append(
                        {
                            "status": "LEGACY_ATTACHMENT_VALIDATION_FAILED",
                            "path": str(candidate),
                            "source_record": str(receipt_path),
                            "error": str(rv.get("file_issue")),
                        }
                    )
                continue
            receipt = rv["data"]
            key = (receipt["role"], receipt["sha256"])
            if key in by_content:
                continue
            validation_meta = rv.get("validation") or {}
            entry = {
                "status": "REUSED",
                "path": str(candidate),
                "role": receipt["role"],
                "sha256": receipt["sha256"],
                "source_record": str(receipt_path),
                "parseable": bool(validation_meta.get("parseable")),
            }
            if "unparseable_reason" in validation_meta:
                entry["unparseable_reason"] = validation_meta["unparseable_reason"]
            if "integrity_depth" in validation_meta:
                entry["integrity_depth"] = validation_meta["integrity_depth"]
            by_content[key] = entry
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
    return by_content


def _attachment_url_allowed(source_page, url, attachment=None):
    from .supplement_repositories import _BASIS as PMC_BASIS
    from .supplement_repositories import file_url_allowed as pmc_file_allowed

    if attachment and attachment.get("association_basis") == PMC_BASIS:
        return pmc_file_allowed(url, attachment)
    if attachment and attachment.get("url"):
        from .supplement_plos import storage_url_allowed

        if storage_url_allowed(attachment["url"], url):
            return True
    from .supplement_figshare import BASIS, PUBLISHER_BASIS, file_url_allowed

    if attachment and attachment.get("association_basis") in {BASIS, PUBLISHER_BASIS}:
        return file_url_allowed(url, attachment)
    return _official_link(source_page, url)


def _retrieve_official_file(
    url,
    *,
    source_page,
    attachment=None,
    diagnostics=None,
    allow_fake_ip: bool = False,
    cancel_check=None,
    cancel_event=None,
    register_cancel_hook=None,
    **kwargs,
):
    """Reuse the streaming transport, rejecting off-publisher redirects before HTTP."""
    if type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")

    class OfficialClient(httpx.Client):
        def stream(self, method, target, *args, **request_options):
            if not _attachment_url_allowed(source_page, str(target), attachment):
                raise ValueError("attachment_redirect_host_not_covered")
            # Public hotlink checks may require the verified article page.
            # Send no query tokens and no browser/session cookies.
            parts = urlsplit(source_page)
            headers = dict(request_options.pop("headers", {}))
            if parts.scheme == "https" and parts.hostname:
                headers["Referer"] = f"https://{parts.netloc}{parts.path}"
            request_options["headers"] = headers
            return super().stream(method, target, *args, **request_options)

    def response_observed(response):
        if diagnostics is not None:
            from .supplement_formats import response_filename_suffix

            suffix = response_filename_suffix(
                response.headers.get("content-disposition")
            )
            diagnostics.append(
                {
                    "status": "HTTP_FILE_RESPONSE",
                    "http_status": response.status_code,
                    "url": redact_url_for_record(str(response.url)),
                    "content_type": response.headers.get("content-type"),
                    "content_length": response.headers.get("content-length"),
                    "filename_extension": suffix if suffix in _SUFFIXES else None,
                }
            )

    extra_transport_kwargs: dict[str, Any] = {}
    if cancel_check is not None:
        extra_transport_kwargs["cancel_check"] = cancel_check
    if cancel_event is not None:
        extra_transport_kwargs["cancel_event"] = cancel_event
    if register_cancel_hook is not None:
        extra_transport_kwargs["register_cancel_hook"] = register_cancel_hook

    with OfficialClient(
        follow_redirects=False, event_hooks={"response": [response_observed]}
    ) as client:
        unregister = None
        if callable(register_cancel_hook):
            try:
                unregister = register_cancel_hook(client.close)
            except Exception:
                unregister = None
        try:
            return retrieve_to_temp(
                url,
                client=client,
                allow_fake_ip=allow_fake_ip,
                **extra_transport_kwargs,
                **kwargs,
            )
        finally:
            if callable(unregister):
                try:
                    unregister()
                except Exception:
                    pass


def _source_page_candidates(sidecar, doi):
    from .supplements_browser import _is_sso_or_auth_url, _looks_like_pdf_url

    pages = []
    for url in (
        sidecar.get("access", {}).get("source_page_url"),
        sidecar.get("candidate", {}).get("url"),
    ):
        if not url or _is_sso_or_auth_url(url):
            continue
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold()
        if parsed.scheme not in {"https", "http"} or not host:
            continue
        pii = re.fullmatch(r"/retrieve/pii/(S(?:\d+|\d{7}X\d{8}))", parsed.path)
        elsevier_pii = re.search(
            r"(?:1-s2\.0-|/pii/)(S(?:\d+|\d{7}X\d{8}))(?:/|$)", parsed.path
        )
        if host == "linkinghub.elsevier.com" and pii:
            pages.append("https://www.sciencedirect.com/science/article/pii/" + pii[1])
        elif elsevier_pii and (
            _under(host, "sciencedirect.com")
            or _under(host, "sciencedirectassets.com")
            or _under(host, "elsevier.com")
            or _under(host, "els-cdn.com")
        ):
            pages.append(
                "https://www.sciencedirect.com/science/article/pii/" + elsevier_pii[1]
            )
        elif any(_under(host, d) for d in ("wiley.com", "acs.org", "science.org")):
            pages.append(f"{parsed.scheme}://{parsed.netloc}/doi/{doi}")
        elif _under(host, "nature.com") and parsed.path.endswith(".pdf"):
            pages.append(f"{parsed.scheme}://{parsed.netloc}{parsed.path[:-4]}")
        elif _under(host, "springer.com") and parsed.path.startswith("/content/pdf/"):
            pages.append(f"{parsed.scheme}://{parsed.netloc}/article/{doi}")
        elif _under(host, "rsc.org"):
            match = re.fullmatch(
                r"/en/content/(?:articlelanding|articlehtml|articlepdf)/(\d{4}/[^/]+/[^/]+)/?",
                parsed.path,
                re.I,
            )
            if (
                match
                and doi.startswith("10.1039/")
                and match[1].rsplit("/", 1)[1].casefold() == doi.split("/", 1)[1]
            ):
                # Preserve the official landing route supplied by metadata;
                # a derived legacy full-text route may have a different gate.
                if (
                    not _looks_like_pdf_url(url)
                    and "/articlepdf/" not in parsed.path.casefold()
                ):
                    pages.append(url)
                for route in ("articlehtml", "articlelanding"):
                    pages.append(
                        f"{parsed.scheme}://{parsed.netloc}/en/content/{route}/{match[1]}"
                    )
            elif not _looks_like_pdf_url(url):
                pages.append(url)
        elif re.search(r"/(?:pdf|epdf|pdfdirect)/?$", parsed.path, re.I):
            # Main-file endpoints often replace the initiating page with blank
            # after native delivery. Recover the article route, not that tab.
            path = re.sub(r"/(?:pdf|epdf|pdfdirect)/?$", "", parsed.path, flags=re.I)
            pages.append(f"{parsed.scheme}://{parsed.netloc}{path}")
        elif (
            sidecar.get("candidate", {}).get("host_type") == "publisher"
            and sidecar.get("candidate", {}).get("url_type") == "landing_page"
        ) or url == sidecar.get("access", {}).get("source_page_url"):
            if not _looks_like_pdf_url(url):
                pages.append(url)
    pages.append("https://doi.org/" + doi)
    return list(dict.fromkeys(pages))


def _is_attachment_too_large(error):
    return (
        isinstance(error, AcquisitionTooLargeError)
        or str(error) == "attachment_exceeds_byte_limit"
    )


def _oversized_attachment(attachment, *, max_bytes, size_bytes=None):
    """A policy skip is recorded without pretending a file was downloaded."""
    return {
        "status": "SKIPPED_TOO_LARGE",
        "role": attachment["role"],
        "label": attachment.get("label"),
        "size_bytes": size_bytes
        if size_bytes is not None
        else attachment.get("expected_size"),
        "limit_bytes": max_bytes,
        "source_url": redact_url_for_record(attachment["url"]),
        "source_page": redact_url_for_record(attachment["page"]),
        "error": "attachment_exceeds_byte_limit",
        "downloaded": False,
    }


def supplement_outcome(
    items,
    errors,
    *,
    truncated=False,
    discovery=None,
    inventory=None,
    inventory_persisted=True,
    evidence_check=None,
):
    """One completion contract for independent and article-bound acquisition."""
    return finalize_si_outcome(
        items,
        errors,
        truncated=truncated,
        discovery=discovery,
        inventory=inventory,
        inventory_persisted=inventory_persisted,
        evidence_check=evidence_check,
    )


def validate_downloaded_attachment(resource, attachment, *, max_bytes, diagnostics=()):
    """One transport/format/manifest gate for bound and DOI-only attachments."""
    temporary = Path(resource.local_path)
    if not _attachment_url_allowed(
        attachment["page"], resource.final_url, attachment
    ) or any(
        not _attachment_url_allowed(attachment["page"], hop.to_url, attachment)
        for hop in getattr(resource, "redirects", ())
    ):
        raise ValueError("attachment_redirect_host_not_covered")
    if temporary.stat().st_size > max_bytes:
        raise ValueError("attachment_exceeds_byte_limit")
    if (
        attachment.get("expected_size") is not None
        and temporary.stat().st_size != attachment["expected_size"]
    ):
        raise ValueError("official_attachment_size_mismatch")
    if attachment.get("expected_md5"):
        with temporary.open("rb") as check:
            if (
                hashlib.file_digest(check, "md5").hexdigest()
                != attachment["expected_md5"]
            ):
                raise ValueError("official_attachment_checksum_mismatch")
    from .supplement_formats import resolve_extension

    delivered_suffix = Path(unquote(urlsplit(resource.final_url).path)).suffix.lower()
    header_suffix = next(
        (
            d.get("filename_extension")
            for d in reversed(diagnostics)
            if d.get("status") == "HTTP_FILE_RESPONSE"
        ),
        None,
    )
    extension = resolve_extension(
        temporary,
        attachment["extension"]
        or (header_suffix if header_suffix in _SUFFIXES else "")
        or (delivered_suffix if delivered_suffix in _SUFFIXES else ""),
        getattr(resource, "content_type", None),
    )
    validation = _validate_attachment(temporary, extension)
    validation.update(
        declared_extension=attachment["extension"],
        detected_extension=extension,
        extension_corrected=bool(
            attachment["extension"] and attachment["extension"] != extension
        ),
        executed=False,
    )
    attachment["extension"] = extension
    return validation


def _call_checkpoint(context, pump=None):
    fn = context.checkpoint
    if pump is not None:
        try:
            sig = inspect.signature(fn)
            accepts_pump = "pump" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_pump = True
        if accepts_pump:
            return fn(pump=pump)
    return fn()


def _raise_if_cancelled(
    context=None,
    *,
    cancel_check=None,
    cancel_event=None,
    pump=None,
):
    from aletheia_nexus.core.task_control import TaskCancelled

    if context is not None and callable(getattr(context, "checkpoint", None)):
        _call_checkpoint(context, pump=pump)
    if (cancel_event is not None and cancel_event.is_set()) or (
        callable(cancel_check) and cancel_check()
    ):
        raise TaskCancelled("cancelled_during_si")


def discover_supplement_candidates(
    *,
    doi,
    title=None,
    source_record=None,
    pmc_version_prefix=None,
    allow_publisher_title=False,
    page_urls=None,
    max_bytes=100 * 1024 * 1024,
    timeout=30.0,
    page_fetch=None,
    browser=None,
    allow_fake_ip: bool = False,
    cancel_check=None,
    cancel_event=None,
    register_cancel_hook=None,
):
    """Shared DOI-bound discovery, independent of possession of a main PDF."""
    if type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")
    _raise_if_cancelled(cancel_check=cancel_check, cancel_event=cancel_event)
    sidecar = source_record or {}
    candidates = (
        list(page_urls)
        if page_urls is not None
        else _source_page_candidates(sidecar, doi)
    )
    discoveries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    inventory_sources: list[dict[str, Any]] = []
    parent_title = title
    # Keep the native transport identifiable. Supplement directory responses
    # can be binary and must use the redirect-gated streaming client.
    if page_fetch is None:
        page_fetch = retrieve_page
    page_options = (
        {"allow_fake_ip": True} if allow_fake_ip and page_fetch is retrieve_page else {}
    )
    from .supplement_pages import expand_supplement_pages

    discovery_truncated = False
    repository_provenance = None
    repository_transport = "http"
    pmc_cancel_kwargs = {}
    if cancel_check is not None:
        pmc_cancel_kwargs["cancel_check"] = cancel_check
    if cancel_event is not None:
        pmc_cancel_kwargs["cancel_event"] = cancel_event
    if register_cancel_hook is not None:
        pmc_cancel_kwargs["register_cancel_hook"] = register_cancel_hook
    if page_urls is None:
        from .supplement_repositories import discover_pmc_attachments

        if pmc_version_prefix is not None:
            from .supplement_repositories import discover_pmc_version_attachments

            repository = discover_pmc_version_attachments(
                prefix=pmc_version_prefix,
                doi=doi,
                title=title,
                timeout=timeout,
                allow_fake_ip=allow_fake_ip,
                **pmc_cancel_kwargs,
            )
            if browser is not None and repository["status"] == "FAILED":
                _raise_if_cancelled(
                    cancel_check=cancel_check, cancel_event=cancel_event
                )
                record_source(
                    inventory_sources, "pmc", "official_repository", repository
                )
                from functools import partial

                from .supplement_browser_repository import read_pmc_evidence

                diagnostics.extend(repository.get("errors", []))
                repository = discover_pmc_version_attachments(
                    prefix=pmc_version_prefix,
                    doi=doi,
                    title=title,
                    timeout=timeout,
                    evidence_fetch=partial(
                        read_pmc_evidence, browser, pmc_version_prefix
                    ),
                    allow_fake_ip=allow_fake_ip,
                    **pmc_cancel_kwargs,
                )
                repository_transport = "browser"
        else:
            repository = discover_pmc_attachments(
                sidecar,
                doi=doi,
                title=title,
                timeout=timeout,
                allow_fake_ip=allow_fake_ip,
                **pmc_cancel_kwargs,
            )
            if browser is not None and repository["status"] == "FAILED":
                _raise_if_cancelled(
                    cancel_check=cancel_check, cancel_event=cancel_event
                )
                record_source(
                    inventory_sources, "pmc", "official_repository", repository
                )
                from functools import partial

                from .supplement_browser_repository import read_pmc_evidence
                from .supplement_repositories import (
                    _prefix,
                    discover_pmc_version_attachments,
                )

                prefix = _prefix(sidecar)
                if prefix:
                    diagnostics.extend(repository.get("errors", []))
                    repository = discover_pmc_version_attachments(
                        prefix=prefix,
                        doi=doi,
                        title=title,
                        timeout=timeout,
                        source_record=sidecar,
                        evidence_fetch=partial(read_pmc_evidence, browser, prefix),
                        allow_fake_ip=allow_fake_ip,
                        **pmc_cancel_kwargs,
                    )
                    repository_transport = "browser"
        record_source(
            inventory_sources,
            "pmc",
            "official_repository",
            repository,
            transport=repository_transport,
        )
        discovery_truncated |= repository.get("truncated", False)
        if repository["status"] != "NOT_SUPPORTED":
            parent_title = parent_title or (repository.get("provenance") or {}).get(
                "title"
            )
            repository_provenance = repository.get("provenance")
            for item in repository.get("items", []):
                discoveries.append(
                    {**item, "page": item.get("page") or repository["page_url"]}
                )
            for item in repository.get("diagnostics", []):
                diagnostics.append(item)
            errors.extend(repository.get("errors", []))
            if repository["status"] not in {
                "DISCOVERED",
                "COMPLETED",
                "NOT_FOUND",
            } and not repository.get("errors"):
                errors.append(
                    {"status": repository["status"], "source": "official_PMC_metadata"}
                )
        from .supplement_figshare import (
            discover_acs_attachments,
            discover_publisher_attachments,
        )

        discover_native = (
            discover_acs_attachments
            if doi.startswith("10.1021/")
            else discover_publisher_attachments
        )
        native = discover_native(
            doi=doi,
            title=title,
            timeout=timeout,
            max_bytes=max_bytes,
            **({"allow_fake_ip": True} if allow_fake_ip else {}),
            **({"allow_publisher_title": True} if allow_publisher_title else {}),
        )
        if (
            browser is not None
            and native.get("status") == "FAILED"
            and not native.get("items")
        ):
            record_source(
                inventory_sources, "publisher_manifest", "official_manifest", native
            )
            from functools import partial

            from .supplement_browser_repository import read_public_manifest

            diagnostics.extend(native.get("diagnostics", []))
            diagnostics.extend(native.get("errors", []))
            native = discover_native(
                doi=doi,
                title=title,
                timeout=timeout,
                max_bytes=max_bytes,
                json_fetch=partial(read_public_manifest, browser),
                **({"allow_publisher_title": True} if allow_publisher_title else {}),
            )
        record_source(
            inventory_sources,
            "publisher_manifest",
            "official_manifest",
            native,
            transport="browser_public_API"
            if any(
                d.get("transport") == "browser_public_API"
                for d in native.get("diagnostics", [])
            )
            else "http",
        )
        parent_title = parent_title or native.get("parent_title")
        discovery_truncated |= native.get("truncated", False)
        discoveries.extend(native.get("items", []))
        diagnostics.extend(native.get("diagnostics", []))
        errors.extend(native.get("errors", []))
        if native.get("status") not in {
            "NOT_SUPPORTED",
            "DISCOVERED",
            "COMPLETED",
            "NOT_FOUND",
        } and not native.get("errors"):
            errors.append({"status": native["status"], "source": "official_manifest"})
    else:
        for key, kind in (
            ("pmc", "official_repository"),
            ("publisher_manifest", "official_manifest"),
        ):
            record_source(
                inventory_sources,
                key,
                kind,
                {"status": "NOT_CHECKED", "reason": "EXPLICIT_PAGE_SCOPE"},
            )
    article_checked = False
    repository_files_found = bool(discoveries)
    repository_errors = list(errors)
    article_urls = list(dict.fromkeys(candidates))
    if len(article_urls) > 3:
        record_source(
            inventory_sources,
            "article_limit",
            "official_article",
            {
                "status": "NOT_CHECKED",
                "reason": "ARTICLE_PAGE_LIMIT",
                "truncated": True,
            },
        )
        discovery_truncated = True
    for url in article_urls[:3]:
        _raise_if_cancelled(cancel_check=cancel_check, cancel_event=cancel_event)
        try:
            page = page_fetch(
                url, timeout=timeout, max_bytes=5 * 1024 * 1024, **page_options
            )
            if not page.text or page.body_truncated:
                record_source(
                    inventory_sources,
                    "article",
                    "official_article",
                    {"status": "INVALID_PAGE", "page_url": url},
                )
                errors.append(
                    {"status": "INVALID_PAGE", "page": redact_url_for_record(url)}
                )
                continue
            # Automatic resolver destinations must belong to a covered official
            # publisher. Explicit pages with publisher provenance may use the
            # generic same-host adapter; no arbitrary untrusted host is crawled.
            host = (urlsplit(page.final_url).hostname or "").casefold()
            official = any(_under(host, d) for group in _OFFICIAL_GROUPS for d in group)
            official = official or (
                sidecar.get("candidate", {}).get("host_type") == "publisher"
                and _official_link(sidecar["candidate"]["url"], page.final_url)
            )
            # An actual DOI resolver redirect establishes a publisher origin
            # beyond the known families; attachments remain same-host only.
            hops: tuple[Any, ...] = tuple(getattr(page, "redirects", ()) or ())
            official = official or (
                url == "https://doi.org/" + doi
                and getattr(page, "requested_url", None) == url
                and bool(hops)
                and hops[0].from_url == url
                and hops[-1].to_url == page.final_url
            )
            if not official:
                record_source(
                    inventory_sources,
                    "article",
                    "official_article",
                    {"status": "PUBLISHER_NOT_COVERED", "page_url": page.final_url},
                )
                errors.append(
                    {
                        "status": "PUBLISHER_NOT_COVERED",
                        "page": redact_url_for_record(page.final_url),
                    }
                )
                continue
            discovery = discover_attachments(
                page.text,
                page.final_url,
                doi=doi,
                title=title,
                visible_text=getattr(page, "visible_text", None),
                browser_access_clear=getattr(page, "access_clear", False),
            )
            expanded = expand_supplement_pages(
                discovery,
                fetch=page_fetch,
                **page_options,
                doi=doi,
                title=title,
                timeout=timeout,
            )
            record_source(
                inventory_sources,
                "article",
                "official_article",
                {
                    **discovery,
                    "page_url": page.final_url,
                    "errors": expanded["errors"],
                    "truncated": expanded["truncated"],
                },
                items=expanded["items"],
            )
            inventory_sources.extend(expanded.get("sources", []))
            article_checked = discovery["status"] in {"DISCOVERED", "NOT_FOUND"}
            discovery_truncated |= expanded["truncated"]
            diagnostics.extend(expanded["diagnostics"])
            for attachment in expanded["items"]:
                discoveries.append(
                    {
                        **attachment,
                        "page": attachment.get("page") or discovery["page_url"],
                    }
                )
            diagnostics.append(
                {
                    "status": discovery["status"],
                    "page": redact_url_for_record(page.final_url),
                    "transport": "http",
                }
            )
            if discovery["status"] not in {"DISCOVERED", "NOT_FOUND"}:
                errors.append(
                    {
                        "status": discovery["status"],
                        "page": redact_url_for_record(page.final_url),
                    }
                )
            if article_checked:
                if not expanded["errors"]:
                    kept_errors: list[dict[str, Any]] = []
                    for err in errors:
                        if (
                            err.get("status") == "PAGE_FAILED"
                            and err not in repository_errors
                        ):
                            diagnostics.append(err)
                        else:
                            kept_errors.append(err)
                    errors = [*kept_errors, *expanded["errors"]]
                else:
                    errors.extend(expanded["errors"])
                break
            errors.extend(expanded["errors"])
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            record_source(
                inventory_sources,
                "article",
                "official_article",
                {
                    "status": "PAGE_FAILED",
                    "page_url": url,
                    "errors": [{"status": "PAGE_FAILED", "error": type(exc).__name__}],
                },
            )
            errors.append(
                {
                    "status": "PAGE_FAILED",
                    "error": type(exc).__name__,
                    "page": redact_url_for_record(url),
                }
            )
    # Use only a session the caller explicitly authorized for this task. Startup
    # follows the existing normal launcher/lease and reuses that named profile.
    # Existing tabs are observed only; a missing article is loaded in an owned
    # temporary tab. Clear owned pages live until all attachment fetches finish.
    if browser is not None and (not discoveries or not article_checked):
        _raise_if_cancelled(cancel_check=cancel_check, cancel_event=cancel_event)
        try:
            fetch_article = (
                getattr(browser, "inventory_page_fetch", browser.page_fetch)
                if repository_files_found
                else browser.page_fetch
            )
            page = fetch_article(
                candidates[0] if candidates else "https://doi.org/" + doi,
                timeout=timeout,
                max_bytes=5 * 1024 * 1024,
            )
            discovery = discover_attachments(
                page.text,
                page.final_url,
                doi=doi,
                title=title,
                visible_text=getattr(page, "visible_text", None),
                browser_access_clear=getattr(page, "access_clear", False),
            )
            expanded = expand_supplement_pages(
                discovery,
                fetch=getattr(browser, "supplement_page_fetch", browser.page_fetch),
                doi=doi,
                title=title,
                timeout=timeout,
            )
            # A first DOI-confirmed page can still be a hydrated article shell.
            # Recheck bounded existing fallback routes before declaring absence;
            # the browser can reread the same retained page without navigating.
            for alternate in candidates[1:3]:
                if (
                    repository_files_found
                    or expanded["items"]
                    or expanded["errors"]
                    or discovery["status"] != "NOT_FOUND"
                ):
                    break
                record_source(
                    inventory_sources,
                    "article",
                    "official_article",
                    {
                        **discovery,
                        "page_url": page.final_url,
                        "errors": expanded["errors"],
                        "truncated": expanded["truncated"],
                    },
                    items=expanded["items"],
                    transport="browser",
                )
                diagnostics.append(
                    {
                        "status": "EMPTY_ARTICLE_RECHECK",
                        "page": redact_url_for_record(page.final_url),
                    }
                )
                page = fetch_article(
                    alternate, timeout=timeout, max_bytes=5 * 1024 * 1024
                )
                discovery = discover_attachments(
                    page.text,
                    page.final_url,
                    doi=doi,
                    title=title,
                    visible_text=getattr(page, "visible_text", None),
                    browser_access_clear=getattr(page, "access_clear", False),
                )
                expanded = expand_supplement_pages(
                    discovery,
                    fetch=getattr(browser, "supplement_page_fetch", browser.page_fetch),
                    doi=doi,
                    title=title,
                    timeout=timeout,
                )
            record_source(
                inventory_sources,
                "article",
                "official_article",
                {
                    **discovery,
                    "page_url": page.final_url,
                    "errors": expanded["errors"],
                    "truncated": expanded["truncated"],
                },
                items=expanded["items"],
                transport="browser",
            )
            inventory_sources.extend(expanded.get("sources", []))
            discovery_truncated |= expanded["truncated"]
            diagnostics.extend(expanded["diagnostics"])
            if (
                discovery["status"] in {"DISCOVERED", "NOT_FOUND"}
                and not expanded["errors"]
            ):
                kept_browser_errors: list[dict[str, Any]] = []
                for err in errors:
                    if (
                        err.get("status")
                        in {"PAGE_FAILED", "INVALID_PAGE", "INTERACTION_REQUIRED"}
                        and err not in repository_errors
                    ):
                        diagnostics.append(err)
                    else:
                        kept_browser_errors.append(err)
                errors = [*kept_browser_errors, *expanded["errors"]]
            else:
                errors.extend(expanded["errors"])
            diagnostics.append(
                {
                    "status": discovery["status"],
                    "page": discovery.get("page_url"),
                    "transport": getattr(page, "transport", "browser_existing_DOM"),
                }
            )
            for attachment in expanded["items"]:
                discoveries.append(
                    {
                        **attachment,
                        "page": attachment.get("page") or discovery["page_url"],
                        "transport": "browser_session",
                    }
                )
            if discovery["status"] not in {"DISCOVERED", "NOT_FOUND"}:
                errors.append(
                    {"status": discovery["status"], "transport": "browser_existing_DOM"}
                )
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            record_source(
                inventory_sources,
                "article",
                "official_article",
                {
                    "status": "INTERACTION_REQUIRED"
                    if str(exc) == "attachment_interaction_required"
                    else "BROWSER_PAGE_UNAVAILABLE"
                },
                transport="browser",
            )
            errors.append(
                {
                    "status": "INTERACTION_REQUIRED"
                    if str(exc) == "attachment_interaction_required"
                    else "BROWSER_PAGE_UNAVAILABLE",
                    "error": str(exc)
                    if re.fullmatch(r"[a-z_]+", str(exc))
                    else type(exc).__name__,
                }
            )
    if not any(s["id"] == "article" for s in inventory_sources):
        record_source(
            inventory_sources, "article", "official_article", {"status": "NOT_CHECKED"}
        )
    from .supplement_aliases import enrich_official_aliases

    # A content duplicate reuses the first saved receipt. Prefer a verified
    # publisher entry when available, while retaining every PMC observation
    # and its real origin for fallback. Never rewrite a previously saved receipt.
    from .supplement_repositories import _BASIS as pmc_basis

    discoveries.sort(key=lambda item: item.get("association_basis") == pmc_basis)
    discoveries = enrich_official_aliases(discoveries)
    inventory = reconcile_inventory(doi, inventory_sources, discoveries)
    # Preserve all observations in the inventory, but fetch a same-role URL once.
    unique: dict[str, dict[str, Any]] = {}
    for item in discoveries:
        current = unique.setdefault(candidate_id(item), dict(item))
        for field in ("expected_size", "expected_md5"):
            if current.get(field) is None and item.get(field) is not None:
                current[field] = item[field]
    if not unique:
        for derr in incomplete_discovery_errors(inventory):
            if derr not in errors:
                if any(e.get("status") == "INTERACTION_REQUIRED" for e in errors):
                    errors.insert(0, derr)
                else:
                    errors.append(derr)
    return {
        "items": list(unique.values()),
        "inventory": inventory,
        "title": parent_title,
        "errors": errors,
        "diagnostics": diagnostics,
        "truncated": discovery_truncated,
        "repository_provenance": repository_provenance,
    }


def acquire_supplements(
    main_pdf,
    *,
    library=None,
    page_urls=None,
    max_files=20,
    max_bytes=100 * 1024 * 1024,
    timeout=30.0,
    include_peer_review: bool = False,
    page_fetch=None,
    file_fetch=None,
    browser_session=None,
    context=None,
    auto_resume_interaction=False,
    interaction_timeout=0,
    allow_fake_ip: bool = False,
) -> dict:
    """Save attachments in one classification-level SI directory.

    PDF SI uses AN's existing REGISTERED/DECLARED source contract plus an
    immutable official-link receipt. Main acquisition evidence stays unchanged.
    Other roles are retained distinctly and never enter the parser as SI.
    """
    if type(include_peer_review) is not bool:
        raise ValueError("include_peer_review must be boolean")
    if type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")
    main = validate_parser_input(main_pdf)
    cancel_check = (
        (lambda: bool(context.cancelled))
        if context is not None and hasattr(context, "cancelled")
        else None
    )
    cancel_event = (
        getattr(context, "cancel_event", None) if context is not None else None
    )
    register_cancel_hook = (
        getattr(context, "register_cancel_hook", None) if context is not None else None
    )
    browser = None
    interaction = (
        SIInteraction(context, main.doi, interaction_timeout)
        if auto_resume_interaction
        else None
    )
    if browser_session is not None:
        from .supplements_browser import SupplementBrowserTransport

        browser = SupplementBrowserTransport(
            browser_session,
            doi=main.doi,
            title=main.title,
            **({"interaction": interaction} if interaction is not None else {}),
            **({"allow_fake_ip": True} if allow_fake_ip else {}),
            **({"cancel_check": cancel_check} if cancel_check is not None else {}),
        )
    result = None
    try:
        result = _acquire_supplements(
            main,
            library=library,
            page_urls=page_urls,
            max_files=max_files,
            max_bytes=max_bytes,
            timeout=timeout,
            include_peer_review=include_peer_review,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
            browser=browser,
            allow_fake_ip=allow_fake_ip,
            context=context,
            cancel_check=cancel_check,
            cancel_event=cancel_event,
            register_cancel_hook=register_cancel_hook,
        )
    except SIWaitStopped as exc:
        if exc.error is not None:
            if isinstance(exc.error, AcquisitionCancelledError):
                from aletheia_nexus.core.task_control import TaskCancelled

                tc = TaskCancelled(str(exc.error))
                for attr in (
                    "inventory_persisted",
                    "si_persistence_error",
                    "inventory",
                ):
                    if hasattr(exc.error, attr):
                        setattr(tc, attr, getattr(exc.error, attr))
                raise tc from exc.error
            raise exc.error
        result = {
            "status": "SKIPPED",
            "items": [],
            "errors": [],
            "diagnostics": [],
            "inventory_persisted": True,
            "inventory_error": None,
            "main_status_unchanged": True,
        }
    except AcquisitionCancelledError as exc:
        from aletheia_nexus.core.task_control import TaskCancelled

        tc = TaskCancelled(str(exc))
        for attr in ("inventory_persisted", "si_persistence_error", "inventory"):
            if hasattr(exc, attr):
                setattr(tc, attr, getattr(exc, attr))
        raise tc from exc
    finally:
        if interaction is not None:
            interaction.close()
        if browser is not None:
            previous = len(browser.diagnostics)
            browser.close()
            if result is not None:
                result.setdefault("diagnostics", []).extend(
                    browser.diagnostics[previous:]
                )
    return result


def _is_reparse(path: Path) -> bool:
    return bool(
        path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    )


def _load_existing_inventory(path: Path, *, expected_doi: str) -> dict[str, Any] | None:
    if not path.is_file() or _is_reparse(path):
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != INVENTORY_SCHEMA:
        return None
    raw_doi = payload.get("doi")
    if not isinstance(raw_doi, str):
        return None
    try:
        if normalize_doi(raw_doi) != normalize_doi(expected_doi):
            return None
    except ValueError:
        return None
    if not isinstance(payload.get("entries"), list):
        return None
    return payload


def _live_library_attachments_for_main(main, library=None) -> list[dict[str, Any]]:
    if library is None or not hasattr(library, "scan"):
        return []
    found: list[dict[str, Any]] = []
    try:
        papers = (library.scan() or {}).get("items") or []
    except Exception:
        return []
    for paper in papers:
        if not isinstance(paper, dict) or paper.get("pdf_sha256") != main.pdf_sha256:
            continue
        for att in paper.get("attachments") or []:
            if isinstance(att, dict):
                found.append(att)
    return found


def _verify_bound_inventory_entry_on_disk(
    main,
    directory: Path,
    entry: dict[str, Any],
    *,
    library=None,
    live_attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-verify one previously delivered bound-SI entry against current disk bytes."""
    delivery = dict(entry.get("delivery") or {})
    prev_status = str(delivery.get("status") or "SAVED")
    expected_sha = delivery.get("sha256")
    role = str(entry.get("role") or "")
    if not isinstance(expected_sha, str) or not expected_sha:
        return {
            "status": "TAMPERED_ON_DISK",
            "reason": "DELIVERED_FILE_HASH_MISSING",
            "previous_status": prev_status,
        }

    allowed_roots = [directory.resolve()]
    if library is not None and hasattr(library, "root"):
        try:
            allowed_roots.append(Path(library.root).resolve())
        except OSError:
            pass

    candidates: list[Path] = []
    for key in ("current_path", "path"):
        raw = delivery.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(Path(raw))

    if live_attachments is None:
        live_attachments = _live_library_attachments_for_main(main, library)
    for att in live_attachments:
        if att.get("sha256") == expected_sha and (not role or att.get("role") == role):
            raw_att = att.get("path")
            if isinstance(raw_att, str) and raw_att.strip():
                p = Path(raw_att)
                if p not in candidates:
                    candidates.append(p)

    # Fallback: scan verified .attachment.json receipts in SI/json by sha256
    records_dir = directory / "json"
    if records_dir.is_dir() and not _is_reparse(records_dir):
        for receipt_path in records_dir.glob("*.attachment.json"):
            if _is_reparse(receipt_path):
                continue
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if (
                isinstance(receipt, dict)
                and receipt.get("schema") == _SCHEMA
                and receipt.get("sha256") == expected_sha
                and (not role or receipt.get("role") == role)
                and (receipt.get("parent") or {}).get("pdf_sha256") == main.pdf_sha256
            ):
                p = directory / receipt_path.name.removesuffix(".attachment.json")
                if p not in candidates:
                    candidates.append(p)

    saw_existing = False
    for cand in candidates:
        if _is_reparse(cand):
            continue
        try:
            resolved = cand.resolve()
            if not any(resolved.is_relative_to(root) for root in allowed_roots):
                continue
            if not cand.is_file():
                continue
            saw_existing = True
            actual_sha = sha256_file(cand)
            if actual_sha != expected_sha:
                continue
            suffix = cand.suffix.lower()
            if suffix not in _SUFFIXES:
                continue
            validation_meta = _validate_attachment(cand, suffix)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
        updated = dict(delivery)
        updated["status"] = (
            prev_status if prev_status in {"SAVED", "REUSED"} else "REUSED"
        )
        if str(cand) != str(delivery.get("path") or ""):
            updated["current_path"] = str(cand)
        updated["parseable"] = bool(validation_meta.get("parseable"))
        if "unparseable_reason" in validation_meta:
            updated["unparseable_reason"] = validation_meta["unparseable_reason"]
        if "integrity_depth" in validation_meta:
            updated["integrity_depth"] = validation_meta["integrity_depth"]
        return updated

    if saw_existing:
        return {
            "status": "TAMPERED_ON_DISK",
            "reason": "DELIVERED_FILE_HASH_MISMATCH",
            "previous_status": prev_status,
            "expected_sha256": expected_sha,
        }
    return {
        "status": "MISSING_ON_DISK",
        "reason": "DELIVERED_FILE_MISSING",
        "previous_status": prev_status,
        "sha256": expected_sha,
    }


def rebuild_supplement_inventory(
    main_pdf: str | Path,
    *,
    library=None,
    include_peer_review: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    """Reconstruct a paper's .si-inventory.json from verified on-disk files and receipts without network."""
    if type(include_peer_review) is not bool:
        raise ValueError("include_peer_review must be boolean")
    if type(persist) is not bool:
        raise ValueError("persist must be boolean")
    main: Any = (
        main_pdf
        if hasattr(main_pdf, "pdf_path") and hasattr(main_pdf, "pdf_sha256")
        else validate_parser_input(Path(main_pdf))
    )
    if main.document_role != "ARTICLE":
        raise ValueError("attachments require a main article")
    if not main.doi:
        raise ValueError("rebuilding SI inventory requires a DOI-bound main article")

    directory = main.pdf_path.parent / "SI"
    if _is_reparse(directory) or not directory.resolve().is_relative_to(
        main.pdf_path.parent.resolve()
    ):
        raise ValueError("unsafe_SI_directory")
    records = directory / "json"
    if _is_reparse(records) or not records.resolve().is_relative_to(
        directory.resolve()
    ):
        raise ValueError("unsafe_SI_record_directory")

    receipt_pairs: list[tuple[Path, Path]] = []
    if records.is_dir():
        for receipt_path in sorted(records.glob("*.attachment.json")):
            receipt_pairs.append(
                (
                    receipt_path,
                    directory / receipt_path.name.removesuffix(".attachment.json"),
                )
            )
    if library is not None and hasattr(library, "scan"):
        for att in _live_library_attachments_for_main(main, library):
            source = att.get("source")
            raw_path = att.get("path")
            if isinstance(source, str) and isinstance(raw_path, str):
                try:
                    receipt_pairs.append(
                        (
                            library.path(source, existing=True),
                            library.path(raw_path, existing=True),
                        )
                    )
                except (OSError, ValueError):
                    continue

    seen_keys: set[tuple[str, str]] = set()
    candidates: list[dict[str, Any]] = []
    deliveries: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    skipped_invalid = 0

    for receipt_path, candidate in receipt_pairs:
        try:
            if _is_reparse(receipt_path) or _is_reparse(candidate):
                skipped_invalid += 1
                continue
            if not receipt_path.is_file():
                continue
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict) or receipt.get("schema") != _SCHEMA:
                continue
            parent = receipt.get("parent")
            if not isinstance(parent, dict):
                continue
            if (
                parent.get("pdf_sha256") != main.pdf_sha256
                or parent.get("article_id") != main.article_id
                or parent.get("sidecar_sha256") != main.sidecar_sha256
            ):
                continue
            role = str(receipt.get("role") or "")
            if not role:
                skipped_invalid += 1
                continue
            if not candidate.is_file():
                skipped_invalid += 1
                diagnostics.append(
                    {
                        "status": "REBUILD_ATTACHMENT_MISSING",
                        "source_record": str(receipt_path),
                    }
                )
                continue
            actual_sha = sha256_file(candidate)
            if actual_sha != receipt.get("sha256"):
                skipped_invalid += 1
                diagnostics.append(
                    {
                        "status": "REBUILD_ATTACHMENT_HASH_MISMATCH",
                        "source_record": str(receipt_path),
                    }
                )
                continue
            suffix = candidate.suffix.lower()
            if suffix not in _SUFFIXES:
                skipped_invalid += 1
                continue
            validation_meta = _validate_attachment(candidate, suffix)
            url = str(
                receipt.get("source_url")
                or receipt.get("final_url")
                or f"urn:an-attachment:{receipt.get('source_url_sha256') or actual_sha}"
            )
            dedup_key = (role, actual_sha)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            cand_entry = {
                "role": role,
                "url": url,
                "label": receipt.get("link_label") or candidate.name,
            }
            candidates.append(cand_entry)
            delivery_item: dict[str, Any] = {
                "status": "REUSED",
                "path": str(candidate),
                "role": role,
                "sha256": actual_sha,
                "source_record": str(receipt_path),
                "parseable": bool(validation_meta.get("parseable")),
            }
            if "unparseable_reason" in validation_meta:
                delivery_item["unparseable_reason"] = validation_meta[
                    "unparseable_reason"
                ]
            if "integrity_depth" in validation_meta:
                delivery_item["integrity_depth"] = validation_meta["integrity_depth"]
            record_delivery(deliveries, cand_entry, delivery_item)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            skipped_invalid += 1
            diagnostics.append(
                {
                    "status": "REBUILD_RECEIPT_INVALID",
                    "source_record": str(receipt_path),
                    "error": type(exc).__name__,
                }
            )

    sources: list[dict[str, Any]] = []
    record_source(
        sources,
        "local_receipts",
        "local_receipt_rebuild",
        {
            "status": "DISCOVERED" if candidates else "NOT_FOUND",
            "items": candidates,
        },
        transport="local",
    )
    base_inv = reconcile_inventory(main.doi, sources, candidates)
    rebuilt = reconcile_delivery(
        base_inv,
        deliveries,
        excluded_roles=() if include_peer_review else ("PEER_REVIEW",),
    )
    rebuilt["delivery"]["rebuilt_from_receipts"] = True
    rebuilt["delivery"]["inventory_reconciled"] = True

    inv_path: Path | None = None
    if persist:
        candidate_inv = records / f"{main.pdf_path.stem}.si-inventory.json"
        if not candidate_inv.resolve().is_relative_to(records.resolve()):
            raise ValueError("unsafe_SI_inventory_path")
        atomic_json(candidate_inv, rebuilt)
        inv_path = candidate_inv

    return {
        "status": "COMPLETED" if candidates else "SI_NOT_FOUND",
        "rebuilt": True,
        "verified_count": len(candidates),
        "skipped_invalid": skipped_invalid,
        "inventory": rebuilt,
        "inventory_path": str(inv_path) if inv_path is not None else None,
        "inventory_reconciled": True,
        "diagnostics": diagnostics,
    }


def _acquire_supplements(
    main,
    *,
    library,
    page_urls,
    max_files,
    max_bytes,
    timeout,
    include_peer_review: bool = False,
    page_fetch,
    file_fetch,
    browser,
    allow_fake_ip: bool = False,
    context=None,
    cancel_check=None,
    cancel_event=None,
    register_cancel_hook=None,
):
    if type(include_peer_review) is not bool:
        raise ValueError("include_peer_review must be boolean")
    if main.document_role != "ARTICLE":
        raise ValueError("attachments require a main article")
    if not main.doi:
        return {
            "status": "NOT_SUPPORTED",
            "items": [],
            "reason": "automatic_SI_requires_DOI_bound_official_page",
            "inventory_persisted": True,
            "inventory_error": None,
        }
    if type(max_files) is not int or not 1 <= max_files <= 100:
        raise ValueError("SI file limit must be 1..100")
    sidecar = json.loads(main.sidecar_path.read_text("utf-8"))
    directory = main.pdf_path.parent / "SI"
    if (
        directory.is_symlink()
        or (hasattr(directory, "is_junction") and directory.is_junction())
        or not directory.resolve().is_relative_to(main.pdf_path.parent.resolve())
    ):
        raise ValueError("unsafe_SI_directory")
    records = directory / "json"
    if (
        records.is_symlink()
        or (hasattr(records, "is_junction") and records.is_junction())
        or not records.resolve().is_relative_to(directory.resolve())
    ):
        raise ValueError("unsafe_SI_record_directory")
    discoveries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    deliveries: list[dict[str, Any]] = []
    discovery_state: dict[str, Any] = {}
    reconciled_inventory: dict[str, Any] | None = None
    inv_path: Path | None = None
    inventory_required = False
    inventory_persisted = True
    inventory_persistence_error: dict[str, Any] | None = None

    if directory.exists() or records.exists():
        _recover_incomplete_commits(main, directory, records, library, diagnostics)

    ev_root = (
        Path(library.root)
        if library is not None
        and getattr(library, "root", None) is not None
        and _safe_within(directory.parent, Path(library.root))
        else directory.parent
    )
    ev_check = verify_bound_supplements(
        main,
        None,
        library=library,
        root=ev_root,
        include_si=True,
    )
    diag_review = next(
        (
            d
            for d in diagnostics
            if isinstance(d, dict)
            and d.get("status") in {"UNPROVEN_COMMIT_ARTIFACT", "LIBRARY_UNAVAILABLE"}
        ),
        None,
    )
    if ev_check["category"] == "NEEDS_REVIEW" or diag_review is not None:
        if ev_check["category"] == "NEEDS_REVIEW":
            reason_code = ev_check["reason_code"]
            reason_text = ev_check["reason"]
            evidence_issue = ev_check["evidence_issue"]
            evidence_status = ev_check["evidence_status"]
        else:
            assert diag_review is not None
            diag_status = str(diag_review["status"])
            reason_code = f"si_{diag_status.lower()}"
            reason_text = (
                "文库索引不可读或校验失败，无法安全恢复未完成 SI 提交，请先修复文库索引后再核对。"
                if diag_status == "LIBRARY_UNAVAILABLE"
                else "检测到无法证明归属的 SI 提交冲突文件，原件已保留，请人工核对后再继续。"
            )
            evidence_issue = diag_status
            evidence_status = (
                "UNKNOWN" if diag_status == "LIBRARY_UNAVAILABLE" else "NEEDS_REVIEW"
            )
        return {
            "status": "NEEDS_REVIEW",
            "needs_review": True,
            "reason_code": reason_code,
            "reason": reason_text,
            "evidence_issue": evidence_issue,
            "evidence_status": evidence_status,
            "items": [
                {
                    "status": "REUSED",
                    "path": ri["resolved_path"],
                    "role": ri["role"],
                    "sha256": ri["sha256"],
                    "source_record": ri["source_record"],
                }
                for ri in (ev_check.get("resolved_items") or ())
                if isinstance(ri, dict) and ri.get("valid") and ri.get("resolved_path")
            ],
            "resolved_items": ev_check.get("resolved_items") or [],
            "inventory_path": ev_check.get("resolved_inventory_path"),
            "inventory_persisted": ev_check.get("resolved_inventory_path") is not None,
            "inventory_error": None,
            "truncated": False,
            "errors": [
                {
                    "status": evidence_issue or "NEEDS_REVIEW",
                    "reason": reason_text,
                }
            ],
            "diagnostics": diagnostics,
            "si_directory": str(directory) if directory.exists() else None,
            "main_status_unchanged": True,
        }
    if library is not None and ev_check.get("library_binding_missing"):
        for ri in ev_check.get("resolved_items") or ():
            if (
                isinstance(ri, dict)
                and ri.get("valid")
                and isinstance(ri.get("resolved_path"), str)
                and isinstance(ri.get("role"), str)
            ):
                library.register_attachment(
                    main.pdf_path,
                    ri["resolved_path"],
                    role=ri["role"],
                    source_record=ri.get("source_record"),
                )
                diagnostics.append(
                    {
                        "status": "REPAIRED_LIBRARY_BINDING",
                        "path": ri["resolved_path"],
                        "source_record": ri.get("source_record"),
                    }
                )

    historical_inventory, verified_historical_deliveries = (
        _load_historical_inventory_and_deliveries(
            main, directory, records, library, diagnostics
        )
    )

    run_token = uuid4().hex
    staging_dir: Path | None = None
    owner_lock_handle = None
    owner_lock_path: Path | None = None

    def _ensure_staging_dir() -> Path:
        nonlocal staging_dir, owner_lock_handle, owner_lock_path
        with _TEMP_REGISTRY_LOCK:
            if staging_dir is None:
                staging_dir = records / ".staging" / run_token
                staging_dir.mkdir(parents=True, exist_ok=True)
                owner_lock_path = staging_dir / ".owner.lock"
                owner_lock_handle = _acquire_owner_lock(owner_lock_path)
                _register_staging_dir(records, run_token, staging_dir, owner_lock_path)
        return staging_dir

    def _attach_cancel_persistence(target_exc):
        if inventory_required and not inventory_persisted:
            target_exc.inventory_persisted = False
            target_exc.si_persistence_error = (
                dict(inventory_persistence_error)
                if inventory_persistence_error is not None
                else {"status": "SI_INVENTORY_WRITE_FAILED", "error": "OSError"}
            )
            target_exc.inventory = reconciled_inventory
        else:
            target_exc.inventory_persisted = inventory_persisted
            target_exc.si_persistence_error = None
            target_exc.inventory = reconciled_inventory
        return target_exc

    def _build_stopped_inventory(reason="CANCELLED") -> dict[str, Any]:
        existing = discovery_state.get("discovery")
        if isinstance(existing, dict) and isinstance(existing.get("inventory"), dict):
            return existing["inventory"]
        fallback_sources: list[dict[str, Any]] = []
        record_source(
            fallback_sources,
            "article",
            "official_article",
            {"status": reason, "reason": reason},
        )
        return reconcile_inventory(main.doi, fallback_sources, [])

    def _persist_inventory(
        stop_reason: str | None = None,
        *,
        inventory_override: dict[str, Any] | None = None,
    ):
        nonlocal inventory_required, inventory_persisted, inventory_persistence_error
        base_inventory = (
            inventory_override
            if inventory_override is not None
            else discovery_state["discovery"]["inventory"]
        )
        effective_stop_reason = stop_reason
        if (
            effective_stop_reason is None
            and not discoveries
            and errors
            and verified_historical_deliveries
        ):
            effective_stop_reason = str(errors[0].get("status") or "DISCOVERY_FAILED")
        reconciled = reconcile_delivery(
            base_inventory,
            deliveries,
            excluded_roles=() if include_peer_review else ("PEER_REVIEW",),
            max_files=max_files,
            stop_reason=effective_stop_reason,
            historical_inventory=historical_inventory,
            verified_historical_deliveries=verified_historical_deliveries,
            diagnose_unverified=lambda entry: _verify_bound_inventory_entry_on_disk(
                main, directory, entry, library=library
            ),
        )
        discovery_executed = any(
            source.get("status") != "NOT_CHECKED"
            for source in reconciled.get("sources", ())
        )
        if (
            not (
                discoveries
                or items
                or deliveries
                or discovery_executed
                or verified_historical_deliveries
                or historical_inventory is not None
            )
            and effective_stop_reason != "CANCELLED"
        ):
            return reconciled, None
        candidate_inv = records / f"{main.pdf_path.stem}.si-inventory.json"
        with _TEMP_REGISTRY_LOCK:
            if (
                _is_symlink_or_junction(directory)
                or _is_symlink_or_junction(records)
                or not _safe_within(candidate_inv, records)
            ):
                raise ValueError("unsafe_SI_inventory_path")
            inv_key = str(_normalize_resolved(candidate_inv)).casefold()
            _ACTIVE_INVENTORY_STAGING.add(inv_key)
        inventory_required = True
        try:
            with _journal_lock(records, create=True, diagnostics=diagnostics):
                if atomic_json is _ORIG_ATOMIC_JSON:
                    _write_verified_atomic_json(
                        candidate_inv,
                        reconciled,
                        allow_overwrite=True,
                        diagnostics=diagnostics,
                    )
                else:
                    atomic_json(candidate_inv, reconciled)
                if not candidate_inv.is_file() or candidate_inv.stat().st_size <= 0:
                    raise OSError("inventory_file_missing_after_write")
                reloaded_inv = _read_journal_json(candidate_inv)
                validated_inv, inv_errs = validate_inventory_payload(
                    reloaded_inv, expected_doi=main.doi
                )
                if validated_inv is None:
                    code = inv_errs[0]["code"] if inv_errs else "INVALID"
                    raise ValueError(f"inventory_post_write_validation_failed:{code}")
            inventory_persisted = True
            inventory_persistence_error = None
            return reconciled, candidate_inv
        except Exception as inv_exc:
            inventory_persisted = False
            inventory_persistence_error = {
                "status": "SI_INVENTORY_WRITE_FAILED",
                "error": type(inv_exc).__name__,
            }
            diagnostics.append(dict(inventory_persistence_error))
            reconciled["delivery"]["persisted"] = False
            reconciled["delivery"]["persistence_error"] = dict(
                inventory_persistence_error
            )
            return reconciled, None
        finally:
            with _TEMP_REGISTRY_LOCK:
                _ACTIVE_INVENTORY_STAGING.discard(inv_key)

    try:
        _raise_if_cancelled(
            context=context,
            cancel_check=cancel_check,
            cancel_event=cancel_event,
            pump=getattr(getattr(browser, "session", None), "pump_events", None)
            if browser is not None
            else None,
        )
        discovery = discover_supplement_candidates(
            doi=main.doi,
            title=main.title,
            source_record=sidecar,
            page_urls=page_urls,
            max_bytes=max_bytes,
            timeout=timeout,
            page_fetch=page_fetch,
            browser=browser,
            allow_fake_ip=allow_fake_ip,
            cancel_check=cancel_check,
            cancel_event=cancel_event,
            register_cancel_hook=register_cancel_hook,
        )
        discovery_state["discovery"] = discovery
    except BaseException as exc:
        from aletheia_nexus.core.task_control import TaskCancelled

        inner_err = exc.error if isinstance(exc, SIWaitStopped) else exc
        if isinstance(exc, SIWaitStopped) and inner_err is None:
            stopped, path = _persist_inventory(
                stop_reason="INTERACTION_SKIPPED",
                inventory_override=_build_stopped_inventory("INTERACTION_SKIPPED"),
            )
            return {
                "status": "SKIPPED",
                "items": [],
                "errors": [],
                "diagnostics": diagnostics,
                "interaction_skipped": True,
                "inventory": stopped,
                "inventory_path": str(path) if path is not None else None,
                "inventory_persisted": inventory_persisted,
                "inventory_error": inventory_persistence_error,
                **inventory_result_fields(stopped, inventory_persisted, diagnostics),
                "main_status_unchanged": True,
            }
        if isinstance(inner_err, (TaskCancelled, AcquisitionCancelledError)):
            reconciled_inventory, inv_path = _persist_inventory(
                stop_reason="CANCELLED",
                inventory_override=_build_stopped_inventory(),
            )
            if isinstance(inner_err, TaskCancelled) and isinstance(exc, SIWaitStopped):
                _attach_cancel_persistence(inner_err)
                raise inner_err from exc
            if isinstance(inner_err, AcquisitionCancelledError):
                tc = TaskCancelled(str(inner_err))
                _attach_cancel_persistence(tc)
                raise tc from exc
            _attach_cancel_persistence(inner_err)
            raise
        raise
    discoveries = discovery["items"]
    errors = discovery["errors"]
    diagnostics.extend(discovery["diagnostics"])
    candidates = [
        item
        for item in discoveries
        if include_peer_review or item["role"] != "PEER_REVIEW"
    ]
    if len(candidates) != len(discoveries):
        diagnostics.append(
            {
                "status": "PEER_REVIEW_EXCLUDED",
                "count": len(discoveries) - len(candidates),
            }
        )
    discovery_truncated = discovery["truncated"]
    repository_provenance = discovery["repository_provenance"]
    by_content = _seed_known_content(main, directory, library, diagnostics=diagnostics)

    # Boundary 1: persist initial discovery inventory
    reconciled_inventory, inv_path = _persist_inventory()

    current_attachment = None
    current_recorded = False
    interaction_skipped = False
    stop_reason = None
    caught_cancel_exc = None
    pump_fn = (
        getattr(getattr(browser, "session", None), "pump_events", None)
        if browser is not None
        else None
    )
    try:
        for attachment in candidates[:max_files]:
            current_attachment = attachment
            current_recorded = False
            iteration_completed = False
            _raise_if_cancelled(
                context=context,
                cancel_check=cancel_check,
                cancel_event=cancel_event,
                pump=pump_fn,
            )
            temporary = None
            target = None
            commit_path = None
            created = False
            transport = "http"
            file_diagnostics: list[dict[str, Any]] = []
            try:
                if attachment.get("expected_size", 0) > max_bytes:
                    items.append(_oversized_attachment(attachment, max_bytes=max_bytes))
                    record_delivery(deliveries, attachment, items[-1])
                    current_recorded = True
                    iteration_completed = True
                    continue
                known = _known_attachment(
                    main, directory, attachment, library, diagnostics=diagnostics
                )
                if known:
                    by_content.setdefault((known["role"], known["sha256"]), known)
                    if not any(
                        item.get("path") == known["path"]
                        and item.get("role") == known["role"]
                        for item in items
                    ):
                        items.append(known)
                    record_delivery(deliveries, attachment, known)
                    current_recorded = True
                    if library:
                        library.register_attachment(
                            main.pdf_path,
                            known["path"],
                            role=known["role"],
                            source_record=known["source_record"],
                        )
                    iteration_completed = True
                    continue
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                    dl_dir = _ensure_staging_dir()

                    def retrieve_file(use_browser=False):
                        nonlocal temporary, transport
                        if use_browser:
                            transport = "browser_session"
                            resource = browser.file_fetch(
                                attachment["url"],
                                source_page=attachment["page"],
                                extension=attachment["extension"],
                                output_dir=dl_dir,
                                max_bytes=max_bytes,
                                timeout=timeout,
                                diagnostics=file_diagnostics,
                                attachment=attachment,
                            )
                        elif file_fetch is not None:
                            resource = file_fetch(
                                attachment["url"],
                                output_dir=dl_dir,
                                max_bytes=max_bytes,
                                timeout=timeout,
                            )
                        else:
                            extra_official = {}
                            if cancel_check is not None:
                                extra_official["cancel_check"] = cancel_check
                            if cancel_event is not None:
                                extra_official["cancel_event"] = cancel_event
                            if register_cancel_hook is not None:
                                extra_official["register_cancel_hook"] = (
                                    register_cancel_hook
                                )
                            resource = _retrieve_official_file(
                                attachment["url"],
                                source_page=attachment["page"],
                                attachment=attachment,
                                output_dir=dl_dir,
                                max_bytes=max_bytes,
                                timeout=timeout,
                                diagnostics=file_diagnostics,
                                **({"allow_fake_ip": True} if allow_fake_ip else {}),
                                **extra_official,
                            )
                        temporary = resource.local_path
                        _record_staging_temp_path(records, run_token, temporary)
                        validation = validate_downloaded_attachment(
                            resource,
                            attachment,
                            max_bytes=max_bytes,
                            diagnostics=file_diagnostics,
                        )
                        return resource, validation

                    try:
                        # A DOM discovery may point to a public CDN; the discovery's
                        # session does not require every file to use browser delivery.
                        resource, validation = retrieve_file(False)
                    except Exception as exc:
                        from aletheia_nexus.core.task_control import TaskCancelled

                        if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                            raise
                        if _is_attachment_too_large(exc):
                            raise
                        if (
                            browser is None
                            or transport == "browser_session"
                            or file_fetch is not None
                        ):
                            raise
                        file_diagnostics.append(
                            {
                                "status": "HTTP_DELIVERY_FAILED",
                                "error": type(exc).__name__,
                            }
                        )
                        if temporary:
                            temporary.unlink(missing_ok=True)
                            temporary = None
                        resource, validation = retrieve_file(True)
                    if resource.sha256 == main.pdf_sha256:
                        raise ValueError("attachment_duplicates_main_article")
                    role = attachment["role"]
                    duplicate = by_content.get((role, resource.sha256))
                    if duplicate:
                        diagnostics.append(
                            {
                                "status": "DUPLICATE_ATTACHMENT_CONTENT",
                                "source_record": duplicate["source_record"],
                                "path": duplicate["path"],
                                "sha256": duplicate["sha256"],
                                "source_url": redact_url_for_record(attachment["url"]),
                            }
                        )
                        reused_entry = {**duplicate, "status": "REUSED"}
                        if not any(
                            item.get("path") == duplicate["path"]
                            and item.get("role") == duplicate["role"]
                            for item in items
                        ):
                            items.append(reused_entry)
                        if library:
                            library.register_attachment(
                                main.pdf_path,
                                duplicate["path"],
                                role=duplicate["role"],
                                source_record=duplicate["source_record"],
                            )
                        record_delivery(deliveries, attachment, reused_entry)
                        current_recorded = True
                        iteration_completed = True
                        continue
                    if temporary is None:
                        raise ValueError("missing_temporary_attachment")
                    if sha256_file(temporary) != resource.sha256:
                        raise ValueError("attachment_transport_hash_mismatch")
                    suffix_label = {
                        "SUPPLEMENT": "SI",
                        "SOURCE_DATA": "SourceData",
                        "PEER_REVIEW": "PeerReview",
                        "REPORTING_SUMMARY": "ReportingSummary",
                    }[role]
                    needs_pdf_sidecar = (
                        attachment["extension"] == ".pdf"
                        and role == "SUPPLEMENT"
                        and validation.get("parseable", True)
                    )
                    source_url_sha256 = hashlib.sha256(
                        attachment["url"].encode()
                    ).hexdigest()
                    receipt = {
                        "schema": _SCHEMA,
                        "acquired_at": datetime.now(timezone.utc).isoformat(),
                        "role": role,
                        "status": "SAVED",
                        "candidate_id": candidate_id(attachment),
                        "parent": {
                            "article_id": main.article_id,
                            "pdf_sha256": main.pdf_sha256,
                            "sidecar_sha256": main.sidecar_sha256,
                            "doi": main.doi,
                        },
                        "sha256": resource.sha256,
                        "source_page": attachment["page"],
                        "source_url": redact_url_for_record(attachment["url"]),
                        "source_url_sha256": source_url_sha256,
                        "final_url": redact_url_for_record(resource.final_url),
                        "link_label": attachment["label"],
                        "association_basis": attachment.get(
                            "association_basis",
                            "sole_scholarly_DOI_on_official_page_and_explicit_attachment_link",
                        ),
                        "association_evidence": attachment.get("evidence"),
                        "repository_provenance": repository_provenance,
                        "transport": transport,
                        "transport_diagnostics": file_diagnostics,
                        "retrieval": {
                            "http_status": getattr(resource, "http_status", None),
                            "content_type": getattr(resource, "content_type", None),
                            "size_bytes": temporary.stat().st_size,
                            "elapsed_seconds": getattr(
                                resource, "elapsed_seconds", None
                            ),
                            "redirects": [
                                {
                                    "from_url": redact_url_for_record(hop.from_url),
                                    "to_url": redact_url_for_record(hop.to_url),
                                    "status": hop.status_code,
                                }
                                for hop in getattr(resource, "redirects", ())
                            ],
                        },
                        "validation": validation,
                    }
                    commit_id = uuid4().hex
                    commits_dir = records / ".commits"
                    commit_path = commits_dir / f"{commit_id}.commit.json"
                    stage_file = dl_dir / f".stage-{commit_id}.part"
                    with (
                        stage_file.open("xb") as out_stage,
                        temporary.open("rb") as src_tmp,
                    ):
                        shutil.copyfileobj(src_tmp, out_stage)
                        out_stage.flush()
                        _fsync_handle(out_stage, diagnostics=diagnostics)
                    if sha256_file(stage_file) != resource.sha256:
                        stage_file.unlink(missing_ok=True)
                        raise ValueError("attachment_changed_during_copy")

                    try:
                        number = 1
                        with _journal_lock(
                            records, create=True, diagnostics=diagnostics
                        ):
                            while True:
                                reserved_targets = set()
                                if commits_dir.is_dir():
                                    for cf in list(commits_dir.glob("*.commit.json")):
                                        if _is_symlink_or_junction(cf):
                                            continue
                                        try:
                                            cdata = _read_journal_json(cf)
                                        except (
                                            OSError,
                                            UnicodeError,
                                            json.JSONDecodeError,
                                            ValueError,
                                        ):
                                            continue
                                        if isinstance(cdata, dict) and isinstance(
                                            cdata.get("target_path"), str
                                        ):
                                            reserved_targets.add(
                                                str(
                                                    _normalize_resolved(
                                                        Path(cdata["target_path"])
                                                    )
                                                ).casefold()
                                            )
                                while True:
                                    prefix = f"{main.pdf_path.stem}__{suffix_label}-{number:02d}"
                                    target = (
                                        directory / f"{prefix}{attachment['extension']}"
                                    )
                                    if (
                                        target.is_symlink()
                                        or _receipt_path(target).is_symlink()
                                    ):
                                        raise ValueError(
                                            "attachment_target_is_symbolic_link"
                                        )
                                    if (
                                        str(_normalize_resolved(target)).casefold()
                                        in reserved_targets
                                        or acquisition_sidecar_path(target).exists()
                                        or _receipt_path(target).exists()
                                        or (
                                            directory.is_dir()
                                            and any(
                                                p.name.casefold().startswith(
                                                    (prefix + ".").casefold()
                                                )
                                                for p in directory.iterdir()
                                            )
                                        )
                                    ):
                                        number += 1
                                        continue
                                    break
                                record = _receipt_path(target)
                                commit_payload: dict[str, Any] = {
                                    "schema": _COMMIT_SCHEMA,
                                    "commit_id": commit_id,
                                    "stage": "PREPARED",
                                    "created_at": datetime.now(
                                        timezone.utc
                                    ).isoformat(),
                                    "run_token": run_token,
                                    "target_path": str(target),
                                    "receipt_path": str(record),
                                    "pdf_sidecar_path": str(
                                        acquisition_sidecar_path(target)
                                    )
                                    if needs_pdf_sidecar
                                    else None,
                                    "temp_path": str(temporary),
                                    "sha256": resource.sha256,
                                    "role": role,
                                    "source_url_sha256": source_url_sha256,
                                    "parent": dict(receipt["parent"]),
                                    "receipt": receipt,
                                }
                                _write_journal_json(commit_path, commit_payload)
                                try:
                                    os.link(stage_file, target)
                                    created = True
                                    break
                                except FileExistsError:
                                    number += 1
                                except OSError as link_exc:
                                    if getattr(link_exc, "errno", None) == errno.EEXIST:
                                        number += 1
                                        continue
                                    target_part = target.with_name(
                                        f"{target.name}.{uuid4().hex}.part"
                                    )
                                    part_key = str(
                                        _normalize_resolved(target_part)
                                    ).casefold()
                                    with _TEMP_REGISTRY_LOCK:
                                        _ACTIVE_JOURNAL_PARTS.add(part_key)
                                    _record_staging_temp_path(
                                        records, run_token, target_part
                                    )
                                    try:
                                        with (
                                            target_part.open("xb") as output,
                                            stage_file.open("rb") as source,
                                        ):
                                            shutil.copyfileobj(source, output)
                                            output.flush()
                                            _fsync_handle(
                                                output, diagnostics=diagnostics
                                            )
                                        if sha256_file(target_part) != resource.sha256:
                                            raise ValueError(
                                                "attachment_changed_during_copy"
                                            )
                                        if target.exists() or _is_symlink_or_junction(
                                            target
                                        ):
                                            number += 1
                                            continue
                                        for attempt in range(12):
                                            try:
                                                os.replace(target_part, target)
                                                created = True
                                                break
                                            except OSError as rep_exc:
                                                if (
                                                    attempt + 1 >= 12
                                                    or not _is_transient_windows_lock_error(
                                                        rep_exc
                                                    )
                                                    or not target_part.exists()
                                                ):
                                                    raise
                                                time.sleep(
                                                    min(0.05, 0.005 * (attempt + 1))
                                                )
                                        if created:
                                            break
                                    finally:
                                        with _TEMP_REGISTRY_LOCK:
                                            _ACTIVE_JOURNAL_PARTS.discard(part_key)
                                        try:
                                            _unlink_journal_file(target_part)
                                        except OSError:
                                            pass
                    finally:
                        stage_file.unlink(missing_ok=True)

                    if sha256_file(target) != resource.sha256:
                        raise ValueError("attachment_changed_during_copy")
                    commit_payload["stage"] = "TARGET_PUBLISHED"
                    with _journal_lock(records, diagnostics=diagnostics):
                        _write_journal_json(commit_path, commit_payload)
                    if (
                        needs_pdf_sidecar
                        and not acquisition_sidecar_path(target).exists()
                    ):
                        register_local_pdf(
                            target,
                            output_dir=directory,
                            title=f"{main.title or main.doi} — Supplementary Information",
                            role="SUPPLEMENT",
                            parent_pdf=main.pdf_path,
                            parent_sidecar=main.sidecar_path,
                        )
                    if not record.exists():
                        _write_new_json(record, receipt)
                    if library:
                        library.register_attachment(
                            main.pdf_path, target, role=role, source_record=record
                        )
                    # Step 7: unlink temporary BEFORE unlinking commit_path
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                        temporary = None
                    if commit_path is not None:
                        with _journal_lock(records, diagnostics=diagnostics):
                            _unlink_journal_file(commit_path)
                        commit_path = None
                    saved_item = {
                        "status": "SAVED",
                        "path": str(target),
                        "role": role,
                        "sha256": resource.sha256,
                        "source_record": str(record),
                        "transport": transport,
                        "parseable": validation["parseable"],
                        "identity_status": "DECLARED"
                        if role == "SUPPLEMENT"
                        and attachment["extension"] == ".pdf"
                        and validation.get("parseable", True)
                        else "OFFICIAL_LINK",
                    }
                    if "unparseable_reason" in validation:
                        saved_item["unparseable_reason"] = validation[
                            "unparseable_reason"
                        ]
                    if "integrity_depth" in validation:
                        saved_item["integrity_depth"] = validation["integrity_depth"]
                    items.append(saved_item)
                    by_content[(role, resource.sha256)] = saved_item
                    verified_historical_deliveries.append(
                        {
                            "candidate_id": candidate_id(attachment),
                            "role": role,
                            "sha256": resource.sha256,
                            "path": str(target),
                            "source_record": str(record),
                            "source_url": redact_url_for_record(attachment["url"]),
                            "source_url_sha256": source_url_sha256,
                            "label": attachment.get("label"),
                            "size_bytes": target.stat().st_size,
                            "parseable": bool(validation.get("parseable")),
                        }
                    )
                    record_delivery(deliveries, attachment, items[-1])
                    current_recorded = True
                    iteration_completed = True
                except SIWaitStopped as exc:
                    if exc.error is not None:
                        raise
                    interaction_skipped = True
                    items.append({"status": "SKIPPED", "role": attachment["role"]})
                    record_delivery(deliveries, attachment, items[-1])
                    current_recorded = True
                    iteration_completed = True
                    break
                except Exception as exc:
                    from aletheia_nexus.core.task_control import TaskCancelled

                    if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                        raise
                    # Once a complete receipt exists, retain the durable downloaded
                    # evidence even if optional mutable library registration failed.
                    if created and target and not _receipt_path(target).exists():
                        _try_cleanup_file(target, diagnostics)
                        _try_cleanup_file(acquisition_sidecar_path(target), diagnostics)
                        if commit_path is not None:
                            with _journal_lock(records, diagnostics=diagnostics):
                                _unlink_journal_file(commit_path)
                            commit_path = None
                    reason = (
                        str(exc)
                        if isinstance(exc, ValueError)
                        and re.fullmatch(r"[a-z_]+", str(exc))
                        else type(exc).__name__
                    )
                    items.append(
                        {
                            "status": "REFERENCE_ONLY",
                            "role": attachment["role"],
                            "source_url": redact_url_for_record(attachment["url"]),
                            "error": reason,
                            "downloaded": False,
                        }
                        if reason
                        == "attachment_archive_contains_only_external_references"
                        else _oversized_attachment(attachment, max_bytes=max_bytes)
                        if _is_attachment_too_large(exc)
                        else {
                            "status": "INTERACTION_REQUIRED"
                            if reason == "attachment_interaction_required"
                            else "FAILED",
                            "role": attachment["role"],
                            "error": reason,
                            "error_type": type(exc).__name__,
                            "source_url": redact_url_for_record(attachment["url"]),
                            "diagnostics": file_diagnostics,
                        }
                    )
                    record_delivery(deliveries, attachment, items[-1])
                    current_recorded = True
                    iteration_completed = True
                finally:
                    if temporary and commit_path is None:
                        temporary.unlink(missing_ok=True)
            finally:
                # Boundary 2: persist per-file delivery/outcome snapshot
                if iteration_completed:
                    reconciled_inventory, inv_path = _persist_inventory(
                        stop_reason="INTERACTION_SKIPPED"
                        if interaction_skipped
                        else None
                    )
            current_attachment = None
        current_attachment = None
    except BaseException as exc:
        from aletheia_nexus.core.task_control import TaskCancelled

        inner_err = exc.error if isinstance(exc, SIWaitStopped) else exc
        is_cancel = isinstance(inner_err, (TaskCancelled, AcquisitionCancelledError))
        if is_cancel:
            stop_reason = "CANCELLED"
            if current_attachment is not None and not current_recorded:
                record_delivery(
                    deliveries,
                    current_attachment,
                    {"status": "CANCELLED", "reason": "CANCELLED"},
                )
                current_recorded = True
        else:
            err_name = (
                type(inner_err).__name__
                if inner_err is not None
                else type(exc).__name__
            )
            stop_reason = err_name
            if current_attachment is not None and not current_recorded:
                record_delivery(
                    deliveries,
                    current_attachment,
                    {
                        "status": "FAILED",
                        "error": err_name,
                        "error_type": err_name,
                    },
                )
                current_recorded = True
        if isinstance(exc, AcquisitionCancelledError):
            caught_cancel_exc = TaskCancelled(str(exc))
            raise caught_cancel_exc from exc
        if isinstance(exc, SIWaitStopped) and isinstance(
            exc.error, AcquisitionCancelledError
        ):
            caught_cancel_exc = TaskCancelled(str(exc.error))
            raise caught_cancel_exc from exc
        if isinstance(exc, SIWaitStopped) and isinstance(exc.error, TaskCancelled):
            caught_cancel_exc = exc.error
            raise caught_cancel_exc from exc
        elif isinstance(exc, TaskCancelled):
            caught_cancel_exc = exc
        raise
    finally:
        # Pre-settlement live verification of every SAVED/REUSED item before final inventory persistence
        dir_root = _normalize_resolved(directory.resolve())
        lib_root_res = (
            _normalize_resolved(Path(library.root).resolve())
            if library is not None and getattr(library, "root", None) is not None
            else None
        )
        settlement_roots = (
            (dir_root, lib_root_res)
            if lib_root_res is not None and lib_root_res != dir_root
            else (dir_root,)
        )
        inflight_review_issue: str | None = None
        inflight_review_reason: str | None = None
        if stop_reason is None:
            for item in items:
                if not isinstance(item, dict) or item.get("status") not in {
                    "SAVED",
                    "REUSED",
                }:
                    continue
                item_path_raw = item.get("path")
                item_sr_raw = item.get("source_record")
                item_role = item.get("role")
                item_sha = item.get("sha256")
                rv = (
                    verify_attachment_receipt_file(
                        Path(item_sr_raw),
                        expected_parent=main,
                        expected_role=item_role if isinstance(item_role, str) else None,
                        expected_sha256=item_sha if isinstance(item_sha, str) else None,
                        file_path=Path(item_path_raw)
                        if isinstance(item_path_raw, str)
                        else None,
                        roots=settlement_roots,
                        standalone=False,
                    )
                    if isinstance(item_sr_raw, str) and item_sr_raw
                    else {
                        "valid": False,
                        "issue": "MISSING_RECEIPT",
                        "file_issue": None,
                    }
                )
                if not rv.get("valid"):
                    issue_code = str(
                        rv.get("issue") or rv.get("file_issue") or "INVALID_EVIDENCE"
                    )
                    is_review_issue = issue_code in {
                        "MISSING_RECEIPT",
                        "INVALID_RECEIPT",
                        "PARENT_MISMATCH",
                        "RECEIPT_MISMATCH",
                    }
                    err_token = f"inflight_{issue_code.lower()}"
                    item["status"] = "NEEDS_REVIEW" if is_review_issue else "FAILED"
                    item["error"] = err_token
                    errors = [*errors, {"status": item["status"], "error": err_token}]
                    if is_review_issue and inflight_review_issue is None:
                        inflight_review_issue = issue_code
                        inflight_review_reason = str(
                            rv.get("reason")
                            or "执行期间 SI 交付证据损坏或归属不一致，请人工核对。"
                        )
                    diagnostics.append(
                        {
                            "status": "INFLIGHT_EVIDENCE_DEGRADED",
                            "issue": issue_code,
                            "path": item_path_raw,
                            "source_record": item_sr_raw,
                        }
                    )
                    for d_rec in deliveries:
                        if not isinstance(d_rec, dict):
                            continue
                        if (
                            isinstance(item_sr_raw, str)
                            and d_rec.get("source_record") == item_sr_raw
                        ) or (
                            isinstance(item_path_raw, str)
                            and d_rec.get("path") == item_path_raw
                        ):
                            d_rec["status"] = "FAILED"
                            d_rec["error"] = err_token
                            d_rec["reason"] = issue_code
                    verified_historical_deliveries[:] = [
                        vh
                        for vh in verified_historical_deliveries
                        if not (
                            (
                                isinstance(item_sr_raw, str)
                                and vh.get("source_record") == item_sr_raw
                            )
                            or (
                                isinstance(item_path_raw, str)
                                and vh.get("path") == item_path_raw
                            )
                        )
                    ]

        # Boundary 3: persist inventory on cancel/exception/exit without masking original error
        if staging_dir is not None and owner_lock_path is not None:
            _unregister_staging_dir(
                records, run_token, staging_dir, owner_lock_handle, owner_lock_path
            )
        commits_dir = records / ".commits"
        with _journal_lock(records, diagnostics=diagnostics):
            if commits_dir.is_dir() and not any(commits_dir.iterdir()):
                try:
                    commits_dir.rmdir()
                except OSError:
                    pass
        if stop_reason is None and (
            interaction_skipped or any(i.get("status") == "SKIPPED" for i in items)
        ):
            stop_reason = "INTERACTION_SKIPPED"
        reconciled_inventory, inv_path = _persist_inventory(stop_reason=stop_reason)
        if caught_cancel_exc is not None:
            _attach_cancel_persistence(caught_cancel_exc)

    un_delivered_over_limit = (
        any(
            isinstance(e.get("delivery"), dict)
            and e["delivery"].get("reason") == "FILE_LIMIT"
            for e in reconciled_inventory.get("entries", [])
        )
        if isinstance(reconciled_inventory, dict)
        else len(candidates) > max_files
    )
    truncated = discovery_truncated or un_delivered_over_limit

    # Final pre-settlement live verification across main PDF, all attachments, receipts, inventory, and library binding
    main_degraded_reason: str | None = None
    try:
        live_main = validate_parser_input(main.pdf_path, sidecar_path=main.sidecar_path)
        if (
            live_main.document_role != "ARTICLE"
            or live_main.identity_basis != main.identity_basis
            or live_main.pdf_sha256 != main.pdf_sha256
            or live_main.sidecar_sha256 != main.sidecar_sha256
            or live_main.article_id != main.article_id
            or _doi_key(live_main.doi) != _doi_key(main.doi)
        ):
            main_degraded_reason = "inflight_main_identity_mismatch"
    except (OSError, ValueError):
        main_degraded_reason = (
            "inflight_main_missing"
            if not main.pdf_path.exists()
            else "inflight_main_pdf_invalid"
        )

    # Pre-settlement live verification of .si-inventory.json, library binding, and .commits on disk
    inflight_inv_issue: str | None = None
    if inv_path is not None and inventory_persisted:
        if not inv_path.is_file() or _is_symlink_or_junction(inv_path):
            inflight_inv_issue = "MISSING_INVENTORY"
        else:
            try:
                inv_disk_raw = _read_journal_json(inv_path)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                inv_disk_raw = None
            validated_disk_inv, _ = validate_inventory_payload(
                inv_disk_raw, expected_doi=main.doi
            )
            if validated_disk_inv is None:
                inflight_inv_issue = "INVALID_INVENTORY"
            else:
                disk_entries = validated_disk_inv.get("entries") or []
                disk_deliv_keys = {
                    (
                        str(Path(e["delivery"]["source_record"]).resolve()).casefold()
                        if isinstance(e["delivery"].get("source_record"), str)
                        and e["delivery"]["source_record"]
                        else None,
                        e.get("role"),
                        e["delivery"].get("sha256"),
                    )
                    for e in disk_entries
                    if isinstance(e, dict)
                    and isinstance(e.get("delivery"), dict)
                    and e["delivery"].get("status") in {"SAVED", "REUSED"}
                }
                for it in items:
                    if not isinstance(it, dict) or it.get("status") not in {
                        "SAVED",
                        "REUSED",
                    }:
                        continue
                    it_sr = (
                        str(Path(it["source_record"]).resolve()).casefold()
                        if isinstance(it.get("source_record"), str)
                        and it["source_record"]
                        else None
                    )
                    key = (it_sr, it.get("role"), it.get("sha256"))
                    if key not in disk_deliv_keys and not any(
                        dk[1] == key[1] and dk[2] == key[2] for dk in disk_deliv_keys
                    ):
                        inflight_inv_issue = "INCOMPLETE_INVENTORY"
                        break
        if inflight_inv_issue is not None:
            errors = [
                *errors,
                {"status": "FAILED", "error": f"inflight_{inflight_inv_issue.lower()}"},
            ]

    inflight_lib_issue: str | None = None
    if library is not None and any(
        isinstance(it, dict) and it.get("status") in {"SAVED", "REUSED"} for it in items
    ):
        try:
            scan_res = library.scan() if hasattr(library, "scan") else {"items": []}
            lib_rows = scan_res.get("items") if isinstance(scan_res, dict) else None
            raw_snap = (
                library.attachment_bindings_snapshot()
                if hasattr(library, "attachment_bindings_snapshot")
                else {}
            )
            if not isinstance(lib_rows, list) or not isinstance(raw_snap, dict):
                inflight_lib_issue = "LIBRARY_UNAVAILABLE"
            else:
                main_pdf_res = _normalize_resolved(main.pdf_path.resolve())
                matched_row = next(
                    (
                        r
                        for r in lib_rows
                        if isinstance(r, dict)
                        and r.get("pdf_sha256") == main.pdf_sha256
                        and r.get("article_id") == main.article_id
                        and isinstance(r.get("pdf_path"), str)
                        and _normalize_resolved(Path(r["pdf_path"]).resolve())
                        == main_pdf_res
                    ),
                    None,
                )
                matched_pid = (
                    matched_row.get("id") if isinstance(matched_row, dict) else None
                )
                for it in items:
                    if not isinstance(it, dict) or it.get("status") not in {
                        "SAVED",
                        "REUSED",
                    }:
                        continue
                    it_path_str = it.get("path")
                    if not isinstance(it_path_str, str) or not it_path_str:
                        continue
                    it_res_key = str(
                        _normalize_resolved(Path(it_path_str).resolve())
                    ).casefold()
                    for b in raw_snap.values():
                        if not isinstance(b, dict) or not isinstance(
                            b.get("path"), str
                        ):
                            continue
                        b_path = Path(b["path"])
                        if (
                            not b_path.is_absolute()
                            and getattr(library, "root", None) is not None
                        ):
                            b_path = Path(library.root) / b_path
                        if (
                            str(_normalize_resolved(b_path.resolve())).casefold()
                            != it_res_key
                        ):
                            continue
                        b_src_raw = b.get("source")
                        b_src_mismatch = False
                        if (
                            isinstance(b_src_raw, str)
                            and b_src_raw
                            and isinstance(it.get("source_record"), str)
                            and it["source_record"]
                        ):
                            try:
                                b_src_path = Path(b_src_raw)
                                if (
                                    not b_src_path.is_absolute()
                                    and getattr(library, "root", None) is not None
                                ):
                                    b_src_path = Path(library.root) / b_src_path
                                it_src_path = Path(it["source_record"])
                                b_src_key = str(
                                    _normalize_resolved(b_src_path.resolve())
                                ).casefold()
                                it_src_key = str(
                                    _normalize_resolved(it_src_path.resolve())
                                ).casefold()
                                if b_src_key != it_src_key:
                                    if (
                                        not _is_symlink_or_junction(b_src_path)
                                        and not _is_symlink_or_junction(it_src_path)
                                        and b_src_path.is_file()
                                        and it_src_path.is_file()
                                        and any(
                                            _safe_within(b_src_path, r)
                                            for r in settlement_roots
                                        )
                                        and sha256_file(b_src_path)
                                        == sha256_file(it_src_path)
                                    ):
                                        b_src_mismatch = False
                                    else:
                                        b_src_mismatch = True
                            except OSError:
                                b_src_mismatch = True
                        if (
                            matched_pid is None
                            or b.get("parent_id") != matched_pid
                            or b.get("sha256") != it.get("sha256")
                            or (
                                isinstance(it.get("role"), str)
                                and b.get("role") != it.get("role")
                            )
                            or b_src_mismatch
                        ):
                            inflight_lib_issue = "LIBRARY_CONFLICT"
                            break
                    if inflight_lib_issue is not None:
                        break
        except Exception:
            inflight_lib_issue = "LIBRARY_UNAVAILABLE"
        if inflight_lib_issue is not None:
            errors = [
                *errors,
                {
                    "status": "NEEDS_REVIEW",
                    "error": f"inflight_{inflight_lib_issue.lower()}",
                },
            ]

    if main_degraded_reason is not None:
        errors = [*errors, {"status": "NEEDS_REVIEW", "error": main_degraded_reason}]
        diagnostics.append(
            {
                "status": "INFLIGHT_MAIN_EVIDENCE_CHANGED",
                "error": main_degraded_reason,
            }
        )

    post_ev: dict[str, Any]
    if main_degraded_reason is not None:
        post_ev = {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "reason_code": "si_inflight_main_changed",
            "reason": "执行期间正文 PDF 或来源侧录发生变化，已中止结算并转为待人工核对。",
            "evidence_issue": "MAIN_EVIDENCE_CHANGED",
            "evidence_status": "NEEDS_REVIEW",
            "resolved_items": [],
        }
    elif inflight_review_issue is not None:
        post_ev = {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "reason_code": f"si_{inflight_review_issue.lower()}",
            "reason": inflight_review_reason
            or "执行期间 SI 交付证据发生变化，请人工核对。",
            "evidence_issue": inflight_review_issue,
            "evidence_status": "NEEDS_REVIEW",
            "resolved_items": [],
        }
    elif inflight_lib_issue is not None:
        post_ev = {
            "category": "NEEDS_REVIEW",
            "si_status": "NEEDS_REVIEW",
            "reason_code": f"si_{inflight_lib_issue.lower()}",
            "reason": "执行期间文库索引或附件归属绑定发生异常，请人工核对。",
            "evidence_issue": inflight_lib_issue,
            "evidence_status": "NEEDS_REVIEW",
            "resolved_items": [],
        }
    elif inflight_inv_issue is not None or any(
        isinstance(it, dict) and str(it.get("error") or "").startswith("inflight_")
        for it in items
    ):
        inv_or_file_issue = inflight_inv_issue or "CORRUPT_FILE"
        post_ev = {
            "category": "SI_INCOMPLETE",
            "si_status": "PARTIAL"
            if any(
                isinstance(it, dict) and it.get("status") in {"SAVED", "REUSED"}
                for it in items
            )
            else "FAILED",
            "reason_code": f"si_{inv_or_file_issue.lower()}",
            "reason": "执行期间 SI 附件或清单在磁盘上发生损坏或缺失。",
            "evidence_issue": inv_or_file_issue,
            "evidence_status": "MISSING"
            if inv_or_file_issue == "MISSING_INVENTORY"
            else "CORRUPT",
            "resolved_items": [],
        }
    else:
        post_ev = {"category": "COMPLETE", "resolved_items": []}

    saved_count = sum(item.get("status") in {"SAVED", "REUSED"} for item in items)
    if inventory_required and not inventory_persisted:
        if inventory_persistence_error and inventory_persistence_error not in errors:
            errors = [*errors, dict(inventory_persistence_error)]
        final_status = "PERSISTENCE_INCOMPLETE" if saved_count > 0 else "FAILED"
    else:
        final_status = finalize_si_outcome(
            items,
            errors,
            truncated=truncated,
            inventory=reconciled_inventory,
            inventory_persisted=not (inventory_required and not inventory_persisted),
            evidence_check=post_ev,
        )
        if post_ev.get("category") == "SI_INCOMPLETE" and final_status in {
            "COMPLETED",
            "SI_NOT_FOUND",
        }:
            if (
                post_ev.get("evidence_issue") == "PERSISTENCE_INCOMPLETE"
                and saved_count > 0
            ):
                final_status = "PERSISTENCE_INCOMPLETE"
            elif saved_count > 0:
                final_status = "PARTIAL"
            else:
                final_status = "FAILED"

    needs_review_flag = (
        final_status == "NEEDS_REVIEW" or post_ev.get("category") == "NEEDS_REVIEW"
    )
    result_payload: dict[str, Any] = {
        "status": final_status,
        **inventory_result_fields(
            reconciled_inventory, inventory_persisted, diagnostics
        ),
        "items": items,
        "discovered": len(candidates),
        "inventory": reconciled_inventory,
        "inventory_path": str(inv_path)
        if (inv_path is not None and inventory_persisted)
        else None,
        "inventory_persisted": inventory_persisted,
        "inventory_error": dict(inventory_persistence_error)
        if inventory_persistence_error is not None
        else None,
        "truncated": truncated,
        "errors": errors,
        "diagnostics": diagnostics
        + (browser.diagnostics if browser is not None else []),
        "browser_handoff_scope": "DOI_confirmed_official_existing_or_owned_article_tabs"
        if browser is not None
        else None,
        "si_directory": str(directory) if directory.exists() else None,
        "main_status_unchanged": main_degraded_reason is None,
    }
    if needs_review_flag:
        result_payload["needs_review"] = True
        if post_ev.get("evidence_issue"):
            result_payload["evidence_issue"] = post_ev["evidence_issue"]
        if post_ev.get("reason_code"):
            result_payload["reason_code"] = post_ev["reason_code"]
        if post_ev.get("reason"):
            result_payload["reason"] = post_ev["reason"]
        if post_ev.get("resolved_items"):
            result_payload["resolved_items"] = post_ev["resolved_items"]
    if (
        final_status == "PARTIAL"
        and not needs_review_flag
        and post_ev["category"] == "COMPLETE"
        and inventory_persisted
        and not truncated
        and only_discovery_pending(reconciled_inventory, result_payload)
    ):
        delivery = verify_bound_supplements(
            main, result_payload, library=library, root=ev_root
        )
        result_payload.update(verified_delivery_fields(delivery, result_payload))
    return result_payload


__all__ = [
    "attachment_role",
    "discover_attachments",
    "supplement_outcome",
    "validate_downloaded_attachment",
    "discover_supplement_candidates",
    "acquire_supplements",
    "rebuild_supplement_inventory",
    "verify_bound_supplements",
    "register_temp_artifact",
    "unregister_temp_artifact",
    "discovery_allows_completion",
    "finalize_si_outcome",
]
