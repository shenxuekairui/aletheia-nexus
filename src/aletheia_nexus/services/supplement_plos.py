"""File-scoped PLOS corpus redirects; never authorize an entire cloud host."""

import re
from urllib.parse import parse_qs, unquote, urlsplit


def file_doi_aliases(page_url, parent_doi, files):
    """Index only unambiguous SI identifiers already accepted on a PLOS article.

    A resolver hyperlink is evidence about the file, never a download source.
    Neither matching labels nor a matching ordinal on another article suffice.
    """
    from .supplement_inventory import candidate_id

    page = urlsplit(page_url)
    if page.scheme != "https" or page.netloc != "journals.plos.org":
        return {}
    if not re.fullmatch(r"10\.1371/journal\.[a-z0-9]+\.\d+", parent_doi, re.I):
        return {}
    matches: dict[str, set[str]] = {}
    for item in files:
        if item["role"] != "SUPPLEMENT" or item["kind"] != "file":
            continue
        file = urlsplit(item["url"])
        if (
            file.scheme != "https"
            or file.netloc != page.netloc
            or not re.fullmatch(r"/[a-z0-9]+/article/file", file.path)
            or file.fragment
        ):
            continue
        query = parse_qs(file.query, keep_blank_values=True)
        ids = query.get("id", [])
        if len(ids) != 1 or query.get("type") != ["supplementary"]:
            continue
        identifier = ids[0].removeprefix("info:doi/").casefold()
        if re.fullmatch(re.escape(parent_doi.casefold()) + r"\.s\d+", identifier):
            matches.setdefault("https://doi.org/" + identifier, set()).add(
                candidate_id(item)
            )
    return {url: next(iter(ids)) for url, ids in matches.items() if len(ids) == 1}


def storage_url_allowed(source_url, target_url):
    source, target = urlsplit(source_url), urlsplit(target_url)
    host = (source.hostname or "").lower()
    if not (
        host == "plos.org" or host.endswith(".plos.org")
    ) or not source.path.endswith("/article/file"):
        return False
    query = parse_qs(source.query)
    ids = query.get("id", [])
    if query.get("type") != ["supplementary"] or len(ids) != 1:
        return False
    identifier = ids[0].removeprefix("info:doi/")
    match = re.fullmatch(r"(10\.1371/(?:journal\.)?[^/]+)\.(s\d+)", identifier, re.I)
    if not match:
        return False
    # The actual official /article/file response supplies the account-specific
    # signed redirect. Bind its object to the exact parent and SI identifier.
    if (
        target.scheme != "https"
        or target.username
        or target.password
        or target.port not in {None, 443}
    ):
        return False
    hostname = target.hostname or ""
    if not (
        re.fullmatch(
            r"corpus-prod\.[a-f0-9]{32}\.r2\.cloudflarestorage\.com",
            hostname,
            re.I,
        )
        or hostname.casefold() == "plos-corpus-prod.storage.googleapis.com"
    ):
        return False
    from .supplements import _SUFFIXES

    filename = match[1].split("/", 1)[1].removeprefix("journal.") + "." + match[2]
    path = unquote(target.path)
    prefix = re.escape("/" + match[1]) + r"/[1-9]\d*/" + re.escape(filename)
    return any(
        re.fullmatch(prefix + re.escape(suffix), path, re.I) for suffix in _SUFFIXES
    )


__all__ = [
    "file_doi_aliases",
    "storage_url_allowed",
]
