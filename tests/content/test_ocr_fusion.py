"""Native text, local OCR repairs and independent figure readings."""

from dataclasses import replace

import pytest
from an_testkit.layout import cells_from, glyph_line, line

from aletheia_nexus.content.backends import AdaptiveOcrBackend
from aletheia_nexus.content.models import LayoutLine, PageLayout


def native_line(text="A Pt/C (23 wt%) layer on the coef\ue123cient membrane at 25 °C"):
    return LayoutLine(
        text,
        30,
        200,
        530,
        212,
        10,
        uncertain=True,
        source_engines=("native",),
        glyph_spans=tuple((i, i + 1, 30 + i * 8, 38 + i * 8) for i in range(len(text))),
    )


def merge(native, text, **kw):
    page = PageLayout(page=2, width=600, height=800, lines=(native,))
    ocr = replace(
        native,
        text=text,
        extraction_method="ocr",
        source_engines=("ocr",),
        glyph_spans=(),
        extraction_confidence=0.96,
        **kw,
    )
    return AdaptiveOcrBackend()._merge(page, [replace(page, lines=(ocr,))])


def test_missing_ligature_only_uses_observed_word_and_preserves_native_scientific_text():
    source = native_line()
    ocr = "A PUC (23 wi%) layer on the coefficient membrane at 25 °C"
    output, warnings = merge(source, ocr)
    assert output[0].text == source.text.replace("\ue123", "fi")
    assert output[0].uncertain
    assert {x.text for x in output[1:]} == {source.text, ocr}
    assert all(x.content_region.endswith("alternative") for x in output[1:])
    warning = next(w for w in warnings if w["code"] == "OCR_GLYPH_WORD_RECOVERED")
    assert warning["after"] == "fi" and warning["page"] == 2
    assert warning["bbox"][1:4:2] == pytest.approx([200 / 800, 212 / 800])


@pytest.mark.parametrize(
    "text",
    [
        "A Pt/C (23 wt%) layer on the COEFFICIENT membrane at 25 °C",
        "A Pt/C (23 wt%) layer on the coefficient membrane at 28 °C",
        "A Pt/C (23 wt%) layer on the coefficient coefficient membrane at 25 °C",
        "A different experiment uses coefficient with changed conditions 25 °C",
    ],
)
def test_case_numbers_repeated_words_or_different_context_do_not_repair(text):
    source = native_line()
    output, _ = merge(source, text)
    assert output[0].text == source.text


def test_missing_position_low_confidence_and_distant_ocr_do_not_repair():
    source = native_line()
    text = source.text.replace("\ue123", "fi")
    for native, kw in [
        (replace(source, glyph_spans=()), {}),
        (source, dict(x0=350, x1=580)),
        (source, dict(y0=300, y1=312)),
    ]:
        output, _ = merge(native, text, **kw)
        assert output[0].text == source.text
    page = PageLayout(page=2, width=600, height=800, lines=(source,))
    low = replace(
        source,
        text=text,
        extraction_confidence=0.89,
        source_engines=("ocr",),
        glyph_spans=(),
    )
    output, _ = AdaptiveOcrBackend()._merge(page, [replace(page, lines=(low,))])
    assert output[0].text == source.text


def test_numeric_gap_and_unmarked_spelling_are_never_filled():
    for text in (
        "A measured 2\ue1233 mV under the reported conditions",
        "The coeficient membrane was measured at 25 °C",
    ):
        source = native_line(text)
        output, _ = merge(
            source, text.replace("\ue123", "8").replace("coeficient", "coefficient")
        )
        assert output[0].text == text


@pytest.mark.parametrize("scale", [0.7, 1.6])
@pytest.mark.parametrize(
    "labels,mark,dy", [(("82.4", "97.6"), ":", -5), (("Tin", "Nickel"), ".", 5)]
)
def test_partial_glyph_punctuation_keeps_native_shared_conditions(
    scale, labels, mark, dy
):
    native = [line("Table 2. Shared conditions.", 30, 750, 500)]
    native += [
        line(t, x, 735)
        for t, x in zip(["Group", "Time", "A", "B"], [50, 150, 300, 400])
    ]
    for group, label in enumerate(labels):
        native.append(glyph_line([(label, 60)], 710 - group * 40))
        for i in range(4):
            y = 725 - (group * 4 + i) * 10
            native += [
                line(str(v), x, y)
                for v, x in zip([i + 1, 20 + i, 60 + i], [150, 300, 400])
            ]
    label = next(item for item in native if item.text == labels[0])
    glyph = label.glyph_spans[1]
    ocr = LayoutLine(
        mark,
        glyph[2] + 0.2,
        label.y0 + dy,
        glyph[3] - 0.2,
        label.y1 + dy,
        6,
        extraction_method="page-ocr",
        content_region="body",
    )

    def scaled(item):
        return replace(
            item,
            x0=item.x0 * scale,
            y0=item.y0 * scale,
            x1=item.x1 * scale,
            y1=item.y1 * scale,
            font_size=item.font_size * scale,
            glyph_spans=tuple(
                (a, b, x * scale, z * scale) for a, b, x, z in item.glyph_spans
            ),
        )

    page = PageLayout(
        page=1, width=600 * scale, height=800 * scale, lines=tuple(map(scaled, native))
    )
    merged, warnings = AdaptiveOcrBackend()._merge(
        page, [replace(page, lines=(scaled(ocr),))]
    )
    _, tables = cells_from(merged, page.width, page.height)
    shared = [c for c in tables[0][0] if c["text"] in labels]
    assert len(shared) == 2
    assert all(c.get("row_span") == 4 for c in shared)
    raw = next(item for item in merged if item.text == mark)
    assert raw.content_region == "ocr-alternative"
    assert (raw.x0, raw.y0, raw.x1, raw.y1) == (
        ocr.x0 * scale,
        ocr.y0 * scale,
        ocr.x1 * scale,
        ocr.y1 * scale,
    )
    assert any(w["code"] == "OCR_ENGINE_DISAGREEMENT" for w in warnings)


@pytest.mark.parametrize(
    "case",
    [
        "separate-row",
        "between-glyphs",
        "outside-word",
        "minus",
        "plus-minus",
        "footnote",
        "digit",
        "damaged-native",
    ],
)
def test_fragment_rule_cannot_consume_distinct_symbols_or_damaged_native(case):
    native = glyph_line([("AB", 100)], 300)
    ocr = LayoutLine(
        ".", native.x0 + 0.2, 305, native.x0 + 1, 311, 6, extraction_method="page-ocr"
    )
    if case == "separate-row":
        ocr = replace(ocr, y0=307, y1=313)
    elif case == "between-glyphs":
        native = replace(
            native, glyph_spans=((0, 1, 90, 94), (1, 2, 102, 106)), x0=90, x1=106
        )
        ocr = replace(ocr, x0=98, x1=99)
    elif case == "outside-word":
        ocr = replace(ocr, x0=native.x1 + 1, x1=native.x1 + 2)
    elif case == "damaged-native":
        native = replace(native, uncertain=True)
    else:
        ocr = replace(
            ocr,
            text={"minus": "−", "plus-minus": "±", "footnote": "*", "digit": "7"}[case],
        )
    page = PageLayout(page=1, width=600, height=800, lines=(native,))
    merged, _ = AdaptiveOcrBackend()._merge(page, [replace(page, lines=(ocr,))])
    assert any(
        item.text == ocr.text and not item.content_region.endswith("alternative")
        for item in merged
    )


def _ocr_line(text, box, *, method="image-reading", alternative=False, score=0.98):
    return LayoutLine(
        text,
        *box,
        10,
        extraction_method=method,
        extraction_confidence=score,
        source_engines=(method,),
        content_region="ocr-alternative" if alternative else "figure",
        uncertain=True,
    )


@pytest.mark.parametrize(
    "method",
    [
        "printed-bar-label-association",
        "positioned-axis-label-ticks",
        "positioned-panel-scale",
        "positioned-panel-length",
    ],
)
def test_relationship_does_not_compete_with_overlapping_legends_or_other_relations(
    method,
):
    page = PageLayout(page=1, width=600, height=800)
    legend = _ocr_line("Alpha", (100, 400, 150, 410))
    first = _ocr_line("Observed group one", (90, 200, 350, 420), method=method)
    second = replace(first, text="Observed group two")
    output, warnings = AdaptiveOcrBackend()._merge(
        page, [replace(page, lines=(legend, first, second))]
    )
    assert [x.text for x in output if not x.content_region.endswith("alternative")] == [
        legend.text,
        first.text,
        second.text,
    ]
    assert all(x.uncertain for x in output)
    assert not any(w["code"] == "OCR_ENGINE_DISAGREEMENT" for w in warnings)


@pytest.mark.parametrize("text", ["37.2", "372", "-37.2", "37.2 mL"])
def test_secondary_ocr_compares_with_the_actual_source_of_a_relation(text):
    page = PageLayout(page=1, width=600, height=800)
    source = _ocr_line(
        "37.2",
        (100, 250, 130, 260),
        method="image-reading+association-source",
        alternative=True,
    )
    relation = _ocr_line(
        "Sample C: Alpha 37.2; Beta 19",
        (80, 200, 400, 420),
        method="printed-bar-label-association",
    )
    ocr = _ocr_line(text, (101, 249, 131, 261), method="page-ocr", score=0.88)
    other = _ocr_line("37.2", (450, 250, 480, 260), method="page-ocr")
    output, warnings = AdaptiveOcrBackend()._merge(
        page,
        [replace(page, lines=(source, relation)), replace(page, lines=(ocr, other))],
    )
    primary = [x for x in output if not x.content_region.endswith("alternative")]
    assert [x.text for x in primary] == [relation.text, other.text]
    assert primary[-1].x0 == other.x0
    if text == source.text:
        raw = next(x for x in output if x.x0 < 200 and x.text == source.text)
        assert set(raw.source_engines) == {source.extraction_method, "page-ocr"}
        assert not any(w["code"] == "OCR_ENGINE_DISAGREEMENT" for w in warnings)
    else:
        assert any(
            x.text == text and x.content_region == "ocr-alternative" for x in output
        )
        warning = next(w for w in warnings if w["code"] == "OCR_ENGINE_DISAGREEMENT")
        assert warning["page"] == 1
        assert warning["bbox"] == pytest.approx(
            [101 / 600, 249 / 800, 131 / 600, 261 / 800]
        )


def test_unrelated_alternative_does_not_suppress_a_new_primary_reading():
    page = PageLayout(page=1, width=600, height=800)
    old = _ocr_line("7.3", (100, 250, 130, 260), alternative=True)
    current = _ocr_line("73", (100, 250, 130, 260), method="page-ocr")
    output, _ = AdaptiveOcrBackend()._merge(page, [replace(page, lines=(old, current))])
    assert [x.text for x in output if not x.content_region.endswith("alternative")] == [
        "73"
    ]
