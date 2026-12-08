"""Tests for DraftStore persistence, consent stripping, and SelectionBasket survival."""

from __future__ import annotations

from aletheia_nexus.ui_cli import create_context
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
    from pypdf import PdfWriter

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with pdf.open("wb") as handle:
        writer.write(handle)

    ctx1 = create_context(lib, ws)
    try:
        item = ctx1.library.import_pdf(
            pdf,
            title="Sample Alloy Paper",
            doi="10.1000/sample.1",
        )
        basket1 = SelectionBasket(ctx1.lease(), DraftStore(ws, ctx1.library.root))
        basket1.set_ids([item["id"]], mode="replace")
        assert basket1.ids() == [item["id"]]
    finally:
        ctx1.jobs.close(wait=True)

    # Simulate clearing in-memory/library selection state or restarting via a fresh DraftStore + context
    ctx2 = create_context(lib, ws)
    try:
        ctx2.library.set_selection([], mode="replace")
        basket2 = SelectionBasket(ctx2.lease(), DraftStore(ws, ctx2.library.root))
        assert basket2.ids() == [item["id"]]
        assert basket2.summary()["paper_count"] == 1

        basket2.clear()
    finally:
        ctx2.jobs.close(wait=True)

    ctx3 = create_context(lib, ws)
    try:
        basket3 = SelectionBasket(ctx3.lease(), DraftStore(ws, ctx3.library.root))
        assert basket3.ids() == []
    finally:
        ctx3.jobs.close(wait=True)
