"""Tests for shared title rules, English cache/output validation, CAS protection, and budget recomputation."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import workbench_app_context

from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.workbench.title_rules import (
    classify_title_translation_state,
    needs_chinese_title,
    validate_target_title,
)
from aletheia_nexus.workbench.translation import TranslationService
from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
    title_translation_scope,
)


def _mock_response(translations: list[dict[str, str]]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": "completed",
            "usage": {"input_tokens": 120, "output_tokens": 60},
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps({"translations": translations}),
                        }
                    ],
                }
            ],
        },
    )


def test_shared_title_rules_and_library_untranslated_filter_consistency(tmp_path):
    assert (
        classify_title_translation_state({"title_original": ""}) == "MISSING_ORIGINAL"
    )
    assert (
        classify_title_translation_state({"title_original": "电催化还原研究"})
        == "CHINESE_ORIGINAL"
    )
    # Manual English title stays protected
    assert (
        classify_title_translation_state(
            {
                "title_original": "Selective CO2 reduction",
                "title_zh": "MOF-5",
                "translation": {"source": "manual", "confirmed": False},
            }
        )
        == "MANUAL_PROTECTED"
    )
    # Polluted machine English title needs Chinese translation
    assert (
        classify_title_translation_state(
            {
                "title_original": "Selective CO2 reduction",
                "title_zh": "Selective CO2 reduction",
                "translation": {"source": "model", "confirmed": False},
            }
        )
        == "NEEDS_CHINESE_TITLE"
    )
    assert (
        classify_title_translation_state(
            {
                "title_original": "Selective CO2 reduction",
                "title_zh": "选择性二氧化碳还原",
                "translation": {"source": "model", "confirmed": False},
            }
        )
        == "HAS_MACHINE_TITLE"
    )

    ok, err = validate_target_title(
        "Selective CO2 reduction", "Selective CO2 reduction", "zh-CN"
    )
    assert not ok and err == "untranslated_title_output"
    ok2, err2 = validate_target_title(
        "Selective CO2 reduction", "选择性 CO2 还原", "zh-CN"
    )
    assert ok2 and err2 is None

    lib = LibraryService(tmp_path / "lib")
    specs = [
        ("en_missing.pdf", "Electrocatalysis of CO2", None, None),
        (
            "en_polluted.pdf",
            "Oxidation of Methane",
            "Oxidation of Methane",
            {"source": "model", "confirmed": False},
        ),
        (
            "en_machine_zh.pdf",
            "Hydrogen Evolution Study",
            "析氢反应研究",
            {"source": "model", "confirmed": False},
        ),
        (
            "en_manual_en.pdf",
            "MOF Synthesis Protocol",
            "MOF-5",
            {"source": "manual", "confirmed": True},
        ),
        ("zh_orig.pdf", "高熵合金催化机理研究", None, None),
    ]
    ids = {}
    for idx, (fname, title, zh, trans) in enumerate(specs):
        p = tmp_path / fname
        write_pdf(p, width=200 + idx * 10, height=300)
        row = lib.import_pdf(p, title=title)
        if zh is not None:
            lib.update_metadata(row["id"], title_zh=zh, translation=trans)
        ids[fname] = row["id"]

    untranslated_ids = {r["id"] for r in lib.scan(untranslated=True)["items"]}
    expected_ids = {ids["en_missing.pdf"], ids["en_polluted.pdf"]}
    assert untranslated_ids == expected_ids
    for row in lib.scan()["items"]:
        assert (row["id"] in untranslated_ids) == needs_chinese_title(row)


def test_polluted_english_cache_ignored_and_untranslated_model_output_rejected(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    lib = LibraryService(tmp_path / "lib")
    p1 = tmp_path / "a.pdf"
    p2 = tmp_path / "b.pdf"
    write_pdf(p1, width=200, height=300)
    write_pdf(p2, width=210, height=300)
    r1 = lib.import_pdf(p1, title="Selective reduction of CO2 on Cu")
    r2 = lib.import_pdf(p2, title="TiO2 / Cu2O")

    calls = []

    def handler(request):
        body = json.loads(request.content)
        payload = json.loads(body["input"][0]["content"][0]["text"])
        calls.append(payload)
        return _mock_response(
            [
                {"id": r1["id"], "title": "Cu 上 CO2 的选择性还原"},
                {"id": r2["id"], "title": "TiO2 / Cu2O"},  # untranslated!
            ]
        )

    svc = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(handler)
    )
    opts = svc.estimate([r1["id"]])["options"]

    # Seed a polluted English-only cache file for r1
    key = svc._key("Selective reduction of CO2 on Cu", opts)
    cache_dir = Path(svc.directory) / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"{key}.json").write_text(
        json.dumps(
            {
                "original": "Selective reduction of CO2 on Cu",
                "title": "Selective reduction of CO2 on Cu",
                "cache_key": key,
                "target_language": "zh-CN",
            }
        ),
        encoding="utf-8",
    )

    # Polluted cache must NOT be hit
    est = svc.estimate([r1["id"], r2["id"]])
    assert est["cached"] == []
    assert set(est["pending"]) == {r1["id"], r2["id"]}

    receipt = svc.translate([r1["id"], r2["id"]], consent=True)
    assert len(calls) == 1
    assert receipt["status"] == "PARTIAL"
    by_id = {item["id"]: item for item in receipt["items"]}
    assert by_id[r1["id"]]["status"] == "TRANSLATED"
    assert lib.get(r1["id"])["title_zh"] == "Cu 上 CO2 的选择性还原"

    # r2 failed with untranslated_title_output, no cache written, no title_zh written
    assert by_id[r2["id"]]["status"] == "FAILED"
    assert by_id[r2["id"]]["error"] == "untranslated_title_output"
    assert by_id[r2["id"]]["formula_hint"] is True
    assert "人工核对" in by_id[r2["id"]]["detail"]
    assert lib.get(r2["id"])["title_zh"] == ""
    r2_key = svc._key("TiO2 / Cu2O", opts)
    assert not (cache_dir / f"{r2_key}.json").exists()


def test_replace_translation_cas_concurrency_and_explicit_manual_override(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    lib = LibraryService(tmp_path / "lib")
    p1 = tmp_path / "p1.pdf"
    p2 = tmp_path / "p2.pdf"
    write_pdf(p1, width=200, height=300)
    write_pdf(p2, width=220, height=300)
    r1 = lib.import_pdf(p1, title="Electrochemical ammonia synthesis")
    r2 = lib.import_pdf(p2, title="Catalytic nitrogen fixation")

    svc = TranslationService(lib, tmp_path / "ws")
    svc.edit(r1["id"], "人工旧译名一", confirmed=True)
    svc.edit(r2["id"], "人工旧译名二", confirmed=True)

    # Default update_metadata still refuses automatic overwrite
    with pytest.raises(ValueError, match="confirmed/manual"):
        lib.update_metadata(
            r1["id"], title_zh="无意覆盖", translation={"source": "model"}
        )

    # replace_translation refuses manual override when allow_override_manual=False
    snap1 = lib.get(r1["id"])
    with pytest.raises(ValueError, match="confirmed/manual"):
        lib.replace_translation(
            r1["id"],
            title_zh="模型译名",
            translation={"source": "model", "confirmed": False, "updated_at": "t-new"},
            expected_title_zh=snap1["title_zh"],
            expected_translation_updated_at=snap1["translation"]["updated_at"],
            allow_override_manual=False,
        )

    # Mid-flight concurrent edit wins even when override_manual=True!
    def mid_flight_handler(request):
        # User manually edits r1 while the remote HTTP request is in-flight
        svc.edit(r1["id"], "并发期间新人工译名", confirmed=True)
        return _mock_response(
            [
                {"id": r1["id"], "title": "电化学合成氨"},
                {"id": r2["id"], "title": "催化固氮"},
            ]
        )

    svc_live = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(mid_flight_handler)
    )
    est = svc_live.estimate([r1["id"], r2["id"]], force=True, override_manual=True)
    receipt = svc_live.translate(
        [r1["id"], r2["id"]],
        consent=True,
        force=True,
        override_manual=True,
        expected_snapshots=est["snapshots"],
    )
    by_id = {item["id"]: item for item in receipt["items"]}

    # r1 concurrent manual edit MUST win
    assert by_id[r1["id"]]["status"] == "CONCURRENT_MANUAL_EDIT"
    assert lib.get(r1["id"])["title_zh"] == "并发期间新人工译名"
    assert by_id[r1["id"]]["override_policy"] == {
        "force": True,
        "override_manual": True,
    }

    # r2 was not concurrently edited, so explicit override_manual=True succeeded
    assert by_id[r2["id"]]["status"] == "TRANSLATED"
    assert by_id[r2["id"]]["previous_title_zh"] == "人工旧译名二"
    assert by_id[r2["id"]]["previous_source"] == "manual"
    assert by_id[r2["id"]]["new_title_zh"] == "催化固氮"
    assert lib.get(r2["id"])["title_zh"] == "催化固氮"

    # Failed forced re-translation preserves existing title_zh
    def fail_handler(request):
        return httpx.Response(500, json={"error": "server error"})

    svc_fail = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(fail_handler)
    )
    failed = svc_fail.translate([r2["id"]], consent=True, force=True)
    assert failed["items"][0]["status"] == "FAILED"
    assert lib.get(r2["id"])["title_zh"] == "催化固氮"


def test_strict_boolean_validation_budget_recompute_and_zero_unauthorized_calls(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p1 = tmp_path / "p1.pdf"
        p2 = tmp_path / "p2.pdf"
        write_pdf(p1, width=200, height=300)
        write_pdf(p2, width=220, height=300)
        r1 = ctx.library.import_pdf(p1, title="Catalyst Stability One")
        r2 = ctx.library.import_pdf(p2, title="Catalyst Stability Two")

        # Strict boolean checks
        with pytest.raises(ValueError, match="force must be a boolean"):
            ctx.translation.estimate([r1["id"]], force="true")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="override_manual must be a boolean"):
            ctx.translation.translate([r1["id"]], override_manual=1)  # type: ignore[arg-type]

        # Seed valid machine translation + cache for r1
        calls = []

        def ok_handler(request):
            calls.append(request)
            return _mock_response([{"id": r1["id"], "title": "催化剂稳定性一"}])

        ctx.translation.transport = httpx.MockTransport(ok_handler)
        ctx.translation.translate([r1["id"]], consent=True)
        assert len(calls) == 1

        # Also protect r2 manually
        tp = TranslationPresenter(app_ctx.lease)
        tp.save_single_manual(r2["id"], "人工译名二", confirmed=True)

        # Default estimate (both switches OFF): 0 eligible, 0 pending, 0 planned_calls
        est_default = tp.estimate_batch([r1["id"], r2["id"]])
        assert est_default["eligible_ids"] == []
        assert est_default["has_machine_ids"] == [r1["id"]]
        assert est_default["protected_ids"] == [r2["id"]]
        assert est_default["estimate"]["planned_calls"] == 0

        # Switch 1 ON (force=True): bypasses cache, puts r1 into pending, r2 stays protected
        est_force = tp.estimate_batch([r1["id"], r2["id"]], force=True)
        assert est_force["eligible_ids"] == [r1["id"]]
        assert est_force["protected_ids"] == [r2["id"]]
        assert est_force["estimate"]["cached"] == []
        assert est_force["estimate"]["pending"] == [r1["id"]]
        assert est_force["estimate"]["planned_calls"] == 1

        # Switch 2 ON (override_manual=True): includes r2
        est_both = tp.estimate_batch(
            [r1["id"], r2["id"]], force=True, override_manual=True
        )
        assert set(est_both["eligible_ids"]) == {r1["id"], r2["id"]}
        assert est_both["manual_override_ids"] == [r2["id"]]
        assert set(est_both["estimate"]["pending"]) == {r1["id"], r2["id"]}

        # Zero unauthorized model calls when consent=False
        with pytest.raises(ValueError, match="明确勾选授权"):
            tp.submit_batch(
                [r1["id"], r2["id"]],
                consent=False,
                force=True,
                override_manual=True,
            )
        assert len(calls) == 1

        # Verify scope keys on title_translation_scope
        rows = [
            deepcopy(ctx.library.get(r1["id"])),
            deepcopy(ctx.library.get(r2["id"])),
        ]
        scope = title_translation_scope(
            rows, retranslate_machine=True, override_manual=False
        )
        assert scope["eligible_ids"] == [r1["id"]]
        assert scope["protected_ids"] == [r2["id"]]


def test_russian_and_chemical_formula_untranslated_outputs_never_contradict_candidate_rules(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    lib = LibraryService(tmp_path / "lib")
    p_ru = tmp_path / "ru.pdf"
    p_chem = tmp_path / "chem.pdf"
    write_pdf(p_ru, width=200, height=300)
    write_pdf(p_chem, width=210, height=300)
    r_ru = lib.import_pdf(p_ru, title="Электрокатализ на медных электродах")
    r_chem = lib.import_pdf(p_chem, title="C₆H₁₂O₆")

    def echo_handler(request):
        body = json.loads(request.content)
        payload = json.loads(body["input"][0]["content"][0]["text"])
        return _mock_response(
            [{"id": row["id"], "title": row["title"]} for row in payload["titles"]]
        )

    svc = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(echo_handler)
    )
    receipt = svc.translate([r_ru["id"], r_chem["id"]], consent=True)
    assert receipt["status"] == "PARTIAL"
    by_id = {item["id"]: item for item in receipt["items"]}

    # Both Russian and C₆H₁₂O₆ echoed without CJK must fail validation and never be cached
    assert by_id[r_ru["id"]]["status"] == "FAILED"
    assert by_id[r_ru["id"]]["error"] == "untranslated_title_output"
    assert by_id[r_ru["id"]]["formula_hint"] is False
    assert lib.get(r_ru["id"])["title_zh"] == ""

    assert by_id[r_chem["id"]]["status"] == "FAILED"
    assert by_id[r_chem["id"]]["error"] == "untranslated_title_output"
    assert by_id[r_chem["id"]]["formula_hint"] is True
    assert lib.get(r_chem["id"])["title_zh"] == ""

    # Both remain in needs_chinese_title until translated or manually confirmed
    assert needs_chinese_title(lib.get(r_ru["id"])) is True
    assert needs_chinese_title(lib.get(r_chem["id"])) is True

    # Manual entry promotes formula title to MANUAL_PROTECTED and removes it from candidates
    svc.edit(r_chem["id"], "C₆H₁₂O₆", confirmed=True)
    assert classify_title_translation_state(lib.get(r_chem["id"])) == "MANUAL_PROTECTED"
    assert needs_chinese_title(lib.get(r_chem["id"])) is False


def test_queued_translation_preserves_per_item_audit_rows_when_edited_or_removed_before_run(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p1 = tmp_path / "q1.pdf"
        p2 = tmp_path / "q2.pdf"
        write_pdf(p1, width=200, height=300)
        write_pdf(p2, width=220, height=300)
        r1 = ctx.library.import_pdf(p1, title="Queued Paper One")
        r2 = ctx.library.import_pdf(p2, title="Queued Paper Two")

        http_calls = []
        ctx.translation.transport = httpx.MockTransport(
            lambda req: http_calls.append(req) or _mock_response([])
        )

        # Capture the submitted worker without executing immediately so we simulate queuing
        captured = {}
        orig_submit = ctx.jobs.submit

        def fake_submit(kind, label, items, worker, **kwargs):
            captured["worker"] = worker
            return {"id": "queued-job", "kind": kind, "label": label, "items": items}

        monkeypatch.setattr(ctx.jobs, "submit", fake_submit)
        tp = TranslationPresenter(app_ctx.lease)
        tp.submit_batch([r1["id"], r2["id"]], consent=True)
        monkeypatch.setattr(ctx.jobs, "submit", orig_submit)

        # While queued: user manually edits r1, and r2 becomes unavailable in library
        ctx.translation.edit(r1["id"], "排队期间手填中文题名", confirmed=True)
        orig_get = ctx.library.get
        monkeypatch.setattr(
            ctx.library,
            "get",
            lambda pid: None if pid == r2["id"] else orig_get(pid),
        )

        result = captured["worker"](None)
        assert http_calls == []
        by_id = {item["id"]: item for item in result["items"]}
        assert set(by_id) == {r1["id"], r2["id"]}
        assert by_id[r1["id"]]["status"] == "CONCURRENT_MANUAL_EDIT"
        assert by_id[r1["id"]]["new_title_zh"] == "排队期间手填中文题名"
        assert by_id[r2["id"]]["status"] == "FAILED"
        assert by_id[r2["id"]]["error"] == "selected_paper_unavailable"
        assert result["status"] == "PARTIAL"


def test_mid_request_paper_removal_isolates_failure_and_completes_other_papers_and_receipt(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    lib = LibraryService(tmp_path / "lib")
    p1 = tmp_path / "m1.pdf"
    p2 = tmp_path / "m2.pdf"
    write_pdf(p1, width=200, height=300)
    write_pdf(p2, width=220, height=300)
    r1 = lib.import_pdf(p1, title="Catalyst One Disappears Mid Request")
    r2 = lib.import_pdf(p2, title="Catalyst Two Stays Valid")

    def handler(request):
        # Simulate paper 1's PDF being removed from disk while the model HTTP call is in flight
        Path(r1["pdf_path"]).unlink()
        return _mock_response(
            [
                {"id": r1["id"], "title": "请求期间消失的催化剂一"},
                {"id": r2["id"], "title": "请求期间保持有效的催化剂二"},
            ]
        )

    svc = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(handler)
    )
    receipt = svc.translate([r1["id"], r2["id"]], consent=True)

    assert receipt["status"] == "PARTIAL"
    assert receipt.get("finished_at")
    assert receipt["accounted_cost"] > 0
    assert receipt["billing_uncertain"] is False
    assert len(receipt["calls"]) == 1
    assert receipt["calls"][0]["status"] == "completed"

    by_id = {item["id"]: item for item in receipt["items"]}
    assert set(by_id) == {r1["id"], r2["id"]}
    assert by_id[r1["id"]]["status"] == "FAILED"
    assert by_id[r1["id"]]["error"] == "selected_paper_unavailable"
    assert by_id[r1["id"]]["new_title_zh"] == ""
    assert by_id[r2["id"]]["status"] == "TRANSLATED"
    assert by_id[r2["id"]]["new_title_zh"] == "请求期间保持有效的催化剂二"
    assert lib.get(r2["id"])["title_zh"] == "请求期间保持有效的催化剂二"

    # Durable receipt on disk must also be properly finalized
    saved = json.loads(Path(receipt["receipt"]).read_text(encoding="utf-8"))
    assert saved["status"] == "PARTIAL"
    assert saved.get("finished_at")
    assert len(saved["items"]) == 2
    assert len(saved["calls"]) == 1


def test_unexpected_exception_still_finalizes_durable_translation_receipt(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    lib = LibraryService(tmp_path / "lib")
    p1 = tmp_path / "u1.pdf"
    write_pdf(p1, width=200, height=300)
    r1 = lib.import_pdf(p1, title="Unexpected Failure Study")

    def boom_handler(request):
        raise RuntimeError("unexpected transport crash")

    svc = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(boom_handler)
    )
    with pytest.raises(RuntimeError, match="unexpected transport crash"):
        svc.translate([r1["id"]], consent=True)

    receipt_files = sorted((tmp_path / "ws" / "translations").glob("*.json"))
    assert len(receipt_files) == 1
    saved = json.loads(receipt_files[0].read_text(encoding="utf-8"))
    assert saved["status"] == "FAILED"
    assert saved["error"] == "RuntimeError"
    assert saved.get("finished_at")
    assert saved.get("receipt") == str(receipt_files[0])
    assert len(saved["calls"]) == 1
    assert saved["billing_uncertain"] is True


def test_task_manager_cancel_before_first_item_and_after_partial_completion_marks_receipt_cancelled(
    tmp_path, monkeypatch
):
    import threading
    import time

    from aletheia_nexus.workbench.jobs import TERMINAL

    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")

    def _wait_terminal(jobs, job_id, timeout=10.0):
        deadline = time.monotonic() + timeout
        while True:
            cur = jobs.get(job_id)
            if cur["status"] in TERMINAL:
                return cur
            assert time.monotonic() < deadline, f"Timed out waiting for {job_id}: {cur}"
            time.sleep(0.02)

    # Scenario A: cancel before any translation item starts/completes (0 succeeded)
    with workbench_app_context(tmp_path / "case_a") as app_ctx:
        ctx = app_ctx.raw_context
        p1 = tmp_path / "ca1.pdf"
        write_pdf(p1, width=200, height=300)
        r1 = ctx.library.import_pdf(p1, title="Cancel Before First Item")

        http_calls: list = []
        ctx.translation.transport = httpx.MockTransport(
            lambda req: http_calls.append(req) or _mock_response([])
        )
        started = threading.Event()
        cancelled = threading.Event()

        def worker_a(job_ctx):
            started.set()
            cancelled.wait(timeout=5.0)
            return ctx.translation.translate([r1["id"]], consent=True, context=job_ctx)

        job = ctx.jobs.submit(
            "translation", "取消前翻译测试", [{"id": r1["id"]}], worker_a
        )
        assert started.wait(timeout=5.0)
        ctx.jobs.control(job["id"], "cancel")
        cancelled.set()
        final_job = _wait_terminal(ctx.jobs, job["id"])
        assert final_job["status"] == "CANCELLED"
        assert http_calls == []

        receipts = sorted((ctx.translation.directory).glob("*.json"))
        assert len(receipts) == 1
        saved = json.loads(receipts[0].read_text(encoding="utf-8"))
        assert saved["status"] == "CANCELLED"
        assert saved.get("finished_at")
        assert saved["items"] == []
        assert saved["calls"] == []
        assert "error" not in saved

    # Scenario B: cancel after batch 1 completes (partial completion before batch 2)
    with workbench_app_context(tmp_path / "case_b") as app_ctx:
        ctx = app_ctx.raw_context
        p1 = tmp_path / "cb1.pdf"
        p2 = tmp_path / "cb2.pdf"
        write_pdf(p1, width=200, height=300)
        write_pdf(p2, width=220, height=300)
        r1 = ctx.library.import_pdf(p1, title="Cancel After Batch One Paper One")
        r2 = ctx.library.import_pdf(p2, title="Cancel After Batch One Paper Two")

        job_id_holder: dict[str, str] = {}
        http_calls_b: list = []

        def handler_b(request):
            http_calls_b.append(request)
            body = json.loads(request.content)
            payload = json.loads(body["input"][0]["content"][0]["text"])
            assert len(payload["titles"]) == 1
            # Request cooperative cancellation while batch 1 is finishing
            ctx.jobs.control(job_id_holder["id"], "cancel")
            return _mock_response(
                [{"id": payload["titles"][0]["id"], "title": "首篇已译标题"}]
            )

        ctx.translation.transport = httpx.MockTransport(handler_b)
        ready = threading.Event()

        def worker_b(job_ctx):
            ready.wait(timeout=5.0)
            return ctx.translation.translate(
                [r1["id"], r2["id"]],
                options={"batch_size": 1},
                consent=True,
                context=job_ctx,
            )

        job = ctx.jobs.submit(
            "translation",
            "部分完成后取消翻译测试",
            [{"id": r1["id"]}, {"id": r2["id"]}],
            worker_b,
        )
        job_id_holder["id"] = job["id"]
        ready.set()
        final_job = _wait_terminal(ctx.jobs, job["id"])
        assert final_job["status"] == "CANCELLED"
        assert len(http_calls_b) == 1
        assert ctx.library.get(r1["id"])["title_zh"] == "首篇已译标题"
        assert ctx.library.get(r2["id"])["title_zh"] == ""

        receipts = sorted((ctx.translation.directory).glob("*.json"))
        assert len(receipts) == 1
        saved = json.loads(receipts[0].read_text(encoding="utf-8"))
        assert saved["status"] == "CANCELLED"
        assert saved.get("finished_at")
        assert len(saved["items"]) == 1
        assert saved["items"][0]["id"] == r1["id"]
        assert saved["items"][0]["status"] == "TRANSLATED"
        assert len(saved["calls"]) == 1
        assert saved["accounted_cost"] > 0
        assert saved["billing_uncertain"] is False
        assert "error" not in saved


def test_auto_translation_import_and_acquisition_postprocess_reuse_needs_chinese_title(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from aletheia_nexus.workbench.acquisition_workflow import (
        acquisition_worker,
        translate_missing_english,
    )

    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")

    class _StubContext:
        def checkpoint(self):
            pass

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

        def should_skip(self, *args, **kwargs):
            return False

    # Part A: import / batch translate_missing_english()
    with workbench_app_context(tmp_path / "import_case") as app_ctx:
        ctx = app_ctx.raw_context
        p_polluted = tmp_path / "imp_polluted.pdf"
        p_manual = tmp_path / "imp_manual.pdf"
        p_zh = tmp_path / "imp_zh.pdf"
        for idx, p in enumerate((p_polluted, p_manual, p_zh)):
            write_pdf(p, width=200 + idx * 10, height=300)

        r_polluted = ctx.library.import_pdf(
            p_polluted, title="Electrocatalytic CO2 Reduction"
        )
        r_manual = ctx.library.import_pdf(p_manual, title="Manual English Kept Paper")
        r_zh = ctx.library.import_pdf(p_zh, title="中文原题无需翻译")

        # Write polluted non-manual English into title_zh (shared rule says needs_chinese_title=True!)
        ctx.library.update_metadata(
            r_polluted["id"],
            title_zh="Electrocatalytic CO2 Reduction",
            translation={"source": "legacy", "confirmed": False},
        )
        # Confirmed manual English translation must remain protected!
        ctx.translation.edit(
            r_manual["id"], "Manual English Kept Paper", confirmed=True
        )

        seen_ids_a: list[str] = []

        def handler_a(request):
            body = json.loads(request.content)
            payload = json.loads(body["input"][0]["content"][0]["text"])
            seen_ids_a.extend(row["id"] for row in payload["titles"])
            return _mock_response(
                [
                    {"id": row["id"], "title": "电催化二氧化碳还原"}
                    for row in payload["titles"]
                ]
            )

        ctx.translation.transport = httpx.MockTransport(handler_a)
        report = translate_missing_english(
            ctx,
            [r_polluted["id"], r_manual["id"], r_zh["id"]],
            {"enabled": True, "consent": True},
            _StubContext(),
        )
        assert report["status"] == "COMPLETED"
        assert seen_ids_a == [r_polluted["id"]]
        assert ctx.library.get(r_polluted["id"])["title_zh"] == "电催化二氧化碳还原"
        assert (
            ctx.library.get(r_manual["id"])["title_zh"] == "Manual English Kept Paper"
        )

    # Part B: acquisition_worker() per-paper postprocessing
    with workbench_app_context(tmp_path / "acq_case") as app_ctx:
        ctx = app_ctx.raw_context
        p1 = tmp_path / "acq_polluted.pdf"
        p2 = tmp_path / "acq_manual.pdf"
        write_pdf(p1, width=210, height=300)
        write_pdf(p2, width=230, height=300)
        r1 = ctx.library.import_pdf(p1, title="Acquired Polluted English Title")
        r2 = ctx.library.import_pdf(p2, title="Acquired Manual English Title")

        ctx.library.update_metadata(
            r1["id"],
            title_zh="Acquired Polluted English Title",
            translation={"source": "legacy", "confirmed": False},
        )
        ctx.translation.edit(r2["id"], "Acquired Manual English Title", confirmed=True)

        seen_ids_b: list[str] = []

        def handler_b(request):
            body = json.loads(request.content)
            payload = json.loads(body["input"][0]["content"][0]["text"])
            seen_ids_b.extend(row["id"] for row in payload["titles"])
            return _mock_response(
                [
                    {"id": row["id"], "title": "获取后自动补译中文标题"}
                    for row in payload["titles"]
                ]
            )

        ctx.translation.transport = httpx.MockTransport(handler_b)

        def fake_acq_run(requests, options, *, context=None, on_item=None, **kwargs):
            rows_out = []
            for target_row in (r1, r2):
                item_row = {
                    "id": target_row["id"],
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "pdf_path": target_row["pdf_path"],
                    "request": {"title": target_row["title"]},
                }
                rows_out.append(on_item(item_row) if on_item else item_row)
            return {"status": "COMPLETED", "items": rows_out}

        monkeypatch.setattr(ctx, "acquisition", SimpleNamespace(run=fake_acq_run))
        worker = acquisition_worker(
            ctx,
            [{"title": r1["title"]}, {"title": r2["title"]}],
            {"include_si": False},
            {
                "auto_parse": False,
                "title_translation": {"enabled": True, "consent": True},
            },
        )
        acq_report = worker(_StubContext())
        assert acq_report["status"] == "COMPLETED"
        assert seen_ids_b == [r1["id"]]
        assert ctx.library.get(r1["id"])["title_zh"] == "获取后自动补译中文标题"
        assert ctx.library.get(r2["id"])["title_zh"] == "Acquired Manual English Title"


def test_translation_clear_and_empty_edit_reset_manual_title(tmp_path):
    lib = LibraryService(tmp_path / "lib")
    pdf = tmp_path / "clear_me.pdf"
    write_pdf(pdf, width=205, height=300)
    paper = lib.import_pdf(pdf, title="Electrocatalytic Nitrogen Reduction")

    svc = TranslationService(lib, tmp_path / "ws")
    svc.edit(paper["id"], "电催化固氮", confirmed=True)
    assert lib.get(paper["id"])["title_zh"] == "电催化固氮"
    assert lib.get(paper["id"])["translation"]["confirmed"] is True

    cleared = svc.clear(paper["id"])
    assert cleared["title_zh"] == ""
    assert cleared["translation"]["source"] == "manual"
    assert cleared["translation"]["confirmed"] is False
    assert cleared["translation"]["original"] == "Electrocatalytic Nitrogen Reduction"
    assert cleared["translation"]["target_language"] == "zh-CN"
    assert "allow_manual_replacement" not in cleared

    reopened = LibraryService(lib.root).get(paper["id"])
    assert reopened["title_zh"] == ""
    assert needs_chinese_title(reopened) is True
    assert paper["id"] in svc.estimate([paper["id"]])["pending"]

    # Re-set confirmed manual title and clear via edit(paper_id, "", confirmed=False)
    svc.edit(paper["id"], "人工确认名称", confirmed=True)
    svc.edit(paper["id"], "   ", confirmed=False)
    after_empty_edit = LibraryService(lib.root).get(paper["id"])
    assert after_empty_edit["title_zh"] == ""
    assert after_empty_edit["translation"]["confirmed"] is False
    assert after_empty_edit["translation"]["source"] == "manual"

    with pytest.raises(ValueError, match="1–5000"):
        svc.edit(paper["id"], "", confirmed=True)
