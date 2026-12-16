"""Vertical labels retain rotated scripts and all observed source fragments."""

import pytest
from an_testkit.pdf_objects import dictionary, regular_font, stream
from pypdf import PdfWriter
from pypdf.generic import NameObject

from aletheia_nexus.content.backends import LayoutPdfBackend
from aletheia_nexus.content.backends.image_vertical import (
    _preserves_fragments,
    read_vertical_labels,
)


def extract(content):
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    page[NameObject("/Resources")] = dictionary(Font=dictionary(F=regular_font()))
    page[NameObject("/Contents")] = stream(writer, content)
    return LayoutPdfBackend().extract_page(page, 1)


@pytest.mark.parametrize(
    ("direction", "scale", "exponent", "expected"),
    [
        (1, 0.7, "-7", "⁻⁷"),
        (-1, 1.5, "-7", "⁻⁷"),
        (1, 1.5, "+2", "⁺²"),
        (-1, 0.7, "+2", "⁺²"),
        (1, 0.7, "3", "³"),
        (-1, 1.5, "3", "³"),
    ],
)
def test_rotated_exponents_keep_sign_value_and_following_unit(
    direction, scale, exponent, expected
):
    layout = extract(
        f"q 0 {direction * scale} {-direction * scale} 0 200 400 cm "
        f"BT /F 10 Tf 1 0 0 1 0 0 Tm (Flux 10) Tj "
        f"/F 6 Tf 4 Ts ({exponent}) Tj /F 10 Tf 0 Ts ( A) Tj ET Q".encode()
    )
    assert [line.text for line in layout.lines] == [f"Flux 10{expected} A"]
    assert layout.lines[0].content_region == "figure"


def test_rotated_unit_exponents_do_not_merge_across_axes():
    content = b""
    for x, exponent in [(200, -2), (400, -3)]:
        content += (
            f"q 0 1 -1 0 {x} 300 cm BT /F 10 Tf 1 0 0 1 0 0 Tm (Rate m) Tj "
            f"/F 6 Tf 4 Ts ({exponent}) Tj ET Q "
        ).encode()
    layout = extract(content)
    assert [line.text for line in sorted(layout.lines, key=lambda line: line.x0)] == [
        "Rate m⁻²",
        "Rate m⁻³",
    ]


@pytest.mark.parametrize("size,rise", [(10, 4), (6, -4)])
def test_equal_size_or_lower_annotation_does_not_become_an_exponent(size, rise):
    layout = extract(
        f"q 0 1 -1 0 200 300 cm BT /F 10 Tf 1 0 0 1 0 0 Tm (Rate m) Tj "
        f"/F {size} Tf {rise} Ts (-7) Tj ET Q".encode()
    )
    assert not any("⁻⁷" in line.text for line in layout.lines)
    assert any("-7" in line.text for line in layout.lines)


def test_competing_bases_or_overlapping_scripts_stay_separate():
    from types import SimpleNamespace

    from aletheia_nexus.content.backends.vertical_text import _join_raised_numbers

    def glyph(text, baseline, start, size, advance=5):
        return SimpleNamespace(
            get_text=lambda: text,
            x0=baseline - size,
            x1=baseline,
            y0=start,
            y1=start + advance,
            matrix=(0, 1, -1, 0, baseline, start),
        )

    base = [glyph("m", 200, 300, 10), glyph("A", 200, 320, 10)]
    competing = [glyph("n", 202, 300, 10), glyph("B", 202, 320, 10)]
    script = [glyph("2", 197, 305, 6)]
    runs = [(True, base), (True, competing), (True, script)]
    result, raised = _join_raised_numbers(runs)
    assert result == runs and not raised
    other_script = [glyph("3", 196, 305, 6)]
    runs = [(True, base), (True, script), (True, other_script)]
    result, raised = _join_raised_numbers(runs)
    assert result == runs and not raised


@pytest.mark.parametrize(
    "reading,fragments",
    [
        ("production rate", ["(ml min1)", "production rate (", "H"]),
        ("volume", ["(ml)", "H2 volume"]),
        ("Current (mA)", ["Current (MA)"]),
        ("Potential vs reference (mV)", ["Potential", "VS reference (MV)"]),
        ("Potential vs Ag/AgCl (mV)", ["Potential", "VS Ag/AgCI (mV)"]),
        ("Current 10 A", ["Current 10−4 A"]),
        ("Current 102 A", ["Current 10² A"]),
        ("Current 10⁴ A", ["Current 10⁻⁴ A"]),
        ("Current 05 mA", ["Current 0.5 mA"]),
        ("Current 210³ A", ["Current 2×10³ A"]),
    ],
)
def test_shorter_crop_cannot_remove_observed_scientific_characters(reading, fragments):
    assert not _preserves_fragments(reading, fragments)


def test_fragmented_crop_can_keep_complete_label_in_either_reading_direction():
    assert _preserves_fragments("Hydrogen volume (mL)", ["(mL)", "Hydrogen volume"])
    assert _preserves_fragments("Current (mA cm−2)", ["Current", "(mA cm-2)"])


@pytest.mark.parametrize("reference", ["Ag/AgCI", "reference"])
def test_reference_operator_case_does_not_discard_a_complete_vertical_label(reference):
    assert _preserves_fragments(
        f"E vs {reference} / mV", ["mV", f"{reference} /", "VS", "E"]
    )


def test_truncated_crop_keeps_all_original_primary_fragments():
    Image = pytest.importorskip("PIL.Image")
    image = Image.new("RGB", (500, 400), "white")
    records = [
        dict(text="(mL)", box=(20, 30, 40, 80), score=0.99),
        dict(text="Volume", box=(20, 79, 40, 170), score=0.99),
    ]
    out = read_vertical_labels(
        records,
        image,
        lambda _: [dict(text="Volume", score=0.999, box=(0, 0, 120, 20))],
    )
    assert out == records
    assert not any(r.get("alternative") for r in out)


@pytest.mark.parametrize(
    "first,second",
    [
        ("Current (mA)", "Current (MA)"),
        ("Current 0.5 mA", "Current 05 mA"),
        ("Current 10⁻⁴ A", "Current 10⁴ A"),
    ],
)
def test_competing_complete_vertical_readings_preserve_scientific_differences(
    first, second
):
    Image = pytest.importorskip("PIL.Image")
    image = Image.new("RGB", (500, 400), "white")
    original = dict(text="Current", box=(20, 30, 40, 150), score=0.91)
    reads = iter([first, second])
    out = read_vertical_labels(
        [original],
        image,
        lambda _: [dict(text=next(reads), score=0.99, box=(0, 0, 150, 20))],
    )
    assert out == [original]
    assert not original.get("alternative")
