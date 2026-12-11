"""Layer 2 tests for interaction console, immutable revision dialog, and catalog disambiguation."""

from __future__ import annotations

from pathlib import Path

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.workbench.web.components.catalog_source_picker import (
    group_rows_by_source,
)
from aletheia_nexus.workbench.web.components.interaction_console import (
    interaction_console_state,
)
from aletheia_nexus.workbench.web.components.revision_dialog import (
    prepare_revision_submission,
)


def test_interaction_console_state_and_paper_boundary_disables_skip():
    assert interaction_console_state({"id": "j1", "status": "RUNNING"}) is None

    captcha = interaction_console_state(
        {
            "id": "j2",
            "status": "INTERACTION_REQUIRED",
            "stage": "下载正文",
            "interaction": {
                "site": "pubs.acs.org",
                "doi": "10.1021/jacs.4c01234",
                "kind": "CAPTCHA",
                "browser_session": "ACS 会话",
                "auto_resume": True,
            },
        }
    )
    assert captcha is not None
    assert captcha["continue_label"] == "立即重新检查"
    assert captcha["skip_enabled"] is True
    assert captcha["auto_resume"] is True

    boundary = interaction_console_state(
        {
            "id": "j3",
            "status": "INTERACTION_REQUIRED",
            "interaction": {"stage": "paper_boundary", "doi": "10.1000/b"},
        }
    )
    assert boundary is not None
    assert boundary["continue_label"] == "继续后续论文"
    assert boundary["skip_enabled"] is False


def test_prepare_revision_submission_not_reported_clearing_and_confirm_gating(tmp_path):
    rec = {
        "id": "rec-1",
        "fields": {
            "temperature": {
                "status": "reported",
                "value": 600,
                "raw_value": "600 C",
                "unit": "C",
                "nature": "reported",
                "context": "calcined",
                "citations": [],
            }
        },
    }
    target, repl, safe_confirm = prepare_revision_submission(
        "record",
        "rec-1",
        rec,
        field_name="temperature",
        field_type="number",
        field_values={
            "status": "not_reported",
            "value": 600,
            "raw_value": "600 C",
            "unit": "C",
            "nature": "reported",
            "context": "not reported in main",
        },
        reason="Correction after checking SI",
        author="Researcher",
        authority="human",
        confirm=True,
    )
    assert target == {"record_id": "rec-1"}
    assert repl["fields"]["temperature"]["value"] is None
    assert repl["fields"]["temperature"]["unit"] is None
    assert safe_confirm is True

    # AI revision & issue revision must force confirm=False
    _, _, ai_confirm = prepare_revision_submission(
        "claim",
        0,
        {"statement": "claim text"},
        field_values={"statement": "edited claim"},
        reason="AI suggestion",
        author="assistant",
        authority="assistant",
        confirm=True,
    )
    assert ai_confirm is False

    _, _, issue_confirm = prepare_revision_submission(
        "issue",
        0,
        {"message": "missing page"},
        field_values={"message": "fixed note"},
        reason="issue note",
        author="Researcher",
        authority="human",
        confirm=True,
    )
    assert issue_confirm is False

    with pytest.raises(ValueError, match="修订原因"):
        prepare_revision_submission(
            "claim",
            0,
            {"statement": "x"},
            reason="  ",
            author="Researcher",
        )


def test_group_rows_by_source_groups_duplicate_sha256():
    rows = [
        {"id": "d1", "pdf_sha256": "a" * 64, "title": "Paper A (copy 1)"},
        {"id": "d2", "pdf_sha256": "a" * 64, "title": "Paper A (copy 2)"},
        {"id": "d3", "pdf_sha256": "b" * 64, "title": "Paper B"},
    ]
    groups = group_rows_by_source(rows)
    assert len(groups) == 2
    assert [r["id"] for r in groups[0]] == ["d1", "d2"]


def test_expand_catalog_source_rows_triggers_disambiguation_for_merged_row():
    from types import SimpleNamespace

    from aletheia_nexus.workbench.web.components.catalog_source_picker import (
        expand_catalog_source_rows,
    )

    records = {
        "s1": {
            "id": "s1",
            "pdf_sha256": "f" * 64,
            "folder": "催化/来源甲",
            "doi": "10.1000/merged",
            "identity_basis": "acquisition_verified",
            "attachments": [],
        },
        "s2": {
            "id": "s2",
            "pdf_sha256": "f" * 64,
            "folder": "催化/来源乙",
            "doi": "10.1000/merged",
            "identity_basis": "acquisition_verified",
            "attachments": [{"role": "SUPPLEMENT", "path": "/si/s2_si.pdf"}],
        },
    }
    ctx = SimpleNamespace(library=SimpleNamespace(get=lambda pid: records.get(pid)))

    # 1 merged catalog grid row carrying 2 member_ids MUST expand to 2 records -> ambiguous!
    merged_row = {
        "id": "s1",
        "pdf_sha256": "f" * 64,
        "member_ids": ["s1", "s2"],
        "is_catalog_group": True,
    }
    expanded = expand_catalog_source_rows(ctx, [merged_row])
    assert [r["id"] for r in expanded] == ["s1", "s2"]
    assert len(expanded[1]["attachments"]) == 1
    groups = group_rows_by_source(expanded)
    assert len(groups) == 1
    assert [r["id"] for r in groups[0]] == ["s1", "s2"]

    # A narrowed single-member row expands to 1 record -> no ambiguity
    narrowed_row = {"id": "s1", "pdf_sha256": "f" * 64, "member_ids": ["s1"]}
    narrowed_groups = group_rows_by_source(
        expand_catalog_source_rows(ctx, [narrowed_row])
    )
    assert len(narrowed_groups) == 1
    assert [r["id"] for r in narrowed_groups[0]] == ["s1"]


def test_source_reader_verifies_real_pdf_attachment(tmp_path):
    pdf = tmp_path / "doc.pdf"
    write_pdf(pdf)

    with workbench_app_context(tmp_path) as app_ctx:
        item = app_ctx.lease.library.import_pdf(
            pdf, title="Reader Test", doi="10.1000/r1"
        )
        doc = app_ctx.lease.research.pdf_document(item["id"])
        assert doc["id"] == item["id"]
        url = app_ctx.files.register(doc["pdf"])
        token = url.rsplit("/", 1)[-1]
        assert app_ctx.files.resolve(token) == Path(doc["pdf"]).resolve()
