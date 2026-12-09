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


def test_reacquire_supplements_for_papers_runs_real_task_manager_and_preserves_main(
    tmp_path, monkeypatch
):
    import hashlib
    import io
    import json
    import struct
    import zlib

    from an_testkit.library import make_verified_paper
    from an_testkit.pdf import pdf_bytes
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.components.stage_progress import (
        compute_task_stages,
    )

    def _rar5_vint(value: int) -> bytes:
        out = bytearray()
        while True:
            c = value & 0x7F
            value >>= 7
            if value:
                out.append(c | 0x80)
            else:
                out.append(c)
                return bytes(out)

    def _rar5_block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = _rar5_vint(head_type) + _rar5_vint(flags) + payload
        crc_region = _rar5_vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    rar5 = b"Rar!\x1a\x07\x01\x00" + _rar5_block(1, 0, b"\x00") + _rar5_block(5, 0)
    enc_buf = io.BytesIO()
    enc_w = PdfWriter()
    enc_w.add_blank_page(width=100, height=100)
    enc_w.encrypt("pw")
    enc_w.write(enc_buf)
    valid_si_pdf = pdf_bytes(title="Valid SI")

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        p1 = make_verified_paper(
            ctx.library,
            doi="10.1000/reacq-one",
            title="Catalyst Paper One",
            folder="催化",
        )
        # Second verified paper missing DOI (local imported PDF without DOI)
        no_doi_src = tmp_path / "no-doi.pdf"
        _write_blank_pdf(no_doi_src)
        p2 = ctx.library.import_pdf(no_doi_src, title="No DOI Paper", folder="催化")

        p1_pdf = Path(p1["pdf_path"])
        p1_sidecar = Path(p1["sidecar_path"])
        before_p1 = (sha256_file(p1_pdf), p1_sidecar.read_bytes())

        observed_profiles = []
        orig_acquire = sup_mod.acquire_supplements

        def fake_page_fetch(url, **kwargs):
            return SimpleNamespace(
                text=(
                    '<meta name="citation_doi" content="10.1000/reacq-one">'
                    '<a href="/si.pdf">Supplementary Information</a>'
                    '<a href="/archive.rar">Supplementary File</a>'
                    '<a href="/archive-dup.rar">Supplementary File Mirror</a>'
                    '<a href="/enc.pdf">Supplementary Information Encrypted PDF</a>'
                    '<a href="/review.pdf">Peer Review File</a>'
                ),
                final_url="https://www.nature.com/articles/reacq-one",
                body_truncated=False,
                redirects=(),
            )

        bodies = {
            "/si.pdf": valid_si_pdf,
            "/archive.rar": rar5,
            "/archive-dup.rar": rar5,
            "/enc.pdf": enc_buf.getvalue(),
        }

        def fake_file_fetch(url, output_dir, **kwargs):
            key = "/" + url.rsplit("/", 1)[1]
            part = Path(output_dir) / "dl.part"
            part.write_bytes(bodies[key])
            return SimpleNamespace(
                local_path=part,
                sha256=hashlib.sha256(bodies[key]).hexdigest(),
                final_url=url,
            )

        def wrapped_acquire(main_pdf, **kw):
            bs = kw.get("browser_session")
            if bs is not None:
                observed_profiles.append(bs.config.profile_name)
            kw.pop("browser_session", None)
            return orig_acquire(
                main_pdf,
                **kw,
                page_urls=["https://www.nature.com/articles/reacq-one"],
                page_fetch=fake_page_fetch,
                file_fetch=fake_file_fetch,
            )

        monkeypatch.setattr(sup_mod, "acquire_supplements", wrapped_acquire)

        job = ctx.jobs.submit(
            "si_acquisition",
            "为已入库论文补抓 SI",
            [p1["id"], p2["id"]],
            lambda job_ctx: reacquire_supplements_for_papers(
                ctx,
                [p1["id"], p2["id"], p1["id"]],
                browser_profile="si-profile",
                context=job_ctx,
            ),
            parameters={"paper_ids": [p1["id"], p2["id"]]},
        )
        done = wait_job(ctx.jobs, job["id"], timeout=10.0)
        assert done["status"] == "PARTIAL"
        result = done["result"]
        assert result["status"] == "PARTIAL"
        assert result["total"] == 2
        assert result["main_status_unchanged"] is True
        assert observed_profiles == ["si-profile"]

        r1, r2 = result["items"]
        assert r1["paper_id"] == p1["id"] and r1["status"] == "COMPLETED"
        assert r2["paper_id"] == p2["id"] and r2["status"] == "SKIPPED" and r2["reason"] == "missing_doi"

        si_dir = p1_pdf.parent / "SI"
        assert si_dir.is_dir()
        assert {Path(item["path"]).parent for item in r1["items"]} == {si_dir}
        assert any(item.get("integrity_depth") == "header_verified_only" for item in r1["items"])
        assert any(item.get("unparseable_reason") == "encrypted_or_empty_pdf" for item in r1["items"])
        inv_path = Path(r1["inventory_path"])
        assert inv_path == si_dir / "json" / f"{p1_pdf.stem}.si-inventory.json"
        inv_payload = json.loads(inv_path.read_text("utf-8"))
        assert inv_payload["schema"] == "aletheia-nexus/supplement-inventory/v1"

        # Main PDF & sidecar hashes remain untouched; library attachments updated cleanly.
        assert (sha256_file(p1_pdf), p1_sidecar.read_bytes()) == before_p1
        validate_parser_input(p1_pdf)
        stages = {s["name"]: s for s in compute_task_stages(done)}
        assert stages["正文"]["pct"] == 0 and stages["正文"]["state"] == "未请求"
        assert stages["SI"]["tone"] == "warn"
        assert stages["翻译命名"]["pct"] == 0 and stages["解析"]["pct"] == 0
