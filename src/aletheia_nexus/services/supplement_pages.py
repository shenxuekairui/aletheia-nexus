"""Follow only explicit supplementary landing pages, with a fresh DOI gate."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import httpx

from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
from aletheia_nexus.acquire.fulltext.resolution.transport import retrieve_page
from aletheia_nexus.core.urls import redact_url_for_record

from .supplement_inventory import candidate_id, record_source
from .supplement_metadata_retry import check_temporary_status, read_public_metadata


class _BinaryDirectoryResponse(Exception):
    def __init__(self, page):
        self.page = page


def expand_supplement_pages(
    discovery, *, fetch, doi, title, timeout, allow_fake_ip=False
):
    from .supplements import _official_link, discover_attachments

    if type(allow_fake_ip) is not bool:
        raise ValueError("allow_fake_ip must be boolean")
    files: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    seen: set[Any] = set()
    sources: list[dict[str, Any]] = []

    def exclusions(page):
        for item in page.get("excluded", []):
            diagnostics.append({"status": "EXCLUDED_ATTACHMENT", **item})
            if item.get("role") and item["reason"] in {
                "attachment_extension_not_supported",
                "publisher_attachment_identity_mismatch",
                "attachment_host_not_covered",
            }:
                errors.append({"status": "UNHANDLED_ATTACHMENT", **item})

    exclusions(discovery)
    truncated = discovery.get("truncated", False)
    pages = 0
    for item in discovery.get("items", []):
        if item.get("kind") != "page":
            files.append(item)
            continue
        key = "directory:" + hashlib.sha256(item["url"].encode()).hexdigest()[:24]
        if pages >= 2:
            record_source(
                sources,
                key,
                "supplement_directory",
                {
                    "status": "NOT_CHECKED",
                    "reason": "PAGE_LIMIT",
                    "truncated": True,
                    "page_url": item["url"],
                },
            )
            truncated = True
            errors.append(
                {
                    "status": "SUPPLEMENT_PAGE_LIMIT",
                    "page": redact_url_for_record(item["url"]),
                }
            )
            continue
        pages += 1
        try:
            # Gate each redirect before network I/O for native HTTP, just like
            # file delivery. Custom/browser transports are checked again below.
            class OfficialPageClient(httpx.Client):
                @contextmanager
                def stream(self, method, url, *args, **kwargs):
                    if not _official_link(item["url"], str(url)):
                        raise ValueError("attachment_redirect_host_not_covered")
                    with super().stream(method, url, *args, **kwargs) as response:
                        from .supplement_formats import (
                            MIME_SUFFIXES,
                            response_filename_suffix,
                        )

                        check_temporary_status(response)
                        mime = (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .lower()
                            .strip()
                        )
                        suffix = response_filename_suffix(
                            response.headers.get("content-disposition")
                        )
                        binary = (
                            MIME_SUFFIXES.get(mime)
                            if not mime.startswith("text/")
                            and mime not in {"application/json", "application/xml"}
                            else None
                        )
                        if (
                            response.status_code == 200
                            and (binary or suffix)
                            and "html" not in mime
                        ):
                            declared = response.headers.get("content-length", "")
                            hint = {"extension": suffix or binary}
                            if declared.isdigit():
                                hint["expected_size"] = int(declared)
                            raise _BinaryDirectoryResponse(
                                SimpleNamespace(
                                    final_url=str(url),
                                    text=None,
                                    body_truncated=False,
                                    size_bytes=0,
                                    redirects=(),
                                    download_hint=hint,
                                    transport="http_download_headers",
                                )
                            )
                        yield response

            if fetch is retrieve_page:

                def read_directory():
                    with OfficialPageClient(follow_redirects=False) as client:
                        return fetch(
                            item["url"],
                            timeout=timeout,
                            max_bytes=5 * 1024**2,
                            client=client,
                            **({"allow_fake_ip": True} if allow_fake_ip else {}),
                        )

                try:
                    page = read_public_metadata(read_directory)
                except _BinaryDirectoryResponse as response:
                    page = response.page
            else:
                page = fetch(item["url"], timeout=timeout, max_bytes=5 * 1024**2)
            if not _official_link(item["url"], page.final_url) or any(
                not _official_link(item["url"], hop.to_url)
                for hop in getattr(page, "redirects", ())
            ):
                raise ValueError("attachment_redirect_host_not_covered")
            hint = getattr(page, "download_hint", None)
            if hint:
                from .supplements import _SUFFIXES

                if hint.get("extension") not in _SUFFIXES:
                    raise ValueError("attachment_extension_not_supported")
                candidate = {
                    **item,
                    **hint,
                    "kind": "file",
                    "page": discovery["page_url"],
                    "evidence": {
                        "article_page": discovery["page_url"],
                        "download_entry": redact_url_for_record(item["url"]),
                        "response_url": redact_url_for_record(page.final_url),
                    },
                }
                files.append(candidate)
                record_source(
                    sources,
                    key,
                    "supplement_directory",
                    {"status": "DISCOVERED", "page_url": item["url"]},
                    items=[candidate],
                    transport=page.transport,
                )
                continue
            if not page.text or page.body_truncated:
                raise ValueError("invalid_supplement_landing_page")
            child = discover_attachments(
                page.text, page.final_url, doi=doi, title=title
            )
            record_source(
                sources,
                key,
                "supplement_directory",
                child,
                items=[i for i in child.get("items", []) if i.get("kind") != "page"],
                transport=getattr(page, "transport", "http"),
            )
            exclusions(child)
            diagnostics.append(
                {
                    "status": child["status"],
                    "page": redact_url_for_record(page.final_url),
                    "source": "explicit_supplement_landing_page",
                }
            )
            if child["status"] != "DISCOVERED":
                errors.append(
                    {
                        "status": child["status"],
                        "page": redact_url_for_record(page.final_url),
                    }
                )
                continue
            truncated |= child.get("truncated", False)
            for candidate in child["items"]:
                if candidate.get("kind") == "page":
                    errors.append(
                        {
                            "status": "SUPPLEMENT_PAGE_DEPTH_LIMIT",
                            "page": redact_url_for_record(candidate["url"]),
                        }
                    )
                    truncated = True
                elif candidate_id(candidate) not in seen:
                    seen.add(candidate_id(candidate))
                    files.append(
                        {
                            **candidate,
                            "page": redact_url_for_record(page.final_url),
                            "evidence": {
                                "article_page": discovery["page_url"],
                                "supplement_page": redact_url_for_record(
                                    page.final_url
                                ),
                                "supplement_page_url_sha256": hashlib.sha256(
                                    item["url"].encode()
                                ).hexdigest(),
                            },
                        }
                    )
        except Exception as exc:
            from aletheia_nexus.core.task_control import TaskCancelled

            if isinstance(exc, (TaskCancelled, AcquisitionCancelledError)):
                raise
            record_source(
                sources,
                key,
                "supplement_directory",
                {
                    "status": "PAGE_FAILED",
                    "page_url": item["url"],
                    "errors": [{"status": "PAGE_FAILED", "error": type(exc).__name__}],
                },
            )
            errors.append(
                {
                    "status": "SUPPLEMENT_PAGE_FAILED",
                    "page": redact_url_for_record(item["url"]),
                    "error": type(exc).__name__,
                }
            )
    unique = {candidate_id(item): item for item in files}
    if len(unique) > 256:
        truncated = True
    return {
        "items": list(unique.values())[:256],
        "errors": errors,
        "diagnostics": diagnostics,
        "truncated": truncated,
        "sources": sources,
    }


__all__ = [
    "expand_supplement_pages",
]
