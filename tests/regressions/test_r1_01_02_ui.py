"""UI regression tests for Round-1 Items 01 (scope parity) and 02 (atomic single-use consent)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import socket
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path
from threading import Event
from typing import Any

import httpx
import pytest
from an_testkit.r1_fixtures import build_r1_paper_pair
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench.web.components.normalization_dialog import (
    open_normalization_dialog,
)
from aletheia_nexus.workbench.web.components.translation_dialog import (
    open_translation_dialog,
)
from aletheia_nexus.workbench.web.pages.research import render_research_page
from aletheia_nexus.workbench.web.pages.results import render_results_page
from aletheia_nexus.workbench.web.presenters.research_presenter import ResearchPresenter


async def _click_btn(btn) -> None:
    from nicegui.events import ClickEventArguments

    with btn:
        for listener in list(btn._event_listeners.values()):
            if listener.type == "click":
                res = listener.handler(
                    ClickEventArguments(sender=btn, client=btn.client)
                )
                if inspect.isawaitable(res):
                    await res
    await asyncio.sleep(0.05)


def _find_research_si_cb(elems):
    from nicegui import ui

    for el in elems:
        if isinstance(el, ui.element) and "an-option-row" in " ".join(
            el._classes or []
        ):
            labels = [
                d.text
                for d in el.descendants()
                if isinstance(d, ui.label) and getattr(d, "text", None)
            ]
            if any("纳入关联的补充材料" in text for text in labels):
                cbs = [d for d in el.descendants() if isinstance(d, ui.checkbox)]
                if cbs:
                    return cbs[0]
    raise AssertionError("SI toggle checkbox not found")


def _find_btn(elems, text: str):
    from nicegui import ui

    return next(
        el for el in elems if isinstance(el, ui.button) and text in (el.text or "")
    )


def _find_cb(elems, text: str):
    from nicegui import ui

    return next(
        el for el in elems if isinstance(el, ui.checkbox) and text in (el.text or "")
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


def _make_hybrid_observer_provider(
    recorded_requests: list[dict], *, follow_up_page: int | None = None
):
    class ObserverProvider:
        identity = {"provider": "offline-observer"}

        def generate(self, request, schema, images, budget, max_output_tokens):
            recorded_requests.append({"request": request, "images": list(images or [])})
            budget.reserve(0.0).update(status="completed", estimated_cost=0)
            doc = request["material"]["documents"][0]
            block = (doc.get("blocks") or [{}])[0]
            reqs = []
            if follow_up_page is not None and len(recorded_requests) == 1:
                reqs = [
                    {
                        "source_id": doc["id"],
                        "pages": [follow_up_page],
                        "reason": "Need page 2",
                    }
                ]
            return {
                "records": [
                    {
                        "id": "rec_1",
                        "subject": "Alpha_Core",
                        "stage": "measurement",
                        "fields": {
                            "finding": {
                                "value": "observed",
                                "raw_value": "observed",
                                "unit": None,
                                "status": "reported",
                                "nature": "reported",
                                "context": "observed",
                                "step_ids": [],
                                "citations": [
                                    {
                                        "source_id": doc["id"],
                                        "page": block.get("page", 1),
                                        "block_id": block.get("id"),
                                        "quote": block.get("text") or "observed",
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

    return ObserverProvider()


@pytest.mark.slow
def test_r1_01_ui_si_off_reload_blocks_stale_then_rebuild_executes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """01-A/B: SI on -> off -> reload blocks stale execution, then rebuild -> execute sends 0 SI markers/images; positive control sends A's SI."""
    from nicegui import core, ui

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-01-ui-key")
    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                fx = build_r1_paper_pair(
                    tmp_path / "fx",
                    library=ctx.library,
                    include_oversized=True,
                    include_excluded=True,
                    include_unbound=False,
                )
                paper_a = fx["paper_a"]["row"]
                paper_b = fx["paper_b"]["row"]
                a_si_markers = [
                    fx["paper_a"]["markers"]["csv"],
                    fx["paper_a"]["markers"]["tsv"],
                    fx["paper_a"]["markers"]["xlsx_b2"],
                    fx["paper_a"]["markers"]["pdf_si"],
                    fx["paper_a"]["markers"]["shared_csv"],
                    fx["paper_a"]["markers"]["excluded_role"],
                ]
                ctx.library.set_selection([paper_a["id"]], mode="replace")
                app_ctx.basket.set_ids([paper_a["id"]], mode="replace")
                ctx.research.parse([paper_a["id"]], include_si=True)

                recorded: list[dict] = []
                real_execute = ctx.research.execute
                provider = _make_hybrid_observer_provider(recorded)
                ctx.research.execute = lambda t, *, consent=False, **kw: real_execute(
                    t, consent=consent, provider=provider, **kw
                )

                # Seed draft with include_si=True and parsed mode
                rp = ResearchPresenter(ctx, app_ctx.drafts)
                si_task = rp.build_local_plan(
                    fx["paper_a"]["objective"],
                    [paper_a["id"]],
                    include_si=True,
                    mode="parsed",
                    extraction_strategy="direct",
                )
                assert any(m in str(si_task) for m in a_si_markers)
                rp.save_draft(
                    {
                        "goal": fx["paper_a"]["objective"],
                        "include_si": True,
                        "mode": "parsed",
                        "extraction_strategy": "direct",
                        "task": si_task,
                        "document_ids": [paper_a["id"]],
                    }
                )

                # 1. Render -> uncheck SI
                with ui.column() as c1:
                    containers.append(c1)
                    render_research_page(app_ctx)
                    elems1 = list(c1.descendants())
                si_cb1 = _find_research_si_cb(elems1)
                assert si_cb1.value is True
                si_cb1.set_value(False)
                await asyncio.sleep(0.05)

                # Stale banner must appear immediately and table_notices must clear
                labels1 = [
                    el.text
                    for el in c1.descendants()
                    if isinstance(el, ui.label) and getattr(el, "text", None)
                ]
                assert any(
                    "当前计划已过期" in t or "原计划已失效" in t for t in labels1
                )
                assert not any("单元格数量超限" in t for t in labels1)

                # 2. Reload -> stale task must fail closed before provider
                with ui.column() as c2:
                    containers.append(c2)
                    render_research_page(app_ctx)
                    elems2 = list(c2.descendants())
                assert _find_research_si_cb(elems2).value is False
                labels2 = [
                    el.text
                    for el in elems2
                    if isinstance(el, ui.label) and getattr(el, "text", None)
                ]
                assert any("仅论文正文" in t for t in labels2)
                content_cb2 = _find_cb(elems2, "我明确授权将已选定材料")
                content_cb2.set_value(True)
                await _click_btn(_find_btn(elems2, "执行研究任务"))
                assert recorded == [], (
                    "Stale plan after reload must never reach provider"
                )
                assert [j for j in ctx.jobs.list() if j.get("kind") == "research"] == []

                # 3. Rebuild plan -> authorize -> execute -> 0 SI markers
                await _click_btn(_find_btn(c2.descendants(), "按当前范围重建计划"))
                elems2_rebuilt = list(c2.descendants())
                content_cb_rebuilt = _find_cb(elems2_rebuilt, "我明确授权将已选定材料")
                assert content_cb_rebuilt.value is False
                content_cb_rebuilt.set_value(True)
                await _click_btn(_find_btn(elems2_rebuilt, "执行研究任务"))
                assert content_cb_rebuilt.value is False, (
                    "Consent checkbox must reset immediately"
                )
                for job in ctx.jobs.list():
                    if job.get("kind") == "research":
                        wait_job(ctx.jobs, job["id"])

                assert len(recorded) == 1
                serialized_no_si = json.dumps(recorded, ensure_ascii=False)
                leaked = [m for m in a_si_markers if m in serialized_no_si]
                assert leaked == [], (
                    f"SI markers leaked after rebuild without SI: {leaked}"
                )
                assert fx["paper_b"]["markers"]["pdf_only"] not in serialized_no_si

                # 4. Positive control: re-enable SI -> rebuild -> re-authorize -> execute -> A's SI present, 0 B markers
                recorded.clear()
                _find_research_si_cb(c2.descendants()).set_value(True)
                await asyncio.sleep(0.05)
                await _click_btn(_find_btn(c2.descendants(), "按当前范围重建计划"))
                elems2_si = list(c2.descendants())
                _find_cb(elems2_si, "我明确授权将已选定材料").set_value(True)
                await _click_btn(_find_btn(elems2_si, "执行研究任务"))
                for job in ctx.jobs.list():
                    if job.get("kind") == "research":
                        wait_job(ctx.jobs, job["id"])
                assert len(recorded) == 1
                serialized_with_si = json.dumps(recorded, ensure_ascii=False)
                assert fx["paper_a"]["markers"]["csv"] in serialized_with_si
                assert fx["paper_a"]["markers"]["xlsx_b2"] in serialized_with_si
                assert fx["paper_b"]["markers"]["pdf_only"] not in serialized_with_si
                assert paper_b["id"] not in serialized_with_si
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


@pytest.mark.slow
def test_r1_01_ui_local_mode_hybrid_json_edit_a_to_b_and_async_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """01: Local mode 0 calls; hybrid extra-pages consent; JSON edit validation; A->B switch; async plan & catalog dialog races."""
    from nicegui import core, ui

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-01-race-key")
    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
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
                ctx.library.set_selection([paper_a["id"]], mode="replace")
                app_ctx.basket.set_ids([paper_a["id"]], mode="replace")
                ctx.research.parse([paper_a["id"], paper_b["id"]], include_si=True)

                recorded: list[dict] = []
                real_execute = ctx.research.execute
                provider = _make_hybrid_observer_provider(recorded, follow_up_page=2)
                ctx.research.execute = lambda t, *, consent=False, **kw: real_execute(
                    t, consent=consent, provider=provider, **kw
                )

                with ui.column() as c:
                    containers.append(c)
                    render_research_page(app_ctx)

                    goal_box = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.textarea) and el.label == "研究目标或问题"
                    )
                    goal_box.set_value(fx["paper_a"]["objective"])
                    await asyncio.sleep(0.05)

                    # A) Local mode produces 0 outgoing model requests
                    await _click_btn(_find_btn(c.descendants(), "生成本地零费用计划"))
                    await _click_btn(_find_btn(c.descendants(), "执行研究任务"))
                    for job in ctx.jobs.list():
                        if job.get("kind") == "research":
                            wait_job(ctx.jobs, job["id"])
                    assert recorded == [], "Local mode must produce 0 provider calls"

                    # B) Hybrid mode + JSON edit validation + extra_pages single-use consent
                    mode_sel = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.select)
                        and isinstance(el.options, dict)
                        and "hybrid" in el.options
                    )
                    mode_sel.set_value("hybrid")
                    await asyncio.sleep(0.05)

                    _find_research_si_cb(c.descendants()).set_value(True)
                    await asyncio.sleep(0.05)
                    await _click_btn(_find_btn(c.descendants(), "生成本地零费用计划"))

                    # Check table notice present for Paper A oversized CSV
                    assert any(
                        "单元格数量超限（至少 10,001，上限 10,000）" in (el.text or "")
                        for el in c.descendants()
                        if isinstance(el, ui.label)
                    )

                    # Edit JSON to enable max_supplement_rounds=1 + strategy=direct
                    json_box = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.textarea)
                        and "原始计划 JSON" in (el.label or "")
                    )
                    parsed_json = json.loads(json_box.value)
                    parsed_json["budget"]["max_supplement_rounds"] = 1
                    parsed_json["extraction_strategy"] = "direct"
                    strat_sel = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.select)
                        and isinstance(el.options, dict)
                        and "direct" in el.options
                    )
                    strat_sel.set_value("direct")
                    await asyncio.sleep(0.05)
                    json_box = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.textarea)
                        and "原始计划 JSON" in (el.label or "")
                    )
                    json_box.set_value(
                        json.dumps(parsed_json, ensure_ascii=False, indent=2)
                    )
                    await asyncio.sleep(0.05)
                    # Uncheck SI without rebuilding -> saving JSON that still contains SI must fail closed
                    _find_research_si_cb(c.descendants()).set_value(False)
                    await asyncio.sleep(0.05)
                    json_box = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.textarea)
                        and "原始计划 JSON" in (el.label or "")
                    )
                    json_box.set_value(
                        json.dumps(parsed_json, ensure_ascii=False, indent=2)
                    )
                    await _click_btn(_find_btn(c.descendants(), "保存策略与规则修改"))
                    # Must remain stale because SI is unchecked while JSON has SI
                    assert any(
                        "当前计划已过期" in (el.text or "")
                        or "原计划已失效" in (el.text or "")
                        for el in c.descendants()
                        if isinstance(el, ui.label)
                    )

                    # Re-check SI -> save -> authorize content + extra pages -> execute hybrid
                    _find_research_si_cb(c.descendants()).set_value(True)
                    await asyncio.sleep(0.05)
                    json_box = next(
                        el
                        for el in c.descendants()
                        if isinstance(el, ui.textarea)
                        and "原始计划 JSON" in (el.label or "")
                    )
                    json_box.set_value(
                        json.dumps(parsed_json, ensure_ascii=False, indent=2)
                    )
                    await _click_btn(_find_btn(c.descendants(), "保存策略与规则修改"))
                    content_cb = _find_cb(c.descendants(), "我明确授权将已选定材料")
                    extra_cb = _find_cb(c.descendants(), "允许在初步证据不足时")
                    content_cb.set_value(True)
                    extra_cb.set_value(True)
                    await _click_btn(_find_btn(c.descendants(), "执行研究任务"))
                    assert content_cb.value is False
                    assert extra_cb.value is False
                    for job in ctx.jobs.list():
                        if job.get("kind") == "research":
                            wait_job(ctx.jobs, job["id"])
                    assert len(recorded) >= 1

                    # C) A -> B basket switch clears notices, resets consents, and marks stale
                    recorded.clear()
                    app_ctx.basket.set_ids([paper_b["id"]], mode="replace")
                    await asyncio.sleep(0.05)
                    assert not any(
                        "单元格数量超限" in (el.text or "")
                        for el in c.descendants()
                        if isinstance(el, ui.label)
                    )
                    assert any(
                        "当前计划已过期" in (el.text or "")
                        or "原计划已失效" in (el.text or "")
                        for el in c.descendants()
                        if isinstance(el, ui.label)
                    )

                    # D) Async research_plan race: start remote plan for B, switch to A before completion
                    plan_started = Event()
                    plan_release = Event()
                    b_local_task = ResearchPresenter(
                        ctx, app_ctx.drafts
                    ).build_local_plan(
                        fx["paper_b"]["objective"],
                        [paper_b["id"]],
                        include_si=True,
                        mode="parsed",
                    )

                    def slow_plan(goal, ids, **kw):
                        plan_started.set()
                        plan_release.wait(timeout=5)
                        return {"task": deepcopy(b_local_task), "status": "COMPLETED"}

                    monkeypatch.setattr(ctx.research, "plan", slow_plan)
                    plan_cb = _find_cb(
                        c.descendants(), "授权发送文献元数据以使用远程 AI 协助规划"
                    )
                    plan_cb.set_value(True)
                    await _click_btn(_find_btn(c.descendants(), "远程自然语言规划"))
                    assert plan_cb.value is False, (
                        "Planning consent must reset immediately"
                    )
                    assert plan_started.wait(timeout=3)

                    # Switch basket back to A while remote plan for B is still running
                    app_ctx.basket.set_ids([paper_a["id"]], mode="replace")
                    await asyncio.sleep(0.05)
                    plan_release.set()

                    plan_jobs = [
                        j for j in ctx.jobs.list() if j.get("kind") == "research_plan"
                    ]
                    assert len(plan_jobs) == 1
                    wait_job(ctx.jobs, plan_jobs[0]["id"])
                    # Deliver snapshot through hub and click "载入此计划" -> both must reject stale B plan
                    await app_ctx.hub.poll_once(force=True)
                    await asyncio.sleep(0.05)
                    await _click_btn(_find_btn(c.descendants(), "载入此计划"))
                    # Draft & UI must still belong to Paper A, never overwritten by Paper B's stale plan
                    assert app_ctx.basket.ids() == [paper_a["id"]]
                    loaded_draft = ResearchPresenter(ctx, app_ctx.drafts).load_draft()
                    assert loaded_draft.get("document_ids") == [paper_a["id"]]

                    # E) Cancel mid-flight & retry requires fresh consent
                    exec_started = Event()
                    exec_release = Event()
                    fail_cancelled = [True]
                    real_gen = provider.generate

                    def slow_gen(*a, **kw):
                        exec_started.set()
                        exec_release.wait(timeout=5)
                        if fail_cancelled[0]:
                            raise RuntimeError("cancelled_mid_flight")
                        return real_gen(*a, **kw)

                    provider.generate = slow_gen
                    await _click_btn(_find_btn(c.descendants(), "按当前范围重建计划"))
                    _find_cb(c.descendants(), "我明确授权将已选定材料").set_value(True)
                    before_job_ids = {j["id"] for j in ctx.jobs.list()}
                    await _click_btn(_find_btn(c.descendants(), "执行研究任务"))
                    new_job = next(
                        j
                        for j in ctx.jobs.list()
                        if j["id"] not in before_job_ids and j.get("kind") == "research"
                    )
                    assert exec_started.wait(timeout=3)
                    ctx.jobs.control(new_job["id"], "cancel")
                    exec_release.set()
                    done_cancelled = wait_job(ctx.jobs, new_job["id"])
                    assert done_cancelled["status"] in {"CANCELLED", "FAILED"}
                    assert (
                        _find_cb(c.descendants(), "我明确授权将已选定材料").value
                        is False
                    )
                    before_retry_calls = len(recorded)
                    await _click_btn(_find_btn(c.descendants(), "执行研究任务"))
                    assert len(recorded) == before_retry_calls
                    # Re-authorizing allows clean retry
                    fail_cancelled[0] = False
                    _find_cb(c.descendants(), "我明确授权将已选定材料").set_value(True)
                    before_retry_ids = {j["id"] for j in ctx.jobs.list()}
                    await _click_btn(_find_btn(c.descendants(), "执行研究任务"))
                    retry_jobs = [
                        j
                        for j in ctx.jobs.list()
                        if j["id"] not in before_retry_ids
                        and j.get("kind") == "research"
                    ]
                    assert len(retry_jobs) == 1
                    done_retry = wait_job(ctx.jobs, retry_jobs[0]["id"])
                    assert done_retry["status"] in {"COMPLETED", "PARTIAL"}
                    assert len(recorded) >= before_retry_calls + 1

                    # F) submit_catalog_sources async disambiguation dialog race
                    dup_pdf = tmp_path / "dup_a.pdf"
                    dup_pdf.write_bytes(Path(paper_a["pdf_path"]).read_bytes())
                    dup_dir = ctx.library.root / "dup_folder"
                    dup_dir.mkdir(parents=True, exist_ok=True)
                    dup_registered = register_local_pdf(
                        dup_pdf,
                        output_dir=dup_dir,
                        title=paper_a["title"],
                        doi=paper_a["doi"],
                    )
                    dup_row = next(
                        item
                        for item in ctx.library.scan()["items"]
                        if Path(item["pdf_path"]).resolve()
                        == Path(dup_registered).resolve()
                    )
                    app_ctx.basket.set_ids(
                        [paper_a["id"], dup_row["id"]], mode="replace"
                    )
                    await asyncio.sleep(0.05)
                    before_dlg = set(root_layout.default_slot.children)
                    await _click_btn(_find_btn(c.descendants(), "生成本地零费用计划"))
                    dlg_added = [
                        el
                        for el in root_layout.default_slot.children
                        if el not in before_dlg
                    ]
                    containers.extend(dlg_added)
                    dlg_elems = [d for root in dlg_added for d in root.descendants()]
                    confirm_dlg_btn = _find_btn(dlg_elems, "锁定来源并生成本地计划")
                    # Mutate SI scope while disambiguation dialog is open
                    _find_research_si_cb(c.descendants()).set_value(False)
                    await asyncio.sleep(0.05)
                    epoch_before_dlg_confirm = ResearchPresenter(
                        ctx, app_ctx.drafts
                    ).scope_epoch
                    assert epoch_before_dlg_confirm >= 0
                    await _click_btn(confirm_dlg_btn)
                    # Stale confirmation must be rejected (task remains stale)
                    assert any(
                        "当前计划已过期" in (el.text or "")
                        or "原计划已失效" in (el.text or "")
                        for el in c.descendants()
                        if isinstance(el, ui.label)
                    )
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


@pytest.mark.slow
def test_r1_01_ui_results_clone_legacy_unconfirmed_and_trigger_supplement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """01: Legacy article-only clone sets scope_unconfirmed=True; _trigger_supplement syncs include_si=True & hybrid."""
    from nicegui import core, ui

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-01-clone-key")
    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                fx = build_r1_paper_pair(
                    tmp_path / "fx",
                    library=ctx.library,
                    include_excluded=False,
                    include_paper_b=False,
                    include_unbound=False,
                )
                paper_a = fx["paper_a"]["row"]
                ctx.library.set_selection([paper_a["id"]], mode="replace")
                ctx.research.parse([paper_a["id"]], include_si=True)

                rp = ResearchPresenter(ctx, app_ctx.drafts)
                article_task = rp.build_local_plan(
                    fx["paper_a"]["objective"],
                    [paper_a["id"]],
                    include_si=False,
                    mode="parsed",
                    extraction_strategy="direct",
                    context_pages=2,
                    query="Alpha",
                    rules=["Rule one"],
                )

                class SeedProvider:
                    identity = {"provider": "offline-seed"}

                    def generate(
                        self, request, schema, images, budget, max_output_tokens
                    ):
                        budget.reserve(0.0).update(status="completed", estimated_cost=0)
                        doc = request["material"]["documents"][0]
                        blk = doc["blocks"][0]
                        return {
                            "records": [
                                {
                                    "id": "rec_seed",
                                    "subject": "Alpha_Core",
                                    "stage": "measurement",
                                    "fields": {
                                        "finding": {
                                            "value": "baseline",
                                            "raw_value": "baseline",
                                            "unit": None,
                                            "status": "reported",
                                            "nature": "reported",
                                            "context": "main pdf",
                                            "step_ids": [],
                                            "citations": [
                                                {
                                                    "source_id": doc["id"],
                                                    "page": blk["page"],
                                                    "block_id": blk["id"],
                                                    "quote": blk["text"],
                                                }
                                            ],
                                        }
                                    },
                                    "steps": [],
                                }
                            ],
                            "claims": [],
                            "issues": [
                                {
                                    "kind": "material_insufficient",
                                    "detail": "Need SI verification",
                                    "source_id": doc["id"],
                                    "page": blk["page"],
                                }
                            ],
                            "requests": [
                                {
                                    "source_id": doc["id"],
                                    "pages": [blk["page"]],
                                    "reason": "Need SI verification",
                                }
                            ],
                        }

                receipt = ctx.research.execute(
                    article_task, consent=True, provider=SeedProvider()
                )
                assert receipt["status"] in {"COMPLETED", "PARTIAL"}, (
                    f"Unexpected receipt: {receipt}"
                )

                with ui.column() as c_res:
                    containers.append(c_res)
                    render_results_page(app_ctx)

                    # 1) Clone legacy article-only scope -> scope_unconfirmed=True until rebuilt
                    await _click_btn(
                        _find_btn(c_res.descendants(), "基于此范围创建新任务")
                    )
                    cloned_draft = rp.load_draft()
                    assert cloned_draft.get("include_si") is False
                    assert cloned_draft.get("scope_unconfirmed") is True
                    assert cloned_draft.get("query") == "Alpha"
                    assert cloned_draft.get("context_pages") == 2
                    assert cloned_draft.get("rules_text") == "Rule one"

                    # 2) Trigger supplement -> include_si=True, mode=hybrid, zero consents
                    await _click_btn(
                        _find_btn(c_res.descendants(), "生成补充研究计划（不调用模型）")
                    )
                    sup_draft = rp.load_draft()
                    assert sup_draft.get("include_si") is True
                    assert sup_draft.get("mode") == "hybrid"
                    assert sup_draft.get("scope_unconfirmed") is False
                    assert sup_draft.get("query") == "Alpha"
                    assert sup_draft.get("rules_text") == "Rule one"
                    assert "content_consent" not in sup_draft

                # 3) Clone include_si=True result -> draft persists include_si=True and /research renders SI checked
                before_result_ids = {r["id"] for r in ctx.research.results()}
                si_task = rp.build_local_plan(
                    fx["paper_a"]["objective"],
                    [paper_a["id"]],
                    include_si=True,
                    mode="parsed",
                    extraction_strategy="direct",
                )
                receipt_si = ctx.research.execute(
                    si_task, consent=True, provider=SeedProvider()
                )
                assert receipt_si["status"] in {"COMPLETED", "PARTIAL"}, (
                    f"Unexpected SI receipt: {receipt_si}"
                )
                si_artifact_id = next(
                    r["id"]
                    for r in ctx.research.results()
                    if r["id"] not in before_result_ids
                )

                with ui.column() as c_res_si:
                    containers.append(c_res_si)
                    render_results_page(app_ctx, artifact_id=si_artifact_id)
                    await _click_btn(
                        _find_btn(c_res_si.descendants(), "基于此范围创建新任务")
                    )
                si_cloned_draft = rp.load_draft()
                assert si_cloned_draft.get("include_si") is True, (
                    f"Cloned SI result failed to persist include_si=True: {si_cloned_draft!r}"
                )
                with ui.column() as c_research_si:
                    containers.append(c_research_si)
                    render_research_page(app_ctx)
                    elems_research_si = list(c_research_si.descendants())
                assert _find_research_si_cb(elems_research_si).value is True
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_02_ui_normalization_dialog_drift_revert_double_click_failure_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02: Normalization dialog enforces single-use consent across double-click, completion, failure retry, text revert, cost & model drift."""
    from nicegui import core, ui

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-norm-ui-key")
    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        created: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                calls: list[dict] = []
                app_ctx.lease.input_normalization.transport = _norm_ok_transport(
                    calls, fail_once=True
                )

                with ui.column() as anchor:
                    created.append(anchor)
                    before = set(anchor.client.layout.default_slot.children)
                    open_normalization_dialog(
                        app_ctx, "1. 10.5555/an.r1.paper.a", lambda _: None
                    )
                    added = [
                        el
                        for el in anchor.client.layout.default_slot.children
                        if el not in before
                    ]
                    created.extend(added)
                    elems = [d for root in added for d in root.descendants()]

                text_in = next(
                    el
                    for el in elems
                    if isinstance(el, ui.textarea) and el.label == "待整理清单原文"
                )
                cost_in = next(el for el in elems if isinstance(el, ui.number))
                consent_cb = next(el for el in elems if isinstance(el, ui.checkbox))
                submit_btn = _find_btn(elems, "开始整理输入")

                # 1. Text edit + revert back to original must keep consent unchecked
                consent_cb.set_value(True)
                text_in.set_value("1. 10.5555/an.r1.paper.b")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False
                text_in.set_value("1. 10.5555/an.r1.paper.a")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # 2. Cost edit + revert keeps consent unchecked
                consent_cb.set_value(True)
                cost_in.set_value(0.50)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False
                cost_in.set_value(0.10)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # 3. Model drift via settings blocks submit and resets consent
                consent_cb.set_value(True)
                app_ctx.lease.settings.set(
                    "input_normalization", {"model": {"name": "drifted-model"}}
                )
                await _click_btn(submit_btn)
                assert consent_cb.value is False
                assert len(calls) == 0

                # 4. First valid consent -> failure (500) -> retry without re-checking fails closed
                consent_cb.set_value(True)
                await _click_btn(submit_btn)
                await _click_btn(submit_btn)  # double-click blocked
                for job in app_ctx.raw_context.jobs.list():
                    wait_job(app_ctx.raw_context.jobs, job["id"])
                assert consent_cb.value is False
                assert len(calls) == 1
                await _click_btn(submit_btn)  # retry without consent blocked
                assert len(calls) == 1

                # 5. Second explicit consent -> succeeds; post-completion re-click blocked
                consent_cb.set_value(True)
                await _click_btn(submit_btn)
                for job in app_ctx.raw_context.jobs.list():
                    wait_job(app_ctx.raw_context.jobs, job["id"])
                assert consent_cb.value is False
                assert len(calls) == 2
                await _click_btn(submit_btn)
                assert len(calls) == 2
        finally:
            for r in created:
                try:
                    r.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_02_ui_translation_dialog_single_use_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02: Translation dialog issues single-use grant, clears consent immediately, blocks double-click/drift/post-completion replay."""
    from nicegui import core, ui

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-r1-trans-ui-key")
    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        created: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                fx = build_r1_paper_pair(
                    tmp_path / "fx",
                    library=ctx.library,
                    include_excluded=False,
                    include_paper_b=False,
                    include_unbound=False,
                )
                paper_a = fx["paper_a"]["row"]
                calls: list[dict] = []
                ctx.translation.transport = _translation_ok_transport(calls)

                with ui.column() as anchor:
                    created.append(anchor)
                    before = set(anchor.client.layout.default_slot.children)
                    open_translation_dialog(ctx, [paper_a["id"]])
                    added = [
                        el
                        for el in anchor.client.layout.default_slot.children
                        if el not in before
                    ]
                    created.extend(added)
                    elems = [d for root in added for d in root.descendants()]

                force_cb = _find_cb(elems, "忽略缓存")
                lang_sel = next(el for el in elems if isinstance(el, ui.select))
                consent_cb = _find_cb(elems, "我明确授权本次对未缓存英文原题")
                submit_btn = _find_btn(elems, "提交批量标题翻译任务")

                # 1. Policy/language drift resets consent
                consent_cb.set_value(True)
                force_cb.set_value(True)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False
                consent_cb.set_value(True)
                lang_sel.set_value("zh-TW")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # 2. Settings/cost drift blocks submit and resets consent
                consent_cb.set_value(True)
                ctx.settings.set("translation", {"max_cost": 1.5})
                await _click_btn(submit_btn)
                assert consent_cb.value is False
                assert len(calls) == 0

                # 3. Single consent + double-click -> 1 queued job & 1 provider call
                consent_cb.set_value(True)
                await _click_btn(submit_btn)
                await _click_btn(submit_btn)
                assert consent_cb.value is False
                trans_jobs = [
                    j for j in ctx.jobs.list() if j.get("kind") == "translation"
                ]
                assert len(trans_jobs) == 1
                done = wait_job(ctx.jobs, trans_jobs[0]["id"])
                assert done["status"] == "COMPLETED"
                assert len(calls) == 1
        finally:
            for r in created:
                try:
                    r.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


@pytest.mark.browser_live
@pytest.mark.slow
def test_r1_01_playwright_research_si_toggle_reload_local_smoke(tmp_path: Path) -> None:
    """Playwright browser smoke: /research SI on -> off -> reload shows stale banner -> rebuild -> local execute (0 console/page errors)."""
    from playwright.sync_api import sync_playwright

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
        ctx.library.set_selection([paper_a["id"]], mode="replace")
        app_ctx.basket.set_ids([paper_a["id"]], mode="replace")
        ctx.research.parse([paper_a["id"]], include_si=True)
        rp = ResearchPresenter(ctx, app_ctx.drafts)
        si_task = rp.build_local_plan(
            fx["paper_a"]["objective"],
            [paper_a["id"]],
            include_si=True,
            mode="local",
        )
        rp.save_draft(
            {
                "goal": fx["paper_a"]["objective"],
                "include_si": True,
                "mode": "local",
                "task": si_task,
                "document_ids": [paper_a["id"]],
            }
        )
        lib_root = Path(ctx.library.root)
        ws_root = Path(app_ctx.drafts.workspace)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    env["HOME"] = str(tmp_path / "home")
    env["USERPROFILE"] = str(tmp_path / "home")
    log_path = tmp_path / "ui-server.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "aletheia_nexus.ui_cli",
                "--library",
                str(lib_root),
                "--workspace",
                str(ws_root),
                "--port",
                str(port),
                "--no-open",
            ],
            cwd=tmp_path,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            deadline = time.monotonic() + 35
            with httpx.Client(trust_env=False, timeout=2) as client:
                while True:
                    assert proc.poll() is None, log_path.read_text(encoding="utf-8")
                    try:
                        if client.get(base + "/").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert time.monotonic() < deadline, log_path.read_text(
                        encoding="utf-8"
                    )
                    time.sleep(0.15)
            with sync_playwright() as pw:
                browser = None
                for channel in (None, "msedge", "chrome"):
                    try:
                        browser = pw.chromium.launch(
                            headless=True, **({"channel": channel} if channel else {})
                        )
                        break
                    except Exception:
                        continue
                if browser is None:
                    pytest.skip(
                        "No installed Chromium/Edge browser for Playwright smoke"
                    )
                try:
                    bctx = browser.new_context()
                    page = bctx.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.on(
                        "console",
                        lambda msg: (
                            errors.append(msg.text) if msg.type == "error" else None
                        ),
                    )
                    page.goto(base + "/research", wait_until="networkidle")
                    page.get_by_text("纳入关联的补充材料 (SI)").wait_for()
                    si_row = page.locator(
                        ".an-option-row", has_text="纳入关联的补充材料 (SI)"
                    )
                    si_row.locator(".q-checkbox").click()
                    page.get_by_text("按当前范围重建计划").wait_for()
                    page.reload(wait_until="networkidle")
                    page.get_by_text("仅论文正文").wait_for()
                    page.get_by_text("按当前范围重建计划").click()
                    page.get_by_text("已就绪 · 中文计划摘要").wait_for()
                    page.get_by_role("button", name="执行研究任务").click()
                    page.get_by_text("已提交研究执行任务").wait_for()
                    assert errors == [], f"Browser errors: {errors}"
                finally:
                    browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
