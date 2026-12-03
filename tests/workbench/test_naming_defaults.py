"""Default naming prefers saved Chinese titles and falls back without model calls."""

from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from aletheia_nexus.workbench.defaults import ui_workflow_defaults
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.translation import TranslationService


def test_new_naming_default_prefers_saved_chinese_and_falls_back_without_charges(
    tmp_path,
):
    library = LibraryService(tmp_path / "library")
    source = tmp_path / "incoming-0.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Fixture title 0"})
    with source.open("wb") as handle:
        writer.write(handle)
    paper = library.import_pdf(source, title="Fixture title 0")

    def forbidden(_):
        pytest.fail("Focused edit/cache tests must never send HTTP")

    service = TranslationService(
        library, tmp_path / "workspace", transport=httpx.MockTransport(forbidden)
    )
    library.update_metadata(paper["id"], year=2026, journal="Fixture journal")
    template = ui_workflow_defaults()["template"]
    before = Path(paper["pdf_path"]).read_bytes()
    fallback = library.preview_rename([paper["id"]], template)
    assert (
        fallback["items"][0]["new_name"] == "2026-Fixture journal-Fixture title 0.pdf"
    )
    service.edit(paper["id"], "人工中文标题", confirmed=True)
    chinese = library.preview_rename([paper["id"]], template)
    assert chinese["items"][0]["new_name"] == "2026-Fixture journal-人工中文标题.pdf"
    assert Path(paper["pdf_path"]).read_bytes() == before
