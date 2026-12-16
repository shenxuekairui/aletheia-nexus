"""Layer 1 unit tests for AcquirePresenter: preview, disambiguation, placement, SI, and presets."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from an_testkit.pdf import pdf_bytes
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.workbench.acquisition import normalize_request
from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
    AcquirePresenter,
    cleanup_staged_uploads,
    is_large_normalization_input,
)


def test_large_input_detection_and_preview_guards(tmp_path):
    assert is_large_normalization_input("short\nlist") is False
    assert is_large_normalization_input("10.1000/a\n" * 40) is True
    assert is_large_normalization_input("a" * 6005) is True

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)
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


def test_standalone_si_validation(tmp_path):
    with workbench_app_context(tmp_path) as app_ctx:
        p = AcquirePresenter(app_ctx.lease)
        with pytest.raises(ValueError, match="DOI"):
            p.submit_standalone_si("Title Without DOI Only")
        with pytest.raises(ValueError, match="1 到 100"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", max_files=200)
        with pytest.raises(ValueError, match="2048 MiB"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", max_size_mib=4096)


def test_submit_refresh_acquisition_and_refresh_flag(tmp_path, monkeypatch):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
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
        p = AcquirePresenter(app_ctx.lease)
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
        stored = wait_job(ctx.jobs, job["id"])
        assert stored["parameters"]["refresh"] is True
        assert "parse_options" in stored["parameters"]["workflow"]
        assert seen_refresh[-1] is True

        refreshed = p.submit_refresh_acquisition(job["id"])
        refreshed_stored = wait_job(ctx.jobs, refreshed["id"])
        assert refreshed_stored["parameters"]["refresh"] is True
        assert refreshed_stored["parameters"]["source_job_id"] == job["id"]
        assert (
            refreshed_stored["parameters"]["workflow"]["title_translation"].get(
                "consent", False
            )
            is False
        )
        assert seen_refresh[-1] is True


def test_submit_paper_acquisition_forwards_explicit_consent_without_persisting(
    tmp_path, monkeypatch
):
    from an_testkit.library import make_verified_paper

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        ws = ctx.workspace
        observed_translation = []

        imported = make_verified_paper(
            ctx.library,
            doi="10.1038/s41467-019-08805-x",
            title="Nickel Alloy Catalyst",
        )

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
        p = AcquirePresenter(app_ctx.lease)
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
        stored = wait_job(ctx.jobs, job["id"])
        assert stored["status"] == "COMPLETED"
        assert observed_translation == [([imported["id"]], True)]
        assert "consent" not in stored["parameters"]["workflow"]["title_translation"]

        # Refresh job must NOT inherit prior one-shot paid consent
        refreshed = p.submit_refresh_acquisition(job["id"])
        refreshed_stored = wait_job(ctx.jobs, refreshed["id"])
        assert observed_translation[-1] == ([imported["id"]], False)
        assert refreshed_stored["status"] == "PARTIAL"


@pytest.mark.parametrize("separate_index", [False, True])
def test_default_and_separate_index_layouts_keep_checkpoints_in_acquisition_state_dir(
    tmp_path, monkeypatch, separate_index
):
    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus

    idx_dir = (tmp_path / "separate_index") if separate_index else None
    with workbench_app_context(tmp_path, library_state_dir=idx_dir) as app_ctx:
        raw_ctx = app_ctx.raw_context
        assert raw_ctx.library.state_dir != raw_ctx.acquisition.state_dir

        def fake_acquire_item(value, *, output_dir, **kwargs):
            req = (
                value
                if isinstance(value, PaperRequest)
                else PaperRequest(doi=str(value))
            )
            dest_dir = Path(output_dir) / (req.folder or "")
            dest_dir.mkdir(parents=True, exist_ok=True)
            slug = req.doi.rsplit("/", 1)[1]
            pdf_path = dest_dir / f"{slug}.pdf"
            pdf_path.write_bytes(pdf_bytes(title=slug))
            sidecar = acquisition_sidecar_path(pdf_path)
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text(
                (
                    '{"schema":"aletheia-nexus/acquisition-record/v1",'
                    '"status":"VERIFIED",'
                    f'"target":{{"doi":"{req.doi}","expected_title":"{slug}"}},'
                    f'"retrieval":{{"sha256":"{sha256_file(pdf_path)}"}},'
                    '"pdf_validation":{"valid_pdf":true,"page_count":1},'
                    '"identity_validation":{"status":"MATCH","document_role":"ARTICLE"}}'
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

        monkeypatch.setattr(batch, "_acquire_item", fake_acquire_item)
        p = AcquirePresenter(app_ctx.lease)
        prev = p.build_preview("10.1000/layout-one")
        params = {**p.default_parameters(), "include_si": False}
        wf = {**p.default_workflow(), "auto_parse": False}

        job = p.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            parameters=params,
            workflow=wf,
            preview_dirty=False,
        )
        stored = wait_job(raw_ctx.jobs, job["id"])
        assert stored["status"] == "COMPLETED"
        ckpt_path = Path(stored["parameters"]["checkpoint"]).resolve()
        expected_ckpt = (
            raw_ctx.acquisition.state_dir
            / "checkpoints"
            / f"{job['id']}.checkpoint.json"
        ).resolve()
        assert ckpt_path == expected_ckpt
        assert ckpt_path.is_relative_to(raw_ctx.acquisition.state_dir.resolve())
        assert not ckpt_path.is_relative_to(raw_ctx.library.state_dir.resolve())
        assert ckpt_path.is_file()

        refreshed = p.submit_refresh_acquisition(job["id"])
        refreshed_stored = wait_job(raw_ctx.jobs, refreshed["id"])
        assert refreshed_stored["status"] == "COMPLETED"
        r_ckpt = Path(refreshed_stored["parameters"]["checkpoint"]).resolve()
        assert (
            r_ckpt
            == (
                raw_ctx.acquisition.state_dir
                / "checkpoints"
                / f"{refreshed['id']}.checkpoint.json"
            ).resolve()
        )
        assert r_ckpt != ckpt_path


def test_equal_size_and_concurrent_batches_get_distinct_checkpoints(
    tmp_path, monkeypatch
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        seen_checkpoints = []

        def fake_run(
            requests,
            options=None,
            context=None,
            checkpoint_path=None,
            *,
            on_item=None,
            refresh=False,
        ):
            seen_checkpoints.append(str(checkpoint_path))
            return {
                "status": "COMPLETED",
                "items": [],
                "checkpoint": str(checkpoint_path),
            }

        monkeypatch.setattr(ctx.acquisition, "run", fake_run)
        p = AcquirePresenter(app_ctx.lease)
        prev_a = p.build_preview("10.1000/batch-a1\n10.1000/batch-a2")
        prev_b = p.build_preview("10.1000/batch-b1\n10.1000/batch-b2")
        wf = {**p.default_workflow(), "auto_parse": False}
        params = {**p.default_parameters(), "include_si": False}

        job_a = p.submit_paper_acquisition(
            prev_a["rows"],
            prev_a["request_map"],
            parameters=params,
            workflow=wf,
        )
        job_b = p.submit_paper_acquisition(
            prev_b["rows"],
            prev_b["request_map"],
            parameters=params,
            workflow=wf,
        )
        stored_a = wait_job(ctx.jobs, job_a["id"])
        stored_b = wait_job(ctx.jobs, job_b["id"])
        assert job_a["id"] != job_b["id"]
        ckpt_a = Path(stored_a["parameters"]["checkpoint"]).resolve()
        ckpt_b = Path(stored_b["parameters"]["checkpoint"]).resolve()
        assert ckpt_a != ckpt_b
        assert ckpt_a.is_relative_to(ctx.acquisition.state_dir.resolve())
        assert ckpt_b.is_relative_to(ctx.acquisition.state_dir.resolve())
        assert len(seen_checkpoints) == 2 and len(set(seen_checkpoints)) == 2


def test_cancelled_job_renamed_main_pdf_retry_preview_and_submit_retry_preserves_name_and_lineage(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
    from aletheia_nexus.workbench import supplements

    with workbench_app_context(tmp_path, library_state_dir=tmp_path / "idx") as app_ctx:
        raw_ctx = app_ctx.raw_context
        doi1 = "10.1000/renamed-main"
        doi2 = "10.1000/cancelled-second"
        fetched_calls = []

        def fake_acquire_item(value, *, output_dir, **kwargs):
            req = (
                value
                if isinstance(value, PaperRequest)
                else PaperRequest(doi=str(value))
            )
            fetched_calls.append(req.doi)
            dest_dir = Path(output_dir) / (req.folder or "")
            dest_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = dest_dir / f"{req.doi.rsplit('/', 1)[1]}.pdf"
            pdf_path.write_bytes(pdf_bytes(title=req.title or req.doi))
            sidecar = acquisition_sidecar_path(pdf_path)
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text(
                (
                    '{"schema":"aletheia-nexus/acquisition-record/v1",'
                    '"status":"VERIFIED",'
                    f'"target":{{"doi":"{req.doi}","expected_title":"{req.title or req.doi}"}},'
                    f'"retrieval":{{"sha256":"{sha256_file(pdf_path)}"}},'
                    '"pdf_validation":{"valid_pdf":true,"page_count":1},'
                    '"identity_validation":{"status":"MATCH","document_role":"ARTICLE"}}'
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

        si_phase = {"fail_first": True, "calls": []}

        def fake_acquire_si(source_pdf, *args, **kwargs):
            si_phase["calls"].append(Path(source_pdf))
            if si_phase["fail_first"]:
                si_phase["fail_first"] = False
                # Trigger cooperative cancel on paper 1's SI boundary so paper 2 is never dispatched
                raw_ctx.jobs.control(job["id"], "cancel")
                return {"status": "FAILED", "items": []}
            return {"status": "COMPLETED", "items": []}

        monkeypatch.setattr(batch, "_acquire_item", fake_acquire_item)
        monkeypatch.setattr(supplements, "acquire_supplements", fake_acquire_si)

        p = AcquirePresenter(app_ctx.lease)
        prev = p.build_preview(f"{doi1}\n{doi2}", default_folder="初始分类")
        params = {**p.default_parameters(), "include_si": True}
        wf = {**p.default_workflow(), "auto_parse": False}

        job = p.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            default_folder="初始分类",
            parameters=params,
            workflow=wf,
        )
        cancelled_receipt = wait_job(raw_ctx.jobs, job["id"])
        assert cancelled_receipt["status"] == "CANCELLED"
        assert fetched_calls == [doi1]

        # User renames & moves Paper 1 after job cancellation
        lib_items = raw_ctx.library.scan()["items"]
        assert len(lib_items) == 1
        rename_prev = raw_ctx.library.preview_rename(
            [lib_items[0]["id"]], "人工改名保留文件", folder="新分类"
        )
        raw_ctx.library.execute_rename(rename_prev)
        renamed_item = raw_ctx.library.scan()["items"][0]
        renamed_pdf = Path(renamed_item["pdf_path"])
        renamed_sidecar = Path(renamed_item["sidecar_path"])
        assert renamed_pdf.name == "人工改名保留文件.pdf"
        before_pdf_sha = sha256_file(renamed_pdf)
        before_sidecar_sha = sha256_file(renamed_sidecar)
        parent_ckpt = Path(cancelled_receipt["parameters"]["checkpoint"])
        parent_ckpt_bytes = parent_ckpt.read_bytes()
        parent_receipt_path = raw_ctx.workspace / "tasks" / f"{job['id']}.json"
        parent_receipt_bytes = parent_receipt_path.read_bytes()

        # P1-02: retry_preview must succeed and re-verify renamed Paper 1
        retry_prev = p.retry_preview(job["id"])
        assert retry_prev["source_job_id"] == job["id"]
        assert retry_prev["lineage_root_id"] == job["id"]
        row1, row2 = retry_prev["rows"]
        assert row1["main_verified"] is True
        assert row1["category"] == "SI_INCOMPLETE"
        assert row1["folder"] == "新分类"
        assert Path(row1["pdf"]).resolve() == renamed_pdf.resolve()
        assert row2["main_verified"] is False
        assert row2["can_retry"] is True

        # Retry both Paper 1 (SI only, preserving renamed filename despite template) & Paper 2
        fetched_calls.clear()
        si_phase["calls"].clear()
        retry_wf = {**wf, "template": "{title_original}-不应改名"}
        child_job = p.submit_retry(
            retry_prev,
            [row1["id"], row2["id"]],
            parameters=params,
            workflow=retry_wf,
        )
        child_stored = wait_job(raw_ctx.jobs, child_job["id"])
        assert child_stored["status"] == "COMPLETED"
        assert child_stored["resume_of"] == job["id"]
        assert child_stored["parameters"]["source_job_id"] == job["id"]
        assert child_stored["parameters"]["lineage_root_id"] == job["id"]
        assert child_stored["parameters"]["recovery_scope"] == "all"
        assert child_stored["parameters"]["checkpoint_source"] == str(
            parent_ckpt.resolve()
        )
        preserve = set(
            child_stored["parameters"]["workflow"]["preserve_existing_names_for"]
        )
        assert normalize_request(row1["request"]).key in preserve
        assert doi1 in preserve

        # Paper 1 was NOT re-downloaded and kept exact filename & hashes
        assert fetched_calls == [doi2]
        assert renamed_pdf.is_file()
        assert renamed_pdf.name == "人工改名保留文件.pdf"
        assert sha256_file(renamed_pdf) == before_pdf_sha
        assert sha256_file(renamed_sidecar) == before_sidecar_sha
        assert si_phase["calls"][0].resolve() == renamed_pdf.resolve()

        # Parent checkpoint and parent receipt remain untouched
        assert parent_ckpt.read_bytes() == parent_ckpt_bytes
        assert parent_receipt_path.read_bytes() == parent_receipt_bytes

        # Multi-hop lineage (job_1 -> child_job -> grandchild_job)
        # Re-open retry preview on child_job after forcing a partial status on a synthetic hop,
        # or test 3-hop lineage via a second retry on a failed child.
        raw_ctx.jobs._update(child_job["id"], status="PARTIAL")
        hop2_prev = p.retry_preview(child_job["id"], force_recheck_si=True)
        assert hop2_prev["source_job_id"] == child_job["id"]
        assert hop2_prev["lineage_root_id"] == job["id"]
        grandchild_job = p.submit_retry(
            hop2_prev,
            [hop2_prev["rows"][0]["id"]],
            parameters=params,
            workflow=wf,
            recovery_scope="si_only",
        )
        grandchild_stored = wait_job(raw_ctx.jobs, grandchild_job["id"])
        assert grandchild_stored["resume_of"] == child_job["id"]
        assert grandchild_stored["parameters"]["source_job_id"] == child_job["id"]
        assert grandchild_stored["parameters"]["lineage_root_id"] == job["id"]
        assert grandchild_stored["parameters"]["recovery_scope"] == "si_only"
        assert parent_ckpt.read_bytes() == parent_ckpt_bytes
        assert parent_receipt_path.read_bytes() == parent_receipt_bytes


def test_save_preset_from_ui_strips_refresh_and_consent_and_cleanup_staged_uploads(
    tmp_path,
):
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)
        params = {
            **p.default_parameters(),
            "public_only": True,
            "browser_enabled": False,
            "max_si_files": 7,
            "si_max_bytes": 50 * 1024 * 1024,
            "interaction_timeout": 120,
            "auto_resume_interaction": False,
            "refresh": True,
            "consent": True,
        }
        wf = {
            **p.default_workflow(),
            "template": "{year}-{title_zh}",
            "auto_parse": False,
            "title_translation": {
                "enabled": True,
                "consent": True,
                "options": {"max_cost": 1.25},
            },
        }
        saved = p.save_preset_from_ui("催化批量预设", parameters=params, workflow=wf)
        assert "refresh" not in saved["parameters"]
        assert "consent" not in saved["parameters"]
        assert "consent" not in saved["workflow"]["title_translation"]

        raw_saved = ctx.settings.load_preset("acquisition", "催化批量预设")
        assert "refresh" not in raw_saved["parameters"]
        assert "consent" not in raw_saved["workflow"]["title_translation"]

        loaded = p.load_preset_for_ui("催化批量预设")
        assert loaded["parameters"]["public_only"] is True
        assert loaded["parameters"]["browser_enabled"] is False
        assert loaded["parameters"]["max_si_files"] == 7
        assert loaded["parameters"]["si_max_bytes"] == 50 * 1024 * 1024
        assert loaded["parameters"]["interaction_timeout"] == 120
        assert loaded["parameters"]["auto_resume_interaction"] is False
        assert loaded["workflow"]["template"] == "{year}-{title_zh}"
        assert loaded["workflow"]["title_translation"]["enabled"] is True
        assert loaded["workflow"]["title_translation"]["consent"] is False
        assert loaded["workflow"]["title_translation"]["options"]["max_cost"] == 1.25

        # W-08: cleanup_staged_uploads removes staged PDFs under workspace/uploads/<uuid>/ safely
        uploads_dir = ctx.workspace / "uploads" / "batch123"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        staged_pdf = uploads_dir / "paper.pdf"
        staged_pdf.write_bytes(pdf_bytes(title="Staged"))
        outside_file = tmp_path / "keep_me.pdf"
        outside_file.write_bytes(pdf_bytes(title="Outside"))

        removed = cleanup_staged_uploads(ctx.workspace, [staged_pdf, outside_file])
        assert removed == 1
        assert not staged_pdf.exists()
        assert not uploads_dir.exists()
        assert outside_file.exists()


def test_standalone_si_forwards_browser_session_and_validates_custom_browser_exe(
    tmp_path, monkeypatch
):
    from aletheia_nexus.workbench.standalone_supplements import (
        StandaloneSupplementService,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        seen_opts = []

        def fake_acquire_many(self, requests, *, context=None, **options):
            seen_opts.append(options)
            return {"status": "COMPLETED", "items": []}

        monkeypatch.setattr(
            StandaloneSupplementService, "acquire_many", fake_acquire_many
        )
        p = AcquirePresenter(app_ctx.lease)
        job = p.submit_standalone_si(
            "10.1038/s41467-019-08805-x",
            browser_session="inst-edge",
            include_peer_review=True,
        )
        stored = wait_job(ctx.jobs, job["id"])
        assert stored["status"] == "COMPLETED"
        assert stored["parameters"]["browser_session"] == "inst-edge"
        assert seen_opts[0]["browser_config"].profile_name == "inst-edge"
        assert seen_opts[0].get("browser_session") is None

        # Custom browser.executable_path validation on submit & save_preset
        from an_testkit.browser_fakes import browser_path_fixture

        fake_browser = browser_path_fixture(tmp_path, monkeypatch)
        prev = p.build_preview("10.1038/s41467-019-08805-x")
        bad_params = p.default_parameters()
        bad_params["browser"] = {
            **(bad_params.get("browser") or {}),
            "executable_path": str(tmp_path / "does-not-exist.exe"),
        }
        with pytest.raises(ValueError, match="不存在"):
            p.submit_paper_acquisition(
                prev["rows"],
                prev["request_map"],
                parameters=bad_params,
                workflow=p.default_workflow(),
            )
        with pytest.raises(ValueError, match="不存在"):
            p.save_preset_from_ui(
                "bad-exe-preset",
                parameters=bad_params,
                workflow=p.default_workflow(),
            )
        good_params = p.default_parameters()
        good_params["browser"] = {
            **(good_params.get("browser") or {}),
            "executable_path": str(fake_browser),
        }
        saved = p.save_preset_from_ui(
            "good-exe-preset",
            parameters=good_params,
            workflow=p.default_workflow(),
        )
        assert saved["parameters"]["browser"]["executable_path"] == str(fake_browser)


def test_recovery_dialog_needs_review_label_and_file_limit_preview_metrics(tmp_path):
    from dataclasses import asdict

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench.web.components.recovery_dialog import SCOPE_LABELS

    assert SCOPE_LABELS["needs_review"] == "存在需重新核对项（已禁止自动重下正文）"
    assert SCOPE_LABELS["needs_review"] != SCOPE_LABELS["main_failed"]

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/file-limit-preview",
            title="File Limit Paper",
            folder="分类",
        )
        pdf = Path(paper["pdf_path"])
        gate = validate_parser_input(pdf)
        req = PaperRequest(
            doi="10.1000/file-limit-preview", title="File Limit Paper", folder="分类"
        )
        ckpt = ctx.acquisition.state_dir / "checkpoints" / "file-limit.checkpoint.json"
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            '{"schema":"aletheia-nexus/access-batch-checkpoint/v1","records":{"'
            + req.batch_key
            + '":{"doi":"10.1000/file-limit-preview","status":"VERIFIED","verified_path":"'
            + str(pdf).replace("\\", "\\\\")
            + '","sha256":"'
            + gate.pdf_sha256
            + '","sidecar_sha256":"'
            + gate.sidecar_sha256
            + '"}}}',
            encoding="utf-8",
        )
        si_dir = pdf.parent / "SI"
        si_json = si_dir / "json"
        si_dir.mkdir(parents=True, exist_ok=True)
        si_json.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{pdf.stem}__SI-01.csv"
        si_file.write_bytes(b"k,v\n1,1\n")
        si_sha = sha256_file(si_file)
        rec_file = si_json / f"{si_file.name}.attachment.json"
        rec_file.write_text(
            '{"schema":"aletheia-nexus/attachment-source/v1","role":"SUPPLEMENT","status":"SAVED","sha256":"'
            + si_sha
            + '","parent":{"article_id":"'
            + gate.article_id
            + '","pdf_sha256":"'
            + gate.pdf_sha256
            + '","sidecar_sha256":"'
            + gate.sidecar_sha256
            + '","doi":"10.1000/file-limit-preview"}}',
            encoding="utf-8",
        )
        inv_file = si_json / f"{pdf.stem}.si-inventory.json"
        inv_file.write_text(
            '{"schema":"aletheia-nexus/supplement-inventory/v1","doi":"10.1000/file-limit-preview","discovery":{"status":"CHECKED","issues":[]},"delivery":{"status":"PARTIAL","all_selected_candidates_delivered":false},"counts":{"unique_delivered_files":1,"discovered_candidates":2},"sources":[],"manifests":[],"entries":[{"id":"c1","role":"SUPPLEMENT","label":"SI-01.csv","delivery":{"status":"SAVED","sha256":"'
            + si_sha
            + '","path":"'
            + str(si_file).replace("\\", "\\\\")
            + '","source_record":"'
            + str(rec_file).replace("\\", "\\\\")
            + '"}},{"id":"c2","role":"SUPPLEMENT","label":"SI-02.csv","delivery":{"status":"NOT_ATTEMPTED","reason":"FILE_LIMIT"}}]}',
            encoding="utf-8",
        )
        job = ctx.jobs.submit(
            "acquisition",
            "File limit parent",
            [asdict(req)],
            lambda _t: {
                "status": "PARTIAL",
                "checkpoint": str(ckpt),
                "items": [
                    {
                        "request": asdict(req),
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": "PARTIAL",
                        "pdf": str(pdf),
                        "supplements": {
                            "status": "PARTIAL",
                            "inventory_path": str(inv_file),
                            "items": [
                                {
                                    "status": "SAVED",
                                    "role": "SUPPLEMENT",
                                    "path": str(si_file),
                                    "sha256": si_sha,
                                    "source_record": str(rec_file),
                                }
                            ],
                        },
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [asdict(req)],
                "options": {"include_si": True},
                "checkpoint": str(ckpt),
            },
        )
        done = wait_job(ctx.jobs, job["id"])
        p = AcquirePresenter(app_ctx.lease)
        preview = p.retry_preview(done["id"])
        row = preview["rows"][0]
        assert row["category"] == "SI_INCOMPLETE"
        assert row["can_retry"] is True
        assert row["file_limit_count"] == 1
        assert row["saved_count"] == 1
        assert "SI-02.csv" in row["file_limit_labels"]


def test_standalone_si_input_validation_null_title_and_browser_options(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import BrowserAccessConfig
    from aletheia_nexus.services.standalone_supplements import (
        StandaloneSupplementService,
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)

        # Mixed input with malformed DOI line must raise explicit error with line number
        with pytest.raises(ValueError, match="第 2 行"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x\n10.1000/bad doi line")

        # Strict parameter type & boundary checks
        with pytest.raises(ValueError, match="1 到 100"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", max_files=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="2048 MiB"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", max_size_mib=0)
        with pytest.raises(ValueError, match="人工验证等待秒数"):
            p.submit_standalone_si("10.1038/s41467-019-08805-x", interaction_timeout=-1)
        with pytest.raises(ValueError, match="profile_name"):
            p.submit_standalone_si(
                "10.1038/s41467-019-08805-x",
                browser_enabled=True,
                browser_profile="../escape",
            )

        captured: list[dict] = []

        def fake_acquire_many(
            self,
            requests,
            *,
            context=None,
            browser_config=None,
            allow_fake_ip=False,
            **options,
        ):
            captured.append(
                {
                    "requests": list(requests),
                    "browser_config": browser_config,
                    "browser_session": options.get("browser_session"),
                    "options": dict(options),
                }
            )
            return {
                "status": "COMPLETED",
                "items": [],
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
            }

        monkeypatch.setattr(
            StandaloneSupplementService, "acquire_many", fake_acquire_many
        )

        # 1. browser_enabled + browser_profile constructs real BrowserAccessConfig & leaves title=None
        job1 = p.submit_standalone_si(
            "10.1038/s41467-019-08805-x",
            max_files=12,
            max_size_mib=64,
            include_peer_review=True,
            browser_enabled=True,
            browser_profile="an-test-prof",
            interaction_timeout=0,
            auto_resume_interaction=True,
        )
        stored1 = wait_job(ctx.jobs, job1["id"])
        assert stored1["status"] == "COMPLETED"
        assert stored1["parameters"]["requests"] == [
            {"doi": "10.1038/s41467-019-08805-x", "title": None}
        ]
        assert stored1["parameters"]["browser_enabled"] is True
        assert stored1["parameters"]["browser_profile"] == "an-test-prof"
        assert (
            Path(stored1["parameters"]["library"]).resolve()
            == ctx.library.root.resolve()
        )
        cfg1 = captured[-1]["browser_config"]
        assert isinstance(cfg1, BrowserAccessConfig)
        assert cfg1.profile_name == "an-test-prof"
        assert cfg1.interactive is True
        assert cfg1.wait_for_interaction is True
        assert cfg1.interaction_timeout == 180.0
        assert captured[-1]["browser_session"] is None

        # 2. Legacy string browser_session maps cleanly to BrowserAccessConfig
        job2 = p.submit_standalone_si(
            "10.1038/s41467-019-08805-x",
            browser_session="legacy-prof",
            interaction_timeout=45,
        )
        wait_job(ctx.jobs, job2["id"])
        cfg2 = captured[-1]["browser_config"]
        assert isinstance(cfg2, BrowserAccessConfig)
        assert cfg2.profile_name == "legacy-prof"
        assert cfg2.interaction_timeout == 45.0

        # 3. Live BrowserSession object passes straight through and is never persisted
        live_session = SimpleNamespace(tag="live-session", pump_events=lambda: None)
        job3 = p.submit_standalone_si(
            "10.1038/s41467-019-08805-x",
            browser_session=live_session,
        )
        stored3 = wait_job(ctx.jobs, job3["id"])
        assert captured[-1]["browser_session"] is live_session
        assert captured[-1]["browser_config"] is None
        assert "live-session" not in str(stored3["parameters"])


def test_standalone_si_recovery_from_persistence_incomplete_interrupted_and_mixed(
    tmp_path, monkeypatch
):
    import hashlib
    import json

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.services.standalone_supplements import (
        StandaloneSupplementService,
    )
    from aletheia_nexus.services.supplement_inventory import (
        reconcile_delivery,
        reconcile_inventory,
        record_delivery,
        record_source,
    )
    from aletheia_nexus.workbench.web.components.recovery_dialog import SCOPE_LABELS

    assert SCOPE_LABELS["inventory_repair"] == "仅重建本地 SI 清单"

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)

        # Never enter main acquisition in standalone SI recovery
        monkeypatch.setattr(
            batch,
            "_acquire_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("standalone SI must not fetch main")
            ),
        )

        # Helper to seed a real standalone SI file + .standalone.json on disk
        def seed_standalone_file(doi: str, filename: str, content: bytes):
            doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]
            doi_dir = ctx.library.root / "SI" / "independent" / doi_hash
            doi_dir.mkdir(parents=True, exist_ok=True)
            file_path = doi_dir / filename
            file_path.write_bytes(content)
            fsha = sha256_file(file_path)
            url = f"https://example.org/{filename}"
            url_sha = hashlib.sha256(url.encode()).hexdigest()
            rec_id = (
                "si_"
                + hashlib.sha256(
                    f"{doi}:SUPPLEMENT:{url_sha}:{fsha}".encode()
                ).hexdigest()[:24]
            )
            rec_path = doi_dir / f"{rec_id}.standalone.json"
            rec_path.write_text(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/standalone-attachment-source/v1",
                        "id": rec_id,
                        "doi": doi,
                        "title": None,
                        "association_status": "DOI_ONLY",
                        "main_pdf": None,
                        "role": "SUPPLEMENT",
                        "sha256": fsha,
                        "file_name": filename,
                        "source_url_sha256": url_sha,
                        "source_url": url,
                    }
                ),
                encoding="utf-8",
            )
            cand = {"role": "SUPPLEMENT", "url": url, "label": filename}
            sources: list[dict] = []
            record_source(
                sources,
                "article",
                "official_article",
                {"status": "DISCOVERED"},
                items=[cand],
            )
            inv = reconcile_inventory(doi, sources, [cand])
            delivs: list[dict] = []
            record_delivery(
                delivs,
                cand,
                {
                    "status": "SAVED",
                    "sha256": fsha,
                    "path": str(file_path),
                    "source_record": str(rec_path),
                },
            )
            prior_inv = reconcile_delivery(inv, delivs)
            return doi_dir, file_path, rec_path, prior_inv

        # Case 1: PERSISTENCE_INCOMPLETE -> local inventory repair with ZERO network calls
        doi_pi = "10.1000/standalone-pi"
        doi_dir_pi, _file_pi, rec_pi, prior_inv_pi = seed_standalone_file(
            doi_pi, "si_data_1.csv", b"a,b\n1,2\n"
        )
        parent_pi = ctx.jobs.submit(
            "si_acquisition",
            "独立 SI 获取（1 篇）",
            [{"doi": doi_pi, "title": doi_pi}],  # legacy title == doi
            lambda _t: {
                "status": "PERSISTENCE_INCOMPLETE",
                "persistence_incomplete": True,
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
                "items": [
                    {
                        "status": "PERSISTENCE_INCOMPLETE",
                        "doi": doi_pi,
                        "title": doi_pi,
                        "items": [
                            {
                                "status": "SAVED",
                                "role": "SUPPLEMENT",
                                "path": str(_file_pi),
                                "sha256": sha256_file(_file_pi),
                                "source_record": str(rec_pi),
                            }
                        ],
                        "inventory": prior_inv_pi,
                        "inventory_persisted": False,
                        "inventory_path": None,
                        "main_status": "NOT_REQUESTED",
                        "association_status": "DOI_ONLY",
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [{"doi": doi_pi, "title": doi_pi}],
                "max_files": 20,
                "max_bytes": 100 * 1024 * 1024,
                "include_peer_review": False,
            },
        )
        wait_job(ctx.jobs, parent_pi["id"])

        prev_pi = p.retry_preview(parent_pi["id"])
        assert prev_pi["recovery_mode"] == "standalone_si"
        assert prev_pi["main_status"] == "NOT_REQUESTED"
        assert prev_pi["association_status"] == "DOI_ONLY"
        row_pi = prev_pi["rows"][0]
        assert row_pi["category"] == "SI_INCOMPLETE"
        assert row_pi["local_repair_only"] is True
        assert row_pi["inventory_rebuilt_needed"] is True
        assert row_pi["reused_count"] == 1
        assert row_pi["request"]["title"] is None  # title == doi normalized!

        # Intercept historical illegal parameter override
        with pytest.raises(ValueError, match="1 到 100"):
            p.submit_retry(
                prev_pi,
                [row_pi["id"]],
                parameters={**prev_pi["options"], "max_files": 500},
                workflow=p.default_workflow(),
            )

        # Submit real local inventory repair (zero network!)
        monkeypatch.setattr(
            StandaloneSupplementService,
            "acquire",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("local repair must not hit network")
            ),
        )
        child_pi = p.submit_retry(
            prev_pi,
            [row_pi["id"]],
            parameters={**prev_pi["options"], "local_repair_only": True},
            workflow=p.default_workflow(),
            recovery_scope="inventory_repair",
        )
        done_pi = wait_job(ctx.jobs, child_pi["id"])
        assert done_pi["kind"] == "si_acquisition"
        assert done_pi["status"] == "COMPLETED"
        assert done_pi["resume_of"] == parent_pi["id"]
        assert done_pi["parameters"]["recovery_scope"] == "inventory_repair"
        assert done_pi["result"]["main_status"] == "NOT_REQUESTED"
        assert done_pi["result"]["association_status"] == "DOI_ONLY"
        assert done_pi["result"]["inventory_rebuilt"] is True
        assert done_pi["result"]["reused_count"] == 1
        assert done_pi["result"]["saved_count"] == 0
        assert done_pi["result"]["needs_network"] is False
        rebuilt_inv = (
            doi_dir_pi
            / "json"
            / f"{hashlib.sha256(doi_pi.encode()).hexdigest()[:16]}.si-inventory.json"
        )
        assert rebuilt_inv.is_file()

        # Re-open retry_preview after repair -> COMPLETE (cannot retry)
        after_prev = p.retry_preview(done_pi["id"])
        assert after_prev["rows"][0]["category"] == "COMPLETE"
        assert after_prev["rows"][0]["can_retry"] is False

        # Case 2: Tampering between preview and submit must be rejected
        rec_pi.unlink()
        with pytest.raises(ValueError, match="重新打开恢复预览"):
            p.submit_retry(
                prev_pi,
                [row_pi["id"]],
                parameters={**prev_pi["options"], "local_repair_only": True},
                workflow=p.default_workflow(),
            )

        # Case 3: INTERRUPTED parent job (result=None, records carry progress) & multi-DOI mixed batch
        doi_int = "10.1000/standalone-interrupted"
        doi_bad = "10.1000/standalone-corrupt"
        seed_standalone_file(doi_int, "int_1.csv", b"x,y\n3,4\n")
        bad_dir, _bad_f, bad_rec, _bad_inv = seed_standalone_file(
            doi_bad, "bad_1.csv", b"z\n9\n"
        )
        bad_rec.write_text("{broken-json", encoding="utf-8")

        int_job = ctx.jobs.submit(
            "si_acquisition",
            "中断的独立 SI 任务",
            [{"doi": doi_int}, {"doi": doi_bad}],
            lambda _t: {"status": "COMPLETED"},
            parameters={
                "library": str(ctx.library.root),
                "requests": [{"doi": doi_int}, {"doi": doi_bad}],
            },
        )
        wait_job(ctx.jobs, int_job["id"])
        ctx.jobs._update(
            int_job["id"],
            status="INTERRUPTED",
            result=None,
            records=[{"item_id": doi_int, "status": "PARTIAL", "doi": doi_int}],
        )
        mixed_prev = p.retry_preview(int_job["id"])
        by_doi = {r["doi"]: r for r in mixed_prev["rows"]}
        assert by_doi[doi_int]["category"] == "SI_INCOMPLETE"
        assert by_doi[doi_int]["can_retry"] is True
        assert by_doi[doi_bad]["category"] == "NEEDS_REVIEW"
        assert by_doi[doi_bad]["can_retry"] is False

        # Mock acquire on StandaloneSupplementService for doi_int network repair
        monkeypatch.undo()
        monkeypatch.setattr(
            batch,
            "_acquire_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("standalone SI must not fetch main")
            ),
        )
        monkeypatch.setattr(
            StandaloneSupplementService,
            "acquire",
            lambda self, doi, **kw: {
                "status": "COMPLETED",
                "doi": doi,
                "items": [{"status": "REUSED", "role": "SUPPLEMENT"}],
                "reused_count": 1,
                "saved_count": 0,
                "inventory_persisted": True,
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
            },
        )
        child_int = p.submit_retry(
            mixed_prev,
            [by_doi[doi_int]["id"]],
            parameters=mixed_prev["options"],
            workflow=p.default_workflow(),
        )
        done_int = wait_job(ctx.jobs, child_int["id"])
        assert done_int["status"] == "COMPLETED"
        assert done_int["result"]["main_status"] == "NOT_REQUESTED"


def test_bound_submit_retry_rejects_pre_submit_si_tampering_and_inventory_repair(
    tmp_path,
):
    from dataclasses import asdict

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.supplements import _receipt_path

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/pre-submit-tamper",
            title="Bound Tamper",
            folder="分类",
        )
        pdf = Path(paper["pdf_path"])
        gate = validate_parser_input(pdf)
        req = PaperRequest(
            doi="10.1000/pre-submit-tamper", title="Bound Tamper", folder="分类"
        )
        ckpt = (
            ctx.acquisition.state_dir / "checkpoints" / "bound-tamper.checkpoint.json"
        )
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            '{"schema":"aletheia-nexus/access-batch-checkpoint/v1","records":{"'
            + req.batch_key
            + '":{"doi":"10.1000/pre-submit-tamper","status":"VERIFIED","verified_path":"'
            + str(pdf).replace("\\", "\\\\")
            + '","sha256":"'
            + gate.pdf_sha256
            + '","sidecar_sha256":"'
            + gate.sidecar_sha256
            + '"}}}',
            encoding="utf-8",
        )
        si_dir = pdf.parent / "SI"
        si_dir.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{pdf.stem}__SI-01.csv"
        si_file.write_text("k,v\n1,1\n", encoding="utf-8")
        ctx.library.scan()
        rec_path = _receipt_path(si_file)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            '{"schema":"aletheia-nexus/attachment-source/v1","role":"SUPPLEMENT","status":"SAVED","sha256":"'
            + sha256_file(si_file)
            + '","parent":{"article_id":"'
            + gate.article_id
            + '","pdf_sha256":"'
            + gate.pdf_sha256
            + '","sidecar_sha256":"'
            + gate.sidecar_sha256
            + '","doi":"10.1000/pre-submit-tamper"}}',
            encoding="utf-8",
        )
        ctx.library.register_attachment(
            pdf, si_file, role="SUPPLEMENT", source_record=rec_path
        )

        parent = ctx.jobs.submit(
            "acquisition",
            "Bound SI parent",
            [asdict(req)],
            lambda _t: {
                "status": "PARTIAL",
                "checkpoint": str(ckpt),
                "items": [
                    {
                        "request": asdict(req),
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": "PARTIAL",
                        "pdf": str(pdf),
                        "supplements": {
                            "status": "PARTIAL",
                            "items": [
                                {
                                    "status": "SAVED",
                                    "role": "SUPPLEMENT",
                                    "path": str(si_file),
                                    "sha256": sha256_file(si_file),
                                    "source_record": str(rec_path),
                                }
                            ],
                        },
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [asdict(req)],
                "options": {"include_si": True},
                "checkpoint": str(ckpt),
            },
        )
        wait_job(ctx.jobs, parent["id"])
        p = AcquirePresenter(app_ctx.lease)
        preview = p.retry_preview(parent["id"])
        row = preview["rows"][0]
        assert row["can_retry"] is True

        # Reject inventory_repair on bound job
        with pytest.raises(ValueError, match="inventory_repair"):
            p.submit_retry(
                preview,
                [row["id"]],
                parameters={**p.default_parameters(), "include_si": True},
                workflow=p.default_workflow(),
                recovery_scope="inventory_repair",
            )

        # Delete receipt between preview and submit -> must reject before queuing
        rec_path.unlink()
        with pytest.raises(ValueError, match="重新打开恢复预览"):
            p.submit_retry(
                preview,
                [row["id"]],
                parameters={**p.default_parameters(), "include_si": True},
                workflow=p.default_workflow(),
                recovery_scope="si_only",
            )


def test_submit_retry_out_of_order_selected_ids_and_post_preview_file_tampering(
    tmp_path, monkeypatch
):
    import hashlib
    import json
    from dataclasses import asdict

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.standalone_supplements import (
        StandaloneSupplementService,
    )
    from aletheia_nexus.services.supplements import _receipt_path

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)

        # 1. Standalone SI out-of-order selected_ids + post-preview file tampering
        def _seed_si(doi: str, filename: str, body: bytes):
            doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]
            doi_dir = ctx.library.root / "SI" / "independent" / doi_hash
            doi_dir.mkdir(parents=True, exist_ok=True)
            fp = doi_dir / filename
            fp.write_bytes(body)
            fsha = sha256_file(fp)
            url = f"https://example.org/{filename}"
            url_sha = hashlib.sha256(url.encode()).hexdigest()
            rec_id = (
                "si_"
                + hashlib.sha256(
                    f"{doi}:SUPPLEMENT:{url_sha}:{fsha}".encode()
                ).hexdigest()[:24]
            )
            rp = doi_dir / f"{rec_id}.standalone.json"
            rp.write_text(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/standalone-attachment-source/v1",
                        "id": rec_id,
                        "doi": doi,
                        "title": None,
                        "association_status": "DOI_ONLY",
                        "main_pdf": None,
                        "role": "SUPPLEMENT",
                        "sha256": fsha,
                        "file_name": filename,
                        "source_url_sha256": url_sha,
                        "source_url": url,
                    }
                ),
                encoding="utf-8",
            )
            return fp, rp

        doi_a = "10.1000/order-a"
        doi_b = "10.1000/order-b"
        fp_a, _rp_a = _seed_si(doi_a, "a.csv", b"k,v\na,1\n")
        _fp_b, _rp_b = _seed_si(doi_b, "b.csv", b"k,v\nb,2\n")

        parent_si = ctx.jobs.submit(
            "si_acquisition",
            "Multi DOI parent",
            [{"doi": doi_a}, {"doi": doi_b}],
            lambda _t: {
                "status": "PARTIAL",
                "items": [
                    {"doi": doi_a, "status": "PARTIAL"},
                    {"doi": doi_b, "status": "PARTIAL"},
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [{"doi": doi_a}, {"doi": doi_b}],
            },
        )
        wait_job(ctx.jobs, parent_si["id"])

        prev_si = p.retry_preview(parent_si["id"])
        row_a, row_b = prev_si["rows"]
        assert row_a["doi"] == doi_a and row_b["doi"] == doi_b

        monkeypatch.setattr(
            StandaloneSupplementService,
            "recover_many",
            lambda self, reqs, **kw: {
                "status": "COMPLETED",
                "items": [],
                "main_status": "NOT_REQUESTED",
                "association_status": "DOI_ONLY",
            },
        )
        # Reversed selected_ids [row_b, row_a] must align cleanly without DOI mismatch
        child_ok = p.submit_retry(
            prev_si,
            [row_b["id"], row_a["id"]],
            parameters=prev_si["options"],
            workflow=p.default_workflow(),
        )
        done_ok = wait_job(ctx.jobs, child_ok["id"])
        assert done_ok["status"] == "COMPLETED"

        # Tamper physical SI file content on disk after preview -> must reject submit_retry!
        fp_a.write_bytes(b"k,v\ntampered,999\n")
        with pytest.raises(ValueError, match="重新打开恢复预览"):
            p.submit_retry(
                prev_si,
                [row_b["id"], row_a["id"]],
                parameters=prev_si["options"],
                workflow=p.default_workflow(),
            )

        # 2. Bound mode post-preview physical SI file tampering -> must reject submit_retry!
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/bound-file-tamper",
            title="Bound File Tamper",
            folder="分类",
        )
        pdf = Path(paper["pdf_path"])
        gate = validate_parser_input(pdf)
        req = PaperRequest(
            doi="10.1000/bound-file-tamper", title="Bound File Tamper", folder="分类"
        )
        ckpt = (
            ctx.acquisition.state_dir
            / "checkpoints"
            / "bound-file-tamper.checkpoint.json"
        )
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {
                        req.batch_key: {
                            "doi": req.doi,
                            "status": "VERIFIED",
                            "verified_path": str(pdf),
                            "sha256": gate.pdf_sha256,
                            "sidecar_sha256": gate.sidecar_sha256,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        si_dir = pdf.parent / "SI"
        si_dir.mkdir(parents=True, exist_ok=True)
        bound_si = si_dir / f"{pdf.stem}__SI-01.csv"
        bound_si.write_bytes(b"k,v\n1,1\n")
        ctx.library.scan()
        bound_rp = _receipt_path(bound_si)
        bound_rp.parent.mkdir(parents=True, exist_ok=True)
        bound_rp.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "status": "SAVED",
                    "sha256": sha256_file(bound_si),
                    "parent": {
                        "article_id": gate.article_id,
                        "pdf_sha256": gate.pdf_sha256,
                        "sidecar_sha256": gate.sidecar_sha256,
                        "doi": req.doi,
                    },
                }
            ),
            encoding="utf-8",
        )
        ctx.library.register_attachment(
            pdf, bound_si, role="SUPPLEMENT", source_record=bound_rp
        )

        parent_bound = ctx.jobs.submit(
            "acquisition",
            "Bound file tamper parent",
            [asdict(req)],
            lambda _t: {
                "status": "PARTIAL",
                "checkpoint": str(ckpt),
                "items": [
                    {
                        "request": asdict(req),
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": "PARTIAL",
                        "pdf": str(pdf),
                        "supplements": {
                            "status": "PARTIAL",
                            "items": [
                                {
                                    "status": "SAVED",
                                    "role": "SUPPLEMENT",
                                    "path": str(bound_si),
                                    "sha256": sha256_file(bound_si),
                                    "source_record": str(bound_rp),
                                }
                            ],
                        },
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [asdict(req)],
                "options": {"include_si": True},
                "checkpoint": str(ckpt),
            },
        )
        wait_job(ctx.jobs, parent_bound["id"])
        bound_prev = p.retry_preview(parent_bound["id"])
        bound_row = bound_prev["rows"][0]
        assert bound_row["can_retry"] is True

        # Corrupt physical SI file after preview (receipt stays intact) -> must reject before queuing
        bound_si.write_bytes(b"k,v\ncorrupted,0\n")
        with pytest.raises(ValueError, match="重新打开恢复预览"):
            p.submit_retry(
                bound_prev,
                [bound_row["id"]],
                parameters={**p.default_parameters(), "include_si": True},
                workflow=p.default_workflow(),
                recovery_scope="si_only",
            )


def test_si_acquisition_paper_ids_recovery_preview_submit_retry_end_to_end(
    tmp_path, monkeypatch
):
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.workbench import supplements

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)

        paper_root = make_verified_paper(
            ctx.library,
            doi="10.1000/paper-ids-root",
            title="Root Library Paper",
            folder="",
        )
        paper_sub = make_verified_paper(
            ctx.library,
            doi="10.1000/paper-ids-sub",
            title="Subfolder Library Paper",
            folder="催化",
        )

        parent = ctx.jobs.submit(
            "si_acquisition",
            "库内论文补取 SI",
            [{"id": paper_root["id"]}, {"id": paper_sub["id"]}],
            lambda _t: {
                "status": "FAILED",
                "items": [
                    {"paper_id": paper_root["id"], "status": "FAILED", "items": []},
                    {"paper_id": paper_sub["id"], "status": "FAILED", "items": []},
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "paper_ids": [paper_root["id"], paper_sub["id"]],
                "max_files": 15,
                "max_bytes": 50 * 1024 * 1024,
                "include_peer_review": True,
                "browser_enabled": False,
                "browser_profile": "an-paper-ids",
                "browser_session": "an-paper-ids",
            },
        )
        wait_job(ctx.jobs, parent["id"])

        monkeypatch.setattr(
            batch,
            "_acquire_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("paper_ids si_only recovery must not fetch main PDF")
            ),
        )
        si_calls: list[Path] = []

        def fake_acquire_si(source_pdf, *a, **k):
            si_calls.append(Path(source_pdf))
            return {
                "status": "SI_NOT_FOUND",
                "items": [],
                "truncated": False,
                "errors": [],
                "inventory": {"discovery": {"status": "CHECKED", "issues": []}},
            }

        monkeypatch.setattr(supplements, "acquire_supplements", fake_acquire_si)

        prev = p.retry_preview(parent["id"])
        assert "recovery_mode" not in prev
        assert len(prev["rows"]) == 2
        assert all(r["main_verified"] is True for r in prev["rows"])
        assert all(r["category"] == "SI_INCOMPLETE" for r in prev["rows"])
        assert prev["rows"][0]["folder"] == ""

        # Explicit illegal caller parameter must still fail acquisition_recipe validation
        with pytest.raises(ValueError, match="unsupported acquisition options"):
            p.submit_retry(
                prev,
                [r["id"] for r in prev["rows"]],
                parameters={"unsupported_flag": True},
                workflow={**p.default_workflow(), "auto_parse": False},
                recovery_scope="si_only",
            )

        # Real end-to-end submit_retry -> wait_job without mocking acquisition_recipe
        child = p.submit_retry(
            prev,
            [r["id"] for r in prev["rows"]],
            parameters={},
            workflow={**p.default_workflow(), "auto_parse": False},
            recovery_scope="si_only",
        )
        done = wait_job(ctx.jobs, child["id"])
        assert done["status"] == "COMPLETED"
        assert done["resume_of"] == parent["id"]
        assert done["parameters"]["recovery_scope"] == "si_only"
        assert done["parameters"]["max_si_files"] == 15
        assert done["parameters"]["si_max_bytes"] == 50 * 1024 * 1024
        # The failed job explicitly disabled browser use. A stale session
        # name must not re-enable it when retrying without new settings.
        assert done["parameters"]["browser_allowed"] is False
        assert done["parameters"]["browser_enabled"] is False
        assert done["parameters"]["browser_profile"] is None
        assert "profile_name" not in done["parameters"].get("browser", {})
        assert {path.resolve() for path in si_calls} == {
            Path(paper_root["pdf_path"]).resolve(),
            Path(paper_sub["pdf_path"]).resolve(),
        }


def test_recovery_dialog_standalone_browser_choices_respects_profile_root(tmp_path):
    """Standalone recovery dialog browser selector uses configured profile_root rather than host defaults."""
    from types import SimpleNamespace

    from aletheia_nexus.workbench.web.components.recovery_dialog import (
        resolve_standalone_browser_choices,
    )

    ws_profiles = tmp_path / "ws_profiles"
    (ws_profiles / "ws-prof-a").mkdir(parents=True)
    (ws_profiles / "ws-prof-b").mkdir(parents=True)

    override_profiles = tmp_path / "override_profiles"
    (override_profiles / "override-prof").mkdir(parents=True)

    fake_presenter = SimpleNamespace(
        default_parameters=lambda: {
            "browser": {"profile_root": str(ws_profiles), "profile_name": "default"}
        }
    )

    choices_from_ctx = resolve_standalone_browser_choices(
        fake_presenter,
        {"max_si_files": 20},
        {"browser_profile": "default"},
        selected_profile="ws-prof-a",
    )
    assert "ws-prof-a" in choices_from_ctx["options"]
    assert "ws-prof-b" in choices_from_ctx["options"]
    assert Path(choices_from_ctx["root"]) == ws_profiles

    choices_from_preview = resolve_standalone_browser_choices(
        fake_presenter,
        {"browser": {"profile_root": str(ws_profiles)}},
        {"profile_root": str(override_profiles), "browser_profile": "override-prof"},
    )
    assert "override-prof" in choices_from_preview["options"]
    assert "ws-prof-a" not in choices_from_preview["options"]
    assert Path(choices_from_preview["root"]) == override_profiles


def test_recovery_dialog_format_resolved_item_diagnostics_sanitized_and_bound_force_recheck(
    tmp_path, monkeypatch
):
    from dataclasses import asdict

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench import supplements
    from aletheia_nexus.workbench.web.components.recovery_dialog import (
        format_resolved_item_diagnostics,
    )

    diags = format_resolved_item_diagnostics(
        {
            "category": "NEEDS_REVIEW",
            "resolved_items": [
                {
                    "path": "C:/lib/SI/independent/abc/a.csv",
                    "role": "SUPPLEMENT",
                    "valid": False,
                    "file_issue": "FILE_CONFLICT",
                    "receipt_issue": None,
                    "source_record": "C:/lib/SI/independent/abc/si_1.standalone.json",
                    "conflict_reason": "https://publisher.test/file?token=secret PrivateSDKClass",
                },
                {
                    "historical_path": "C:/lib/SI/independent/abc/b.csv",
                    "role": "DATA",
                    "valid": False,
                    "file_issue": None,
                    "receipt_issue": "MISSING_RECEIPT",
                    "source_record": None,
                },
            ],
        }
    )
    assert len(diags) == 2
    assert diags[0]["filename"] == "a.csv"
    assert diags[0]["file_issue"] == "FILE_CONFLICT"
    assert diags[0]["receipt_label"] == "回执正常"
    assert "https://" not in diags[0]["conflict_reason"]
    assert "token=" not in diags[0]["conflict_reason"]
    assert "PrivateSDKClass" not in diags[0]["conflict_reason"]
    assert diags[1]["filename"] == "b.csv"
    assert diags[1]["receipt_issue"] == "MISSING_RECEIPT"
    assert diags[1]["receipt_label"] == "来源回执缺失"

    # Bound force_recheck_si on COMPLETE SI_NOT_FOUND row routes to si_only without fetching main
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/force-recheck-bound",
            title="Force Recheck Bound",
            folder="催化",
        )
        pdf = Path(paper["pdf_path"])
        gate = validate_parser_input(pdf)
        req = PaperRequest(
            doi="10.1000/force-recheck-bound",
            title="Force Recheck Bound",
            folder="催化",
        )
        ckpt = ctx.acquisition.state_dir / "checkpoints" / "recheck.checkpoint.json"
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        ckpt.write_text(
            '{"schema":"aletheia-nexus/access-batch-checkpoint/v1","records":{"'
            + req.batch_key
            + '":{"doi":"10.1000/force-recheck-bound","status":"VERIFIED","verified_path":"'
            + str(pdf).replace("\\", "\\\\")
            + '","sha256":"'
            + gate.pdf_sha256
            + '","sidecar_sha256":"'
            + gate.sidecar_sha256
            + '"}}}',
            encoding="utf-8",
        )
        job = ctx.jobs.submit(
            "acquisition",
            "Completed SI_NOT_FOUND parent",
            [asdict(req)],
            lambda _t: {
                "status": "COMPLETED",
                "checkpoint": str(ckpt),
                "items": [
                    {
                        "request": asdict(req),
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": "SI_NOT_FOUND",
                        "pdf": str(pdf),
                        "supplements": {
                            "status": "SI_NOT_FOUND",
                            "truncated": False,
                            "inventory": {
                                "discovery": {"status": "CHECKED", "issues": []}
                            },
                        },
                    }
                ],
            },
            parameters={
                "library": str(ctx.library.root),
                "requests": [asdict(req)],
                "options": {"include_si": True},
                "checkpoint": str(ckpt),
            },
        )
        wait_job(ctx.jobs, job["id"])

        monkeypatch.setattr(
            batch,
            "_acquire_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError(
                    "force_recheck_si must not re-download verified main PDF"
                )
            ),
        )
        monkeypatch.setattr(
            supplements,
            "acquire_supplements",
            lambda *a, **k: {
                "status": "SI_NOT_FOUND",
                "items": [],
                "truncated": False,
                "errors": [],
                "inventory": {"discovery": {"status": "CHECKED", "issues": []}},
            },
        )
        p = AcquirePresenter(app_ctx.lease)
        prev = p.retry_preview(job["id"], force_recheck_si=True)
        row = prev["rows"][0]
        assert row["category"] == "COMPLETE"
        assert row["can_retry"] is True
        child = p.submit_retry(
            prev,
            [row["id"]],
            parameters={
                **p.default_parameters(),
                "include_si": True,
                "force_recheck_si": True,
                "local_repair_only": False,
            },
            workflow={**p.default_workflow(), "auto_parse": False},
        )
        done = wait_job(ctx.jobs, child["id"])
        assert done["status"] == "COMPLETED"
        assert done["parameters"]["recovery_scope"] == "si_only"
        assert "local_repair_only" not in done["parameters"]
