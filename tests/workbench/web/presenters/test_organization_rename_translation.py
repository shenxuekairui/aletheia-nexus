"""Layer 1 tests for organization concurrency, protected translation scope, and rename drift."""

from __future__ import annotations

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.workbench.web.presenters.organization_presenter import (
    OrganizationPresenter,
)
from aletheia_nexus.workbench.web.presenters.rename_presenter import RenamePresenter
from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
    title_translation_scope,
)


def test_organization_translation_and_rename_presenters(tmp_path):
    pdf1 = tmp_path / "p1.pdf"
    pdf2 = tmp_path / "p2.pdf"
    write_pdf(pdf1, width=200, height=200)
    write_pdf(pdf2, width=210, height=200)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        it1 = ctx.library.import_pdf(
            pdf1, title="Catalyst Study One", doi="10.1000/c1", tags=["HEA"]
        )
        it2 = ctx.library.import_pdf(
            pdf2, title="Catalyst Study Two", doi="10.1000/c2", tags=["DFT"]
        )

        # 1. Organization optimistic lock & filter collection protection
        org = OrganizationPresenter(app_ctx.lease)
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

        # 2. Protected translation scope, offline manual edit/clear (W-09), & single-scan batch estimate (W-10)
        tp = TranslationPresenter(app_ctx.lease)
        tp.save_single_manual(it1["id"], "人工确认译名一", confirmed=True)
        rows = ctx.library.scan()["items"]
        scope = title_translation_scope(rows, mode="missing")
        assert it1["id"] in scope["protected_ids"]
        assert it2["id"] in scope["eligible_ids"]

        # Toggle confirmed False -> True persists to disk
        tp.save_single_manual(it1["id"], "人工确认译名一", confirmed=False)
        reloaded1 = ctx.library.get(it1["id"])
        assert reloaded1["title_zh"] == "人工确认译名一"
        assert reloaded1["translation"]["confirmed"] is False

        tp.save_single_manual(it1["id"], "人工确认译名一", confirmed=True)
        assert ctx.library.get(it1["id"])["translation"]["confirmed"] is True

        # Clearing Chinese title (even when confirmed=True passed by UI) persists via translation.clear
        tp.save_single_manual(it1["id"], "", confirmed=True)
        cleared = ctx.library.get(it1["id"])
        assert cleared["title_zh"] == ""
        assert cleared["translation"]["confirmed"] is False

        # Re-protect it1 and verify W-10 single-scan estimate_batch & SelectionBasket.summary()
        tp.save_single_manual(it1["id"], "人工确认译名一", confirmed=True)
        get_calls: list[str] = []
        orig_get = app_ctx.lease.library.get

        def spy_get(pid):
            get_calls.append(pid)
            return orig_get(pid)

        app_ctx.lease.library.get = spy_get
        try:
            # When all items are protected, TranslationPresenter.estimate_batch resolves
            # via single scan() with zero library.get() calls.
            est_protected = tp.estimate_batch([it1["id"]])
            assert est_protected["protected_ids"] == [it1["id"]]
            assert est_protected["eligible_ids"] == []
            assert get_calls == []

            app_ctx.basket.set_ids([it1["id"], it2["id"]], mode="replace")
            summary = app_ctx.basket.summary()
            assert summary["paper_count"] == 2
            assert summary["source_count"] == 2
            assert get_calls == []
        finally:
            app_ctx.lease.library.get = orig_get

        with pytest.raises(ValueError, match="明确勾选授权"):
            tp.submit_batch([it1["id"], it2["id"]], mode="missing", consent=False)

        # 3. Rename form-drift guard
        rp = RenamePresenter(app_ctx.lease)
        sig1 = rp.form_signature([it1["id"]], "{title_original}")
        bundle = rp.build_preview([it1["id"]], "{title_original}")
        assert bundle["signature"] == sig1
        sig_changed = rp.form_signature([it1["id"]], "{year}-{title_original}")
        with pytest.raises(ValueError, match="重新点击"):
            rp.execute_rename_job(bundle, current_signature=sig_changed)
