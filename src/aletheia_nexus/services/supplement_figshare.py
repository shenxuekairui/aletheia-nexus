"""Official publisher supplementary manifests, without credentials or a browser.

Only exact parent DOI/title, ACS-hosted records and publisher supplement DOIs
authorize files. The generic attachment pipeline still owns saving/registration.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from functools import partial
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
from aletheia_nexus.acquire.fulltext.http import build_user_agent, raise_for_http_status
from aletheia_nexus.acquire.fulltext.resolution.parser import parse_html
from aletheia_nexus.acquire.fulltext.safety import validate_safe_url
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.urls import redact_url_for_record

from .supplement_metadata_retry import check_temporary_status, read_public_metadata

API = "https://api.figshare.com/v2/articles"
BASIS = "official_ACS_Figshare_parent_DOI_title_and_file_manifest"
PUBLISHER_BASIS = "official_publisher_Figshare_parent_DOI_title_and_file_manifest"
# Each portal is a publisher's documented supplementary-material repository.
# Never infer publisher authority from a generic figshare.com upload.
PUBLISHERS = {
    "ACS": ("10.1021/", "acs.figshare.com", r"pstorage-acs-\d+"),
    "AIP": (
        "10.1063/",
        "aip.figshare.com",
        r"figshare-production-eu-aip-storage\d+-eu-west-1",
    ),
    "Royal_Society": ("10.1098/", "rs.figshare.com", r"pstorage-rs-\d+"),
    "Taylor_Francis": ("10.1080/", "tandf.figshare.com", r"pstorage-tf-[a-zA-Z0-9]+"),
}
MAX_RECORDS = 10
MAX_FILES = 64
MAX_JSON_BYTES = 2 * 1024 * 1024


def _read_json(url, *, timeout, search=None, allow_fake_ip=False):
    return read_public_metadata(
        lambda: _read_json_once(
            url, timeout=timeout, search=search, allow_fake_ip=allow_fake_ip
        )
    )


def _read_json_once(url, *, timeout, search, allow_fake_ip):
    # No remote URL from a response is followed. Every endpoint is constructed
    # from the fixed API origin and a validated numeric ID; redirects are refused.
    if type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")
    url = (
        validate_safe_url(url, allow_fake_ip=True)
        if allow_fake_ip
        else validate_safe_url(url)
    )
    with httpx.Client(follow_redirects=False) as client:
        with client.stream(
            "POST" if search is not None else "GET",
            url,
            json=search,
            timeout=timeout,
            headers={"User-Agent": build_user_agent(), "Accept": "application/json"},
        ) as response:
            check_temporary_status(response)
            raise_for_http_status(response.status_code, url)
            if response.status_code != 200:
                raise ValueError("figshare_metadata_unexpected_response")
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                body.extend(chunk)
                if len(body) > MAX_JSON_BYTES:
                    raise ValueError("figshare_metadata_exceeds_limit")
    return json.loads(body), hashlib.sha256(body).hexdigest()


def _title(value):
    text = parse_html(value).visible_text if isinstance(value, str) else ""
    return "".join(
        c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum()
    )


def _record(record, identifier, doi, title, publisher="ACS"):
    if not isinstance(record, dict) or record.get("id") != identifier:
        raise ValueError("figshare_record_identity_mismatch")
    supplement_pattern = (
        re.escape(doi) + r"\.s\d+"
        if publisher == "ACS"
        else r"10\.60893/figshare\.[a-z]+\." + str(identifier) + r"(?:\.v[1-9]\d*)?"
        if publisher == "AIP"
        else r"10\.6084/m9\.figshare\." + str(identifier) + r"(?:\.v[1-9]\d*)?"
    )
    if normalize_doi(record.get("resource_doi", "")) != doi or not re.fullmatch(
        supplement_pattern, normalize_doi(record.get("doi", ""))
    ):
        raise ValueError("figshare_parent_doi_mismatch")
    if not _title(title) or _title(record.get("resource_title")) != _title(title):
        raise ValueError("figshare_parent_title_mismatch")
    page = urlsplit(record.get("url_public_html", ""))
    if (
        page.scheme != "https"
        or page.netloc != PUBLISHERS[publisher][1]
        or not page.path.startswith("/articles/")
        or page.path.rstrip("/").rsplit("/", 1)[-1] != str(identifier)
        or page.query
        or page.fragment
    ):
        raise ValueError(
            "figshare_record_not_official_ACS"
            if publisher == "ACS"
            else "figshare_record_not_official_publisher"
        )


def file_url_allowed(url, attachment):
    """Authorize only this manifest's file, including its scoped ACS S3 redirect."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.fragment:
        return False
    evidence = attachment.get("evidence", {})
    publisher = evidence.get("publisher", "ACS")
    if publisher not in PUBLISHERS:
        return False
    file_id = str(evidence.get("file_id", ""))
    name = evidence.get("filename", "")
    if not re.fullmatch(r"[1-9]\d*", file_id) or not name:
        return False
    if parts.netloc == "ndownloader.figshare.com":
        return parts.path == "/files/" + file_id and not parts.query
    if parts.netloc == "s3-eu-west-1.amazonaws.com":
        path = unquote(parts.path)
        # Figshare's AIP storage removes spaces from the public manifest name.
        names = {name, name.replace(" ", "")} if publisher == "AIP" else {name}
        exact = bool(
            any(
                re.fullmatch(
                    "/" + PUBLISHERS[publisher][2] + "/" + file_id + "/" + re.escape(n),
                    path,
                )
                for n in names
            )
        )
        if exact:
            return True
        # Storage can sanitize whitespace/hyphens in a manifest's filename.
        # Preserve publisher bucket + file id and require the exact official
        # size/checksum contract before admitting this narrow name variation.
        target = re.fullmatch(
            "/" + PUBLISHERS[publisher][2] + "/" + file_id + r"/([^/\\\x00]+)", path
        )
        checksum = attachment.get("expected_md5")
        size = attachment.get("expected_size")
        bound = (
            isinstance(checksum, str)
            and re.fullmatch(r"[a-fA-F0-9]{32}", checksum)
            and checksum.casefold() == str(evidence.get("computed_md5", "")).casefold()
            and type(size) is int
            and size > 0
            and size == evidence.get("size_bytes")
        )
        return bool(
            target
            and bound
            and re.sub(r"[\s-]+", "", target[1]) == re.sub(r"[\s-]+", "", name)
        )
    return False


def discover_acs_attachments(
    *,
    doi,
    title,
    timeout=30.0,
    max_bytes=100 * 1024 * 1024,
    allow_publisher_title=False,
    allow_fake_ip=False,
    json_fetch=None,
):
    return _discover_attachments(
        doi=doi,
        title=title,
        timeout=timeout,
        max_bytes=max_bytes,
        allow_publisher_title=allow_publisher_title,
        publisher="ACS",
        allow_fake_ip=allow_fake_ip,
        json_fetch=json_fetch,
    )


def discover_publisher_attachments(*, doi, title, **kwargs):
    """Use the same manifest rules for supported official publisher portals."""
    doi = normalize_doi(doi)
    for publisher, (prefix, _, _) in PUBLISHERS.items():
        if publisher != "ACS" and doi.startswith(prefix):
            return _discover_attachments(
                doi=doi, title=title, publisher=publisher, **kwargs
            )
    return {"status": "NOT_SUPPORTED", "items": []}


def _discover_attachments(
    *,
    doi,
    title,
    publisher,
    timeout=30.0,
    max_bytes=100 * 1024 * 1024,
    allow_publisher_title=False,
    allow_fake_ip=False,
    json_fetch=None,
):
    if type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")
    doi = normalize_doi(doi)
    if not doi.startswith(PUBLISHERS[publisher][0]) or (
        not title and not allow_publisher_title
    ):
        return {"status": "NOT_SUPPORTED", "items": []}
    result: dict[str, Any] = {
        "status": "NOT_FOUND",
        "items": [],
        "diagnostics": [],
        "errors": [],
        "manifests": [],
    }
    try:
        read_json = json_fetch or (
            partial(_read_json, allow_fake_ip=True) if allow_fake_ip else _read_json
        )
        listing, search_hash = read_json(
            API + "/search",
            timeout=timeout,
            search={"resource_doi": doi, "page": 1, "page_size": MAX_RECORDS + 1},
        )
        if not isinstance(listing, list) or len(listing) > MAX_RECORDS + 1:
            raise ValueError("figshare_invalid_search_response")
        if len(listing) > MAX_RECORDS:
            result["truncated"] = True
            result["errors"].append(
                {"status": "PARTIAL", "error": "figshare_record_limit_reached"}
            )
        seen_records, seen_files = set(), set()
        resolved_title = title
        from .supplements import _SUFFIXES, attachment_role

        for entry in listing[:MAX_RECORDS]:
            try:
                identifier = entry.get("id") if isinstance(entry, dict) else None
                if (
                    type(identifier) is not int
                    or identifier < 1
                    or identifier in seen_records
                ):
                    raise ValueError("figshare_invalid_or_duplicate_record")
                seen_records.add(identifier)
                expected_title = resolved_title or entry.get("resource_title")
                _record(entry, identifier, doi, expected_title, publisher)
                detail, metadata_hash = read_json(
                    API + f"/{identifier}", timeout=timeout
                )
                _record(detail, identifier, doi, expected_title, publisher)
                if (
                    detail.get("is_public") is not True
                    or detail.get("is_confidential") is not False
                    or detail.get("is_embargoed") is not False
                    or detail.get("status") != "public"
                ):
                    raise ValueError("figshare_record_not_public")
                resolved_title = expected_title
                if allow_publisher_title:
                    result["parent_title"] = resolved_title
                files = detail.get("files")
                if not isinstance(files, list) or len(files) > MAX_FILES:
                    raise ValueError("figshare_file_manifest_exceeds_limit")
                from .supplement_inventory import candidate_id

                valid_ids = all(
                    isinstance(f, dict) and type(f.get("id")) is int and f["id"] > 0
                    for f in files
                )
                manifest = {
                    "id": f"figshare:{identifier}:v{detail.get('version')}",
                    "scope": "OFFICIAL_RECORD_VERSION",
                    "expected_count": len({f["id"] for f in files})
                    if valid_ids
                    else None,
                    "listing_complete": valid_ids,
                    "candidate_ids": [],
                    "metadata_sha256": metadata_hash,
                }
                result["manifests"].append(manifest)
                for file in files:
                    try:
                        if not isinstance(file, dict):
                            raise ValueError("figshare_invalid_file")
                        name, file_id = file.get("name"), file.get("id")
                        if (
                            not isinstance(name, str)
                            or not name
                            or name in {".", ".."}
                            or "/" in name
                            or "\\" in name
                            or any(ord(c) < 32 for c in name)
                            or type(file_id) is not int
                            or file_id < 1
                        ):
                            raise ValueError("figshare_invalid_file_identity")
                        extension = PurePosixPath(name).suffix.casefold()
                        size, checksum = file.get("size"), file.get("computed_md5")
                        if (
                            file.get("is_link_only") is not False
                            or extension not in _SUFFIXES
                        ):
                            raise ValueError("figshare_file_not_supported")
                        if type(size) is not int or size < 1:
                            raise ValueError("figshare_file_exceeds_byte_limit")
                        if not isinstance(checksum, str) or not re.fullmatch(
                            r"[a-fA-F0-9]{32}", checksum
                        ):
                            raise ValueError("figshare_file_checksum_missing")
                        evidence = {
                            "record_id": identifier,
                            "version": detail.get("version"),
                            "file_id": file_id,
                            "filename": name,
                            "computed_md5": checksum.casefold(),
                            "size_bytes": size,
                            "resource_doi": doi,
                            "supplement_doi": detail["doi"],
                            "metadata_url": API + f"/{identifier}",
                            "metadata_sha256": metadata_hash,
                            "search_sha256": search_hash,
                        }
                        if publisher != "ACS":
                            evidence["publisher"] = publisher
                        item = {
                            "url": file.get("download_url"),
                            "page": detail["url_public_html"],
                            "role": attachment_role(
                                name
                                + " "
                                + (
                                    detail.get("title", "")
                                    if publisher != "ACS"
                                    else ""
                                )
                            )
                            or "SUPPLEMENT",
                            "extension": extension,
                            "label": name,
                            "expected_md5": checksum.casefold(),
                            "expected_size": size,
                            "association_basis": BASIS
                            if publisher == "ACS"
                            else PUBLISHER_BASIS,
                            "evidence": evidence,
                        }
                        if not isinstance(item["url"], str) or not file_url_allowed(
                            item["url"], item
                        ):
                            raise ValueError("figshare_file_host_not_covered")
                        manifest["candidate_ids"].append(candidate_id(item))
                        if file_id in seen_files:
                            continue
                        if size > max_bytes:
                            item.update(
                                status="SKIPPED_TOO_LARGE", limit_bytes=max_bytes
                            )
                        if len(result["items"]) >= MAX_FILES:
                            raise ValueError("figshare_file_limit_reached")
                        seen_files.add(file_id)
                        result["items"].append(item)
                    except (ValueError, TypeError) as exc:
                        result["errors"].append(
                            {
                                "status": "PARTIAL",
                                "error": str(exc),
                                "file_id": file.get("id")
                                if isinstance(file, dict)
                                else None,
                                "filename": file.get("name")
                                if isinstance(file, dict)
                                and isinstance(file.get("name"), str)
                                else None,
                                "source_url": redact_url_for_record(
                                    file["download_url"]
                                )
                                if isinstance(file, dict)
                                and isinstance(file.get("download_url"), str)
                                else None,
                            }
                        )
            except (ValueError, TypeError) as exc:
                result["errors"].append(
                    {
                        "status": "FAILED",
                        "error": str(exc)
                        if isinstance(exc, ValueError)
                        else type(exc).__name__,
                    }
                )
        result["status"] = (
            "DISCOVERED"
            if result["items"]
            else "FAILED"
            if result["errors"]
            else "NOT_FOUND"
        )
    except Exception as exc:
        from aletheia_nexus.core.task_control import TaskCancelled

        if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
            raise
        result["status"] = "FAILED"
        result["errors"].append({"status": "FAILED", "error": type(exc).__name__})
    result["diagnostics"].append(
        {
            "status": result["status"],
            "transport": "browser_public_API" if json_fetch is not None else "http",
            "source": f"official_{publisher}_Figshare",
            "discovered": len(result["items"]),
        }
    )
    return result


__all__ = [
    "API",
    "BASIS",
    "PUBLISHER_BASIS",
    "PUBLISHERS",
    "MAX_RECORDS",
    "MAX_FILES",
    "MAX_JSON_BYTES",
    "file_url_allowed",
    "discover_acs_attachments",
    "discover_publisher_attachments",
]
