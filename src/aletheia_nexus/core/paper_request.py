"""A bibliographic acquisition request; DOI is optional, never synthesized."""

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass

from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.organization import normalize_folder


def compact_bibliography(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum()
    )


def journal_aliases(value: str) -> tuple[str, ...]:
    """Recognize an institutional journal apposition, never arbitrary editions.

    Main title + (institution 大学/学院 学报) is a structural naming form, not
    a table of known journals. Natural/social science and language editions
    remain distinct. Two different institutional appositions are not aliases.
    """
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))
    match = re.fullmatch(
        r"([^()]+)\([\u3400-\u9fff]{2,}(?:大学|学院)学报\)", normalized
    )
    if match:
        return (value, match[1])
    return (value,)


def bibliographic_field_key(field: str, value: object) -> str:
    compact = compact_bibliography(str(value))
    if field in {"volume", "issue"} and compact.isdigit():
        return str(int(compact))
    return compact


def bibliographic_fields_match(field: str, wanted: object, actual: object) -> bool:
    left, right = (
        bibliographic_field_key(field, wanted),
        bibliographic_field_key(field, actual),
    )
    if left == right:
        return True
    if field == "journal":
        left_names, right_names = (
            journal_aliases(str(wanted)),
            journal_aliases(str(actual)),
        )
        # One full name and its exact main title may agree. Different full
        # institutional titles, or different editions, must still conflict.
        return bool(
            (
                len(left_names) == 2
                and len(right_names) == 1
                and compact_bibliography(left_names[1]) == right
            )
            or (
                len(right_names) == 2
                and len(left_names) == 1
                and compact_bibliography(right_names[1]) == left
            )
        )
    return False


@dataclass(frozen=True, slots=True)
class PaperRequest:
    doi: str | None = None
    title: str | None = None
    authors: tuple[str, ...] = ()
    journal: str | None = None
    year: int | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    cnki_id: str | None = None
    folder: str | None = None
    filename: str | None = None
    tags: tuple[str, ...] = ()
    seed_urls: tuple[str, ...] = ()
    publication_type: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "folder", normalize_folder(self.folder))
        if self.filename is not None:
            if (
                not isinstance(self.filename, str)
                or not self.filename.strip()
                or any(c in self.filename for c in ("/", "\\", "\x00"))
            ):
                raise ValueError("filename must be a name, not a path")
            name = self.filename.strip()
            if name.casefold() in {".", "..", ".pdf"}:
                raise ValueError("filename must contain a non-empty name")
            object.__setattr__(
                self, "filename", name[:-4] if name.lower().endswith(".pdf") else name
            )
        if not isinstance(self.tags, tuple) or any(
            not isinstance(t, str)
            or not t.strip()
            or len(t) > 80
            or any(ord(c) < 32 for c in t)
            for t in self.tags
        ):
            raise ValueError("tags must be a tuple of non-empty labels")
        object.__setattr__(
            self, "tags", tuple(dict.fromkeys(t.strip() for t in self.tags))
        )
        if not isinstance(self.seed_urls, tuple) or any(
            not isinstance(u, str) or not u.strip() or any(ord(c) < 32 for c in u)
            for u in self.seed_urls
        ):
            raise ValueError("seed_urls must be a tuple of non-empty strings")
        object.__setattr__(
            self, "seed_urls", tuple(dict.fromkeys(u.strip() for u in self.seed_urls))
        )
        if self.publication_type is not None:
            if (
                not isinstance(self.publication_type, str)
                or not self.publication_type.strip()
                or any(ord(c) < 32 for c in self.publication_type)
            ):
                raise ValueError("publication_type must be a non-empty string")
            object.__setattr__(
                self, "publication_type", self.publication_type.strip().casefold()
            )
        if self.doi is not None:
            object.__setattr__(self, "doi", normalize_doi(self.doi))
        for field in ("title", "journal", "volume", "issue", "pages"):
            value = getattr(self, field)
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{field} must be a non-empty string")
                object.__setattr__(self, field, value.strip())
        if not self.doi and not self.title:
            raise ValueError("A DOI or a title is required")
        if not isinstance(self.authors, tuple) or any(
            not isinstance(a, str) or not a.strip() for a in self.authors
        ):
            raise ValueError("authors must be a tuple of non-empty strings")
        object.__setattr__(self, "authors", tuple(a.strip() for a in self.authors))
        if self.year is not None and (
            type(self.year) is not int or not 1000 <= self.year <= 9999
        ):
            raise ValueError("year must be a four-digit integer")
        if self.cnki_id is not None:
            if not isinstance(self.cnki_id, str) or not re.fullmatch(
                r"cnki:[A-Za-z0-9_]+:[A-Za-z0-9_.-]+", self.cnki_id
            ):
                raise ValueError("cnki_id must be cnki:<database>:<filename>")
            object.__setattr__(self, "cnki_id", self.cnki_id.casefold())

    @property
    def key(self) -> str:
        """Includes all constraints so a changed request cannot resume old evidence."""
        payload = asdict(self)
        # Classification and delivery hints are never evidence of paper identity.
        for field in ("folder", "filename", "tags", "seed_urls"):
            payload.pop(field)
        if payload.get("publication_type") is None:
            payload.pop("publication_type", None)
        for key, value in payload.items():
            if isinstance(value, str) and key not in {"doi", "cnki_id"}:
                payload[key] = compact_bibliography(value)
        payload["authors"] = sorted(compact_bibliography(a) for a in self.authors)
        return (
            "citation:"
            + hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
        )

    @property
    def batch_key(self) -> str:
        if not (self.folder or self.filename or self.tags):
            return self.key
        placement = json.dumps(
            [self.key, self.folder, self.filename, sorted(self.tags)],
            ensure_ascii=False,
        )
        return "citation:" + hashlib.sha256(placement.encode()).hexdigest()

    @property
    def article_id(self) -> str:
        return (
            "doi:" + self.doi
            if self.doi
            else self.cnki_id or "bibliographic:" + self.key.split(":", 1)[1]
        )
