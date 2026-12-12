"""Deterministic self-authored PDF builders for tests."""

from __future__ import annotations

import io
import runpy
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SCRIPT = ROOT / "benchmarks" / "generate_v07_fixtures.py"
_FIXTURE_EXPORTS = runpy.run_path(str(FIXTURE_SCRIPT))
_raw_write_pdf = _FIXTURE_EXPORTS["_write_pdf"]
_raw_sidecar = _FIXTURE_EXPORTS["_sidecar"]


def _escape_pdf_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_pdf(
    path: str | Path,
    pages_or_title: str | list | tuple = "Sample",
    *,
    title: str | None = None,
    doi: str | None = None,
    pages: int = 1,
    width: float = 200,
    height: float = 200,
    image_pages: set[int] | None = None,
    raster_text_pages: dict[int, list[str]] | None = None,
) -> Path:
    """Write a deterministic PDF from a title/dimensions or explicit layout entries."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(pages_or_title, (list, tuple)):
        if title is None:
            raise TypeError(
                "write_pdf() missing required keyword-only argument: 'title'"
            )
        _raw_write_pdf(
            target,
            list(pages_or_title),
            title=title,
            image_pages=image_pages,
            raster_text_pages=raster_text_pages,
        )
        return target

    resolved_title = title if title is not None else pages_or_title
    if image_pages is not None or raster_text_pages is not None:
        page_entries: list[list[tuple[float, float, float, str]]] = []
        for idx in range(max(1, pages)):
            lines: list[tuple[float, float, float, str]] = [
                (
                    50,
                    730,
                    15,
                    f"{resolved_title} (Page {idx + 1})" if idx else resolved_title,
                ),
            ]
            if idx == 0 and doi:
                lines.append((50, 680, 12, f"DOI: {doi}"))
            lines.append((50, 640, 12, f"Synthetic self-authored page {idx + 1}."))
            page_entries.append(lines)
        _raw_write_pdf(
            target,
            page_entries,
            title=resolved_title,
            image_pages=image_pages,
            raster_text_pages=raster_text_pages,
        )
        return target

    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    for idx in range(max(1, pages)):
        page = writer.add_blank_page(width=width, height=height)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        heading = f"{resolved_title} (Page {idx + 1})" if idx else resolved_title
        y_top = max(24.0, float(height) - 24.0)
        commands = [
            f"BT /F1 10 Tf 16 {y_top:.1f} Td ({_escape_pdf_text(heading)}) Tj ET"
        ]
        if idx == 0 and doi:
            y_doi = max(12.0, y_top - 16.0)
            commands.append(
                f"BT /F1 9 Tf 16 {y_doi:.1f} Td ({_escape_pdf_text('DOI: ' + doi)}) Tj ET"
            )
        content = DecodedStreamObject()
        content.set_data(("\n".join(commands) + "\n").encode("ascii", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(content)
    writer.add_metadata(
        {
            "/Title": resolved_title,
            "/Author": "Aletheia Nexus contributors",
        }
    )
    with target.open("wb") as handle:
        writer.write(handle)
    return target


def pdf_bytes(
    width: float = 200,
    *,
    height: float = 300,
    title: str | None = None,
) -> bytes:
    """Return minimal deterministic single-page PDF bytes."""
    writer = PdfWriter()
    buffer = io.BytesIO()
    writer.add_blank_page(width=width, height=height)
    if title is not None:
        writer.add_metadata({"/Title": title})
    writer.write(buffer)
    return buffer.getvalue()


def _pdf_bytes() -> bytes:
    """Return minimal PDF bytes matching the legacy browser response test helper."""
    return pdf_bytes(width=612, height=792, title="Captured Browser Response")
