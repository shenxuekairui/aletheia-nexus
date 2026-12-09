import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import LimitReachedError, PdfReadError

from aletheia_nexus.acquire.fulltext.models import PdfValidationReport

_HEADER_SCAN_BYTES = 1024
_DEFAULT_TEXT_PAGES = 3


@dataclass(frozen=True, slots=True)
class PdfPageMargins:
    page_number: int
    header: str = ""
    footer: str = ""


@dataclass(frozen=True, slots=True)
class PdfInspection:
    """Internal PDF details reused by identity validation."""

    report: PdfValidationReport
    metadata_title: str | None
    extracted_text: str
    first_page_text: str = ""
    page_margins: tuple[PdfPageMargins, ...] = ()
    page_texts: tuple[str, ...] = ()
    has_images: bool = False
    image_scan_incomplete: bool = False


def _page_text_and_margins(page, page_number: int):
    """Collect only positioned, short fragments in the physical page margins.

    Some Form XObjects replay the entire page as one visitor fragment at a
    stale coordinate. Exclude those replays rather than calling body citations
    a header. Unhandled rotation/coordinates simply provide no extra evidence.
    """
    box = page.cropbox
    bottom, top = float(box.bottom), float(box.top)
    height = top - bottom
    fragments = {"header": [], "footer": []}

    def visitor(text, cm, tm, font, size):
        if page.rotation or not text.strip() or len(text) > 200:
            return
        if len(text.strip().splitlines()) > 3:
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        if not all(math.isfinite(v) for v in (x, y)) or not bottom < y < top:
            return
        region = (
            "header"
            if y >= top - height * 0.08
            else "footer"
            if y <= bottom + height * 0.07
            else None
        )
        if region:
            fragments[region].append((x, y, text.strip()))

    text = page.extract_text(visitor_text=visitor)

    def lines(region):
        rows = []
        for x, y, value in sorted(set(fragments[region]), key=lambda f: (-f[1], f[0])):
            if not rows or abs(rows[-1][0] - y) > 2:
                rows.append((y, []))
            rows[-1][1].append((x, value))
        return "\n".join(" ".join(value for _, value in sorted(row)) for _, row in rows)

    return text, PdfPageMargins(page_number, lines("header"), lines("footer"))


def _clean_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_MAX_IMAGE_XOBJECT_DEPTH = 8
_MAX_IMAGE_XOBJECT_NODES = 128


def _xobject_cycle_key(raw_obj: object, resolved_obj: object) -> tuple[int, int] | int:
    if hasattr(raw_obj, "idnum") and hasattr(raw_obj, "generation"):
        return (int(raw_obj.idnum), int(raw_obj.generation))
    ref = getattr(raw_obj, "indirect_reference", None)
    if ref is not None and hasattr(ref, "idnum") and hasattr(ref, "generation"):
        return (int(ref.idnum), int(ref.generation))
    return id(resolved_obj)


def _resources_has_images(
    resources: object,
    *,
    depth: int,
    visited: set[tuple[int, int] | int],
    budget: list[int],
) -> tuple[bool, bool]:
    if depth > _MAX_IMAGE_XOBJECT_DEPTH or budget[0] <= 0:
        return False, True
    if hasattr(resources, "get_object"):
        resources = resources.get_object()
    if not isinstance(resources, Mapping):
        return False, False
    xobjects = resources.get("/XObject")
    if hasattr(xobjects, "get_object"):
        xobjects = xobjects.get_object()
    if not isinstance(xobjects, Mapping):
        return False, False
    incomplete = False
    for raw_obj in xobjects.values():
        if budget[0] <= 0:
            return False, True
        budget[0] -= 1
        obj = raw_obj.get_object() if hasattr(raw_obj, "get_object") else raw_obj
        key = _xobject_cycle_key(raw_obj, obj)
        if key in visited:
            continue
        visited.add(key)
        if not isinstance(obj, Mapping):
            continue
        subtype = obj.get("/Subtype")
        if subtype == "/Image":
            return True, False
        if subtype == "/Form":
            nested_resources = obj.get("/Resources")
            if nested_resources is not None:
                found, sub_incomplete = _resources_has_images(
                    nested_resources,
                    depth=depth + 1,
                    visited=visited,
                    budget=budget,
                )
                if found:
                    return True, False
                if sub_incomplete:
                    incomplete = True
    return False, incomplete


def _inspect_page_images(page) -> tuple[bool, bool]:
    try:
        resources = page.get("/Resources")
        if resources is None:
            return False, False
        return _resources_has_images(
            resources,
            depth=0,
            visited=set(),
            budget=[_MAX_IMAGE_XOBJECT_NODES],
        )
    except (
        LimitReachedError,
        PdfReadError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
    ):
        return False, True


def _page_has_images(page) -> bool:
    return _inspect_page_images(page)[0]


def inspect_pdf(
    path: str | Path,
    *,
    text_pages: int = _DEFAULT_TEXT_PAGES,
) -> PdfInspection:
    """Validate PDF structure and extract limited identity evidence."""

    file_path = Path(path)
    if (
        not isinstance(text_pages, int)
        or isinstance(text_pages, bool)
        or text_pages < 0
    ):
        raise ValueError("text_pages must be a non-negative integer")

    with file_path.open("rb") as handle:
        header = handle.read(_HEADER_SCAN_BYTES)

    magic_bytes_ok = b"%PDF-" in header
    if not magic_bytes_ok:
        return PdfInspection(
            report=PdfValidationReport(
                valid_pdf=False,
                magic_bytes_ok=False,
                parseable=False,
                page_count=None,
                encrypted=False,
                warning="PDF header marker was not found",
            ),
            metadata_title=None,
            extracted_text="",
        )

    try:
        reader = PdfReader(str(file_path), strict=False)
    except (LimitReachedError, PdfReadError, OSError, ValueError) as exc:
        return PdfInspection(
            report=PdfValidationReport(
                valid_pdf=False,
                magic_bytes_ok=True,
                parseable=False,
                page_count=None,
                encrypted=False,
                warning=f"PDF parser rejected the file: {exc}",
            ),
            metadata_title=None,
            extracted_text="",
        )

    encrypted = bool(reader.is_encrypted)
    warning: str | None = None

    if encrypted:
        try:
            unlocked = bool(reader.decrypt(""))
        except (LimitReachedError, PdfReadError, ValueError, TypeError):
            unlocked = False
        if not unlocked:
            metadata_title = None
            try:
                metadata = reader.metadata
                metadata_title = _clean_text(metadata.title if metadata else None)
            except (LimitReachedError, PdfReadError, KeyError, TypeError, ValueError):
                pass
            return PdfInspection(
                report=PdfValidationReport(
                    valid_pdf=True,
                    magic_bytes_ok=True,
                    parseable=True,
                    page_count=None,
                    encrypted=True,
                    warning="Encrypted PDF could not be opened without a password",
                ),
                metadata_title=metadata_title,
                extracted_text="",
            )

    try:
        page_count = len(reader.pages)
    except (LimitReachedError, PdfReadError, KeyError, TypeError, ValueError) as exc:
        return PdfInspection(
            report=PdfValidationReport(
                valid_pdf=False,
                magic_bytes_ok=True,
                parseable=False,
                page_count=None,
                encrypted=encrypted,
                warning=f"Could not read PDF pages: {exc}",
            ),
            metadata_title=None,
            extracted_text="",
        )

    if page_count < 1:
        return PdfInspection(
            report=PdfValidationReport(
                valid_pdf=False,
                magic_bytes_ok=True,
                parseable=True,
                page_count=0,
                encrypted=encrypted,
                warning="PDF contains no pages",
            ),
            metadata_title=None,
            extracted_text="",
        )

    metadata_title = None
    try:
        metadata = reader.metadata
        metadata_title = _clean_text(metadata.title if metadata else None)
    except (LimitReachedError, PdfReadError, KeyError, TypeError, ValueError):
        warning = "PDF metadata could not be read"

    per_page: list[str] = []
    first_page_text = ""
    page_margins = []
    extraction_failed = False
    has_images = False
    image_scan_incomplete = False
    for page_index, page in enumerate(reader.pages[: min(text_pages, page_count)]):
        if not has_images:
            page_has_img, page_incomplete = _inspect_page_images(page)
            if page_has_img:
                has_images = True
                image_scan_incomplete = False
            elif page_incomplete:
                image_scan_incomplete = True
        try:
            text, margins = _page_text_and_margins(page, page_index + 1)
            page_margins.append(margins)
        except LimitReachedError:
            # Do not retry more streams after the parser's resource guard fires.
            # Existing evidence can still be assessed by the unchanged identity gate.
            warning = "PDF text inspection stopped at the parser resource limit"
            break
        except (PdfReadError, KeyError, TypeError, ValueError):
            extraction_failed = True
            per_page.append("")
            continue
        cleaned = text or ""
        per_page.append(cleaned)
        if page_index == 0 and cleaned:
            first_page_text = cleaned

    if extraction_failed and warning is None:
        warning = "Text extraction failed for one or more inspected pages"
    elif not has_images and image_scan_incomplete and warning is None:
        warning = "PDF image inspection stopped at XObject traversal limit"

    return PdfInspection(
        report=PdfValidationReport(
            valid_pdf=True,
            magic_bytes_ok=True,
            parseable=True,
            page_count=page_count,
            encrypted=encrypted,
            warning=warning,
        ),
        metadata_title=metadata_title,
        extracted_text="\n".join(t for t in per_page if t),
        first_page_text=first_page_text,
        page_margins=tuple(page_margins),
        page_texts=tuple(per_page),
        has_images=has_images,
        image_scan_incomplete=image_scan_incomplete,
    )
