"""Layer 1 tests for organization concurrency, protected translation scope, and rename drift."""

from __future__ import annotations

import pytest
from pypdf import PdfWriter

from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.web.presenters.organization_presenter import (
    OrganizationPresenter,
)
from aletheia_nexus.workbench.web.presenters.rename_presenter import RenamePresenter
from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
    title_translation_scope,
)


def _make_pdf(path, *, w=200):
    writer = PdfWriter()
    writer.add_blank_page(width=w, height=200)
    with path.open("wb") as handle:
        writer.write(handle)


def test_organization_translation_and_rename_presenters(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf1 = tmp_path / "p1.pdf"
    pdf2 = tmp_path / "p2.pdf"
    _make_pdf(pdf1, w=200)
    _make_pdf(pdf2, w=210)

    ctx = create_context(lib, ws)
    try:
        it1 = ctx.library.import_pdf(
            pdf1, title="Catalyst Study One", doi="10.1000/c1", tags=["HEA"]
        )
        it2 = ctx.library.import_pdf(
            pdf2, title="Catalyst Study Two", doi="10.1000/c2", tags=["DFT"]
        )

        # 1. Organization optimistic lock & filter collection protection
        org = OrganizationPresenter(ctx.lease())
        org.save_collection("核心组", [it1["id"]])
        with pytest.raises(ValueError, match="其他操作修改"):
            org.save_collection("核心组", [it1["id"], it2["id"]], baseline=[])
        with pytest.raises(ValueError, match="确认"):
            org.save_collection(
                "核心组",
                [it1["id"], it2["id"]],
                baseline=[it1["id"]],
                confirm_changes=False,
            )
        res_col = org.save_collection(
            "核心组", [it1["id"], it2["id"]], baseline=[it1["id"]], confirm_changes=True
        )
        assert res_col["added"] == [it2["id"]]

        org.save_filter("核心筛选", {"collection": "核心组"})
        with pytest.raises(ValueError):
            org.delete_named("collections", "核心组")

        # 2. Protected translation scope & offline manual edit
        tp = TranslationPresenter(ctx.lease())
        tp.save_single_manual(it1["id"], "人工确认译名一", confirmed=True)
        rows = ctx.library.scan()["items"]
        scope = title_translation_scope(rows, mode="missing")
        assert it1["id"] in scope["protected_ids"]
        assert it2["id"] in scope["eligible_ids"]

        with pytest.raises(ValueError, match="明确勾选授权"):
            tp.submit_batch([it1["id"], it2["id"]], mode="missing", consent=False)

        # 3. Rename form-drift guard
        rp = RenamePresenter(ctx.lease())
        sig1 = rp.form_signature([it1["id"]], "{title_original}")
        bundle = rp.build_preview([it1["id"]], "{title_original}")
        assert bundle["signature"] == sig1
        sig_changed = rp.form_signature([it1["id"]], "{year}-{title_original}")
        with pytest.raises(ValueError, match="重新点击"):
            rp.execute_rename_job(bundle, current_signature=sig_changed)
    finally:
        ctx.jobs.close(wait=True)
