"""Layer 1 unit tests for AcquirePresenter: preview, disambiguation, placement, SI, and presets."""

from __future__ import annotations

import pytest

from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
    AcquirePresenter,
    is_large_normalization_input,
)


def test_large_input_detection_and_preview_guards(tmp_path):
    assert is_large_normalization_input("short\nlist") is False
    assert is_large_normalization_input("10.1000/a\n" * 40) is True
    assert is_large_normalization_input("a" * 6005) is True

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    ctx = create_context(lib, ws)
    try:
        p = AcquirePresenter(ctx.lease())
        prev = p.build_preview(
            "10.1038/s41467-019-08805-x\nA Missing DOI Paper Title Without DOI"
        )
        assert len(prev["rows"]) == 2
        doi_row = next(r for r in prev["rows"] if r["doi"])
        title_row = next(r for r in prev["rows"] if not r["doi"])
        assert doi_row["needs_title_resolution"] is False
        assert title_row["needs_title_resolution"] is True

        # Dirty input blocks submit
        with pytest.raises(ValueError, match="解析预览"):
            p.submit_paper_acquisition(
                prev["rows"],
                prev["request_map"],
                parameters=p.default_parameters(),
                workflow=p.default_workflow(),
                preview_dirty=True,
            )

        # Unresolved title blocks submit
        with pytest.raises(ValueError, match="未解析 DOI"):
            p.submit_paper_acquisition(
                prev["rows"],
                prev["request_map"],
                parameters=p.default_parameters(),
                workflow=p.default_workflow(),
                preview_dirty=False,
            )

        # Placement update & consent stripping on preset load
        updated = p.apply_placement(
            prev["rows"],
            [doi_row["id"]],
            folder_action="set",
            folder="Catalysis/HEA",
            tag_action="replace",
            tags="HEA, DFT",
        )
        edited = next(r for r in updated if r["id"] == doi_row["id"])
        assert edited["effective_folder"] == "Catalysis/HEA"
        assert edited["folder_status"] == "下载时新建"
        assert edited["tags"] == "HEA, DFT"

        ctx.settings.save_preset(
            "acquisition",
            "safe_test",
            {
                "parameters": {"include_si": True},
                "workflow": {"title_translation": {"enabled": True, "consent": True}},
            },
        )
        loaded = p.load_preset_for_ui("safe_test")
        assert loaded["workflow"]["title_translation"]["consent"] is False
    finally:
        ctx.jobs.close(wait=True)


def test_standalone_si_validation(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    ctx = create_context(lib, ws)
    try:
        p = AcquirePresenter(ctx.lease())
        with pytest.raises(ValueError, match="DOI"):
            p.submit_standalone_si("Title Without DOI Only")
        with pytest.raises(ValueError, match="1 到 100"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", max_files=200)
        with pytest.raises(ValueError, match="2048 MiB"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", max_size_mib=4096)
    finally:
        ctx.jobs.close(wait=True)


def _wait_job(jobs, job_id: str, timeout: float = 5.0) -> dict:
    import time

    from aletheia_nexus.workbench.jobs import TERMINAL

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = jobs.get(job_id)
        if snap.get("status") in TERMINAL:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


def test_submit_refresh_acquisition_and_refresh_flag(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    ctx = create_context(lib, ws)
    seen_refresh = []

    def fake_run(
        requests,
        options=None,
        context=None,
        checkpoint_path=None,
        *,
        on_item=None,
        refresh=False,
    ):
        seen_refresh.append(refresh)
        return {"status": "COMPLETED", "items": []}

    monkeypatch.setattr(ctx.acquisition, "run", fake_run)
    try:
        p = AcquirePresenter(ctx.lease())
        prev = p.build_preview("10.1038/s41467-019-08805-x")
        wf = p.default_workflow()
        wf["auto_parse"] = True
        wf["title_translation"]["enabled"] = True
        wf["title_translation"]["consent"] = True

        job = p.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            parameters=p.default_parameters(),
            workflow=wf,
            preview_dirty=False,
            refresh=True,
        )
        stored = _wait_job(ctx.jobs, job["id"])
        assert stored["parameters"]["refresh"] is True
        assert "parse_options" in stored["parameters"]["workflow"]
        assert seen_refresh[-1] is True

        refreshed = p.submit_refresh_acquisition(job["id"])
        refreshed_stored = _wait_job(ctx.jobs, refreshed["id"])
        assert refreshed_stored["parameters"]["refresh"] is True
        assert refreshed_stored["parameters"]["source_job_id"] == job["id"]
        assert (
            refreshed_stored["parameters"]["workflow"]["title_translation"].get(
                "consent", False
            )
            is False
        )
        assert seen_refresh[-1] is True
    finally:
        ctx.jobs.close(wait=True)


def test_submit_paper_acquisition_forwards_explicit_consent_without_persisting(
    tmp_path, monkeypatch
):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    ctx = create_context(lib, ws)
    observed_translation = []

    from pypdf import PdfWriter

    pdf_path = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with pdf_path.open("wb") as fh:
        writer.write(fh)
    imported = ctx.library.import_pdf(pdf_path, title="Nickel Alloy Catalyst")

    def fake_run(
        requests,
        options=None,
        context=None,
        checkpoint_path=None,
        *,
        on_item=None,
        refresh=False,
    ):
        current_pdf = ctx.library.scan()["items"][0]["pdf_path"]
        row = {
            "id": "item_1",
            "status": "VERIFIED",
            "pdf": current_pdf,
            "request": requests[0],
        }
        if on_item is not None:
            row = on_item(row)
        return {"status": "COMPLETED", "items": [row]}

    def fake_create_budget(options, *, context=None):
        from types import SimpleNamespace

        return SimpleNamespace(calls=[]), ws / "budget.json"

    def fake_translate(ids, options, *, consent=False, context=None, budget=None):
        observed_translation.append((list(ids), bool(consent)))
        if not consent:
            return {"status": "FAILED", "code": "consent_required", "calls": []}
        return {"status": "COMPLETED", "items": ids, "calls": []}

    monkeypatch.setattr(ctx.acquisition, "run", fake_run)
    monkeypatch.setattr(ctx.translation, "create_budget", fake_create_budget)
    monkeypatch.setattr(ctx.translation, "translate", fake_translate)
    try:
        p = AcquirePresenter(ctx.lease())
        prev = p.build_preview("10.1038/s41467-019-08805-x")
        wf = p.default_workflow()
        wf["auto_parse"] = False
        wf["title_translation"]["enabled"] = True
        wf["title_translation"]["consent"] = True

        job = p.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            parameters=p.default_parameters(),
            workflow=wf,
            preview_dirty=False,
        )
        stored = _wait_job(ctx.jobs, job["id"])
        assert stored["status"] == "COMPLETED"
        assert observed_translation == [([imported["id"]], True)]
        assert "consent" not in stored["parameters"]["workflow"]["title_translation"]

        # Refresh job must NOT inherit prior one-shot paid consent
        refreshed = p.submit_refresh_acquisition(job["id"])
        refreshed_stored = _wait_job(ctx.jobs, refreshed["id"])
        assert observed_translation[-1] == ([imported["id"]], False)
        assert refreshed_stored["status"] == "PARTIAL"
    finally:
        ctx.jobs.close(wait=True)
