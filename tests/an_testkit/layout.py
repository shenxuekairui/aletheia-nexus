"""Shared layout line and table cell builders for content tests."""

from __future__ import annotations

from aletheia_nexus.content.models import LayoutLine, PageLayout
from aletheia_nexus.content.parser import (
    ParserConfig,
    _is_page_furniture,
    _order_lines,
    _prepare_table_lines,
    _table_cells,
)


def cells_from(lines, width=600, height=800):
    ordered = _order_lines(
        _prepare_table_lines(tuple(lines), width), width, ParserConfig()
    )
    layout = PageLayout(page=1, width=width, height=height)
    ordered = [item for item in ordered if not _is_page_furniture(item, layout, {"#"})]
    blocks, anchors = [], {}
    for i, item in enumerate(ordered):
        bid = str(i)
        blocks.append(
            dict(
                id=bid,
                anchor_id=bid,
                page=1,
                order=i,
                kind="caption"
                if item.text.startswith(("Table", "Figure"))
                else "paragraph",
                text=item.text,
                content_region=item.content_region,
            )
        )
        anchors[bid] = dict(
            id=bid,
            bbox=[item.x0 / width, item.y0 / height, item.x1 / width, item.y1 / height],
        )
    captions = [b for b in blocks if b["text"].startswith("Table")]
    return blocks, [_table_cells(b, blocks, anchors) for b in captions]


def line(text, x, y, width=18, scale=1):
    return LayoutLine(
        text, x * scale, y * scale, (x + width) * scale, (y + 6) * scale, 6 * scale
    )


def glyph_line(parts, y):
    text, spans = "", []
    for word, center in parts:
        if text:
            text += " "
        start = center - len(word) * 1.5
        for i, char in enumerate(word):
            offset = len(text)
            text += char
            if not char.isspace():
                spans.append((offset, offset + 1, start + i * 3, start + (i + 1) * 3))
    return LayoutLine(
        text, spans[0][2], y, spans[-1][3], y + 6, 6, glyph_spans=tuple(spans)
    )
