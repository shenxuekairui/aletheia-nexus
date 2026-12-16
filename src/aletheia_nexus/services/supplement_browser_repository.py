"""Read only the public Figshare API in an explicitly selected AN browser.

Publisher/parent/file authorization stays in supplement_figshare. This transport
does not widen repository discovery or copy authentication to an HTTP client.
"""

from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlencode

import httpx

from aletheia_nexus.acquire.access.browser_engine.observation import bounded_read
from aletheia_nexus.acquire.access.security import validate_browser_network_url
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.urls import redact_url_for_record

from .supplement_figshare import API, MAX_JSON_BYTES, MAX_RECORDS


def read_pmc_evidence(browser, prefix, url, _directory, maximum, timeout):
    """Only exact public PMC version metadata and its MD5-bound XML."""
    from urllib.parse import parse_qs, urlsplit

    parts = urlsplit(url)
    if (
        not re.fullmatch(r"PMC[1-9]\d*\.[1-9]\d*", prefix)
        or parts.scheme != "https"
        or parts.netloc != "pmc-oa-opendata.s3.amazonaws.com"
        or parts.fragment
        or not (
            parts.path == f"/metadata/{prefix}.json"
            and not parts.query
            or parts.path == f"/{prefix}/{prefix}.xml"
            and set(parse_qs(parts.query)) == {"md5"}
            and re.fullmatch(r"[a-fA-F0-9]{32}", parse_qs(parts.query)["md5"][0])
        )
    ):
        raise ValueError("figshare_browser_metadata_scope_mismatch")
    from .supplements_browser import SupplementBrowserTransport

    cancel_check = getattr(browser, "cancel_check", None)
    if callable(cancel_check) and cancel_check():
        from aletheia_nexus.core.task_control import TaskCancelled

        raise TaskCancelled("cancelled_during_pmc_browser_evidence")
    browser.session._ensure_started()
    transport = SupplementBrowserTransport(
        browser.session,
        doi=browser.doi,
        **({"cancel_check": cancel_check} if cancel_check is not None else {}),
    )
    resource = None
    try:
        resource = transport._native_file(
            url,
            source_page=url,
            output_dir=_directory,
            max_bytes=maximum,
            timeout=timeout,
            allowed_url=lambda target: str(httpx.URL(target)) == str(httpx.URL(url)),
        )
        if str(httpx.URL(resource.final_url)) != str(httpx.URL(url)):
            raise ValueError("官方 PMC 官方身份材料被重定向到其他来源")
        data = resource.local_path.read_bytes()
        if len(data) > maximum:
            raise ValueError("官方 PMC 身份材料超过大小限制")
        evidence = {
            "url": redact_url_for_record(url),
            "final_url": redact_url_for_record(resource.final_url),
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "transport": "browser_public_API",
        }
        browser.diagnostics.append({"status": "BROWSER_PUBLIC_MANIFEST", **evidence})
        return data, evidence
    except Exception as exc:
        from aletheia_nexus.core.task_control import TaskCancelled

        if isinstance(
            exc, (TaskCancelled, AcquisitionCancelledError, ValueError, RuntimeError)
        ):
            raise
        raise RuntimeError("PMC 浏览器身份材料读取失败：" + type(exc).__name__) from exc
    finally:
        if resource is not None:
            resource.local_path.unlink(missing_ok=True)
        transport.close()


def read_public_manifest(browser, url, *, timeout, search=None):
    """Translate the documented public resource_doi filter to a GET navigation."""
    if search is not None:
        if (
            url != API + "/search"
            or set(search) != {"resource_doi", "page", "page_size"}
            or search["page"] != 1
            or search["page_size"] != MAX_RECORDS + 1
            or normalize_doi(search["resource_doi"]) != browser.doi
        ):
            raise ValueError("figshare_browser_metadata_scope_mismatch")
        url = API + "?" + urlencode(search)
    elif not re.fullmatch(re.escape(API) + r"/[1-9]\d*", url):
        raise ValueError("figshare_browser_metadata_scope_mismatch")
    cancel_check = getattr(browser, "cancel_check", None)
    if callable(cancel_check) and cancel_check():
        from aletheia_nexus.core.task_control import TaskCancelled

        raise TaskCancelled("cancelled_during_browser_manifest")
    url = str(httpx.URL(validate_browser_network_url(url)))
    context = browser.session._ensure_started()
    factory = getattr(browser.session, "new_background_page", context.new_page)
    page = factory()
    blocked = []

    def guard(route):
        target = str(route.request.url)
        if target.startswith(("http://", "https://")):
            try:
                target = str(httpx.URL(validate_browser_network_url(target)))
            except (ValueError, TypeError):
                target = ""
            if target != url:
                blocked.append(True)
                route.abort("blockedbyclient")
                return
        route.fallback()

    try:
        page.route("**/*", guard)
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        if callable(cancel_check) and cancel_check():
            from aletheia_nexus.core.task_control import TaskCancelled

            raise TaskCancelled("cancelled_during_browser_manifest")
        if blocked or str(httpx.URL(page.url)) != url:
            raise ValueError("figshare_browser_metadata_scope_mismatch")
        mime = (
            response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if response
            else ""
        )
        if response is None or response.status != 200 or mime != "application/json":
            raise ValueError("figshare_metadata_unexpected_response")
        declared = response.headers.get("content-length")
        if declared and int(declared) > MAX_JSON_BYTES:
            raise ValueError("figshare_metadata_exceeds_limit")
        # JSON viewer DOM contains only the public response. Bound UTF-8 text
        # inside the page before returning anything over the automation channel.
        text = bounded_read(
            page,
            "evaluate",
            "limit => { const value = document.body.innerText; return new TextEncoder().encode(value).length <= limit ? value : null; }",
            MAX_JSON_BYTES,
            timeout=min(timeout, 5),
        )
        if not isinstance(text, str):
            raise ValueError("figshare_metadata_exceeds_limit")
        body = text.encode("utf-8")
        if len(body) > MAX_JSON_BYTES:
            raise ValueError("figshare_metadata_exceeds_limit")
        data = json.loads(body)
        browser.diagnostics.append(
            {
                "status": "BROWSER_PUBLIC_MANIFEST",
                "page": redact_url_for_record(url),
                "http_status": response.status,
                "size_bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
        return data, hashlib.sha256(body).hexdigest()
    finally:
        unroute = getattr(page, "unroute", None)
        if callable(unroute):
            try:
                unroute("**/*", guard)
            except Exception:
                pass
        if not page.is_closed():
            page.close()


__all__ = [
    "read_pmc_evidence",
    "read_public_manifest",
]
