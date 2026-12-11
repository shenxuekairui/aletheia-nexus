"""Conservative CNKI routing, independent of retrieval and browser lifetime."""

import re
from urllib.parse import urlsplit

from aletheia_nexus.acquire.access.cnki_journals import (
    cnki_indexed_journal,
    cnki_journal_from_doi,
)


def cnki_route_reason(
    *, doi, metadata, expected_title, config, source_urls=(), request=None
):
    """Return a routing reason, or None. Ordinary route failure is not evidence."""
    if not config.cnki_enabled:
        return None
    for url in source_urls:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            continue
        if host == "cnki.net" or host.endswith(".cnki.net"):
            return "observed_cnki_source"
    if request and request.cnki_id:
        return "explicit_cnki_record"
    normalized = doi.casefold()
    if ".cnki." in normalized or normalized.startswith("10.7503/cjcu"):
        return "cnki_doi_family"
    doi_journal = cnki_journal_from_doi(normalized, metadata)
    if doi_journal is not None:
        return f"cnki_journal_doi_pattern; evidence={doi_journal.evidence_url}"
    if config.cnki_search_all_titles:
        return "explicit_all_titles_opt_in"
    indexed = cnki_indexed_journal(metadata)
    if indexed is not None:
        issn, journal = indexed
        return f"cnki_indexed_issn:{issn}; evidence={journal.evidence_url}"

    def chinese(text):
        return bool(text and re.search(r"[\u3400-\u9fff]", text))

    if (
        request is not None
        and request.publication_type == "thesis"
        and (
            chinese(expected_title)
            or chinese(request.title)
            or chinese(request.journal)
            or chinese(metadata.title if metadata else None)
            or chinese(metadata.journal if metadata else None)
            or ".cnki." in normalized
        )
    ):
        return "cnki_thesis"

    journal = (metadata.journal if metadata else None) or (
        request.journal if request else None
    )
    if chinese(journal):
        return "chinese_journal"
    metadata_title = metadata.title if metadata else None
    if chinese(metadata_title):
        return "chinese_metadata_title"
    # A translated user title must not redirect a known English-language paper.
    if metadata_title and not chinese(metadata_title):
        return None
    publisher = (metadata.publisher or "").casefold() if metadata else ""
    if normalized.startswith(
        (
            "10.1016/",
            "10.1021/",
            "10.1038/",
            "10.1002/",
            "10.1007/",
            "10.1109/",
            "10.1126/",
        )
    ) or any(
        name in publisher
        for name in (
            "elsevier",
            "springer",
            "wiley",
            "ieee",
            "american chemical society",
            "nature publishing",
        )
    ):
        return None
    if chinese(expected_title):
        return "chinese_title_fallback"
    return None
