"""Caption recognition in prose, supplementary numbering and abbreviated table labels."""

from copy import deepcopy

import pytest
from an_testkit.pdf_objects import segmented_page

from aletheia_nexus.content.captions import (
    _caption_description,
    _caption_match,
    _deduplicate_caption_blocks,
    _is_table_caption,
)
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.content.models import PageLayout, PageObject
from aletheia_nexus.content.parser import _objects
from aletheia_nexus.content.service import parse_document


@pytest.mark.parametrize(
    "text",
    [
        "图 8(C) 给 出 了不同温度下的测量曲线。",
        "表 4 显 示 了所有实验结果。",
        "图 8为不同材料在2.5 A下的测量结果。其中，样品存在差异。",
        "图 8 为不同材料的变化 . 其 中，横轴表示时间。",
    ],
)
def test_spaced_caption_mentions_are_kept_as_prose(text):
    assert _caption_match(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "图 8 (C) 不同温度的测量曲线",
        "表 4 显示器件的实验参数",
        "图 8 为不同材料的测量结果",
        "图 8 不同材料的测量结果。其中，横轴表示时间。",
    ],
)
def test_real_descriptive_captions_remain_recognized(text):
    assert _caption_match(text)


def test_prose_mention_does_not_claim_an_unrelated_nearby_image():
    captions = [
        dict(
            id="a",
            anchor_id="aa",
            page=1,
            kind="caption",
            text="Figure 3. Measurements.",
        ),
        dict(
            id="b",
            anchor_id="ab",
            page=1,
            kind="caption",
            text="图 8(A) 给 出 了下一组测量结果。",
        ),
    ]
    anchors = [
        dict(id="aa", bbox=[0.1, 0.36, 0.8, 0.38]),
        dict(id="ab", bbox=[0.1, 0.2, 0.8, 0.22]),
    ]
    original = [b.copy() for b in captions]
    figures, _, unassociated = _objects(
        captions,
        anchors,
        {
            1: PageLayout(
                1,
                600,
                800,
                objects=(PageObject("image", "im", 500, 300, (0.1, 0.4, 0.8, 0.7)),),
            )
        },
    )
    assert [f["label"] for f in figures] == ["3"]
    assert unassociated == 0
    assert [b["text"] for b in captions] == [b["text"] for b in original]


@pytest.mark.parametrize(
    ("text", "kind", "label", "description"),
    [
        ("Supplementary Figure 2. XRD patterns.", "Figure", "2", "XRD patterns."),
        ("Supplementary Fig. S3 | Optical images.", "Fig", "S3", "Optical images."),
        (
            "SUPPLEMENTARY TABLE IV. Sample parameters",
            "TABLE",
            "IV",
            "Sample parameters",
        ),
        (
            "Supplementary  Table 1. Concentrations (μmol L−1)",
            "Table",
            "1",
            "Concentrations (μmol L−1)",
        ),
    ],
)
def test_supplementary_caption_preserves_label_and_description(
    text, kind, label, description
):
    match = _caption_match(text)
    assert match is not None
    assert match.group("kind") == kind
    assert match.group("label") == label
    assert _caption_description(text, match) == description


@pytest.mark.parametrize(
    "text",
    [
        "Supplementary Figure 6 shows the measured response.",
        "Supplementary Figure 6 displays the measured response.",
        "Supplementary Fig. 6 (a) illustrates the response.",
        "Supplementary Table 2 lists the parameters.",
        "Supplementary Figure 1, 2 and 3.",
        "Supplementary Figure 1 and Supplementary Table 2 show the data.",
        "Supplementary Figures 1–3 show the data.",
        "Supplementary Figure 1–3 are compared below.",
        "Supplementary Table II–IV provide the parameters.",
    ],
)
def test_supplementary_prose_and_reference_lists_are_not_captions(text):
    assert _caption_match(text) is None


def test_combined_pdf_keeps_main_and_supplementary_number_namespaces():
    texts = [
        "Figure 1. Sample micrographs.",
        "Supplementary Figure 1. Sample micrographs.",
        "Supplementary Figure 1.Sample micrographs.",
        "Table 1. Sample parameters.",
        "Supplementary Table 1.",
    ]
    blocks = [
        dict(
            id=f"b{i}",
            anchor_id=f"a{i}",
            page=1,
            order=i + 1,
            kind="caption",
            text=text,
        )
        for i, text in enumerate(texts)
    ]
    original = deepcopy(blocks)
    _deduplicate_caption_blocks(blocks)
    assert [b["kind"] for b in blocks] == [
        "caption",
        "caption",
        "paragraph",
        "caption",
        "caption",
    ]
    assert [b["text"] for b in blocks] == texts
    assert [{**b, "kind": "caption"} for b in blocks] == original
    anchors = [dict(id=f"a{i}", bbox=[0.1, 0.1, 0.8, 0.2]) for i in range(len(texts))]
    figures, tables, _ = _objects(blocks, anchors, {1: PageLayout(1, 600, 800)})
    assert [f["label"] for f in figures] == ["1", "1"]
    assert [f["caption"] for f in figures] == texts[:2]
    assert [t["caption"] for t in tables] == texts[3:]


@pytest.mark.parametrize(
    ("text", "label", "description"),
    [
        ("Tab. 2. Instrument readings", "2", "Instrument readings"),
        ("Supplementary Tab. S3 | Instrument readings", "S3", "Instrument readings"),
        ("SUPPLEMENTARY TAB. IV: Values and units", "IV", "Values and units"),
    ],
)
def test_abbreviation_retains_original_text_label_and_description(
    text, label, description
):
    match = _caption_match(text)
    assert _is_table_caption(match)
    assert match["label"] == label
    assert _caption_description(text, match) == description


@pytest.mark.parametrize(
    "text",
    [
        "Tab. 2 shows the measured response.",
        "Supplementary Tab. 2 lists the parameters.",
        "Tab. 2, 3 show the data.",
        "Tab. II–IV provide the parameters.",
        "Tab. 2 and Tab. 3 show the data.",
        "Tab 2. Navigation control",
        "Tab2. Navigation control",
    ],
)
def test_abbreviation_keeps_prose_and_nonperiod_tab_excluded(text):
    assert _caption_match(text) is None


def test_abbreviation_deduplicates_table_alias_without_crossing_namespace():
    texts = [
        "Table 1. Instrument readings",
        "Tab. 1. Instrument readings",
        "Supplementary Tab. 1. Instrument readings",
    ]
    blocks = [
        dict(id=f"b{i}", page=1, kind="caption", text=text)
        for i, text in enumerate(texts)
    ]
    _deduplicate_caption_blocks(blocks)
    assert [b["kind"] for b in blocks] == ["caption", "paragraph", "caption"]
    assert [b["text"] for b in blocks] == texts


@pytest.mark.parametrize("prefix", ["Tab.", "Supplementary Tab."])
def test_abbreviated_caption_uses_existing_painted_table_cells(tmp_path, prefix):
    title = prefix + " 1. Wrapped instrument readings"
    writer, _ = segmented_page(caption=title)
    pdf = tmp_path / "table.pdf"
    writer.write(pdf)
    local = register_local_pdf(
        pdf, output_dir=tmp_path / "library", title="Self-authored abbreviated caption"
    )
    doc = parse_document(local).document
    assert not doc["errors"]
    assert len(doc["tables"]) == 1 and not doc["figures"]
    table = doc["tables"][0]
    assert title in table["caption"]
    assert (table["row_count"], table["column_count"]) == (4, 3)
    cells = {c["text"]: c for c in table["cells"]}
    assert cells["Readings"]["column_span"] == 2
    for fragment in ("12.", "3"):
        assert (cells[fragment]["row"], cells[fragment]["column"]) == (3, 2)
    assert not any(c["text"] == "12.3" for c in table["cells"])
