"""DOI lookup of retained, acquisition-verified articles before network work."""

from __future__ import annotations

import json
from pathlib import Path

from aletheia_nexus.acquire.fulltext.storage import is_verified_record
from aletheia_nexus.content.gate import validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.organization import destination, filename_stem


class VerifiedArticleCache:
    """Index receipt metadata once; revalidate current bytes on every cache hit.

    Filenames are locators, never identity. Keep versions and original receipts
    intact; prefer the earliest retained verified acquisition deterministically.
    Explicit organization requests still constrain placement. No local DECLARED
    import, SI, stale record or external filesystem link can assert a hit.
    """

    def __init__(self, root):
        self.root = Path(root).resolve()
        self._records = None

    def _owned(self, path):
        if not path.resolve().is_relative_to(self.root):
            return False
        if any(p.startswith(".") for p in path.relative_to(self.root).parts[:-1]):
            return False
        return not any(
            part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction())
            for part in (path, *path.parents)
            if part.is_relative_to(self.root)
        )

    def _index(self):
        self._records = {}
        for sidecar in sorted(self.root.rglob("*.acquisition.json")):
            try:
                if not self._owned(sidecar):
                    continue
                record = json.loads(sidecar.read_text("utf-8"))
                if not is_verified_record(record):
                    continue
                doi = normalize_doi(record["target"]["doi"])
                pdf = sidecar.with_name(
                    sidecar.name.removesuffix(".acquisition.json") + ".pdf"
                )
                if sidecar.parent.name == "json":
                    pdf = sidecar.parent.parent / pdf.name
                if not self._owned(pdf) or acquisition_sidecar_path(pdf) != sidecar:
                    continue
                self._records.setdefault(doi, []).append(
                    (str(record.get("acquired_at") or ""), pdf, sidecar)
                )
            except (OSError, ValueError, TypeError, KeyError):
                continue

    def find(self, doi, *, request=None):
        if not doi:
            return None
        if self._records is None:
            self._index()
        for _, pdf, sidecar in sorted(self._records.get(normalize_doi(doi), [])):
            try:
                if not self._owned(pdf) or not self._owned(sidecar):
                    continue
                if (
                    request
                    and request.folder
                    and pdf.parent != destination(self.root, request.folder)
                ):
                    continue
                if (
                    request
                    and request.filename
                    and not pdf.stem.startswith(filename_stem(request.filename) + "--")
                ):
                    continue
                checked = validate_parser_input(pdf, requested_doi=doi)
                if (
                    checked.document_role == "ARTICLE"
                    and checked.identity_basis == "acquisition_verified"
                    and checked.sidecar_path == sidecar
                ):
                    return checked
            except (OSError, ValueError):
                continue
        return None

    def remember(self, pdf):
        """Include a newly acquired item in this batch's metadata index."""
        if self._records is None:
            return
        pdf = Path(pdf)
        sidecar = acquisition_sidecar_path(pdf)
        try:
            if not self._owned(pdf) or not self._owned(sidecar):
                return
            record = json.loads(sidecar.read_text("utf-8"))
            if is_verified_record(record):
                doi = normalize_doi(record["target"]["doi"])
                row = (str(record.get("acquired_at") or ""), pdf, sidecar)
                if row not in self._records.setdefault(doi, []):
                    self._records[doi].append(row)
        except (OSError, ValueError, TypeError, KeyError):
            return
