"""Unit tests for extracted acquisition workflow preferences, postprocessor, and import workers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.workbench.acquisition_workflow import (
    AcquisitionPostprocessor,
    acquisition_postprocess_snapshot,
    acquisition_recipe,
    acquisition_workflow_preferences,
    import_attachment_worker,
    import_papers_worker,
    read_acquisition_preset,
)
from aletheia_nexus.workbench.library import LibraryService


def _write_blank_pdf(path: Path) -> Path:
    writer = PdfWriter()
    writer.add_blank_page(width=180, height=240)
    with path.open("wb") as stream:
        writer.write(stream)
    return path


def test_workflow_preferences_and_recipe_strip_consent():
    cleaned = acquisition_workflow_preferences(
        {
            "template": "{year}-{title_zh}",
            "folder": "催化/光催化",
            "tags": ["TiO2", " TiO2 ", "光催化"],
            "collection": " 核心文献 ",
            "auto_parse": True,
            "title_translation": {
                "enabled": True,
                "consent": True,
                "options": {"max_cost": 1.5},
            },
        }
    )
    assert "consent" not in cleaned["title_translation"]
    assert cleaned["tags"] == ["TiO2", "光催化"]
    assert cleaned["collection"] == "核心文献"

    legacy = read_acquisition_preset({"public_only": True})
    assert legacy["parameters"]["public_only"] is True
    assert legacy["workflow"]["auto_parse"] is False

    recipe = acquisition_recipe(
        {"public_only": False, "browser_enabled": True}, cleaned
    )
    assert recipe["parameters"]["public_only"] is False
    assert "consent" not in recipe["workflow"]["title_translation"]


def test_postprocess_snapshot_freezes_parse_options():
    snap = acquisition_postprocess_snapshot(
        {"auto_parse": True}, {"ocr": False, "max_pages": 100}, {"max_pages": 50}
    )
    assert snap["parse_options"] == {"ocr": False, "max_pages": 50}
    off = acquisition_postprocess_snapshot({"auto_parse": False}, {"ocr": False})
    assert "parse_options" not in off
    with pytest.raises(ValueError):
        acquisition_postprocess_snapshot({"auto_parse": True}, "not-dict")


def test_import_papers_and_attachment_workers_honor_skip_and_postprocess(tmp_path):
    pdf1 = _write_blank_pdf(tmp_path / "p1.pdf")
    pdf2 = _write_blank_pdf(tmp_path / "p2.pdf")
    si = tmp_path / "si.csv"
    si.write_text("a,b\n1,2\n", encoding="utf-8")

    library = LibraryService(tmp_path / "library")
    translated_calls = []

    class FakeTranslation:
        def translate(self, ids, options, *, consent, context):
            translated_calls.append((ids, consent, context.should_skip("any")))
            return {"status": "COMPLETED", "items": ids, "calls": []}

    ctx = SimpleNamespace(library=library, translation=FakeTranslation())
    skips = [False, True, True]

    class Ctx:
        def __init__(self):
            self.records = []

        def checkpoint(self):
            pass

        def progress(self, *args, **kwargs):
            pass

        def should_skip(self, *_args):
            return skips.pop(0) if skips else False

        def record(self, *args, **kwargs):
            self.records.append((args, kwargs))

    job_ctx = Ctx()
    report = import_papers_worker(
        ctx,
        [pdf1, pdf2],
        folder="测试",
        tags=("t1",),
        translation={"enabled": True, "consent": True, "options": {}},
    )(job_ctx)
    assert report["status"] == "PARTIAL"
    assert [item["status"] for item in report["items"]] == ["REGISTERED", "SKIPPED"]
    assert translated_calls == [([report["items"][0]["paper"]["id"]], True, False)]

    paper_id = report["items"][0]["paper"]["id"]
    att_report = import_attachment_worker(ctx, paper_id, si, role="SUPPLEMENT")(Ctx())
    assert att_report["status"] == "COMPLETED"
    assert att_report["items"][0]["status"] == "REGISTERED"


def test_postprocessor_translate_missing_english_handles_cjk_and_no_consent(tmp_path):
    pdf = _write_blank_pdf(tmp_path / "zh.pdf")
    library = LibraryService(tmp_path / "library")
    paper = library.import_pdf(pdf, title="光催化二氧化碳还原")
    processor = AcquisitionPostprocessor(SimpleNamespace(library=library))
    res = processor.translate_missing_english(
        [paper["id"]], {"enabled": True, "consent": False}, SimpleNamespace()
    )
    assert res["status"] == "COMPLETED" and res["pending"] == 0
