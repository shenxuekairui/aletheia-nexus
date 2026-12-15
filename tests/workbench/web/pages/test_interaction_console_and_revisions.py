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
