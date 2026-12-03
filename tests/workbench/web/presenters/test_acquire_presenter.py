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
        prev = p.build_preview("10.1038/s41467-019-08805-x\nA Missing DOI Paper Title Without DOI")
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
