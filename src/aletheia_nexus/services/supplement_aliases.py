"""Join explicit official filenames to unambiguous manifest checksums."""

import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urlsplit

from .supplement_inventory import candidate_id


def _filename(item):
    evidence = item.get("evidence") or {}
    if not isinstance(evidence, dict):
        evidence = {}
    explicit = evidence.get("filename")
    parsed = urlsplit(item["url"])
    query = parse_qs(parsed.query)
    if not explicit:
        values = query.get("file") or query.get("filename")
        explicit = values[0] if values and len(values) == 1 else unquote(parsed.path)
    name = PurePosixPath(explicit).name
    extension = item.get("extension")
    return name if extension and name.lower().endswith(extension.lower()) else None


def enrich_official_aliases(items):
    """Do not guess by title, file order, extension alone or similar filenames.

    Call only on same-parent candidates already admitted by source discovery.
    An exact explicit filename must have one authoritative checksum; preserve
    every URL candidate and attach its evidence instead of hiding alternatives.
    """
    by_name = {}
    for item in items:
        name, md5 = _filename(item), item.get("expected_md5")
        if name and isinstance(md5, str) and re.fullmatch(r"[0-9a-fA-F]{32}", md5):
            by_name.setdefault((item["role"], name), []).append(item)
    result = []
    for original in items:
        item = dict(original)
        matches = by_name.get((item["role"], _filename(item)), [])
        hashes = {m["expected_md5"].lower() for m in matches}
        sizes = {
            m["expected_size"] for m in matches if m.get("expected_size") is not None
        }
        if not item.get("expected_md5") and len(hashes) == 1 and len(sizes) <= 1:
            item["expected_md5"] = next(iter(hashes))
            if sizes and item.get("expected_size") is None:
                item["expected_size"] = next(iter(sizes))
            item["alias_evidence"] = {
                "basis": "same_parent_role_and_exact_official_filename",
                "manifest_candidate_ids": [candidate_id(m) for m in matches],
            }
        result.append(item)
    return result


__all__ = [
    "enrich_official_aliases",
]
