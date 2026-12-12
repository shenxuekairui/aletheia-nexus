"""Layer 2 tests for interaction console, immutable revision dialog, and catalog disambiguation."""

from __future__ import annotations

from pathlib import Path

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.workbench.web.components.catalog_source_picker import (
    group_rows_by_source,
)
from aletheia_nexus.workbench.web.components.interaction_console import (
    interaction_console_state,
)
from aletheia_nexus.workbench.web.components.normalization_dialog import (
    format_normalization_preview_text,
    load_last_normalization_record,
)
from aletheia_nexus.workbench.web.components.revision_dialog import (
    coerce_record_field_value,
    prepare_revision_submission,
)
from aletheia_nexus.workbench.web.presenters.acquire_presenter import AcquirePresenter
from aletheia_nexus.workbench.web.presenters.results_presenter import ResultsPresenter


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
    assert boundary["pause_enabled"] is True


def test_interaction_console_maps_real_receipt_keys_and_pause_control(tmp_path):
    real_receipt_job = {
        "id": "j-real",
        "kind": "acquisition",
        "status": "INTERACTION_REQUIRED",
        "interaction": {
            "paper": {
                "doi": "10.13822/j.cnki.hxsj.2025.0285",
                "title": "均一黄芪多糖APS-1a的制备与结构表征",
            },
            "source": "https://kns.cnki.net/kcms2/article/abstract?v=abc",
            "challenge": "CAPTCHA",
            "stage": "browser_interaction",
            "auto_monitoring": True,
            "browser_session": "AN 本地受控会话",
        },
    }
    state = interaction_console_state(real_receipt_job)
    assert state is not None
    assert state["site"] == "kns.cnki.net"
    assert state["doi"] == "10.13822/j.cnki.hxsj.2025.0285"
    assert state["title"] == "均一黄芪多糖APS-1a的制备与结构表征"
    assert state["challenge_code"] == "CAPTCHA"
    assert state["auto_resume"] is True
    assert state["monitoring_label"] == "自动监测"
    assert state["browser_session"] == "AN 本地受控会话"
    assert state["pause_enabled"] is True
    assert state["skip_enabled"] is True

    manual_job = {
        "id": "j-manual",
        "kind": "si_acquisition",
        "status": "INTERACTION_REQUIRED",
        "interaction": {
            "paper": {"title": "仅标题论文"},
            "source": "pubs.rsc.org",
            "challenge": "SSO",
            "auto_monitoring": False,
        },
    }
    manual_state = interaction_console_state(manual_job)
    assert manual_state is not None
    assert manual_state["site"] == "pubs.rsc.org"
    assert manual_state["doi"] == "仅标题论文"
    assert manual_state["challenge_code"] == "SSO"
    assert manual_state["auto_resume"] is False
    assert manual_state["monitoring_label"] == "手动触发检查"
    assert manual_state["browser_session"] == "AN 默认浏览器会话"

    # Real TaskManager integration: pause during INTERACTION_REQUIRED -> PAUSED -> resume
    import threading
    import time

    with workbench_app_context(tmp_path) as app_ctx:
        entered = threading.Event()
        release = threading.Event()

        def worker(context):
            entered.wait(timeout=5)
            context.begin_interaction(
                {
                    "paper": {"doi": "10.1000/pause-test", "title": "Pause Test"},
                    "source": "https://example.org/login",
                    "challenge": "CAPTCHA",
                    "stage": "browser_interaction",
                    "auto_monitoring": True,
                    "browser_session": "默认会话",
                }
            )
            while not release.is_set():
                decision = context.poll_interaction()
                if decision in {"continue", "skip"}:
                    break
                time.sleep(0.05)
            return {"status": "COMPLETED", "items": []}

        job = app_ctx.lease.jobs.submit(
            "acquisition", "Pause Test", [{"doi": "10.1000/pause-test"}], worker
        )
        entered.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cur = app_ctx.lease.jobs.get(job["id"])
            if cur["status"] == "INTERACTION_REQUIRED":
                break
            time.sleep(0.05)
        cur = app_ctx.lease.jobs.get(job["id"])
        assert interaction_console_state(cur)["pause_enabled"] is True

        app_ctx.lease.jobs.control(job["id"], "pause")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cur = app_ctx.lease.jobs.get(job["id"])
            if cur["status"] == "PAUSED":
                break
            time.sleep(0.05)
        assert app_ctx.lease.jobs.get(job["id"])["status"] == "PAUSED"
        assert interaction_console_state(app_ctx.lease.jobs.get(job["id"])) is None

        resumed = app_ctx.lease.jobs.control(job["id"], "resume")
        assert resumed["status"] == "INTERACTION_REQUIRED"
        assert interaction_console_state(resumed)["doi"] == "10.1000/pause-test"

        release.set()
        app_ctx.lease.jobs.control(job["id"], "continue")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if app_ctx.lease.jobs.get(job["id"])["status"] == "COMPLETED":
                break
            time.sleep(0.05)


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

    # AI revision & issue revision must force confirm=False and obey contracts.py schemas
    _, claim_repl, ai_confirm = prepare_revision_submission(
        "claim",
        0,
        {"text": "claim text", "nature": "reported", "citations": []},
        field_values={"text": "edited claim", "nature": "author_interpretation"},
        reason="AI suggestion",
        author="assistant",
        authority="assistant",
        confirm=True,
    )
    assert ai_confirm is False
    assert claim_repl == {
        "text": "edited claim",
        "nature": "author_interpretation",
        "citations": [],
    }

    with pytest.raises(ValueError, match="不允许更新字段"):
        prepare_revision_submission(
            "claim",
            0,
            {"text": "claim text", "nature": "reported", "citations": []},
            field_values={"statement": "disallowed"},
            reason="invalid key",
            author="Researcher",
        )

    _, issue_repl, issue_confirm = prepare_revision_submission(
        "issue",
        0,
        {
            "kind": "material_insufficient",
            "detail": "missing page",
            "source_id": "doc_1",
            "page": None,
        },
        field_values={"detail": "fixed note"},
        reason="issue note",
        author="Researcher",
        authority="human",
        confirm=True,
    )
    assert issue_confirm is False
    assert issue_repl["detail"] == "fixed note"

    with pytest.raises(ValueError, match="不允许更新字段"):
        prepare_revision_submission(
            "issue",
            0,
            {
                "kind": "material_insufficient",
                "detail": "missing page",
                "source_id": "doc_1",
                "page": None,
            },
            field_values={"detail": "x", "nature": "reported"},
            reason="invalid key",
            author="Researcher",
        )

    with pytest.raises(ValueError, match="修订原因"):
        prepare_revision_submission(
            "claim",
            0,
            {"text": "x", "nature": "reported", "citations": []},
            reason="  ",
            author="Researcher",
        )

    # Strict type coercion & Chinese errors for record field types
    assert coerce_record_field_value("boolean", "true") is True
    assert coerce_record_field_value("boolean", "否") is False
    assert coerce_record_field_value("string_list", "a\n\nb\n") == ["a", "b"]
    with pytest.raises(ValueError, match="布尔字段"):
        coerce_record_field_value("boolean", "maybe")
    with pytest.raises(ValueError, match="整数"):
        coerce_record_field_value("integer", "3.14")
    with pytest.raises(ValueError, match="数值"):
        coerce_record_field_value("number", "not-a-number")


def test_real_context_revisions_and_input_normalization_pipeline(tmp_path, monkeypatch):
    """W-04 & W-05 real-context contract tests via workbench_app_context + wait_job."""
    import json

    import httpx

    from aletheia_nexus.processing.engine import write_json
    from aletheia_nexus.processing.materials import build_package
    from aletheia_nexus.processing.results import make_result
    from aletheia_nexus.workbench.normalization_api import NormalizationAPI

    pdf = tmp_path / "catalyst_rev.pdf"
    write_pdf(
        pdf,
        [
            [
                (50, 730, 14, "Nickel Alloy Catalyst"),
                (
                    50,
                    680,
                    12,
                    "Overpotential was 250 mV, annealed at 600 C, stable=true.",
                ),
            ]
        ],
        title="Nickel Alloy Catalyst",
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        item = ctx.library.import_pdf(
            pdf, title="Nickel Alloy Catalyst", doi="10.1000/rev-w04"
        )
        task = ctx.research.local_plan(
            "提取过电位、稳定性和前驱体列表",
            [item["id"]],
            fields=[
                {"id": "overpotential", "type": "number", "description": "过电位"},
                {"id": "stable", "type": "boolean", "description": "是否稳定"},
                {"id": "precursors", "type": "string_list", "description": "前驱体"},
            ],
        )
        package, _ = build_package(
            task, [ctx.research.app.check_document(task["documents"][0], "parsed")]
        )
        source = package["documents"][0]
        block = next(b for b in source["blocks"] if "250 mV" in b["text"])
        cit = {
            "source_id": source["id"],
            "page": block["page"],
            "block_id": block["id"],
            "quote": block["text"],
        }
        record = {
            "id": "rec-1",
            "subject": "Ni-alloy",
            "stage": "testing",
            "fields": {
                "overpotential": {
                    "value": 250.0,
                    "raw_value": "250 mV",
                    "unit": "mV",
                    "status": "reported",
                    "nature": "reported",
                    "context": "OER",
                    "step_ids": [],
                    "citations": [cit],
                },
                "stable": {
                    "value": False,
                    "raw_value": "false",
                    "unit": None,
                    "status": "reported",
                    "nature": "reported",
                    "context": "stability",
                    "step_ids": [],
                    "citations": [cit],
                },
                "precursors": {
                    "value": ["NiCl2"],
                    "raw_value": "NiCl2",
                    "unit": None,
                    "status": "reported",
                    "nature": "reported",
                    "context": "synthesis",
                    "step_ids": [],
                    "citations": [cit],
                },
            },
            "steps": [],
        }
        claim = {
            "text": "Nickel alloy shows 250 mV overpotential.",
            "nature": "reported",
            "citations": [cit],
        }
        issue = {
            "kind": "material_insufficient",
            "detail": "Need SI CV curve",
            "source_id": source["id"],
            "page": 1,
        }
        result = make_result(
            task,
            package,
            {"provider": "deterministic-test"},
            {
                "records": [record],
                "claims": [claim],
                "issues": [issue],
                "requests": [],
            },
        )
        res_path = (
            ctx.research.workspace / "research" / "runs" / "r1" / "r1.result.json"
        )
        write_json(res_path, result)

        # W-04: real ctx.research.revise() for record (boolean & string_list), claim, and issue
        rp = ResultsPresenter(app_ctx.lease)
        bundle_v1 = rp.load_result(str(res_path))
        field_types = {
            f["id"]: f.get("type", "string") for f in bundle_v1["raw"]["task"]["fields"]
        }
        assert field_types["stable"] == "boolean"
        assert field_types["precursors"] == "string_list"

        # Revise boolean field -> v2
        t_bool, repl_bool, conf_bool = prepare_revision_submission(
            "record",
            "rec-1",
            record,
            field_name="stable",
            field_type=field_types["stable"],
            field_values={
                "status": "reported",
                "value": "true",
                "raw_value": "stable=true",
                "unit": "",
                "nature": "reported",
                "context": "verified stability",
            },
            reason="核对原文确认 stable=true",
            author="研究者",
            authority="human",
            confirm=True,
        )
        saved_v2 = ctx.research.revise(
            str(res_path),
            t_bool,
            repl_bool,
            reason="核对原文确认 stable=true",
            author="研究者",
            confirm=conf_bool,
            human=True,
            authority="human",
        )
        v2_bundle = rp.load_result(saved_v2["result"])
        assert v2_bundle["records"][0]["fields"]["stable"]["value"] is True
        assert any(
            s["path"] == saved_v2["result"] and "v2" in s["display_label"]
            for s in rp.list_results()
        )

        # Revise string_list -> v3
        t_list, repl_list, conf_list = prepare_revision_submission(
            "record",
            "rec-1",
            v2_bundle["records"][0],
            field_name="precursors",
            field_type=field_types["precursors"],
            field_values={
                "status": "reported",
                "value": "NiCl2\nFeCl3",
                "raw_value": "NiCl2, FeCl3",
                "unit": "",
                "nature": "reported",
                "context": "two precursors",
            },
            reason="补充 FeCl3 前驱体",
            author="研究者",
            authority="human",
            confirm=True,
        )
        saved_v3 = ctx.research.revise(
            saved_v2["result"],
            t_list,
            repl_list,
            reason="补充 FeCl3 前驱体",
            author="研究者",
            confirm=conf_list,
            human=True,
            authority="human",
        )
        assert rp.load_result(saved_v3["result"])["records"][0]["fields"]["precursors"][
            "value"
        ] == ["NiCl2", "FeCl3"]

        # Revise claim -> v4
        t_clm, repl_clm, conf_clm = prepare_revision_submission(
            "claim",
            0,
            claim,
            field_values={
                "text": "Nickel alloy exhibits 250 mV OER overpotential.",
                "nature": "reported",
            },
            reason="规范主张表述",
            author="研究者",
            authority="human",
            confirm=True,
        )
        saved_v4 = ctx.research.revise(
            saved_v3["result"],
            t_clm,
            repl_clm,
            reason="规范主张表述",
            author="研究者",
            confirm=conf_clm,
            human=True,
            authority="human",
        )
        assert (
            rp.load_result(saved_v4["result"])["claims"][0]["text"]
            == "Nickel alloy exhibits 250 mV OER overpotential."
        )

        # Revise issue -> v5 (strict detail-only, confirm=False)
        t_iss, repl_iss, conf_iss = prepare_revision_submission(
            "issue",
            0,
            issue,
            field_values={"detail": "Confirmed SI CV curve needed on S2"},
            reason="补充具体页码",
            author="研究者",
            authority="human",
            confirm=True,
        )
        assert conf_iss is False
        saved_v5 = ctx.research.revise(
            saved_v4["result"],
            t_iss,
            repl_iss,
            reason="补充具体页码",
            author="研究者",
            confirm=conf_iss,
            human=True,
            authority="human",
        )
        assert (
            rp.load_result(saved_v5["result"])["issues"][0]["detail"]
            == "Confirmed SI CV curve needed on S2"
        )

        # W-05: InputNormalizationService options, async TaskManager job, receipt extraction & fallback
        with pytest.raises(ValueError, match="不支持的参数"):
            ctx.input_normalization.options({"max_cost": 0.1, "currency": "CNY"})
        opts = ctx.input_normalization.options(
            {"max_cost": 0.1, "model": {"currency": "CNY"}}
        )

        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-offline-test-key")
        raw_input = "## 催化/电化学\n10.1038/s41467-019-08805-x"

        def _handle_norm(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            user_msg = payload["input"][0]["content"][0]["text"]
            data = json.loads(user_msg)
            explicit = data["explicit_dois"][0]
            model_reply = {
                "papers": [
                    {
                        "id": explicit["id"],
                        "doi": explicit["doi"],
                        "title": None,
                        "authors": [],
                        "year": None,
                        "journal": None,
                        "folder": "催化/电化学",
                        "tags": [],
                        "source_lines": [explicit["source_line"]],
                        "quote": explicit["doi"],
                        "organization_source_lines": [1],
                        "organization": {"folder": "explicit", "tags": "none"},
                    }
                ],
                "warnings": [],
            }
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(model_reply, ensure_ascii=False),
                                }
                            ],
                        }
                    ],
                },
            )

        ctx.input_normalization.transport = httpx.MockTransport(_handle_norm)
        norm_job = ctx.jobs.submit(
            "input_normalization",
            "AI 智能整理文献清单",
            ["fp-1"],
            lambda job_ctx: ctx.input_normalization.normalize(
                raw_input, options=opts, consent=True, context=job_ctx
            ),
            parameters={"fingerprint": "fp-1", "max_cost": 0.1},
        )
        assert "consent" not in norm_job["parameters"]
        finished_norm = wait_job(ctx.jobs, norm_job["id"])
        assert finished_norm["status"] == "COMPLETED", finished_norm

        adopted_text = format_normalization_preview_text(finished_norm)
        assert "10.1038/s41467-019-08805-x" in adopted_text
        assert "分类=催化/电化学" in adopted_text

        acq = AcquirePresenter(app_ctx.lease)
        preview = acq.build_preview(adopted_text)
        assert len(preview["rows"]) == 1
        assert preview["rows"][0]["doi"] == "10.1038/s41467-019-08805-x"
        assert preview["rows"][0]["effective_folder"] == "催化/电化学"

        # Rich bibliography canonical output formats to JSON accepted by AcquirePresenter.build_preview
        rich_receipt = {
            "canonical": {
                "papers": [
                    {
                        "doi": "10.1038/s41467-019-08805-x",
                        "title": "High-Entropy Catalyst",
                        "authors": ["Alice"],
                        "year": 2024,
                        "journal": "Nat. Commun.",
                        "folder": "催化",
                        "tags": ["HEA"],
                    }
                ]
            }
        }
        rich_text = format_normalization_preview_text(rich_receipt)
        rich_preview = acq.build_preview(rich_text)
        assert len(rich_preview["rows"]) == 1
        assert rich_preview["rows"][0]["title"] == "High-Entropy Catalyst"

        # Disk fallback when ctx.jobs.list() has no normalization jobs
        norm_record_from_jobs = load_last_normalization_record(app_ctx.lease)
        assert norm_record_from_jobs["id"] == norm_job["id"]

        ctx.jobs._receipts.pop(norm_job["id"], None)
        disk_fallback = load_last_normalization_record(app_ctx.lease)
        assert "10.1038/s41467-019-08805-x" in format_normalization_preview_text(
            disk_fallback
        )

        # NormalizationAPI exposes .capability (never .token)
        norm_api = NormalizationAPI(ctx)
        assert getattr(norm_api, "capability", None)
        assert getattr(norm_api, "token", None) is None


def test_group_rows_by_source_groups_duplicate_sha256():
    rows = [
        {"id": "d1", "pdf_sha256": "a" * 64, "title": "Paper A (copy 1)"},
        {"id": "d2", "pdf_sha256": "a" * 64, "title": "Paper A (copy 2)"},
        {"id": "d3", "pdf_sha256": "b" * 64, "title": "Paper B"},
    ]
    groups = group_rows_by_source(rows)
    assert len(groups) == 2
    assert [r["id"] for r in groups[0]] == ["d1", "d2"]


def test_expand_catalog_source_rows_triggers_disambiguation_for_merged_row(
    tmp_path,
):
    from aletheia_nexus.workbench.web.components.catalog_source_picker import (
        expand_catalog_source_rows,
    )

    pdf1 = tmp_path / "merged_1.pdf"
    pdf2 = tmp_path / "merged_2.pdf"
    write_pdf(pdf1, width=200, height=200)
    write_pdf(pdf2, width=210, height=200)
    att = tmp_path / "si.csv"
    att.write_text("col1,col2\n1,2\n", encoding="utf-8")

    with workbench_app_context(tmp_path) as app_ctx:
        lib = app_ctx.raw_context.library
        s1 = lib.import_pdf(
            pdf1, title="Merged Study", doi="10.1000/merged", folder="催化/来源甲"
        )
        s2 = lib.import_pdf(
            pdf2, title="Merged Study", doi="10.1000/merged", folder="催化/来源乙"
        )
        lib.import_attachment(s2["id"], att, role="SUPPLEMENT")

        # 1 merged catalog grid row carrying 2 member_ids MUST expand to 2 records -> ambiguous!
        merged_row = {
            "id": s1["id"],
            "pdf_sha256": s1["pdf_sha256"],
            "member_ids": [s1["id"], s2["id"]],
            "is_catalog_group": True,
        }
        expanded = expand_catalog_source_rows(app_ctx.lease, [merged_row])
        assert [r["id"] for r in expanded] == [s1["id"], s2["id"]]
        assert len(expanded[1]["attachments"]) == 1
        # Simulate two copies with same pdf_sha256 for group_rows_by_source grouping check
        expanded[1]["pdf_sha256"] = expanded[0]["pdf_sha256"]
        groups = group_rows_by_source(expanded)
        assert len(groups) == 1
        assert [r["id"] for r in groups[0]] == [s1["id"], s2["id"]]

        # A narrowed single-member row expands to 1 record -> no ambiguity
        narrowed_row = {
            "id": s1["id"],
            "pdf_sha256": s1["pdf_sha256"],
            "member_ids": [s1["id"]],
        }
        narrowed_groups = group_rows_by_source(
            expand_catalog_source_rows(app_ctx.lease, [narrowed_row])
        )
        assert len(narrowed_groups) == 1
        assert [r["id"] for r in narrowed_groups[0]] == [s1["id"]]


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


def test_end_to_end_ui_job_rename_recovery_and_library_si_reconciliation(
    tmp_path, monkeypatch
):
    """End-to-end UI -> Job -> Rename -> Recovery -> Library/Home SI reconciliation."""
    import hashlib
    import json
    from types import SimpleNamespace

    from an_testkit.pdf import pdf_bytes
    from an_testkit.workbench import wait_job

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services import (
        supplement_figshare,
        supplement_repositories,
        supplements,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )
    from aletheia_nexus.workbench.web.presenters.home_presenter import HomePresenter
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        LibraryPresenter,
    )

    doi = "10.1000/e2e-si"
    title = "E2E SI Reconciliation Paper"
    article_url = "https://www.nature.com/articles/e2e-si"
    si_body = pdf_bytes(title="E2E Supplement PDF")
    si_sha = hashlib.sha256(si_body).hexdigest()

    main_fetch_calls = []

    def fake_acquire_item(value, *, output_dir, **kwargs):
        req = value if isinstance(value, PaperRequest) else PaperRequest(doi=str(value))
        main_fetch_calls.append(req.doi)
        dest_dir = Path(output_dir) / (req.folder or "")
        dest_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = dest_dir / "e2e-si.pdf"
        pdf_path.write_bytes(pdf_bytes(title=title))
        sidecar = acquisition_sidecar_path(pdf_path)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": doi, "expected_title": title},
                    "candidate": {"url": article_url, "host_type": "publisher"},
                    "retrieval": {"sha256": sha256_file(pdf_path)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(
            status=MaximizedAcquisitionStatus.VERIFIED,
            doi=req.doi,
            verified_path=pdf_path,
            verified_result=None,
            message="verified",
            base_result=None,
            elsevier_attempt=None,
            browser_attempts=(),
        )

    si_state = {"fail_discovery": True}

    def fake_retrieve_page(url, **kwargs):
        if si_state["fail_discovery"]:
            raise RuntimeError("si gateway blocked")
        html = (
            f'<html><head><meta name="citation_doi" content="{doi}">'
            f'<meta name="citation_title" content="{title}"></head>'
            f'<body><a href="/files/e2e-si.pdf">Supplementary Information</a></body></html>'
        )
        return SimpleNamespace(text=html, final_url=article_url, body_truncated=False)

    def fake_retrieve_official_file(url, *, output_dir, **kwargs):
        temp = Path(output_dir) / ".e2e-si.part"
        temp.write_bytes(si_body)
        return SimpleNamespace(local_path=temp, sha256=si_sha, final_url=url)

    monkeypatch.setattr(batch, "_acquire_item", fake_acquire_item)
    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *a, **k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda *a, **k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )
    monkeypatch.setattr(supplements, "retrieve_page", fake_retrieve_page)
    monkeypatch.setattr(
        supplements, "_retrieve_official_file", fake_retrieve_official_file
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        acq = AcquirePresenter(app_ctx.lease)
        lib = LibraryPresenter(app_ctx.lease)
        home = HomePresenter(app_ctx.lease)

        # 1. Submit via UI presenter: main succeeds, SI discovery fails -> inventory persisted.
        prev = acq.build_preview(doi, default_folder="测试目录")
        params = {
            **acq.default_parameters(),
            "include_si": True,
            "browser_enabled": False,
            "public_only": True,
        }
        wf = {**acq.default_workflow(), "auto_parse": False}
        job1 = acq.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            default_folder="测试目录",
            parameters=params,
            workflow=wf,
        )
        receipt1 = wait_job(ctx.jobs, job1["id"])
        assert receipt1["status"] == "PARTIAL"
        assert main_fetch_calls == [doi]

        row_initial = lib.query({})["grid_rows"][0]
        assert row_initial["si_badge"]["text"] == "SI · 获取失败"
        assert home.snapshot()["recent_papers"][0]["si_label"] == "SI · 获取失败"
        initial_item = ctx.library.scan()["items"][0]
        initial_stem = Path(initial_item["pdf_path"]).stem
        old_inv = (
            ctx.library.root
            / "测试目录"
            / "SI"
            / "json"
            / f"{initial_stem}.si-inventory.json"
        )
        assert old_inv.is_file()
        old_inv_bytes = old_inv.read_bytes()

        # 2. Rename & relocate main PDF -> .si-inventory.json moves atomically and failure stays visible.
        paper_id = row_initial["id"]
        rename_prev = ctx.library.preview_rename(
            [paper_id], "人工命名正文", folder="已整理"
        )
        ctx.library.execute_rename(rename_prev)
        assert not old_inv.exists()
        moved_inv = (
            ctx.library.root
            / "已整理"
            / "SI"
            / "json"
            / "人工命名正文.si-inventory.json"
        )
        assert moved_inv.is_file() and moved_inv.read_bytes() == old_inv_bytes
        renamed_row = ctx.library.scan(ids=[paper_id])["items"][0]
        renamed_pdf = Path(renamed_row["pdf_path"])
        before_main_sha = sha256_file(renamed_pdf)

        row_after_rename = lib.query({})["grid_rows"][0]
        assert row_after_rename["si_badge"]["text"] == "SI · 获取失败"
        assert lib.paper_details(paper_id)["si_spec"].code == "FAILED"

        # 3. Retry SI-only from UI presenter -> main PDF preserved, SI delivered, UI reconciled.
        si_state["fail_discovery"] = False
        main_fetch_calls.clear()
        retry_prev = acq.retry_preview(job1["id"])
        assert retry_prev["rows"][0]["main_verified"] is True
        assert retry_prev["rows"][0]["category"] == "SI_INCOMPLETE"
        job2 = acq.submit_retry(
            retry_prev,
            [retry_prev["rows"][0]["id"]],
            parameters=params,
            workflow={**wf, "template": "{title_original}-不应覆盖"},
            recovery_scope="si_only",
        )
        receipt2 = wait_job(ctx.jobs, job2["id"])
        assert receipt2["status"] == "COMPLETED"
        assert receipt2["resume_of"] == job1["id"]
        assert main_fetch_calls == []
        assert renamed_pdf.name == "人工命名正文.pdf"
        assert sha256_file(renamed_pdf) == before_main_sha

        row_final = lib.query({})["grid_rows"][0]
        assert row_final["si_badge"]["text"] == "SI · 已交付 1 份"
        details_final = lib.paper_details(paper_id)
        assert details_final["si_spec"].code == "MAIN_LINKED"
        assert details_final["si_inventory_summary"]["unique_delivered_files"] == 1
        assert home.snapshot()["recent_papers"][0]["si_label"] == "SI · 已交付 1 份"
