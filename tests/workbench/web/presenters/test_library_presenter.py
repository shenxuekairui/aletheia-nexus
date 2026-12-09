"""Pure unit tests for LibraryPresenter query parsing, grouping, and table rows."""

from __future__ import annotations

import pytest

from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.web.presenters.library_presenter import (
    LibraryPresenter,
    marked_library_ids,
)


def test_query_param_roundtrip():
    params = LibraryPresenter.parse_query_params(
        {
            "q": "entropy",
            "folder": "alloys/hea",
            "tag": "DFT,XRD",
            "tag_mode": "or",
            "collection": "核心",
            "parsed": "PARSED",
            "untranslated": "1",
            "view": "默认视图",
            "source_view": "1",
        }
    )
    assert params["query"] == "entropy"
    assert params["folder"] == "alloys/hea"
    assert params["tags"] == ["DFT", "XRD"]
    assert params["tag_mode"] == "OR"
    assert params["collection"] == "核心"
    assert params["parsed"] == "PARSED"
    assert params["untranslated"] is True
    assert params["view"] == "默认视图"
    assert params["source_view"] is True

    qs = LibraryPresenter.serialize_query_params(
        params, view=params["view"], source_view=params["source_view"]
    )
    assert "q=entropy" in qs
    assert "tag=DFT" in qs and "tag=XRD" in qs
    assert "tag_mode=OR" in qs
    assert "source_view=1" in qs


def test_marked_library_ids_rejects_client_spoofed_ids():
    visible = [{"id": "d1", "member_ids": ["d1", "d2"]}]
    assert marked_library_ids([{"id": "d1"}], visible) == ["d1", "d2"]
    with pytest.raises(ValueError):
        marked_library_ids([], visible)
    with pytest.raises(ValueError):
        marked_library_ids([{"id": "forged-id"}], visible)


def test_library_presenter_query_and_six_dim_badges(tmp_path):
    from pypdf import PdfWriter

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    p1 = tmp_path / "a.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with p1.open("wb") as handle:
        writer.write(handle)

    ctx = create_context(lib, ws)
    try:
        item = ctx.library.import_pdf(
            p1,
            title="High Entropy Catalyst",
            doi="10.1000/hea.1",
            tags=["HEA", "DFT"],
        )
        ctx.library.update_metadata(item["id"], year=2025, journal="Nat. Catal.")
        ctx.library.save_collection("催化", [item["id"]])

        presenter = LibraryPresenter(ctx.lease())
        res = presenter.query({"query": "", "folder": None, "tags": []})
        assert res["counts"]["matched_papers"] == 1
        row = res["grid_rows"][0]
        assert row["source_badge"]["text"] == "正文 · 本地声明身份"
        assert row["si_badge"]["text"] == "SI · 暂无"
        assert row["parse_badge"]["text"] == "解析 · 未解析"
        assert row["source_badge"]["tone"] == "neutral"
        assert res["tree"]["collections"] == [{"name": "催化", "count": 1}]

        from aletheia_nexus.workbench.web.presenters.library_presenter import (
            library_table_row,
        )

        verified_row = library_table_row(
            {
                **item,
                "integrity": "verified",
                "identity_basis": "acquisition_verified",
                "parse_status": "PARSED",
                "si_count": 2,
            },
            "Verified Alloy",
        )
        assert verified_row["source_badge"]["tone"] == "source"
        assert verified_row["si_badge"]["tone"] == "supplement"
        assert verified_row["parse_badge"]["tone"] == "parse"
        assert (
            len(
                {
                    verified_row["source_badge"]["tone"],
                    verified_row["si_badge"]["tone"],
                    verified_row["parse_badge"]["tone"],
                }
            )
            == 3
        )
    finally:
        ctx.jobs.close(wait=True)


def test_selection_column_locked_and_view_title_modes():
    from aletheia_nexus.workbench.web.components.ag_table import (
        SELECTION_COLUMN,
        metadata_column_state,
    )
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        COLUMNS,
        build_library_columns,
        view_title,
    )

    cols = build_library_columns(["title_original", "title_zh", "tags"])
    controls = [c for c in cols if c.get("checkboxSelection")]
    assert len(controls) == 1
    assert controls[0]["colId"] == SELECTION_COLUMN
    assert controls[0]["headerName"] == ""
    assert controls[0]["lockVisible"] is True
    assert controls[0]["headerCheckboxSelectionCurrentPageOnly"] is True

    saved = [
        {"colId": SELECTION_COLUMN, "hide": True},
        {"colId": "title_original", "width": 321},
    ]
    assert metadata_column_state(saved, set(COLUMNS)) == [
        {"colId": "title_original", "width": 321}
    ]

    row = {"title_original": "Orig", "title_zh": "中文", "custom_name": "短名"}
    assert view_title(row, {"title_mode": "bilingual"}) == "中文\nOrig"
    assert view_title(row, {"title_mode": "custom"}) == "短名"
    assert view_title(row, {"title_mode": "zh"}) == "中文"
    assert view_title(row, {"title_mode": "original"}) == "Orig"
