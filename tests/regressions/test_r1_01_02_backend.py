"""Backend & presenter regression tests for Round-1 Items 01 (scope binding) and 02 (atomic single-use consent)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier, Event

import httpx
import pytest
from an_testkit.library import make_verified_paper
from an_testkit.r1_fixtures import build_r1_paper_pair
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.core.consent import (
    ConsentError,
    ConsentRegistry,
    consume_consent_grant,
    issue_consent_grant,
)
from aletheia_nexus.processing.provider import DeepSeekProvider, ProcessingError
from aletheia_nexus.services.input_normalization import InputNormalizationService
from aletheia_nexus.workbench.translation import TranslationService
from aletheia_nexus.workbench.web.presenters.research_presenter import ResearchPresenter
from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
)


def _norm_ok_transport(calls: list[dict], *, fail_once: bool = False):
    def handler(request):
        body = json.loads(request.content)
        doc = json.loads(body["input"][0]["content"][0]["text"])
        calls.append(doc)
        if fail_once and len(calls) == 1:
            return httpx.Response(500, json={"error": "synthetic failure"})
        rows = []
        for occ in doc["explicit_dois"]:
            line_num = occ["source_line"]
            quote = next(
                line["text"] for line in doc["source_lines"] if line["line"] == line_num
            )
            rows.append(
                {
                    "id": occ["id"],
                    "doi": occ["doi"],
                    "title": None,
                    "authors": [],
                    "year": None,
                    "journal": None,
                    "folder": None,
                    "tags": [],
                    "source_lines": [line_num],
                    "quote": quote,
                    "organization_source_lines": [],
                    "organization": {"folder": "none", "tags": "none"},
                }
            )
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "usage": {"input_tokens": 120, "output_tokens": 80},
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps({"papers": rows, "warnings": []}),
                            }
                        ],
                    }
                ],
            },
        )

    return httpx.MockTransport(handler)


def _translation_ok_transport(calls: list[dict], *, fail: bool = False):
    def handler(request):
        body = json.loads(request.content)
        payload = json.loads(body["input"][0]["content"][0]["text"])
        calls.append(payload)
        if fail:
            return httpx.Response(500, json={"error": "synthetic translation failure"})
        translations = [
            {"id": row["id"], "title": f"合成中文译名_{idx}"}
            for idx, row in enumerate(payload["titles"], start=1)
        ]
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "usage": {"input_tokens": 90, "output_tokens": 45},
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

    return httpx.MockTransport(handler)


def test_r1_01_scope_digest_mismatch_fails_closed_across_controls_and_si(
    tmp_path: Path,
) -> None:
    """Item 01: Any mismatch in SI, mode, basket, rules, query, epoch, or digest fails closed before model calls."""
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            include_excluded=False,
            include_unbound=False,
        )
        paper_a = fx["paper_a"]["row"]
        paper_b = fx["paper_b"]["row"]
        ctx.research.parse([paper_a["id"]], include_si=True)

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        task = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
            context_pages=1,
            query="overpotential",
            rules=["仅提取原文明确数值"],
        )
        snap = deepcopy(rp.confirmed_scope)
        assert isinstance(snap, dict)
        assert snap["scope_epoch"] >= 1
        assert len(snap["scope_digest"]) == 64
        assert snap["basket_ids"] == [paper_a["id"]]
        assert snap["include_si"] is True
        assert snap["mode"] == "parsed"
        assert snap["objective"] == fx["paper_a"]["objective"]
        assert snap["query"] == "overpotential"
        assert snap["rules"] == ["仅提取原文明确数值"]
        assert snap["context_pages"] == 1
        assert snap["extraction_strategy"] == "direct"
        assert snap["task_digest"]
        assert len(snap["source_digests"]) >= 2

        provider_calls: list[dict] = []
        real_execute = ctx.research.execute

        class TrapProvider:
            identity = {"provider": "offline-trap"}

            def generate(self, request, *args, **kwargs):
                provider_calls.append(request)
                raise AssertionError(
                    "Mismatched scope must fail closed before provider"
                )

        ctx.research.execute = lambda t, *, consent=False, **kw: real_execute(
            t, consent=consent, provider=TrapProvider(), **kw
        )

        # Control mismatches on ResearchPresenter.submit_execute
        for bad_kwargs in (
            {"include_si": False},
            {"mode": "hybrid"},
            {"basket_ids": [paper_b["id"]]},
            {"expected_scope_epoch": snap["scope_epoch"] + 99},
            {"expected_scope_digest": "0" * 64},
        ):
            with pytest.raises(ValueError):
                rp.submit_execute(task, content_consent=True, **bad_kwargs)

        # Mutated task JSON (dropped SI note or changed objective) vs confirmed scope
        tampered_task = deepcopy(task)
        tampered_task["objective"] = "Tampered objective"
        with pytest.raises(ValueError):
            rp.submit_execute(tampered_task, content_consent=True)

        # Direct WorkbenchResearch.execute scope_binding enforcement
        with pytest.raises(ProcessingError, match="authorization_expired_or_changed"):
            real_execute(
                task,
                consent=True,
                provider=TrapProvider(),
                scope_binding={**snap, "include_si": False},
            )
        with pytest.raises(ProcessingError, match="authorization_expired_or_changed"):
            real_execute(
                task,
                consent=True,
                provider=TrapProvider(),
                scope_binding={**snap, "basket_ids": [paper_b["id"]]},
            )
        with pytest.raises(ProcessingError, match="authorization_expired_or_changed"):
            real_execute(
                task,
                consent=True,
                provider=TrapProvider(),
                scope_binding={**snap, "scope_unconfirmed": True},
            )
        assert provider_calls == []


def test_r1_01_local_mode_zero_calls_and_hybrid_extra_pages_boundary(
    tmp_path: Path,
) -> None:
    """Item 01: Local mode produces 0 model requests; hybrid + extra_pages requires separate consents."""
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            include_excluded=False,
            include_paper_b=False,
            include_unbound=False,
        )
        paper_a = fx["paper_a"]["row"]
        ctx.research.parse([paper_a["id"]], include_si=False)

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        local_task = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=False,
            mode="local",
        )
        provider_calls: list[dict] = []

        class TrapProvider:
            identity = {"provider": "offline-trap"}

            def generate(self, request, *args, **kwargs):
                provider_calls.append(request)
                raise AssertionError("Local mode must never call provider")

        res_local = ctx.research.execute(local_task, provider=TrapProvider())
        assert res_local["status"] == "PREPARED"
        assert provider_calls == []

        # Local task with tampered allow_remote=True must fail closed
        tampered_local = deepcopy(local_task)
        tampered_local["allow_remote"] = True
        with pytest.raises(ProcessingError, match="authorization_expired_or_changed"):
            ctx.research.execute(tampered_local, provider=TrapProvider())

        # Hybrid mode with extra pages requires BOTH content_consent and extra_pages_consent
        hybrid_task = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=False,
            mode="hybrid",
            extraction_strategy="direct",
        )
        hybrid_task["budget"]["max_supplement_rounds"] = 1
        hybrid_task = rp.apply_plan_edits(
            hybrid_task,
            extraction_strategy="direct",
            context_pages=1,
            basket_ids=[paper_a["id"]],
            include_si=False,
            mode="hybrid",
        )
        with pytest.raises(ValueError, match="额外页"):
            rp.submit_execute(
                hybrid_task,
                content_consent=True,
                extra_pages_consent=False,
            )


def test_r1_01_async_plan_race_json_edit_and_a_to_b_notice_reset(
    tmp_path: Path, monkeypatch
) -> None:
    """Item 01: Stale async plan completions, mismatched JSON edits, and stale table notices are rejected/cleared."""
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            include_oversized=True,
            include_excluded=False,
            include_unbound=False,
        )
        paper_a = fx["paper_a"]["row"]
        paper_b = fx["paper_b"]["row"]
        ctx.research.parse([paper_a["id"]], include_si=True)

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        # Paper A with oversized CSV produces a table notice
        task_a_si = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=True,
            mode="parsed",
        )
        assert len(rp.last_table_notices) == 1

        # Switching to Paper B (or include_si=False) clears stale Paper A notices
        task_b = rp.build_local_plan(
            fx["paper_b"]["objective"],
            [paper_b["id"]],
            include_si=False,
            mode="parsed",
        )
        assert rp.last_table_notices == []
        # Executing Paper A's task under Paper B's confirmed scope fails closed
        with pytest.raises(ValueError):
            rp.submit_execute(task_a_si, content_consent=True)
        # Task B aligns cleanly
        assert rp.confirmed_scope["basket_ids"] == [paper_b["id"]]

        # Editing JSON that retains SI docs while include_si=False must fail closed
        with pytest.raises(ValueError, match="SI"):
            rp.apply_plan_edits(
                task_a_si,
                extraction_strategy="direct",
                context_pages=1,
                basket_ids=[paper_a["id"]],
                include_si=False,
                mode="parsed",
            )
        # Editing JSON whose mode disagrees with UI mode must fail closed
        with pytest.raises(ValueError, match="运行方式"):
            rp.apply_plan_edits(
                task_b,
                extraction_strategy="direct",
                context_pages=1,
                basket_ids=[paper_b["id"]],
                include_si=False,
                mode="hybrid",
            )

        # Async research_plan race: submit for A at epoch E, then bump epoch before completion loads
        monkeypatch.setattr(
            ctx.research,
            "plan",
            lambda goal, ids, **kw: {
                "task": deepcopy(task_a_si),
                "status": "COMPLETED",
            },
        )
        epoch_before = rp.scope_epoch
        grant = rp.issue_plan_consent_grant(
            fx["paper_a"]["objective"], [paper_a["id"]], include_si=True
        )
        job = rp.submit_remote_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=True,
            planning_consent=True,
            consent_grant=grant,
            expected_scope_epoch=epoch_before,
        )
        done = wait_job(ctx.jobs, job["id"])
        assert done["status"] == "COMPLETED"

        # User toggles scope while async plan was running -> stale completion rejected
        rp.bump_scope_epoch()
        with pytest.raises(ValueError, match="变更|旧的研究范围"):
            rp.load_planned_task(
                done,
                basket_ids=[paper_a["id"]],
                include_si=True,
            )


def test_r1_01_draft_strips_consents_and_flags_stale_or_cloned_scope(
    tmp_path: Path,
) -> None:
    """Item 01: Draft persistence strips all consent/grant fields and flags stale/unconfirmed scopes."""
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            include_excluded=False,
            include_paper_b=False,
            include_unbound=False,
        )
        paper_a = fx["paper_a"]["row"]
        ctx.research.parse([paper_a["id"]], include_si=True)

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        si_task = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=True,
            mode="parsed",
        )
        # Save draft with consent flags/grants and mismatched include_si=False
        rp.save_draft(
            {
                "goal": fx["paper_a"]["objective"],
                "include_si": False,
                "mode": "parsed",
                "task": si_task,
                "document_ids": [paper_a["id"]],
                "planning_consent": True,
                "content_consent": True,
                "extra_pages_consent": True,
                "consent_grant": "secret-grant",
            }
        )
        loaded = rp.load_draft(known_doc_ids={paper_a["id"]})
        assert "planning_consent" not in loaded
        assert "content_consent" not in loaded
        assert "extra_pages_consent" not in loaded
        assert "consent_grant" not in loaded
        assert loaded["scope_unconfirmed"] is True
        assert loaded["task_stale"] is True
        # Stale/unconfirmed draft task must fail closed on submit_execute
        with pytest.raises(ValueError):
            rp.submit_execute(loaded["task"], content_consent=True)

        # Cloned draft precedence: explicit -> inferred SI -> legacy article-only unconfirmed
        cloned_si = rp.prepare_cloned_draft(si_task, basket_ids=[paper_a["id"]])
        assert cloned_si["include_si"] is True
        assert cloned_si["scope_unconfirmed"] is False

        article_only_task = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=False,
            mode="local",
        )
        cloned_legacy = rp.prepare_cloned_draft(
            article_only_task, basket_ids=[paper_a["id"]]
        )
        assert cloned_legacy["include_si"] is False
        assert cloned_legacy["scope_unconfirmed"] is True


def test_r1_02_consent_registry_atomic_single_use_and_concurrent_race() -> None:
    """Item 02: Atomic single-use grant allows exactly one consumer across concurrent threads."""
    reg = ConsentRegistry()
    token = issue_consent_grant("research_execute", "fp-123", registry=reg)
    barrier = Barrier(8)
    outcomes: list[str] = []

    def try_consume(_idx: int) -> None:
        barrier.wait()
        try:
            consume_consent_grant(
                token,
                action_kind="research_execute",
                fingerprint="fp-123",
                registry=reg,
            )
            outcomes.append("ok")
        except ConsentError as exc:
            outcomes.append(exc.code)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(try_consume, range(8)))

    assert outcomes.count("ok") == 1
    assert outcomes.count("authorization_missing_or_used") == 7

    # Drift + revert invalidates the grant permanently
    token2 = issue_consent_grant("input_normalization", "fp-orig", registry=reg)
    with pytest.raises(ConsentError, match="authorization_expired_or_changed"):
        consume_consent_grant(
            token2,
            action_kind="input_normalization",
            fingerprint="fp-drifted",
            registry=reg,
        )
    with pytest.raises(ConsentError, match="authorization_missing_or_used"):
        consume_consent_grant(
            token2,
            action_kind="input_normalization",
            fingerprint="fp-orig",
            registry=reg,
        )


def test_r1_02_input_normalization_single_use_retry_and_drift_revert(
    tmp_path: Path, monkeypatch
) -> None:
    """Item 02: InputNormalizationService consumes single-use grants atomically and blocks replay/retry/drift."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-norm-key")
    calls: list[dict] = []
    svc = InputNormalizationService(
        tmp_path / "norm_ok", transport=_norm_ok_transport(calls)
    )
    opts = svc.options({"max_cost": 0.25, "model": {"currency": "CNY"}})
    text = "1. 10.5555/an.r1.paper.a"

    grant = svc.issue_consent_grant(text, opts)
    res1 = svc.normalize(text, options=opts, consent=True, consent_grant=grant)
    assert res1["status"] == "COMPLETED"
    assert len(calls) == 1

    # Replay after completion fails closed without HTTP
    res2 = svc.normalize(text, options=opts, consent=True, consent_grant=grant)
    assert res2["status"] == "FAILED"
    assert res2["error"] == "authorization_missing_or_used"
    assert len(calls) == 1

    # Post-failure retry with same grant fails closed without HTTP
    fail_calls: list[dict] = []
    fail_svc = InputNormalizationService(
        tmp_path / "norm_fail", transport=_norm_ok_transport(fail_calls, fail_once=True)
    )
    fail_grant = fail_svc.issue_consent_grant(text, opts)
    failed = fail_svc.normalize(
        text, options=opts, consent=True, consent_grant=fail_grant
    )
    assert failed["status"] == "FAILED"
    assert len(fail_calls) == 1
    retry = fail_svc.normalize(
        text, options=opts, consent=True, consent_grant=fail_grant
    )
    assert retry["status"] == "FAILED"
    assert retry["error"] == "authorization_missing_or_used"
    assert len(fail_calls) == 1

    # Cost/text drift + revert consumes/invalidates the grant
    drift_grant = svc.issue_consent_grant(text, opts)
    drifted_opts = svc.options({"max_cost": 0.50, "model": {"currency": "CNY"}})
    drifted = svc.normalize(
        text, options=drifted_opts, consent=True, consent_grant=drift_grant
    )
    assert drifted["status"] == "FAILED"
    assert drifted["error"] == "authorization_expired_or_changed"
    reverted = svc.normalize(
        text, options=opts, consent=True, consent_grant=drift_grant
    )
    assert reverted["status"] == "FAILED"
    assert reverted["error"] == "authorization_missing_or_used"
    assert len(calls) == 1


def test_r1_02_translation_service_and_presenter_single_use_and_duplicate_guard(
    tmp_path: Path, monkeypatch
) -> None:
    """Item 02: TranslationService & TranslationPresenter enforce atomic single-use grants & duplicate blocking."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-trans-key")
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            include_excluded=False,
            include_unbound=False,
        )
        paper_a = fx["paper_a"]["row"]
        paper_b = fx["paper_b"]["row"]

        calls: list[dict] = []
        ctx.translation.transport = _translation_ok_transport(calls)

        tp = TranslationPresenter(ctx)
        opts = {"model": {"min_interval_seconds": 0}, "max_cost": 0.5}
        grant = tp.issue_batch_consent_grant([paper_a["id"]], options=opts)
        job = tp.submit_batch(
            [paper_a["id"]], consent=True, options=opts, consent_grant=grant
        )
        # Re-click / double-submit with same grant fails closed immediately
        with pytest.raises(ValueError, match="已使用|过期|正在执行中"):
            tp.submit_batch(
                [paper_a["id"]], consent=True, options=opts, consent_grant=grant
            )
        done = wait_job(ctx.jobs, job["id"])
        assert done["status"] == "COMPLETED"
        assert len(calls) == 1

        # Post-completion re-click with force=False sees 0 eligible papers & 0 extra calls
        with pytest.raises(ValueError, match="无可翻译的文献"):
            tp.submit_batch(
                [paper_a["id"]], consent=True, options=opts, consent_grant=grant
            )
        # Post-completion re-click with force=True (still eligible) hits single-use grant rejection
        grant_force = tp.issue_batch_consent_grant(
            [paper_a["id"]], force=True, options=opts
        )
        job_force = tp.submit_batch(
            [paper_a["id"]],
            force=True,
            consent=True,
            options=opts,
            consent_grant=grant_force,
        )
        done_force = wait_job(ctx.jobs, job_force["id"])
        assert done_force["status"] == "COMPLETED"
        assert len(calls) == 2
        with pytest.raises(ValueError, match="已使用|过期"):
            tp.submit_batch(
                [paper_a["id"]],
                force=True,
                consent=True,
                options=opts,
                consent_grant=grant_force,
            )
        assert len(calls) == 2

        # Cost/option drift + revert rejects old grant
        grant_b = tp.issue_batch_consent_grant([paper_b["id"]], options=opts)
        drifted_opts = {"model": {"min_interval_seconds": 0}, "max_cost": 1.0}
        with pytest.raises(ValueError, match="已使用|过期|变更"):
            tp.submit_batch(
                [paper_b["id"]],
                consent=True,
                options=drifted_opts,
                consent_grant=grant_b,
            )
        with pytest.raises(ValueError, match="已使用|过期|变更"):
            tp.submit_batch(
                [paper_b["id"]], consent=True, options=opts, consent_grant=grant_b
            )

        # Concurrent active-job duplicate guard blocks second submit even without grant
        started = Event()
        release = Event()
        orig_translate = ctx.translation.translate

        def slow_translate(*args, **kwargs):
            started.set()
            release.wait(timeout=5)
            return orig_translate(*args, **kwargs)

        ctx.translation.translate = slow_translate
        try:
            j1 = tp.submit_batch([paper_b["id"]], consent=True, options=opts)
            assert started.wait(timeout=3)
            with pytest.raises(ValueError, match="正在执行中|重复提交"):
                tp.submit_batch([paper_b["id"]], consent=True, options=opts)
        finally:
            release.set()
        wait_job(ctx.jobs, j1["id"])

        # Direct TranslationService.translate single-use grant failure + retry check
        fail_calls: list[dict] = []
        fail_svc = TranslationService(
            ctx.library,
            tmp_path / "trans_fail",
            transport=_translation_ok_transport(fail_calls, fail=True),
        )
        direct_grant = fail_svc.issue_consent_grant([paper_a["id"]], opts, force=True)
        res_fail = fail_svc.translate(
            [paper_a["id"]], opts, consent=True, force=True, consent_grant=direct_grant
        )
        assert res_fail["status"] in {"FAILED", "PARTIAL"}
        assert len(fail_calls) == 1
        with pytest.raises(ProcessingError, match="authorization_missing_or_used"):
            fail_svc.translate(
                [paper_a["id"]],
                opts,
                consent=True,
                force=True,
                consent_grant=direct_grant,
            )
        assert len(fail_calls) == 1


def test_r1_02_research_execute_single_use_and_preserves_multi_round_within_one_task(
    tmp_path: Path, monkeypatch
) -> None:
    """Item 02: Research execution consumes consent once per task while preserving multi-round supplements within that task."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-research-key")
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        paper_a = make_verified_paper(
            ctx.library,
            doi="10.5555/an.r1.multi.round",
            title="Multi-Round Paper",
            pages=2,
        )
        ctx.research.parse([paper_a["id"]], include_si=False)

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        task = rp.build_local_plan(
            "Extract overpotential for Alpha catalyst",
            [paper_a["id"]],
            include_si=False,
            mode="parsed",
            extraction_strategy="direct",
        )
        task["budget"]["max_calls"] = 4
        task["budget"]["max_supplement_rounds"] = 1
        task["documents"][0]["pages"] = [1]
        task = rp.apply_plan_edits(
            task,
            extraction_strategy="direct",
            context_pages=1,
            basket_ids=[paper_a["id"]],
            include_si=False,
            mode="parsed",
        )

        requests_seen: list[dict] = []

        def handler(http_req):
            body = json.loads(http_req.content)
            payload = json.loads(body["input"][0]["content"][0]["text"])
            requests_seen.append(payload)
            doc = payload["material"]["documents"][0]
            block = doc["blocks"][0]
            # Round 1 requests page 2; Round 2 finishes without requests
            reqs = (
                [{"source_id": doc["id"], "pages": [2], "reason": "need page 2"}]
                if len(requests_seen) == 1
                else []
            )
            answer = {
                "records": [
                    {
                        "id": "rec_1",
                        "subject": "Alpha_Core",
                        "stage": "measurement",
                        "fields": {
                            "finding": {
                                "value": "245.17 mV",
                                "raw_value": "245.17 mV",
                                "unit": "mV",
                                "status": "reported",
                                "nature": "reported",
                                "context": "page check",
                                "step_ids": [],
                                "citations": [
                                    {
                                        "source_id": doc["id"],
                                        "page": block["page"],
                                        "block_id": block["id"],
                                        "quote": block["text"],
                                    }
                                ],
                            }
                        },
                        "steps": [],
                    }
                ],
                "claims": [],
                "issues": [],
                "requests": reqs,
            }
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "usage": {"input_tokens": 120, "output_tokens": 60},
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": json.dumps(answer)}
                            ],
                        }
                    ],
                },
            )

        provider = DeepSeekProvider(
            task["model"], enabled=True, transport=httpx.MockTransport(handler)
        )
        content_grant = rp.issue_execute_consent_grant(task)
        extra_grant = rp.issue_extra_pages_consent_grant(task)

        # One authorized task executes both rounds (initial + supplement round)
        receipt = ctx.research.execute(
            task,
            consent=True,
            allow_extra_pages=True,
            provider=provider,
            consent_grant=content_grant,
            extra_pages_grant=extra_grant,
            scope_binding=rp.confirmed_scope,
        )
        assert receipt["status"] == "COMPLETED"
        assert len(requests_seen) == 2

        # Second independent execution with the same grants fails closed with 0 extra calls
        with pytest.raises(ProcessingError, match="authorization_missing_or_used"):
            ctx.research.execute(
                task,
                consent=True,
                allow_extra_pages=True,
                provider=provider,
                consent_grant=content_grant,
                extra_pages_grant=extra_grant,
                scope_binding=rp.confirmed_scope,
            )
        assert len(requests_seen) == 2

        # Presenter submit_execute also consumes grants atomically on first submit
        g_content2 = rp.issue_execute_consent_grant(task)
        g_extra2 = rp.issue_extra_pages_consent_grant(task)
        real_exec = ctx.research.execute
        ctx.research.execute = lambda t, *, consent=False, **kw: real_exec(
            t, consent=consent, provider=provider, **kw
        )
        job = rp.submit_execute(
            task,
            content_consent=True,
            extra_pages_consent=True,
            consent_grant=g_content2,
            extra_pages_grant=g_extra2,
        )
        with pytest.raises(ValueError, match="已使用|过期|正在执行中"):
            rp.submit_execute(
                task,
                content_consent=True,
                extra_pages_consent=True,
                consent_grant=g_content2,
                extra_pages_grant=g_extra2,
            )
        done = wait_job(ctx.jobs, job["id"])
        assert done["status"] == "COMPLETED"
        with pytest.raises(ValueError, match="已使用|过期"):
            rp.submit_execute(
                task,
                content_consent=True,
                extra_pages_consent=True,
                consent_grant=g_content2,
                extra_pages_grant=g_extra2,
            )
