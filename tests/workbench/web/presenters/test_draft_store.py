"""Tests for DraftStore persistence, consent stripping, and SelectionBasket survival."""

from __future__ import annotations

from an_testkit.pdf import write_pdf
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.workbench.web.drafts import DraftStore, strip_sensitive_draft_fields
from aletheia_nexus.workbench.web.selection import SelectionBasket


def test_draft_store_strips_consents_recursively_and_tracks_revision(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    store = DraftStore(ws, lib)

    saved = store.save(
        "research_plan",
        {
            "goal": "分析热稳定性",
            "consent": True,
            "planning_consent": {"accepted": True},
            "nested": {
                "content_consent": True,
                "extra_pages_consent": True,
                "authorization_token": "tok_secret",
                "authorized_at": "2026-12-02T00:00:00Z",
                "api_key": "sk-test",
                "keep": "yes",
            },
            "document_ids": ["doc-1", "doc-missing"],
        },
        allowed_doc_ids={"doc-1"},
    )
    assert saved["revision"] == 1
    assert saved["data"]["document_ids"] == ["doc-1"]
    assert "consent" not in saved["data"]
    assert "planning_consent" not in saved["data"]
    assert saved["data"]["nested"] == {"keep": "yes"}
    assert store.is_current_revision("research_plan", 1)

    reloaded = DraftStore(ws, lib).load("research_plan", existing_doc_ids={"doc-1"})
    assert reloaded is not None
    assert reloaded["revision"] == 1
    assert reloaded["data"]["goal"] == "分析热稳定性"
    assert strip_sensitive_draft_fields({"api_key": "x", "ok": 1}) == {"ok": 1}

    store.save("research_plan", {"goal": "v2"})
    assert not store.is_current_revision("research_plan", 1)
    assert store.is_current_revision("research_plan", 2)


def test_selection_basket_persists_across_restarts(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf = tmp_path / "sample.pdf"
    write_pdf(pdf)

    with workbench_app_context(tmp_path, library_dir=lib, workspace_dir=ws) as app1:
        item = app1.lease.library.import_pdf(
            pdf,
            title="Sample Alloy Paper",
            doi="10.1000/sample.1",
        )
        app1.basket.set_ids([item["id"]], mode="replace")
        assert app1.basket.ids() == [item["id"]]

    # Simulate clearing in-memory/library selection state or restarting via a fresh DraftStore + context
    with workbench_app_context(tmp_path, library_dir=lib, workspace_dir=ws) as app2:
        app2.lease.library.set_selection([], mode="replace")
        restarted_basket = SelectionBasket(app2.lease, app2.drafts)
        assert restarted_basket.ids() == [item["id"]]
        assert restarted_basket.summary()["paper_count"] == 1
        restarted_basket.clear()

    with workbench_app_context(tmp_path, library_dir=lib, workspace_dir=ws) as app3:
        assert app3.basket.ids() == []
