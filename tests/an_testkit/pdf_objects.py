"""Low-level PDF object and synthetic font-page constructors for content tests."""

from __future__ import annotations

from types import SimpleNamespace

from fontTools.encodings.StandardEncoding import StandardEncoding
from fontTools.misc import eexec
from fontTools.misc.psCharStrings import T1CharString
from fontTools.t1Lib import T1Font, findEncryptedChunks
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)


def dictionary(**values):
    return DictionaryObject(
        {NameObject("/" + key): value for key, value in values.items()}
    )


def array(*values):
    return ArrayObject([NumberObject(value) for value in values])


def stream(writer, data, **values):
    obj = DecodedStreamObject()
    obj.update(dictionary(**values))
    obj.set_data(data)
    return writer._add_object(obj)


def regular_font():
    return dictionary(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/Helvetica"),
    )


def glyph(text, x, y, size, width=3, height=None, origin=None):
    return SimpleNamespace(
        x0=x,
        x1=x + width,
        y0=y,
        y1=y + (height if height is not None else size),
        size=size,
        matrix=(1, 0, 0, 1, x, y),
        an_text_origin=(x, y if origin is None else origin),
        get_text=lambda: text,
    )


def polygon(points):
    return [
        ("moveTo", (points[0],)),
        *[("lineTo", (p,)) for p in points[1:]],
        ("closePath", ()),
    ]


CAPITAL = polygon(
    [
        (0, 0),
        (0, 600),
        (100, 600),
        (300, 100),
        (500, 600),
        (600, 600),
        (600, 0),
        (520, 0),
        (520, 450),
        (330, 0),
        (270, 0),
        (80, 450),
        (80, 0),
    ]
)

MU = [
    ("moveTo", ((70, -220),)),
    ("lineTo", ((70, 500),)),
    ("lineTo", ((150, 500),)),
    ("lineTo", ((150, 100),)),
    ("curveTo", ((150, 50), (210, 10), (260, 10))),
    ("curveTo", ((320, 10), (400, 50), (400, 100))),
    ("lineTo", ((400, 500),)),
    ("lineTo", ((480, 500),)),
    ("lineTo", ((480, 0),)),
    ("lineTo", ((400, 0),)),
    ("lineTo", ((400, 20),)),
    ("curveTo", ((350, -40), (200, -40), (150, 0))),
    ("lineTo", ((150, -220),)),
    ("curveTo", ((130, -240), (90, -240), (70, -220))),
    ("closePath", ()),
]


def program(ops):
    result = [0, 650, "hsbw"]
    x = y = 0
    for op, points in ops:
        for nx, ny in points:
            result.extend([nx - x, ny - y])
            x, y = nx, ny
        result.append(
            {
                "moveTo": "rmoveto",
                "lineTo": "rlineto",
                "curveTo": "rrcurveto",
                "closePath": "closepath",
            }[op]
        )
    return [*result, "endchar"]


def symbol_page(
    *, mapped=False, broken=False, embedded_zero=False, omit_subrs=False, m_program=None
):
    # Self-authored Type 1 font. The glyph name deliberately differs from T0.
    font = object.__new__(T1Font)
    font.encoding = "ascii"
    font.font = {
        "FontName": "ANCustomSymbols",
        "FontType": 1,
        "PaintType": 0,
        "FontMatrix": [0.001, 0, 0, 0.001, 0, 0],
        "FontBBox": [0, 0, 800, 800],
        "Encoding": list(StandardEncoding),
        "Private": {
            "RD": ("string", "currentfile", "exch", "readstring", "pop"),
            "ND": ("noaccess", "def"),
            "NP": ("noaccess", "put"),
            "BlueValues": [],
            "lenIV": 4,
            "Subrs": [],
        },
        "CharStrings": {
            ".notdef": T1CharString(program=[0, 600, "hsbw", "endchar"]),
            "C42": T1CharString(
                program=[
                    0,
                    600,
                    "hsbw",
                    50,
                    230,
                    "rmoveto",
                    500,
                    0,
                    "rlineto",
                    0,
                    40,
                    "rlineto",
                    -500,
                    0,
                    "rlineto",
                    "closepath",
                    "endchar",
                ]
            ),
        },
    }
    if embedded_zero:
        font.font["Encoding"][0] = "C42"
    if m_program is not None:
        font.font["CharStrings"]["m"] = T1CharString(program=m_program)
    program_stream = DecodedStreamObject()
    program_stream.set_data(b"damaged" if broken else font.getData())
    if omit_subrs and not broken:
        # The Type 1 writer only closes Private correctly when Subrs exists.
        # Remove the empty definition from the encrypted fixture after writing.
        chunks = []
        for encrypted, chunk in findEncryptedChunks(program_stream.get_data()):
            if encrypted:
                plain, _ = eexec.decrypt(chunk, 55665)
                assert b"/Subrs 0 array\ndef\n" in plain
                plain = plain.replace(b"/Subrs 0 array\ndef\n", b"", 1)
                chunk, _ = eexec.encrypt(plain, 55665)
            chunks.append(chunk)
        program_stream.set_data(b"".join(chunks))
    if embedded_zero and not broken:
        program_stream[NameObject("/Length1")] = NumberObject(
            program_stream.get_data().index(b"currentfile eexec ")
            + len(b"currentfile eexec ")
        )
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    definition = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/ANCustomSymbols"),
            NameObject("/FirstChar"): NumberObject(64),
            NameObject("/LastChar"): NumberObject(64),
            NameObject("/Widths"): ArrayObject([NumberObject(600)]),
            NameObject("/Encoding"): DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Encoding"),
                    NameObject("/Differences"): ArrayObject(
                        [NumberObject(64), NameObject("/C42")]
                    ),
                }
            ),
            NameObject("/FontDescriptor"): DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/FontDescriptor"),
                    NameObject("/FontName"): NameObject("/ANCustomSymbols"),
                    NameObject("/Flags"): NumberObject(4),
                    NameObject("/FontBBox"): ArrayObject(
                        [NumberObject(x) for x in [0, 0, 800, 800]]
                    ),
                    NameObject("/Ascent"): NumberObject(800),
                    NameObject("/Descent"): NumberObject(0),
                    NameObject("/FontFile"): writer._add_object(program_stream),
                }
            ),
        }
    )
    if embedded_zero:
        del definition[NameObject("/Encoding")]
        definition[NameObject("/FirstChar")] = NumberObject(0)
        definition[NameObject("/LastChar")] = NumberObject(0)
    if mapped:
        cmap = DecodedStreamObject()
        code = b"00" if embedded_zero else b"40"
        cmap.set_data(
            b"begincmap 1 begincodespacerange <00> <ff> endcodespacerange "
            b"1 beginbfchar <" + code + b"> <0040> endbfchar endcmap"
        )
        definition[NameObject("/ToUnicode")] = writer._add_object(cmap)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): definition})}
    )
    content_stream = DecodedStreamObject()
    content_stream.set_data(
        b"BT /F1 12 Tf 50 700 Td <00> Tj ET"
        if embedded_zero
        else b"BT /F1 12 Tf 50 700 Td (@) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(content_stream)
    if m_program is not None:
        definition[NameObject("/Encoding")] = NameObject("/WinAnsiEncoding")
        definition[NameObject("/FirstChar")] = NumberObject(109)
        definition[NameObject("/LastChar")] = NumberObject(109)
        cmap = DecodedStreamObject()
        cmap.set_data(b"begincmap 1 beginbfchar <6d> <006d> endbfchar endcmap")
        definition[NameObject("/ToUnicode")] = writer._add_object(cmap)
        page["/Resources"]["/Font"][NameObject("/FR")] = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        content_stream.set_data(
            b"BT /FR 12 Tf 50 700 Td (0.4) Tj /F1 12 Tf (m) Tj /FR 12 Tf ( solution; 3.7 ) Tj /F1 12 Tf (m) Tj /FR 12 Tf (m particles; ) Tj /F1 12 Tf (m) Tj /FR 12 Tf ( prose; 5 mm) Tj ET"
        )
    return page


def segmented_page(
    scale=1, *, closed=True, caption="Table 1. Wrapped instrument readings"
):
    writer = PdfWriter()
    page = writer.add_blank_page(600 * scale, 800 * scale)
    page[NameObject("/Resources")] = dictionary(Font=dictionary(F=regular_font()))
    commands = [f"{scale} 0 0 {scale} 0 0 cm".encode()]
    stroke = 1.4
    xs, ys = [50, 350, 382, 414], [540, 580, 625, 660, 700]
    for y in ys:
        for left, right in zip(xs, xs[1:]):
            if y == 660 and left == 50:
                continue  # First header spans both physical header rows.
            commands.append(
                f"{left + stroke} {y} {right - left - stroke} {stroke} re f".encode()
            )
    for x in xs:
        if x == 414 and not closed:
            continue
        for low, high in zip(ys, ys[1:]):
            if x == 382 and low == 660:
                continue  # Shared measurement header.
            commands.append(
                f"{x} {low + stroke} {stroke} {high - low - stroke - 0.1} re f".encode()
            )
    for text, x, y, size in [
        (caption, 50, 735, 12),
        ("Object", 60, 670, 12),
        ("Readings", 355, 680, 10),
        ("X", 358, 640, 10),
        ("Y", 390, 640, 10),
        ("Alpha item", 60, 606, 12),
        ("12.", 358, 606, 12),
        ("34.", 390, 606, 12),
        ("3", 358, 589, 12),
        ("5", 390, 589, 12),
        ("Beta item", 60, 563, 12),
        ("67.", 358, 563, 12),
        ("89.", 390, 563, 12),
        ("8", 358, 546, 12),
        ("1", 390, 546, 12),
        ("Only source layout is asserted.", 50, 515, 10),
    ]:
        commands.append(f"BT /F {size} Tf {x} {y} Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = stream(writer, b"\n".join(commands))
    return writer, page
