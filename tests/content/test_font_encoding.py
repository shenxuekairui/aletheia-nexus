"""PDF WinAnsi aliases require an actual embedded glyph and honor overrides."""

import io
from types import SimpleNamespace

import pytest
from an_testkit.pdf_objects import array, dictionary, regular_font, stream
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, NameObject, NumberObject

from aletheia_nexus.content.backends import LayoutPdfBackend
from aletheia_nexus.content.backends.rapid_images import read_image


def alias_page(*, code=129, difference=False, explicit=False, empty=False):
    builder = FontBuilder(1000, isTTF=False)
    builder.setupGlyphOrder([".notdef", "bullet", "period"])
    glyphs = {}
    for name in builder.font.getGlyphOrder():
        pen = T2CharStringPen(600, None)
        if name != ".notdef" and not (name == "bullet" and empty):
            y = 250 if name == "bullet" else 0
            pen.moveTo((200, y))
            pen.curveTo((145, y), (100, y + 45), (100, y + 100))
            pen.curveTo((100, y + 155), (145, y + 200), (200, y + 200))
            pen.curveTo((255, y + 200), (300, y + 155), (300, y + 100))
            pen.curveTo((300, y + 45), (255, y), (200, y))
            pen.closePath()
        glyphs[name] = pen.getCharString()
    builder.setupCFF("ANEncodingFixture", {}, glyphs, {})
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    program = stream(
        writer,
        builder.font["CFF "].compile(builder.font),
        Subtype=NameObject("/Type1C"),
    )
    font = dictionary(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/ANEncodingFixture"),
        FirstChar=NumberObject(0),
        LastChar=NumberObject(255),
        Widths=array(*([600] * 256)),
        Encoding=dictionary(
            BaseEncoding=NameObject("/WinAnsiEncoding"),
            Differences=ArrayObject([NumberObject(code), NameObject("/period")])
            if difference
            else ArrayObject(),
        ),
        FontDescriptor=dictionary(
            Type=NameObject("/FontDescriptor"),
            FontName=NameObject("/ANEncodingFixture"),
            Flags=NumberObject(4),
            FontBBox=array(0, 0, 600, 800),
            Ascent=NumberObject(800),
            Descent=NumberObject(0),
            FontFile3=program,
        ),
    )
    if explicit:
        font[NameObject("/ToUnicode")] = stream(
            writer,
            f"begincmap 1 begincodespacerange <00> <ff> endcodespacerange 1 beginbfchar <{code:02x}> <0058> endbfchar endcmap".encode(),
        )
    page[NameObject("/Resources")] = dictionary(Font=dictionary(F=font))
    page[NameObject("/Contents")] = stream(
        writer, f"BT /F 12 Tf 50 700 Td <{code:02x}> Tj ET".encode()
    )
    return writer, page


@pytest.mark.parametrize("code", [127, 129, 141, 143, 144, 157])
def test_unused_winansi_codes_read_the_painted_bullet(code):
    writer, page = alias_page(code=code)
    before = io.BytesIO()
    writer.write(before)
    result = LayoutPdfBackend().extract_page(page, 1)
    assert result.lines[0].text == "•"
    notice = next(
        w for w in result.warnings if w["code"] == "NATIVE_GLYPH_MAPPING_CORRECTED"
    )
    assert notice["before"] == f"(cid:{code})" and notice["after"] == "•"
    after = io.BytesIO()
    writer.write(after)
    assert before.getvalue() == after.getvalue()


@pytest.mark.parametrize(
    "options,expected",
    [
        ({"difference": True}, "."),
        ({"explicit": True}, "X"),
        ({"empty": True}, "(cid:129)"),
    ],
)
def test_custom_or_explicit_mappings_and_unpainted_glyphs_are_not_replaced(
    options, expected
):
    _, page = alias_page(**options)
    result = LayoutPdfBackend().extract_page(page, 1)
    assert result.lines[0].text == expected


def case_page(*, mapped="n", same_outline=False, empty=False, difference=False):
    builder = FontBuilder(1000, isTTF=False)
    builder.setupGlyphOrder([".notdef", "N", "n"])
    glyphs = {}
    for name in builder.font.getGlyphOrder():
        pen = T2CharStringPen(600, None)
        if name != ".notdef" and not (empty and name == "N"):
            height = 700 if name == "N" or same_outline else 450
            pen.moveTo((50, 0))
            pen.lineTo((50, height))
            pen.lineTo((120, height))
            pen.lineTo((450, 100))
            pen.lineTo((450, height))
            pen.lineTo((520, height))
            pen.lineTo((520, 0))
            pen.lineTo((450, 0))
            pen.lineTo((120, height - 100))
            pen.lineTo((120, 0))
            pen.closePath()
        glyphs[name] = pen.getCharString()
    builder.setupCFF("ANCaseFixture", {}, glyphs, {})
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    font = dictionary(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/ANCaseFixture"),
        FirstChar=NumberObject(0),
        LastChar=NumberObject(255),
        Widths=array(*([600] * 256)),
        Encoding=dictionary(
            BaseEncoding=NameObject("/WinAnsiEncoding"),
            Differences=ArrayObject([NumberObject(78), NameObject("/n")])
            if difference
            else ArrayObject(),
        ),
        FontDescriptor=dictionary(
            Type=NameObject("/FontDescriptor"),
            FontName=NameObject("/ANCaseFixture"),
            Flags=NumberObject(4),
            FontBBox=array(0, 0, 600, 800),
            Ascent=NumberObject(800),
            Descent=NumberObject(0),
            FontFile3=stream(
                writer,
                builder.font["CFF "].compile(builder.font),
                Subtype=NameObject("/Type1C"),
            ),
        ),
        ToUnicode=stream(
            writer,
            f"begincmap 1 begincodespacerange <00> <ff> endcodespacerange 2 beginbfchar <4e> <{ord(mapped):04x}> <6e> <006e> endbfchar endcmap".encode(),
        ),
    )
    page[NameObject("/Resources")] = dictionary(Font=dictionary(F=font))
    page[NameObject("/Contents")] = stream(writer, b"BT /F 12 Tf 50 700 Td (Nn) Tj ET")
    return writer, page


def test_case_repair_retains_lowercase_and_original_mapping_without_touching_source():
    writer, page = case_page()
    before = io.BytesIO()
    writer.write(before)
    layout = LayoutPdfBackend().extract_page(page, 1)
    assert layout.lines[0].text == "Nn"
    notices = [
        w for w in layout.warnings if w["code"] == "NATIVE_GLYPH_MAPPING_CORRECTED"
    ]
    assert any(
        w["before"] == "nn"
        and w["after"] == "Nn"
        and w["bbox"]
        and {"before": "n", "after": "N"} in w["corrections"]
        for w in notices
    )
    after = io.BytesIO()
    writer.write(after)
    assert before.getvalue() == after.getvalue()


@pytest.mark.parametrize(
    "options,expected",
    [
        ({"same_outline": True}, "nn"),
        ({"empty": True}, "nn"),
        ({"difference": True}, "nn"),
        ({"mapped": "ν"}, "νn"),
        ({"mapped": "N"}, "Nn"),
    ],
)
def test_unproven_case_or_different_character_mapping_is_not_replaced(
    options, expected
):
    _, page = case_page(**options)
    layout = LayoutPdfBackend().extract_page(page, 1)
    assert layout.lines[0].text == expected
    assert not any(
        w["code"] == "NATIVE_GLYPH_MAPPING_CORRECTED" for w in layout.warnings
    )


def cid_font(writer, *, equals):
    names = [".notdef", "painted"]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({32: "painted"})
    pen = TTGlyphPen(None)
    if equals:
        for y in (180, 380):
            pen.moveTo((60, y))
            pen.lineTo((560, y))
            pen.lineTo((560, y + 45))
            pen.lineTo((60, y + 45))
            pen.closePath()
    builder.setupGlyf({".notdef": TTGlyphPen(None).glyph(), "painted": pen.glyph()})
    builder.setupHorizontalMetrics({n: (600, 0) for n in names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "SharedName", "styleName": "Regular"})
    builder.setupOS2()
    builder.setupPost()
    builder.setupMaxp()
    data = io.BytesIO()
    builder.font.save(data)
    # Deliberately share the standard font's name. CID 32 is independent of
    # its ASCII byte 32. The equals outline has a defective space ToUnicode.
    descriptor = dictionary(
        Type=NameObject("/FontDescriptor"),
        FontName=NameObject("/Helvetica"),
        Flags=NumberObject(4),
        FontBBox=array(0, -200, 600, 800),
        Ascent=NumberObject(800),
        Descent=NumberObject(-200),
        FontFile2=stream(writer, data.getvalue()),
    )
    descendant = dictionary(
        Type=NameObject("/Font"),
        Subtype=NameObject("/CIDFontType2"),
        BaseFont=NameObject("/Helvetica"),
        CIDSystemInfo=dictionary(),
        DW=NumberObject(600),
        FontDescriptor=descriptor,
        CIDToGIDMap=stream(writer, b"\0\0" * 32 + b"\0\1"),
    )
    return dictionary(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type0"),
        BaseFont=NameObject("/Helvetica"),
        Encoding=NameObject("/Identity-H"),
        DescendantFonts=ArrayObject([descendant]),
        ToUnicode=stream(
            writer,
            b"begincmap 1 begincodespacerange <0000> <ffff> endcodespacerange "
            b"1 beginbfchar <0020> <0020> endbfchar endcmap",
        ),
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_same_font_name_does_not_share_space_or_outline_corrections(reverse, nested):
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    normal = regular_font()
    blank = cid_font(writer, equals=False)
    equals = cid_font(writer, equals=True)
    resources = [("R", normal), ("B", blank), ("E", equals)]
    if reverse:
        resources.reverse()
    page[NameObject("/Resources")] = dictionary(Font=dictionary(**dict(resources)))
    body = b"BT /R 12 Tf 50 700 Td (A 3.6 mM) Tj ET "
    body += b"BT /R 12 Tf 50 660 Td (Q) Tj /B 12 Tf <0020> Tj /R 12 Tf (R) Tj ET "
    equation = b"BT /R 12 Tf 50 620 Td (Q) Tj /E 12 Tf <0020> Tj /R 12 Tf (R) Tj ET "
    if nested:
        page["/Resources"][NameObject("/XObject")] = dictionary(
            F=stream(
                writer,
                equation,
                Type=NameObject("/XObject"),
                Subtype=NameObject("/Form"),
                BBox=array(0, 0, 600, 800),
                Resources=dictionary(Font=dictionary(R=normal, E=equals)),
            )
        )
        body += b"/F Do"
    else:
        body += equation
    page[NameObject("/Contents")] = stream(writer, body)
    original = io.BytesIO()
    writer.write(original)
    layout = LayoutPdfBackend().extract_page(page, 1)
    text = [line.text for line in layout.lines]
    assert "A 3.6 mM" in text
    assert "Q R" in text
    assert any(line.replace(" ", "") == "Q=R" for line in text)
    corrections = [
        w for w in layout.warnings if w["code"] == "NATIVE_GLYPH_MAPPING_CORRECTED"
    ]
    assert corrections and all("3.6" not in w["after"] for w in corrections)
    after = io.BytesIO()
    writer.write(after)
    assert original.getvalue() == after.getvalue()


@pytest.mark.parametrize(
    "case", ["same-region", "different-region", "single-scale", "script-conflict"]
)
def test_colour_completion_needs_two_source_aligned_scales(case):
    Image = pytest.importorskip("PIL.Image")
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    image = Image.new(
        "RGB", (2000, 1000) if case == "single-scale" else (400, 200), "white"
    )
    ImageDraw.Draw(image).rectangle((0, 0, image.width // 4, image.height), fill="red")
    detections = []

    def engine(prepared, *, use_det, use_cls):
        if not use_det:
            return SimpleNamespace(txts=None)
        detections.append(prepared.size)
        factor = prepared.width / image.width
        box = (100, 60, 180, 80)
        if len(detections) >= 3 and case == "different-region":
            box = (250, 120, 330, 140)
        x0, y0, x1, y1 = [v * factor for v in box]
        text = "18 h" if len(detections) == 1 else "18 h-1"
        if case == "script-conflict":
            text = ["10", "10² A", "102 A"][min(len(detections), 3) - 1]
        return SimpleNamespace(
            txts=[text],
            scores=[0.99],
            boxes=[[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]],
        )

    records = read_image(engine, image)
    complete = [
        r for r in records if r.get("method") == "rapidocr-colour-completed-reading"
    ]
    assert bool(complete) == (case == "same-region")
    original = records[0]
    assert original.get("alternative", False) == (case == "same-region")
    assert len(detections) <= 3
