"""Explicit official-page attachments, independent of main-PDF verification.

Only DOI-bound scholarly pages and explicit attachment links are considered.
Generic site crawling, authentication escalation, archive extraction and guessing
article identity from filenames are deliberately absent.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import shutil
import zipfile
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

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
from .supplement_interaction import SIInteraction, SIWaitStopped
from .supplement_inventory import (
    SCHEMA as INVENTORY_SCHEMA,
)
from .supplement_inventory import (
    candidate_id,
    incomplete_discovery_errors,
    preserve_verified_inventory_on_cancel,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)

_SCHEMA = "aletheia-nexus/attachment-source/v1"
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
            excluded.append(
                {
                    "url": redact_url_for_record(url),
                    "reason": "attachment_host_not_covered",
                    "role": attachment["role"] if attachment else None,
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
    return {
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


def _receipt_path(path: Path) -> Path:
    return path.parent / "json" / (path.name + ".attachment.json")


def _write_new_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _known_attachment(
    main, directory: Path, attachment: dict, library=None, *, diagnostics=None
):
    if not directory.is_dir():
        return None
    url_key = hashlib.sha256(attachment["url"].encode()).hexdigest()
    receipts = [
        (receipt_path, directory / receipt_path.name.removesuffix(".attachment.json"))
        for receipt_path in (directory / "json").glob("*.attachment.json")
    ]
    # Library locators remain valid after safe rename/category moves, while the
    # original attachment-source receipt stays immutable at its historical path.
    if library is not None and hasattr(library, "scan"):
        for paper in library.scan()["items"]:
            if paper.get("pdf_sha256") != main.pdf_sha256:
                continue
            for item in paper.get("attachments", []):
                source = item.get("source")
                if isinstance(source, str):
                    try:
                        receipt_path = library.path(source, existing=True)
                        candidate = library.path(item["path"], existing=True)
                        receipts.append((receipt_path, candidate))
                    except (OSError, ValueError):
                        continue
    for receipt_path, candidate in receipts:
        try:
            if any(
                path.is_symlink()
                or (hasattr(path, "is_junction") and path.is_junction())
                for path in (receipt_path, candidate)
            ):
                continue
            receipt = json.loads(receipt_path.read_text("utf-8"))
            if not isinstance(receipt, dict) or not isinstance(
                receipt.get("parent"), dict
            ):
                continue
            if (
                receipt.get("schema") == _SCHEMA
                and receipt.get("parent", {}).get("pdf_sha256") == main.pdf_sha256
                and receipt.get("parent", {}).get("article_id") == main.article_id
                and receipt.get("parent", {}).get("sidecar_sha256")
                == main.sidecar_sha256
                and receipt.get("role") == attachment["role"]
                and (
                    receipt.get("source_url_sha256") == url_key
                    or bool(attachment.get("expected_md5"))
                )
                and candidate.is_file()
                and sha256_file(candidate) == receipt.get("sha256")
            ):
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
                suffix = candidate.suffix.lower()
                try:
                    if suffix not in _SUFFIXES:
                        raise ValueError("unsupported_attachment_extension")
                    validation_meta = _validate_attachment(candidate, suffix)
                except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                    if diagnostics is not None:
                        reason = (
                            str(exc)
                            if isinstance(exc, ValueError)
                            and re.fullmatch(r"[a-z_]+", str(exc))
                            else type(exc).__name__
                        )
                        diagnostics.append(
                            {
                                "status": "LEGACY_ATTACHMENT_VALIDATION_FAILED",
                                "path": str(candidate),
                                "source_record": str(receipt_path),
                                "error": reason,
                            }
                        )
                    continue
                known_item = {
                    "status": "REUSED",
                    "path": str(candidate),
                    "role": receipt["role"],
                    "sha256": receipt["sha256"],
                    "source_record": str(receipt_path),
                    "parseable": bool(validation_meta.get("parseable")),
                }
                if "unparseable_reason" in validation_meta:
                    known_item["unparseable_reason"] = validation_meta[
                        "unparseable_reason"
                    ]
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
        for paper in library.scan()["items"]:
            if paper.get("pdf_sha256") != main.pdf_sha256:
                continue
            for item in paper.get("attachments", []):
                source = item.get("source")
                if isinstance(source, str):
                    try:
                        receipts.append(
                            (
                                library.path(source, existing=True),
                                library.path(item["path"], existing=True),
                            )
                        )
                    except (OSError, ValueError):
                        continue
    by_content = {}
    for receipt_path, candidate in receipts:
        try:
            if any(
                path.is_symlink()
                or (hasattr(path, "is_junction") and path.is_junction())
                for path in (receipt_path, candidate)
            ):
                continue
            receipt = json.loads(receipt_path.read_text("utf-8"))
            if not isinstance(receipt, dict) or not isinstance(
                receipt.get("parent"), dict
            ):
                continue
            if (
                receipt.get("schema") == _SCHEMA
                and receipt.get("parent", {}).get("pdf_sha256") == main.pdf_sha256
                and receipt.get("parent", {}).get("article_id") == main.article_id
                and receipt.get("parent", {}).get("sidecar_sha256")
                == main.sidecar_sha256
                and isinstance(receipt.get("role"), str)
                and isinstance(receipt.get("sha256"), str)
                and candidate.is_file()
                and sha256_file(candidate) == receipt["sha256"]
            ):
                key = (receipt["role"], receipt["sha256"])
                if key in by_content:
                    continue
                suffix = candidate.suffix.lower()
                try:
                    if suffix not in _SUFFIXES:
                        raise ValueError("unsupported_attachment_extension")
                    validation_meta = _validate_attachment(candidate, suffix)
                except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                    if diagnostics is not None:
                        reason = (
                            str(exc)
                            if isinstance(exc, ValueError)
                            and re.fullmatch(r"[a-z_]+", str(exc))
                            else type(exc).__name__
                        )
                        diagnostics.append(
                            {
                                "status": "LEGACY_ATTACHMENT_VALIDATION_FAILED",
                                "path": str(candidate),
                                "source_record": str(receipt_path),
                                "error": reason,
                            }
                        )
                    continue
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


def supplement_outcome(items, errors, *, truncated=False):
    """One completion contract for independent and article-bound acquisition."""
    saved = sum(item["status"] in {"SAVED", "REUSED"} for item in items)
    material_items = [item for item in items if item["status"] != "REFERENCE_ONLY"]
    if saved:
        return (
            "COMPLETED"
            if saved == len(material_items) and not errors and not truncated
            else "PARTIAL"
        )
    if items and not material_items and not errors:
        return "PARTIAL"
    if any(item.get("status") == "INTERACTION_REQUIRED" for item in [*items, *errors]):
        return "INTERACTION_REQUIRED"
    if truncated:
        return "PARTIAL"
    if items and not errors:
        for status in ("SKIPPED_TOO_LARGE", "SKIPPED"):
            if all(item["status"] == status for item in items):
                return status
    return "FAILED" if items or errors else "SI_NOT_FOUND"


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
    from aletheia_nexus.workbench.jobs import TaskCancelled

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
        if native.get("items"):
            # A successful independent publisher route supersedes earlier
            # discovery failures; its own partial manifest stays visible.
            errors.extend(native.get("errors", []))
        else:
            diagnostics.extend(native.get("errors", []))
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
                diagnostics.extend(errors)
                errors = expanded["errors"]
                break
            errors.extend(expanded["errors"])
        except Exception as exc:
            from aletheia_nexus.workbench.jobs import TaskCancelled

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
            diagnostics.extend(errors)
            diagnostics.extend(expanded["diagnostics"])
            errors = expanded["errors"]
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
            from aletheia_nexus.workbench.jobs import TaskCancelled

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
    if repository_files_found:
        # Additional route checks inform coverage; they do not invalidate the
        # already verified manifest's delivery contract. Keep failures visible.
        diagnostics.extend(errors)
        errors = repository_errors
    # Preserve all observations in the inventory, but fetch a same-role URL once.
    unique: dict[str, dict[str, Any]] = {}
    for item in discoveries:
        current = unique.setdefault(candidate_id(item), dict(item))
        for field in ("expected_size", "expected_md5"):
            if current.get(field) is None and item.get(field) is not None:
                current[field] = item[field]
    if not unique and not errors:
        errors.extend(incomplete_discovery_errors(inventory))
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
                from aletheia_nexus.workbench.jobs import TaskCancelled

                raise TaskCancelled(str(exc.error)) from exc.error
            raise exc.error
        result = {
            "status": "SKIPPED",
            "items": [],
            "errors": [],
            "diagnostics": [],
            "main_status_unchanged": True,
        }
    except AcquisitionCancelledError as exc:
        from aletheia_nexus.workbench.jobs import TaskCancelled

        raise TaskCancelled(str(exc)) from exc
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
    inventory_write_failures = 0
    inventory_reconciled = True
    candidate_inv_path = records / f"{main.pdf_path.stem}.si-inventory.json"
    if not candidate_inv_path.resolve().is_relative_to(records.resolve()):
        raise ValueError("unsafe_SI_inventory_path")
    excluded_roles = () if include_peer_review else ("PEER_REVIEW",)

    def _build_stopped_inventory(
        reason: str = "CANCELLED",
    ) -> tuple[dict[str, Any], bool]:
        existing = discovery_state.get("discovery")
        if isinstance(existing, dict) and isinstance(existing.get("inventory"), dict):
            return existing["inventory"], False
        prev_inv = _load_existing_inventory(candidate_inv_path, expected_doi=main.doi)
        if prev_inv is None:
            # Even if a previous run failed writing .si-inventory.json, never erase
            # verified on-disk deliveries + receipts during a rediscovery cancel.
            rebuilt_info = rebuild_supplement_inventory(
                main,
                library=library,
                include_peer_review=include_peer_review,
                persist=False,
            )
            if rebuilt_info["verified_count"] > 0:
                prev_inv = rebuilt_info["inventory"]
        if prev_inv is not None and prev_inv.get("entries"):
            live_atts = _live_library_attachments_for_main(main, library)
            preserved = preserve_verified_inventory_on_cancel(
                prev_inv,
                verify_entry=lambda e: _verify_bound_inventory_entry_on_disk(
                    main,
                    directory,
                    e,
                    library=library,
                    live_attachments=live_atts,
                ),
                excluded_roles=excluded_roles,
                stop_reason=reason,
            )
            return preserved, True
        fallback_sources: list[dict[str, Any]] = []
        record_source(
            fallback_sources,
            "article",
            "official_article",
            {"status": reason, "reason": reason},
        )
        return reconcile_inventory(main.doi, fallback_sources, []), False

    def _persist_inventory(
        stop_reason: str | None = None,
        *,
        inventory_override: dict[str, Any] | None = None,
        preserve_direct: bool = False,
    ):
        nonlocal inventory_write_failures, inventory_reconciled
        if preserve_direct and inventory_override is not None:
            reconciled = deepcopy(inventory_override)
        else:
            base_inventory = (
                inventory_override
                if inventory_override is not None
                else discovery_state["discovery"]["inventory"]
            )
            reconciled = reconcile_delivery(
                base_inventory,
                deliveries,
                excluded_roles=excluded_roles,
                max_files=max_files,
                stop_reason=stop_reason,
            )
        discovery_executed = any(
            source.get("status") != "NOT_CHECKED"
            for source in reconciled.get("sources", ())
        )
        if (
            not preserve_direct
            and not (discoveries or items or deliveries or discovery_executed)
            and stop_reason != "CANCELLED"
        ):
            return reconciled, None
        try:
            atomic_json(candidate_inv_path, reconciled)
            if inventory_write_failures > 0:
                diagnostics.append(
                    {
                        "status": "SI_INVENTORY_WRITE_RECOVERED",
                        "prior_failures": inventory_write_failures,
                    }
                )
            inventory_reconciled = True
            return reconciled, candidate_inv_path
        except Exception as inv_exc:
            inventory_write_failures += 1
            inventory_reconciled = False
            diagnostics.append(
                {
                    "status": "SI_INVENTORY_WRITE_FAILED",
                    "error": type(inv_exc).__name__,
                }
            )
            return reconciled, None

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
        from aletheia_nexus.workbench.jobs import TaskCancelled

        if isinstance(exc, SIWaitStopped) and exc.error is None:
            stopped, preserve = _build_stopped_inventory("INTERACTION_SKIPPED")
            inventory, path = _persist_inventory(
                stop_reason="INTERACTION_SKIPPED",
                inventory_override=stopped,
                preserve_direct=preserve,
            )
            return {
                "status": "SKIPPED",
                "items": [],
                "errors": [],
                "diagnostics": diagnostics,
                "interaction_skipped": True,
                "inventory": inventory,
                "inventory_path": str(path) if path is not None else None,
                "inventory_reconciled": inventory_reconciled,
                "inventory_write_failed": not inventory_reconciled,
                "main_status_unchanged": True,
            }
        inner_err = exc.error if isinstance(exc, SIWaitStopped) else exc
        if isinstance(inner_err, (TaskCancelled, AcquisitionCancelledError)):
            try:
                cancel_inv, preserve_direct = _build_stopped_inventory()
                _persist_inventory(
                    stop_reason="CANCELLED",
                    inventory_override=cancel_inv,
                    preserve_direct=preserve_direct,
                )
            except Exception:
                pass
            if isinstance(inner_err, TaskCancelled) and isinstance(exc, SIWaitStopped):
                raise inner_err from exc
            if isinstance(inner_err, AcquisitionCancelledError):
                raise TaskCancelled(str(inner_err)) from exc
            raise
        raise
    discoveries = discovery["items"]
    errors = discovery["errors"]
    diagnostics = [*diagnostics, *discovery["diagnostics"]]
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

                    def retrieve_file(use_browser=False):
                        nonlocal temporary, transport
                        if use_browser:
                            transport = "browser_session"
                            resource = browser.file_fetch(
                                attachment["url"],
                                source_page=attachment["page"],
                                extension=attachment["extension"],
                                output_dir=directory,
                                max_bytes=max_bytes,
                                timeout=timeout,
                                diagnostics=file_diagnostics,
                                attachment=attachment,
                            )
                        elif file_fetch is not None:
                            resource = file_fetch(
                                attachment["url"],
                                output_dir=directory,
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
                                output_dir=directory,
                                max_bytes=max_bytes,
                                timeout=timeout,
                                diagnostics=file_diagnostics,
                                **({"allow_fake_ip": True} if allow_fake_ip else {}),
                                **extra_official,
                            )
                        temporary = resource.local_path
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
                        from aletheia_nexus.workbench.jobs import TaskCancelled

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
                    suffix_label = {
                        "SUPPLEMENT": "SI",
                        "SOURCE_DATA": "SourceData",
                        "PEER_REVIEW": "PeerReview",
                        "REPORTING_SUMMARY": "ReportingSummary",
                    }[role]
                    number = 1
                    while True:
                        prefix = f"{main.pdf_path.stem}__{suffix_label}-{number:02d}"
                        target = directory / f"{prefix}{attachment['extension']}"
                        if target.is_symlink() or _receipt_path(target).is_symlink():
                            raise ValueError("attachment_target_is_symbolic_link")
                        if (
                            acquisition_sidecar_path(target).exists()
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
                        try:
                            # Exclusive creation protects against concurrent downloads;
                            # no successful attachment can be overwritten.
                            if temporary is None:
                                raise ValueError("missing_temporary_attachment")
                            with (
                                target.open("xb") as output,
                                temporary.open("rb") as source,
                            ):
                                created = True
                                shutil.copyfileobj(source, output)
                            break
                        except FileExistsError:
                            number += 1
                    if sha256_file(target) != resource.sha256:
                        raise ValueError("attachment_changed_during_copy")
                    receipt = {
                        "schema": _SCHEMA,
                        "acquired_at": datetime.now(timezone.utc).isoformat(),
                        "role": role,
                        "status": "SAVED",
                        "parent": {
                            "article_id": main.article_id,
                            "pdf_sha256": main.pdf_sha256,
                            "sidecar_sha256": main.sidecar_sha256,
                            "doi": main.doi,
                        },
                        "sha256": resource.sha256,
                        "source_page": attachment["page"],
                        "source_url": redact_url_for_record(attachment["url"]),
                        "source_url_sha256": hashlib.sha256(
                            attachment["url"].encode()
                        ).hexdigest(),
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
                            "size_bytes": target.stat().st_size,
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
                    if (
                        attachment["extension"] == ".pdf"
                        and role == "SUPPLEMENT"
                        and validation.get("parseable", True)
                    ):
                        register_local_pdf(
                            target,
                            output_dir=directory,
                            title=f"{main.title or main.doi} — Supplementary Information",
                            role="SUPPLEMENT",
                            parent_pdf=main.pdf_path,
                            parent_sidecar=main.sidecar_path,
                        )
                    record = _receipt_path(target)
                    _write_new_json(record, receipt)
                    if library:
                        library.register_attachment(
                            main.pdf_path, target, role=role, source_record=record
                        )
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
                    from aletheia_nexus.workbench.jobs import TaskCancelled

                    if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                        raise
                    # Once a complete receipt exists, retain the durable downloaded
                    # evidence even if optional mutable library registration failed.
                    if created and target and not _receipt_path(target).exists():
                        target.unlink(missing_ok=True)
                        acquisition_sidecar_path(target).unlink(missing_ok=True)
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
                    if temporary:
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
        from aletheia_nexus.workbench.jobs import TaskCancelled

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
            raise TaskCancelled(str(exc)) from exc
        raise
    finally:
        # Boundary 3: persist inventory on cancel/exception/exit without masking original error
        if stop_reason is None and (
            interaction_skipped or any(i.get("status") == "SKIPPED" for i in items)
        ):
            stop_reason = "INTERACTION_SKIPPED"
        try:
            reconciled_inventory, inv_path = _persist_inventory(stop_reason=stop_reason)
        except Exception:
            pass

    truncated = discovery_truncated or len(candidates) > max_files
    if len(candidates) > max_files:
        reused_within_limit = sum(1 for item in items if item.get("status") == "REUSED")
        blocked_count = len(candidates) - max_files
        suggested_limit = min(len(candidates), 100)
        diagnostics.append(
            {
                "status": "SI_FILE_LIMIT_REACHED",
                "max_files": max_files,
                "discovered_candidates": len(candidates),
                "blocked_candidates": blocked_count,
                "reused_within_limit": reused_within_limit,
                "limit_scope": "per_paper_total",
                "suggested_min_max_files": suggested_limit,
                "hint": (
                    f"当前单篇 SI 总量上限为 {max_files} 份"
                    f"（含 {reused_within_limit} 份已交付复用附件），"
                    f"另有 {blocked_count} 份候选受 FILE_LIMIT 未下载；"
                    f"如需补齐剩余附件，请将单篇 SI 上限提高至至少 {suggested_limit} 后重试。"
                ),
            }
        )
    base_status = supplement_outcome(items, errors, truncated=truncated)
    persistent_write_failure = (not inventory_reconciled) or (
        inventory_write_failures > 0 and inv_path is None
    )
    final_status = base_status
    if persistent_write_failure:
        if final_status in {"COMPLETED", "SI_NOT_FOUND"}:
            final_status = "PARTIAL"
        if isinstance(reconciled_inventory, dict) and isinstance(
            reconciled_inventory.get("delivery"), dict
        ):
            reconciled_inventory["delivery"]["inventory_reconciled"] = False
            reconciled_inventory["delivery"]["inventory_write_failed"] = True
    elif isinstance(reconciled_inventory, dict) and isinstance(
        reconciled_inventory.get("delivery"), dict
    ):
        reconciled_inventory["delivery"]["inventory_reconciled"] = True
        if inventory_write_failures > 0:
            reconciled_inventory["delivery"]["inventory_write_recovered"] = True
    result_payload: dict[str, Any] = {
        "status": final_status,
        "items": items,
        "discovered": len(candidates),
        "inventory": reconciled_inventory,
        "inventory_path": str(inv_path) if inv_path is not None else None,
        "inventory_reconciled": not persistent_write_failure,
        "inventory_write_failed": persistent_write_failure,
        "inventory_write_recovered": bool(
            not persistent_write_failure and inventory_write_failures > 0
        ),
        "truncated": truncated,
        "errors": errors,
        "diagnostics": diagnostics
        + (browser.diagnostics if browser is not None else []),
        "browser_handoff_scope": "DOI_confirmed_official_existing_or_owned_article_tabs"
        if browser is not None
        else None,
        "si_directory": str(directory) if directory.exists() else None,
        "main_status_unchanged": True,
    }
    if persistent_write_failure:
        result_payload["reason_code"] = "si_inventory_write_failed"
        result_payload["reason"] = (
            "附件文件与单件回执已保留在磁盘，但 .si-inventory.json 对账清单持续写入失败；"
            "对账状态未完成，已降级为 PARTIAL，请检查磁盘权限并执行清单重建（无需重新下载附件）。"
        )
    return result_payload


__all__ = [
    "attachment_role",
    "discover_attachments",
    "supplement_outcome",
    "validate_downloaded_attachment",
    "discover_supplement_candidates",
    "acquire_supplements",
    "rebuild_supplement_inventory",
]
