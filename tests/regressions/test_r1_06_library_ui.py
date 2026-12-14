"""Round-1 regression tests for Item 06 (/library UI single & batch SI re-fetch browser policy)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from an_testkit.library import make_verified_paper
from an_testkit.pdf import pdf_bytes
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.acquire.access import browser as browser_mod
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.artifact_paths import find_json_path
from aletheia_nexus.workbench import defaults
from aletheia_nexus.workbench import supplements as sup_mod
from aletheia_nexus.workbench.web.pages import library as library_page
from aletheia_nexus.workbench.web.pages.library import (
    render_library_page,
    resolve_library_reacquire_si_policy,
)

POLICY_MATRIX: list[tuple[dict[str, bool], bool]] = [
    ({}, False),
    ({"public_only": True, "browser_enabled": False}, False),
    ({"public_only": True, "browser_enabled": True}, False),
    ({"public_only": False, "browser_enabled": False}, False),
    ({"public_only": False, "browser_enabled": True}, True),
]


def _seed_profile(root: Path, name: str) -> Path:
    prof = root / name
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "Preferences").write_text('{"historical": true}', encoding="utf-8")
    return prof


def _fake_oa_si_hooks(doi: str, *, payload_bytes: bytes | None = None):
    body = payload_bytes or pdf_bytes(title=f"SI payload for {doi}")
    slug = doi.split("/", 1)[1]
    page_url = f"https://www.nature.com/articles/{slug}"
    file_url = f"https://www.nature.com/files/{slug}-si.pdf"
    html = (
        f'<meta name="citation_doi" content="{doi}">'
        f'<a href="{file_url}">Supplementary Information</a>'
    )

    def page_fetch(url, **_kwargs):
        return SimpleNamespace(
            text=html,
            final_url=page_url,
            body_truncated=False,
            redirects=(),
        )

    def file_fetch(url, output_dir, **_kwargs):
        part = Path(output_dir) / f"{slug}-si.pdf.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(body)
        return SimpleNamespace(
            local_path=part,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    return page_url, page_fetch, file_fetch, body


async def _click_button(btn) -> None:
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


async def _trigger_initial_timers(container) -> None:
    from nicegui import ui

    for timer in [el for el in container.descendants() if isinstance(el, ui.timer)]:
        res = timer.callback()
        if inspect.isawaitable(res):
            await res
    await asyncio.sleep(0.05)


async def _trigger_event(element, event_type: str) -> None:
    from nicegui.events import GenericEventArguments

    for listener in list(element._event_listeners.values()):
        if listener.type == event_type:
            sig = inspect.signature(listener.handler)
            if len(sig.parameters) > 0:
                res = listener.handler(
                    GenericEventArguments(
                        sender=element, client=element.client, args={}
                    )
                )
            else:
                res = listener.handler()
            if inspect.isawaitable(res):
                await res
    await asyncio.sleep(0.05)


def test_r1_06_library_ui_decoupled_from_acquire_page_and_policy_matrix(
    tmp_path: Path,
) -> None:
    """library.py must use defaults.resolve_browser_profile_selector and separate saved name from permission."""
    assert (
        library_page.resolve_browser_profile_selector
        is defaults.resolve_browser_profile_selector
    )

    profile_root = tmp_path / "profiles"
    _seed_profile(profile_root, "human-handoff")
    _seed_profile(profile_root, "isolated-si")

    for base_policy, expected_allowed in POLICY_MATRIX:
        for has_historical in (False, True):
            params: dict[str, Any] = dict(base_policy)
            if has_historical:
                params["browser"] = {
                    "profile_root": str(profile_root),
                    "profile_name": "isolated-si",
                }
            elif params:
                params["browser"] = {"profile_root": str(profile_root)}

            state = resolve_library_reacquire_si_policy(params)
            assert state["browser_allowed"] is expected_allowed
            if not expected_allowed:
                assert state["selected"] is None
                assert state["profiles"] == {}
                assert (
                    "仅使用公开来源" in state["policy_notice"]
                    or "未开启" in state["policy_notice"]
                )
                if has_historical:
                    assert state["saved_profile"] == "isolated-si"
                    assert state["saved_profile_notice"] is not None
                    assert "isolated-si" in state["saved_profile_notice"]
                    assert "不会启用" in state["saved_profile_notice"]
            else:
                expected_name = "isolated-si" if has_historical else "default"
                assert state["selected"] == expected_name
                assert expected_name in state["profiles"]
                assert state["saved_profile_notice"] is None


@pytest.mark.parametrize("base_policy,expected_allowed", POLICY_MATRIX)
@pytest.mark.parametrize("has_historical", [False, True])
@pytest.mark.parametrize("action_mode", ["single", "batch"])
def test_r1_06_library_ui_reacquire_si_dialog_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_policy: dict[str, bool],
    expected_allowed: bool,
    has_historical: bool,
    action_mode: str,
) -> None:
    """Verify single & batch SI re-fetch dialogs in /library across 4 policy combos + empty config x historical."""
    pytest.importorskip("nicegui")
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        created: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                profile_root = tmp_path / "profiles"
                if has_historical:
                    _seed_profile(profile_root, "human-handoff")
                    _seed_profile(profile_root, "isolated-si")

                p1 = make_verified_paper(
                    ctx.library,
                    doi="10.1000/lib-ui-a",
                    title="Library UI Paper A",
                    folder="cat",
                )
                p2: dict[str, Any] | None = None
                if action_mode == "batch":
                    p2 = make_verified_paper(
                        ctx.library,
                        doi="10.1000/lib-ui-b",
                        title="Library UI Paper B",
                        folder="cat",
                    )
                    target_papers = [p1, p2]
                else:
                    target_papers = [p1]
                target_ids = [p["id"] for p in target_papers]

                acq_cfg: dict[str, Any] = dict(base_policy)
                if has_historical:
                    acq_cfg["browser"] = {
                        "profile_root": str(profile_root),
                        "profile_name": "isolated-si",
                    }
                ctx.settings.set("acquisition", acq_cfg)

                browser_constructions: list[str] = []
                browser_entries: list[str] = []

                class SpySession:
                    def __init__(self, config):
                        self.config = config
                        self.connection_diagnostic = None
                        browser_constructions.append(config.profile_name)

                    def __enter__(self):
                        browser_entries.append(self.config.profile_name)
                        return self

                    def __exit__(self, *_args):
                        return False

                    def pump_events(self, seconds=0.1):
                        return None

                monkeypatch.setattr(browser_mod, "BrowserSession", SpySession)

                expected_bodies: dict[str, bytes] = {}
                seen_sessions: list[Any] = []
                orig_acq = sup_mod.acquire_supplements

                def fake_acq(main_pdf, **kw):
                    seen_sessions.append(kw.get("browser_session"))
                    if str(main_pdf) == str(p1["pdf_path"]):
                        doi = p1["doi"]
                    else:
                        assert p2 is not None
                        doi = p2["doi"]
                    si_bytes = pdf_bytes(title=f"Verified SI {doi}")
                    expected_bodies[doi] = si_bytes
                    page_url, page_fetch, file_fetch, _ = _fake_oa_si_hooks(
                        doi, payload_bytes=si_bytes
                    )
                    kw.pop("browser_session", None)
                    return orig_acq(
                        main_pdf,
                        **kw,
                        page_urls=[page_url],
                        page_fetch=page_fetch,
                        file_fetch=file_fetch,
                    )

                monkeypatch.setattr(sup_mod, "acquire_supplements", fake_acq)

                with ui.column() as container:
                    created.append(container)
                    render_library_page(
                        app_ctx,
                        query_params={"paper": p1["id"]}
                        if action_mode == "single"
                        else {},
                    )
                    await _trigger_initial_timers(container)

                    if action_mode == "single":
                        open_btn = next(
                            el
                            for el in container.descendants()
                            if isinstance(el, ui.button)
                            and "联网补抓 SI" in (el.text or "")
                        )
                    else:
                        grid = next(
                            el
                            for el in container.descendants()
                            if isinstance(el, ui.aggrid)
                        )
                        row_data = list(grid.options.get("rowData") or [])
                        assert len(row_data) == 2

                        async def fake_selected():
                            return row_data

                        monkeypatch.setattr(grid, "get_selected_rows", fake_selected)
                        await _trigger_event(grid, "selectionChanged")
                        open_btn = next(
                            el
                            for el in container.descendants()
                            if isinstance(el, ui.button)
                            and (el.text or "").strip() == "补抓 SI"
                        )

                    before_children = set(root_layout.default_slot.children)
                    await _click_button(open_btn)
                    added_children = [
                        el
                        for el in root_layout.default_slot.children
                        if el not in before_children
                    ]
                    created.extend(added_children)
                    dlg = next(el for el in added_children if isinstance(el, ui.dialog))
                    dlg_elems = list(dlg.descendants())

                labels = [
                    el.text
                    for el in dlg_elems
                    if isinstance(el, ui.label) and getattr(el, "text", None)
                ]
                assert any("联网补抓补充材料 (SI)" in t for t in labels)
                assert any(f"{len(target_ids)} 篇" in t for t in labels)

                profile_sel = next(el for el in dlg_elems if isinstance(el, ui.select))
                if not expected_allowed:
                    assert profile_sel.value is None
                    assert profile_sel.enabled is False
                    assert profile_sel.options == {}
                    if base_policy.get("public_only"):
                        assert any("仅使用公开来源" in t for t in labels)
                    else:
                        assert any("未开启" in t for t in labels)
                    if has_historical:
                        assert any(
                            "isolated-si" in t and "不会启用" in t for t in labels
                        )
                else:
                    expected_prof = "isolated-si" if has_historical else "human-handoff"
                    assert profile_sel.enabled is True
                    assert profile_sel.value == expected_prof
                    assert expected_prof in profile_sel.options
                    assert any("允许受控浏览器回退" in t for t in labels)

                submit_btn = next(
                    el
                    for el in dlg_elems
                    if isinstance(el, ui.button) and "开始补抓 SI" in (el.text or "")
                )
                await _click_button(submit_btn)

                si_jobs = [
                    j for j in ctx.jobs.list() if j.get("kind") == "si_acquisition"
                ]
                assert len(si_jobs) == 1
                done = wait_job(ctx.jobs, si_jobs[0]["id"], timeout=10.0)
                assert done["status"] == "COMPLETED"
                assert done["parameters"]["public_only"] is bool(
                    base_policy.get("public_only", False)
                )
                assert done["parameters"]["browser_enabled"] is bool(
                    base_policy.get("browser_enabled", False)
                )

                if not expected_allowed:
                    assert browser_constructions == []
                    assert browser_entries == []
                    assert seen_sessions == [None] * len(target_ids)
                    assert done["parameters"]["browser_profile"] is None
                    assert done["parameters"]["browser_allowed"] is False
                    assert done["result"]["browser_used"] is False
                    assert done["result"]["browser_profile"] is None
                else:
                    expected_prof = "isolated-si" if has_historical else "human-handoff"
                    assert browser_constructions == [expected_prof]
                    assert browser_entries == [expected_prof]
                    assert all(
                        s is not None and s.config.profile_name == expected_prof
                        for s in seen_sessions
                    )
                    assert done["parameters"]["browser_profile"] == expected_prof
                    assert done["parameters"]["browser_allowed"] is True
                    assert done["result"]["browser_used"] is True
                    assert done["result"]["browser_profile"] == expected_prof

                # Verify public OA/SI files, receipts, and parent paper binding for both modes
                for paper in target_papers:
                    updated = ctx.library.get(paper["id"])
                    assert updated is not None
                    attachments = updated.get("attachments") or []
                    assert len(attachments) == 1
                    att_path = Path(attachments[0]["path"])
                    assert att_path.is_file()
                    assert att_path.parent.name == "SI"
                    expected_sha = hashlib.sha256(
                        expected_bodies[paper["doi"]]
                    ).hexdigest()
                    assert sha256_file(att_path) == expected_sha
                    assert attachments[0].get("sha256") == expected_sha
                    assert attachments[0].get("parent_id") == paper["id"]
                    assert attachments[0].get("parent_sha256") == paper["pdf_sha256"]
                    sidecar_path = Path(ctx.library.root) / attachments[0]["sidecar"]
                    assert sidecar_path.is_file()
                    sidecar_data = json.loads(sidecar_path.read_text(encoding="utf-8"))
                    assert (
                        sidecar_data.get("identity_validation", {}).get("document_role")
                        == "SUPPLEMENT"
                    )
                    assert (
                        sidecar_data.get("parent", {}).get("pdf_sha256")
                        == paper["pdf_sha256"]
                    )
                    inv_path = find_json_path(
                        att_path.parent
                        / f"{Path(paper['pdf_path']).stem}.si-inventory.json"
                    )
                    assert inv_path.is_file()
                    inv_data = json.loads(inv_path.read_text(encoding="utf-8"))
                    assert inv_data.get("entries")
        finally:
            for el in created:
                try:
                    el.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


@pytest.mark.parametrize("bad_profile", ["../escape", "linked-prof"])
def test_r1_06_library_ui_invalid_or_linked_profile_warns_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_profile: str,
) -> None:
    """Invalid or reparse-point profile in allowed mode must warn explicitly and never fall back."""
    pytest.importorskip("nicegui")
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        created: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                profile_root = tmp_path / "profiles"
                _seed_profile(profile_root, "default")
                linked_prof = _seed_profile(profile_root, "linked-prof")
                if bad_profile == "linked-prof":
                    monkeypatch.setattr(
                        defaults,
                        "is_reparse_point",
                        lambda p: Path(p) == linked_prof,
                    )

                p1 = make_verified_paper(
                    ctx.library,
                    doi="10.1000/lib-ui-bad",
                    title="Invalid Profile Paper",
                    folder="cat",
                )
                ctx.settings.set(
                    "acquisition",
                    {
                        "public_only": False,
                        "browser_enabled": True,
                        "browser": {
                            "profile_root": str(profile_root),
                            "profile_name": bad_profile,
                        },
                    },
                )

                browser_constructions: list[str] = []

                class SpySession:
                    def __init__(self, config):
                        self.config = config
                        self.connection_diagnostic = None
                        browser_constructions.append(config.profile_name)

                    def __enter__(self):
                        return self

                    def __exit__(self, *_args):
                        return False

                    def pump_events(self, seconds=0.1):
                        return None

                monkeypatch.setattr(browser_mod, "BrowserSession", SpySession)
                orig_acq = sup_mod.acquire_supplements

                def fake_acq(main_pdf, **kw):
                    si_bytes = pdf_bytes(title="Explicitly Selected Profile SI")
                    page_url, page_fetch, file_fetch, _ = _fake_oa_si_hooks(
                        p1["doi"], payload_bytes=si_bytes
                    )
                    kw.pop("browser_session", None)
                    return orig_acq(
                        main_pdf,
                        **kw,
                        page_urls=[page_url],
                        page_fetch=page_fetch,
                        file_fetch=file_fetch,
                    )

                monkeypatch.setattr(sup_mod, "acquire_supplements", fake_acq)

                with ui.column() as container:
                    created.append(container)
                    render_library_page(app_ctx, query_params={"paper": p1["id"]})
                    await _trigger_initial_timers(container)
                    open_btn = next(
                        el
                        for el in container.descendants()
                        if isinstance(el, ui.button)
                        and "联网补抓 SI" in (el.text or "")
                    )
                    before_children = set(root_layout.default_slot.children)
                    await _click_button(open_btn)
                    added_children = [
                        el
                        for el in root_layout.default_slot.children
                        if el not in before_children
                    ]
                    created.extend(added_children)
                    dlg = next(el for el in added_children if isinstance(el, ui.dialog))
                    dlg_elems = list(dlg.descendants())

                warn_labels = [
                    el.text
                    for el in dlg_elems
                    if isinstance(el, ui.label)
                    and "an-warn-banner" in " ".join(el._classes or [])
                ]
                assert warn_labels, (
                    "Expected explicit an-warn-banner for invalid profile"
                )
                assert any("不会静默回退" in w for w in warn_labels)
                if bad_profile == "linked-prof":
                    assert any("符号链接" in w or "目录联接" in w for w in warn_labels)
                else:
                    assert any("无效" in w for w in warn_labels)

                profile_sel = next(el for el in dlg_elems if isinstance(el, ui.select))
                assert profile_sel.value is None, (
                    "Invalid/linked profile must NEVER silently fall back to 'default'"
                )
                assert "default" in profile_sel.options

                submit_btn = next(
                    el
                    for el in dlg_elems
                    if isinstance(el, ui.button) and "开始补抓 SI" in (el.text or "")
                )
                await _click_button(submit_btn)
                assert [
                    j for j in ctx.jobs.list() if j.get("kind") == "si_acquisition"
                ] == []
                assert browser_constructions == []

                # Explicit valid choice succeeds using the user-selected profile
                profile_sel.set_value("default")
                await _click_button(submit_btn)
                si_jobs = [
                    j for j in ctx.jobs.list() if j.get("kind") == "si_acquisition"
                ]
                assert len(si_jobs) == 1
                done = wait_job(ctx.jobs, si_jobs[0]["id"], timeout=10.0)
                assert done["status"] == "COMPLETED"
                assert browser_constructions == ["default"]
                assert done["result"]["browser_profile"] == "default"
        finally:
            for el in created:
                try:
                    el.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())
