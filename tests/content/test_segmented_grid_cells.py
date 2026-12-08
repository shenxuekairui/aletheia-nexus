"""Self-authored painted borders; source fragments are not numerical guesses."""

from collections import Counter

import pytest
from an_testkit.pdf_objects import segmented_page

from aletheia_nexus.content.backends import LayoutPdfBackend
from aletheia_nexus.content.closed_table_cells import prepare_closed_table_cells
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.content.service import parse_document


@pytest.mark.parametrize("scale", [0.75, 1.25])
def test_segmented_grid_keeps_wrapped_readings_in_their_physical_cells(tmp_path, scale):
    writer, page = segmented_page(scale)
    native = LayoutPdfBackend().extract_page(page, 1)
    prepared = prepare_closed_table_cells(native)
    assert prepared is not native
    assert Counter(
        c for line in native.lines for c in line.text if not c.isspace()
    ) == Counter(c for line in prepared.lines for c in line.text if not c.isspace())
    pdf = tmp_path / "segmented.pdf"
    writer.write(pdf)
    registered = register_local_pdf(
        pdf, output_dir=tmp_path / "library", title="Wrapped readings fixture"
    )
    doc = parse_document(registered).document
    assert not doc["errors"]
    table = doc["tables"][0]
    cells = {c["text"]: c for c in table["cells"]}
    assert (table["row_count"], table["column_count"]) == (4, 3)
    assert cells["Object"]["row_span"] == 2
    assert cells["Readings"]["column_span"] == 2
    for texts, position in [
        (("12.", "3"), (3, 2)),
        (("34.", "5"), (3, 3)),
        (("67.", "8"), (4, 2)),
        (("89.", "1"), (4, 3)),
    ]:
        for text in texts:
            assert (cells[text]["row"], cells[text]["column"]) == position
    assert len({(c["row"], c["column"]) for c in table["cells"]}) == 10
    assert all(c["span_evidence"] == "painted-pdf-grid" for c in table["cells"])
    assert not any("12.3" in b["text"] for b in doc["blocks"])
    assert not any("Only source" in c["text"] for c in table["cells"])


def test_open_side_is_not_completed_into_a_closed_grid():
    _, page = segmented_page(closed=False)
    native = LayoutPdfBackend().extract_page(page, 1)
    assert prepare_closed_table_cells(native) is native
