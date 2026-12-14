"""Layer 1 unit tests for AcquirePresenter: preview, disambiguation, placement, SI, and presets."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from an_testkit.pdf import pdf_bytes, write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.workbench.acquisition import normalize_request
from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
    AcquirePresenter,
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
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        ws = ctx.workspace
        observed_translation = []

        pdf_path = tmp_path / "sample.pdf"
        write_pdf(pdf_path)
        imported = ctx.library.import_pdf(pdf_path, title="Nickel Alloy Catalyst")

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
    from aletheia_nexus.ui_cli import create_context

    lib_dir = tmp_path / "lib"
    ws_dir = tmp_path / "ws"
    idx_dir = (tmp_path / "separate_index") if separate_index else None
    lib_dir.mkdir(parents=True, exist_ok=True)
    raw_ctx = create_context(lib_dir, ws_dir, library_state_dir=idx_dir)
    try:
        assert raw_ctx.library.state_dir != raw_ctx.acquisition.state_dir

        def fake_acquire_item(value, *, output_dir, **kwargs):
            req = value if isinstance(value, PaperRequest) else PaperRequest(doi=str(value))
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
        p = AcquirePresenter(raw_ctx.lease())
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
            raw_ctx.acquisition.state_dir / "checkpoints" / f"{job['id']}.checkpoint.json"
        ).resolve()
        assert ckpt_path == expected_ckpt
        assert ckpt_path.is_relative_to(raw_ctx.acquisition.state_dir.resolve())
        assert not ckpt_path.is_relative_to(raw_ctx.library.state_dir.resolve())
        assert ckpt_path.is_file()

        refreshed = p.submit_refresh_acquisition(job["id"])
        refreshed_stored = wait_job(raw_ctx.jobs, refreshed["id"])
        assert refreshed_stored["status"] == "COMPLETED"
        r_ckpt = Path(refreshed_stored["parameters"]["checkpoint"]).resolve()
        assert r_ckpt == (
            raw_ctx.acquisition.state_dir
            / "checkpoints"
            / f"{refreshed['id']}.checkpoint.json"
        ).resolve()
        assert r_ckpt != ckpt_path
    finally:
        raw_ctx.jobs.close(wait=True)
        raw_ctx.research.close()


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
    from aletheia_nexus.ui_cli import create_context
    from aletheia_nexus.workbench import supplements

    lib_dir = tmp_path / "lib"
    ws_dir = tmp_path / "ws"
    idx_dir = tmp_path / "idx"
    lib_dir.mkdir(parents=True, exist_ok=True)
    raw_ctx = create_context(lib_dir, ws_dir, library_state_dir=idx_dir)
    try:
        doi1 = "10.1000/renamed-main"
        doi2 = "10.1000/cancelled-second"
        fetched_calls = []

        def fake_acquire_item(value, *, output_dir, **kwargs):
            req = value if isinstance(value, PaperRequest) else PaperRequest(doi=str(value))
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

        p = AcquirePresenter(raw_ctx.lease())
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
    finally:
        raw_ctx.jobs.close(wait=True)
        raw_ctx.research.close()


def test_recovery_dialog_needs_review_label_and_file_limit_preview_metrics(tmp_path):
    from dataclasses import asdict

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench.web.components.recovery_dialog import SCOPE_LABELS

    assert SCOPE_LABELS["needs_review"] == "存在需重新核对项（已禁止自动重下正文）"
    assert SCOPE_LABELS["needs_review"] != SCOPE_LABELS["main_failed"]

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(ctx.library, doi="10.1000/file-limit-preview", title="File Limit Paper", folder="分类")
        pdf = Path(paper["pdf_path"])
        gate = validate_parser_input(pdf)
        req = PaperRequest(doi="10.1000/file-limit-preview", title="File Limit Paper", folder="分类")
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
                            "items": [{"status": "SAVED", "role": "SUPPLEMENT", "path": str(si_file), "sha256": si_sha, "source_record": str(rec_file)}],
                        },
                    }
                ],
            },
            parameters={"library": str(ctx.library.root), "requests": [asdict(req)], "options": {"include_si": True}, "checkpoint": str(ckpt)},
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
