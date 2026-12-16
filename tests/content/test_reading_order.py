"""Column ordering and font changes at paragraph boundaries."""

from dataclasses import asdict, replace

import pytest
from an_testkit.pdf_objects import dictionary, regular_font, stream
from pypdf import PdfWriter
from pypdf.generic import NameObject

from aletheia_nexus.content.backends import LayoutPdfBackend
from aletheia_nexus.content.models import LayoutLine, PipelineContext
from aletheia_nexus.content.parser import (
    ParserConfig,
    _NativeExtractionStage,
    _order_lines,
    _prose_columns,
)


def column(x, width=145, count=4, y=700):
    return [
        LayoutLine(
            f"Continuous prose in column {x}, line {i}.",
            x,
            y - i * 12,
            x + width,
            y - i * 12 + 9,
            9,
        )
        for i in range(count)
    ]


@pytest.mark.parametrize(
    "positions,width", [((35, 215, 395), 145), ((25, 170, 315, 460), 115)]
)
def test_multiple_columns_keep_short_tail_with_its_own_paragraph(positions, width):
    columns = [column(x, width) for x in positions]
    columns[1][2] = replace(columns[1][2], x1=positions[1] + 25)
    lines = [line for row in zip(*columns) for line in row]
    original = {id(line): asdict(line) for line in lines}
    ordered = _order_lines(tuple(lines), 600, ParserConfig())
    assert ordered == [line for part in columns for line in part]
    assert {id(line): asdict(line) for line in ordered} == original


def test_spanning_heading_stays_above_off_center_columns():
    left, right = column(35, 95), column(155, 190)
    heading = LayoutLine("A full-width section heading", 35, 725, 555, 737, 12)
    ordered = _order_lines(tuple(left + right + [heading]), 600, ParserConfig())
    assert ordered == [heading, *left, *right]


@pytest.mark.parametrize("region", ["figure", "table-cell", "spanning-table-caption"])
def test_visual_regions_are_not_reclassified_as_prose_columns(region):
    lines = [replace(line, content_region=region) for line in column(35) + column(215)]
    assert _prose_columns(lines) is None


def test_side_labels_and_nonoverlapping_sections_do_not_define_columns():
    assert _prose_columns(column(35) + column(215) + column(395, count=1)) is None
    assert _prose_columns(column(35) + column(215, y=500)) is None
    crossing = LayoutLine("A line crossing the supposed gutter", 35, 750, 370, 759, 9)
    assert _prose_columns(column(35) + column(215) + [crossing]) is None


def test_two_column_caption_does_not_interleave_three_column_body_below():
    body = [
        replace(line, dominant_font="Prose")
        for x in (35, 215, 395)
        for line in column(x, y=600)
    ]
    captions = [
        LayoutLine(
            "Caption text continued across this half of the figure.",
            x,
            y,
            x + 250,
            y + 8,
            8,
            dominant_font="Caption",
        )
        for x in (35, 305)
        for y in (650, 640)
    ]
    labels = [LayoutLine("Plot label", 230, 720, 300, 728, 8, content_region="figure")]
    lines = captions + labels + body
    before = {id(line): asdict(line) for line in lines}
    ordered = _order_lines(tuple(lines), 600, ParserConfig())
    body_ids = {id(line) for line in body}
    assert [line for line in ordered if id(line) in body_ids] == body
    assert {id(line): asdict(line) for line in ordered} == before


def test_unknown_heading_weight_keeps_font_boundary_and_body_continuation():
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    other_face = regular_font()
    # A different face without any bold/heading marker. Classification must
    # not depend on a publisher-specific font name or scientific vocabulary.
    other_face[NameObject("/BaseFont")] = NameObject("/Helvetica-Oblique")
    page[NameObject("/Resources")] = dictionary(
        Font=dictionary(R=regular_font(), H=other_face)
    )
    page[NameObject("/Contents")] = stream(
        writer,
        b"BT /H 12 Tf 50 700 Td (Sample treatment) Tj ET "
        b"BT /R 12 Tf 50 684 Td (The material was washed) Tj ET "
        b"BT /R 12 Tf 50 668 Td (and then dried.) Tj ET "
        b"BT /H 12 Tf 50 640 Td (Independent measurement) Tj ET "
        b"BT /R 12 Tf 50 624 Td (The signal was recorded.) Tj ET",
    )
    context = PipelineContext(
        source=None,
        reader=writer,
        config=ParserConfig(),
        created_at="2026-10-26T00:00:00+00:00",
        backend=LayoutPdfBackend(),
    )
    _NativeExtractionStage().run(context)
    assert not context.errors
    assert [b["text"] for b in context.blocks] == [
        "Sample treatment",
        "The material was washed and then dried.",
        "Independent measurement",
        "The signal was recorded.",
    ]
    # A font change is not an automatic claim that the line is a section title.
    assert all(b["kind"] == "paragraph" for b in context.blocks)
    assert all(b["anchor_id"] for b in context.blocks)


def test_inline_emphasis_and_small_symbols_keep_the_body_majority_font():
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    emphasis = regular_font()
    emphasis[NameObject("/BaseFont")] = NameObject("/Helvetica-Bold")
    page[NameObject("/Resources")] = dictionary(
        Font=dictionary(R=regular_font(), E=emphasis)
    )
    page[NameObject("/Contents")] = stream(
        writer,
        b"BT /R 12 Tf 50 700 Td (Ordinary text with ) Tj "
        b"/E 12 Tf (one) Tj /R 12 Tf ( emphasized word) Tj ET "
        b"BT /R 12 Tf 50 684 Td (and a small marker ) Tj "
        b"/E 7 Tf 3 Ts (x) Tj ET",
    )
    layout = LayoutPdfBackend().extract_page(page, 1)
    assert len(layout.lines) == 2
    assert {line.dominant_font for line in layout.lines} == {"Helvetica"}
