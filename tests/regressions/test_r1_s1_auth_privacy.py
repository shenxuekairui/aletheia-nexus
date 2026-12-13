"""Stage-0 / S1 regression tests for Issues 01, 02, 05, and 06 on Round-1 fixtures."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from an_testkit.r1_fixtures import build_r1_paper_pair
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.acquire.access import browser
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.web.components.normalization_dialog import (
    open_normalization_dialog,
)
from aletheia_nexus.workbench.web.pages.acquire import (
    render_acquire_page,
    resolve_browser_profile_selector,
)
from aletheia_nexus.workbench.web.pages.research import render_research_page
from aletheia_nexus.workbench.web.pages.results import render_results_page
from aletheia_nexus.workbench.web.presenters.library_presenter import LibraryPresenter
from aletheia_nexus.workbench.web.presenters.research_presenter import ResearchPresenter
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter


async def _click_nicegui_button(btn) -> None:
    from nicegui.events import ClickEventArguments

    with btn:
        for listener in list(btn._event_listeners.values()):
            if listener.type == "click":
                listener.handler(
                    ClickEventArguments(sender=btn, client=btn.client)
                )
    await asyncio.sleep(0.05)


def _find_si_toggle_checkbox(elems):
    from nicegui import ui

    for el in elems:
        if isinstance(el, ui.element):
            classes = " ".join(el._classes or [])
            if "an-option-row" in classes:
                labels = [
                    d.text
                    for d in el.descendants()
                    if isinstance(d, ui.label) and getattr(d, "text", None)
                ]
                if any("纳入关联的补充材料" in text for text in labels):
                    cbs = [d for d in el.descendants() if isinstance(d, ui.checkbox)]
                    if cbs:
                        return cbs[0]
    raise AssertionError("SI toggle checkbox not found on /research page")


def _find_translation_enable_checkbox(elems):
    from nicegui import ui

    for el in elems:
        if isinstance(el, ui.element):
            classes = " ".join(el._classes or [])
            if "an-option-row" in classes:
                labels = [
                    d.text
                    for d in el.descendants()
                    if isinstance(d, ui.label) and getattr(d, "text", None)
                ]
                if any("自动补充中文译名" in text for text in labels):
                    cbs = [d for d in el.descendants() if isinstance(d, ui.checkbox)]
                    if cbs:
                        return cbs[0]
    raise AssertionError("Translation enable checkbox not found on /acquire page")


def test_r1_01_research_si_toggle_and_reload_excludes_si_from_model_payload(
    tmp_path: Path,
) -> None:
    """Issue 01 (P0): Unchecking SI + reload must prevent SI markers from reaching OfflineModel."""
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                fx = build_r1_paper_pair(
                    tmp_path / "fx", library=ctx.library, include_excluded=True
                )
                paper_a = fx["paper_a"]["row"]
                si_markers = [
                    fx["paper_a"]["markers"]["csv"],
                    fx["paper_a"]["markers"]["tsv"],
                    fx["paper_a"]["markers"]["xlsx_b2"],
                    fx["paper_a"]["markers"]["pdf_si"],
                    fx["paper_a"]["markers"]["shared_csv"],
                    fx["paper_a"]["markers"]["excluded_role"],
                ]
                ctx.library.set_selection([paper_a["id"]], mode="replace")
                app_ctx.basket.set_ids([paper_a["id"]], mode="replace")
                ctx.research.parse([paper_a["id"]], include_si=False)

                presenter = ResearchPresenter(ctx, app_ctx.drafts)
                initial_task = presenter.build_local_plan(
                    fx["paper_a"]["objective"],
                    [paper_a["id"]],
                    include_si=True,
                    mode="parsed",
                )
                assert any(m in str(initial_task) for m in si_markers)
                presenter.save_draft(
                    {
                        "goal": fx["paper_a"]["objective"],
                        "include_si": True,
                        "mode": "parsed",
                        "task": initial_task,
                        "document_ids": [paper_a["id"]],
                    }
                )

                recorded_requests: list[dict] = []
                real_execute = ctx.research.execute

                class OfflineModel:
                    identity = {"provider": "offline-observer"}

                    def generate(self, request, *args, **kwargs):
                        recorded_requests.append(request)
                        raise RuntimeError("STOP_OFFLINE_MODEL")

                ctx.research.execute = lambda task, *, consent=False, **kw: real_execute(
                    task, consent=consent, provider=OfflineModel(), **kw
                )

                # Initial render -> uncheck SI
                with ui.column() as c1:
                    containers.append(c1)
                    render_research_page(app_ctx)
                    elems = list(c1.descendants())
                si_cb = _find_si_toggle_checkbox(elems)
                assert si_cb.value is True
                si_cb.set_value(False)
                await asyncio.sleep(0.05)

                # Simulated reload -> verify summary says 仅论文正文, authorize, execute
                with ui.column() as c2:
                    containers.append(c2)
                    render_research_page(app_ctx)
                    elems2 = list(c2.descendants())
                si_cb2 = _find_si_toggle_checkbox(elems2)
                assert si_cb2.value is False
                labels = [
                    el.text
                    for el in elems2
                    if isinstance(el, ui.label) and getattr(el, "text", None)
                ]
                assert any("仅论文正文" in t for t in labels)

                for cb in elems2:
                    if isinstance(cb, ui.checkbox) and (
                        "我明确授权将已选定材料" in (cb.text or "")
                        or "允许在初步证据不足时" in (cb.text or "")
                    ):
                        cb.set_value(True)
                exec_btn = next(
                    el
                    for el in elems2
                    if isinstance(el, ui.button) and "执行研究任务" in (el.text or "")
                )
                await _click_nicegui_button(exec_btn)
                for job in ctx.jobs.list():
                    if job.get("kind") == "research":
                        wait_job(ctx.jobs, job["id"])

                serialized = json.dumps(recorded_requests, ensure_ascii=False)
                leaked = [m for m in si_markers if m in serialized]
                assert leaked == [], (
                    f"Excluded SI markers leaked into OfflineModel payload after SI unchecked + reload: {leaked}"
                )
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_01_results_clone_syncs_include_si_or_rebuilds_task(tmp_path: Path) -> None:
    """Issue 01 (P0): Cloning a result from /results to /research must sync include_si with the cloned task."""
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                fx = build_r1_paper_pair(
                    tmp_path / "fx", library=ctx.library, include_excluded=True
                )
                paper_a = fx["paper_a"]["row"]
                si_markers = [
                    fx["paper_a"]["markers"]["csv"],
                    fx["paper_a"]["markers"]["tsv"],
                    fx["paper_a"]["markers"]["xlsx_b2"],
                ]
                ctx.library.set_selection([paper_a["id"]], mode="replace")
                ctx.research.parse([paper_a["id"]], include_si=False)

                presenter = ResearchPresenter(ctx, app_ctx.drafts)
                task = presenter.build_local_plan(
                    fx["paper_a"]["objective"],
                    [paper_a["id"]],
                    include_si=True,
                    mode="parsed",
                    extraction_strategy="direct",
                )

                class SeedProvider:
                    identity = {"provider": "offline-seed"}

                    def generate(self, request, schema, images, budget, max_output_tokens):
                        budget.reserve(0.0).update(status="completed", estimated_cost=0)
                        doc = request["material"]["documents"][0]
                        return {
                            "records": [
                                {
                                    "id": "r1",
                                    "subject": "Alpha_Core",
                                    "stage": "measurement",
                                    "fields": {
                                        "finding": {
                                            "value": "245.17 mV",
                                            "raw_value": "245.17",
                                            "unit": "mV",
                                            "status": "normalized",
                                            "nature": "reported",
                                            "context": "Measurements!B2",
                                            "step_ids": [],
                                            "citations": [
                                                {
                                                    "source_id": doc["id"],
                                                    "page": 1,
                                                    "block_id": None,
                                                    "quote": "Measurements!B2=245.17",
                                                }
                                            ],
                                        }
                                    },
                                    "steps": [],
                                }
                            ],
                            "claims": [],
                            "issues": [],
                            "requests": [],
                        }

                receipt = ctx.research.execute(
                    task, consent=True, provider=SeedProvider()
                )
                assert receipt["status"] == "COMPLETED", f"Seed execute failed: {receipt}"

                with ui.column() as c1:
                    containers.append(c1)
                    render_results_page(app_ctx)
                    elems = list(c1.descendants())
                clone_btn = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button)
                    and "基于此范围创建新任务" in (el.text or "")
                )
                await _click_nicegui_button(clone_btn)

                draft = presenter.load_draft()
                assert draft.get("include_si") is True, (
                    f"Cloned draft from /results failed to sync include_si=True: {draft!r}"
                )

                recorded_requests: list[dict] = []
                real_execute = ctx.research.execute

                class OfflineModel:
                    identity = {"provider": "offline-observer"}

                    def generate(self, request, *args, **kwargs):
                        recorded_requests.append(request)
                        raise RuntimeError("STOP_OFFLINE_MODEL")

                ctx.research.execute = lambda t, *, consent=False, **kw: real_execute(
                    t, consent=consent, provider=OfflineModel(), **kw
                )
                with ui.column() as c2:
                    containers.append(c2)
                    render_research_page(app_ctx)
                    elems2 = list(c2.descendants())
                si_cb = _find_si_toggle_checkbox(elems2)
                assert si_cb.value is True
                if not si_cb.value:
                    serialized = json.dumps(recorded_requests, ensure_ascii=False)
                    assert not any(m in serialized for m in si_markers)
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_02_normalization_dialog_consumes_consent_per_submission(
    tmp_path: Path,
) -> None:
    """Issue 02 (P1): Normalization consent must be consumed after one submit and reset on cost change."""
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        created_roots = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                calls: list[tuple[bool, float | None]] = []

                def fake_normalize(text, options=None, consent=False, context=None):
                    calls.append((bool(consent), (options or {}).get("max_cost")))
                    return {
                        "status": "COMPLETED",
                        "canonical": {"papers": [{"doi": "10.5555/an.r1.paper.a"}]},
                    }

                app_ctx.lease.input_normalization.normalize = fake_normalize

                with ui.column() as anchor:
                    created_roots.append(anchor)
                    before = set(anchor.client.layout.default_slot.children)
                    open_normalization_dialog(
                        app_ctx, "10.5555/an.r1.paper.a", lambda _: None
                    )
                    added = [
                        el
                        for el in anchor.client.layout.default_slot.children
                        if el not in before
                    ]
                    created_roots.extend(added)
                    elems = [
                        d
                        for root in added
                        for d in root.descendants()
                    ]

                consent_cb = next(
                    el for el in elems if isinstance(el, ui.checkbox)
                )
                cost_input = next(
                    el for el in elems if isinstance(el, ui.number)
                )
                submit_btn = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button) and el.text == "开始整理输入"
                )

                # Changing cost after consenting must revoke consent
                consent_cb.set_value(True)
                cost_input.set_value(0.25)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False, (
                    "Changing max_cost must reset normalization consent"
                )

                # Single consent + double submit must invoke normalize at most once & reset checkbox
                consent_cb.set_value(True)
                await _click_nicegui_button(submit_btn)
                await _click_nicegui_button(submit_btn)
                for job in app_ctx.raw_context.jobs.list():
                    wait_job(app_ctx.raw_context.jobs, job["id"])

                assert consent_cb.value is False, (
                    "Consent checkbox remained checked after normalization submission"
                )
                assert len(calls) == 1, (
                    f"Single consent permitted {len(calls)} normalize calls: {calls}"
                )
        finally:
            for r in created_roots:
                try:
                    r.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_02_acquire_auto_translation_resets_consent_on_submit_and_cost_change(
    tmp_path: Path,
) -> None:
    """Issue 02 (P1): Auto-translation consent on /acquire must reset after submission and cost change."""
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                app_ctx.lease.acquisition.run = lambda *a, **kw: {
                    "status": "COMPLETED",
                    "items": [],
                }
                with ui.column() as c:
                    containers.append(c)
                    render_acquire_page(app_ctx)
                    elems = list(c.descendants())

                doi_box = next(
                    el
                    for el in elems
                    if isinstance(el, ui.textarea)
                    and "每行输入 DOI" in str(el._props.get("placeholder", ""))
                )
                doi_box.set_value("10.5555/an.r1.paper.a")

                trans_enable = _find_translation_enable_checkbox(elems)
                trans_enable.set_value(True)
                await asyncio.sleep(0.05)

                trans_consent = next(
                    el
                    for el in elems
                    if isinstance(el, ui.checkbox)
                    and "明确授权自动翻译产生外部模型费用" in (el.text or "")
                )
                trans_cost = next(
                    el
                    for el in elems
                    if isinstance(el, ui.number)
                    and el.label == "上限 (CNY)"
                )
                submit_btn = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button) and "启动获取任务" in (el.text or "")
                )

                # Cost change must clear translation consent
                trans_consent.set_value(True)
                trans_cost.set_value(1.20)
                await asyncio.sleep(0.05)
                assert trans_consent.value is False, (
                    "Changing translation cost cap did not reset translation consent"
                )

                # Submitting once must clear translation consent
                trans_consent.set_value(True)
                await _click_nicegui_button(submit_btn)
                for job in app_ctx.raw_context.jobs.list():
                    wait_job(app_ctx.raw_context.jobs, job["id"])
                assert trans_consent.value is False, (
                    "Auto-translation consent remained checked after acquisition submission"
                )
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_05_diagnostics_zip_redacts_si_cells_goals_paths_and_filenames(
    tmp_path: Path,
) -> None:
    """Issue 05 (P1): Failed-task diagnostics ZIP must contain 0 raw SI cells, goals, paths, or filenames."""
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx", library=ctx.library, include_excluded=True
        )
        paper_a = fx["paper_a"]["row"]
        ctx.research.parse([paper_a["id"]], include_si=False)

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        goal = fx["paper_a"]["objective"]
        task = rp.build_local_plan(
            goal, [paper_a["id"]], include_si=True, mode="parsed"
        )
        ctx.research.execute = lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("offline deterministic stop")
        )
        job = rp.submit_execute(
            task, content_consent=True, extra_pages_consent=True
        )
        result = wait_job(ctx.jobs, job["id"])
        assert result["status"] == "FAILED"

        SettingsPresenter(ctx).export_diagnostics(files=app_ctx.files)
        zips = list((Path(ctx.workspace) / "exports").glob("*.zip"))
        assert len(zips) == 1

        forbidden_tokens = [
            fx["run_token"],
            fx["paper_a"]["markers"]["csv"],
            fx["paper_a"]["markers"]["tsv"],
            fx["paper_a"]["markers"]["xlsx_b2"],
            fx["paper_a"]["markers"]["pdf_si"],
            fx["paper_a"]["markers"]["shared_csv"],
            goal,
            str(tmp_path),
            str(tmp_path).replace("\\", "\\\\"),
            Path(paper_a["pdf_path"]).name,
            Path(fx["paper_a"]["attachments"]["csv"]["path"]).name,
            Path(fx["paper_a"]["attachments"]["xlsx"]["path"]).name,
        ]
        leaks: list[str] = []
        with ZipFile(zips[0]) as zf:
            for member in zf.namelist():
                raw = zf.read(member).decode("utf-8", errors="replace")
                for token in forbidden_tokens:
                    if token in raw:
                        leaks.append(f"{member}: leaked {token!r}")
        assert leaks == [], "Diagnostics export leaked sensitive/local data:\n" + "\n".join(
            leaks
        )


def test_r1_06_reacquire_si_respects_public_only_and_browser_disabled(
    tmp_path: Path,
) -> None:
    """Issue 06 (P1): public_only=True + browser_enabled=False must default to no browser and 0 BrowserSession calls."""
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx", library=ctx.library, include_excluded=False
        )
        paper_a = fx["paper_a"]["row"]

        opts = ctx.settings.get("acquisition") or {}
        opts.update(public_only=True, browser_enabled=False)
        ctx.settings.set("acquisition", opts)

        selector = resolve_browser_profile_selector(ctx.settings.get("acquisition"))
        assert selector["selected"] is None, (
            f"Expected default browser profile None when public_only=True & browser_enabled=False, got {selector!r}"
        )

        with (
            patch.object(
                browser, "BrowserSession", side_effect=RuntimeError("STOP_BROWSER")
            ) as mock_browser,
            patch.object(
                supplements,
                "acquire_supplements",
                side_effect=RuntimeError("STOP_NETWORK"),
            ) as mock_acq,
        ):
            receipt = LibraryPresenter(ctx).submit_reacquire_si(
                [paper_a["id"]], browser_profile=selector["selected"]
            )
            wait_job(ctx.jobs, receipt["id"])
            assert mock_browser.call_count == 0
            assert mock_acq.call_count == 1
