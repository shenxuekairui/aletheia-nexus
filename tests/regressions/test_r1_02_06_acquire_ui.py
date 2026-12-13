"""Round-1 regression tests for Items 02 and 06 on /acquire UI and AcquirePresenter."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from an_testkit.pdf import pdf_bytes, write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.acquire.access import batch as batch_mod
from aletheia_nexus.acquire.access import browser as browser_mod
from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.services import standalone_supplements as ss_mod
from aletheia_nexus.workbench import defaults
from aletheia_nexus.workbench import supplements as sup_mod
from aletheia_nexus.workbench.translation import TranslationService
from aletheia_nexus.workbench.web.pages import acquire as acquire_page
from aletheia_nexus.workbench.web.pages.acquire import (
    render_acquire_page,
    resolve_browser_profile_selector,
)
from aletheia_nexus.workbench.web.presenters.acquire_presenter import AcquirePresenter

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


def _find_translation_controls(elems: list[Any]):
    from nicegui import ui

    enable_cb = None
    for el in elems:
        if isinstance(el, ui.element) and "an-option-row" in " ".join(
            el._classes or []
        ):
            labels = [
                d.text
                for d in el.descendants()
                if isinstance(d, ui.label) and getattr(d, "text", None)
            ]
            if any("自动补充中文译名" in txt for txt in labels):
                cbs = [d for d in el.descendants() if isinstance(d, ui.checkbox)]
                if cbs:
                    enable_cb = cbs[0]
                    break
    assert enable_cb is not None

    consent_cb = next(
        el
        for el in elems
        if isinstance(el, ui.checkbox)
        and "明确授权自动翻译产生外部模型费用" in (el.text or "")
    )
    cost_num = next(
        el for el in elems if isinstance(el, ui.number) and el.label == "上限 (CNY)"
    )
    lang_sel = next(
        el
        for el in elems
        if isinstance(el, ui.select)
        and str(el._props.get("label") or "") == "目标译文语言"
    )
    return enable_cb, consent_cb, cost_num, lang_sel


def _find_browser_controls(elems: list[Any]):
    from nicegui import ui

    public_cb = None
    browser_cb = None
    for el in elems:
        if isinstance(el, ui.element) and "an-option-row" in " ".join(
            el._classes or []
        ):
            labels = [
                d.text
                for d in el.descendants()
                if isinstance(d, ui.label) and getattr(d, "text", None)
            ]
            if any("仅使用公开免费渠道" in txt for txt in labels):
                cbs = [d for d in el.descendants() if isinstance(d, ui.checkbox)]
                if cbs:
                    public_cb = cbs[0]
            elif any("允许使用 AN 受控浏览器" in txt for txt in labels):
                cbs = [d for d in el.descendants() if isinstance(d, ui.checkbox)]
                if cbs:
                    browser_cb = cbs[0]
    profile_selects = [
        el
        for el in elems
        if isinstance(el, ui.select)
        and "浏览器会话" in str(el._props.get("label") or "")
    ]
    assert public_cb is not None
    assert browser_cb is not None
    assert len(profile_selects) == 2
    return public_cb, browser_cb, profile_selects[0], profile_selects[1]


def _make_oa_si_hooks(doi: str):
    body = pdf_bytes(title=f"SI for {doi}")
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


# ==================== ITEM 06: BROWSER POLICY IN /acquire UI & PRESENTER ====================


def test_r1_06_acquire_resolve_browser_profile_delegates_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_root = tmp_path / "profiles"
    _seed_profile(profile_root, "default")
    _seed_profile(profile_root, "linked-prof")

    assert (
        resolve_browser_profile_selector(
            {
                "public_only": True,
                "browser_enabled": True,
                "browser": {
                    "profile_root": str(profile_root),
                    "profile_name": "default",
                },
            }
        )["selected"]
        is None
    )

    bad = resolve_browser_profile_selector(
        {
            "public_only": False,
            "browser_enabled": True,
            "browser": {
                "profile_root": str(profile_root),
                "profile_name": "../outside",
            },
        }
    )
    assert bad["selected"] is None
    assert bad["valid"] is False
    assert bad["warnings"]

    linked = profile_root / "linked-prof"
    monkeypatch.setattr(defaults, "is_reparse_point", lambda p: Path(p) == linked)
    linked_info = resolve_browser_profile_selector(
        {
            "public_only": False,
            "browser_enabled": True,
            "browser": {
                "profile_root": str(profile_root),
                "profile_name": "linked-prof",
            },
        }
    )
    assert linked_info["selected"] is None
    assert linked_info["valid"] is False
    assert linked_info["warnings"]
    assert (
        acquire_page._DEFAULT_BROWSER_PROFILE_CHOICES
        is defaults.browser_profile_choices
    )


@pytest.mark.parametrize("base_policy,expected_allowed", POLICY_MATRIX)
@pytest.mark.parametrize("has_historical", [False, True])
def test_r1_06_acquire_tab1_and_tab2_ui_policy_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_policy: dict[str, bool],
    expected_allowed: bool,
    has_historical: bool,
) -> None:
    """Tab 1 & Tab 2 must disable/clear browser profile in restricted modes and use selected isolated session when allowed."""
    pytest.importorskip("nicegui")
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                profile_root = tmp_path / "profiles"
                if has_historical:
                    _seed_profile(profile_root, "human-handoff")
                    _seed_profile(profile_root, "isolated-acq")

                acq_cfg: dict[str, Any] = dict(base_policy)
                if not base_policy:
                    # Explicit restricted baseline when acquisition settings are empty.
                    acq_cfg = {"public_only": False, "browser_enabled": False}
                if has_historical:
                    acq_cfg["browser"] = {
                        "profile_root": str(profile_root),
                        "profile_name": "isolated-acq",
                    }
                else:
                    acq_cfg["browser"] = {"profile_root": str(profile_root)}
                ctx.settings.set("acquisition", acq_cfg)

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
                monkeypatch.setattr(batch_mod, "BrowserSession", SpySession)
                monkeypatch.setattr(
                    "aletheia_nexus.workbench.acquisition.BrowserSession", SpySession
                )

                doi = "10.1000/r1-06-acquire-ui"
                pdf_file = ctx.library.root / "r1-06-oa.pdf"
                write_pdf(pdf_file, [[(50, 720, 12, f"Verified {doi}")]], title="OA")
                sidecar = acquisition_sidecar_path(pdf_file)
                sidecar.parent.mkdir(parents=True, exist_ok=True)
                sidecar.write_text(
                    json.dumps(
                        {
                            "schema": "aletheia-nexus/acquisition-record/v1",
                            "status": "VERIFIED",
                            "target": {"doi": doi, "expected_title": "OA"},
                            "retrieval": {
                                "sha256": hashlib.sha256(
                                    pdf_file.read_bytes()
                                ).hexdigest()
                            },
                            "pdf_validation": {"valid_pdf": True, "page_count": 1},
                            "identity_validation": {
                                "status": "MATCH",
                                "document_role": "ARTICLE",
                            },
                        }
                    ),
                    encoding="utf-8",
                )

                def fake_acquire_maximized(value, **kwargs):
                    if not expected_allowed:
                        assert kwargs.get("browser_session") is None
                    return SimpleNamespace(
                        doi=doi,
                        status=MaximizedAcquisitionStatus.VERIFIED,
                        verified_path=pdf_file,
                        verified_result=None,
                        browser_attempts=(),
                        elsevier_attempt=None,
                        base_result=None,
                        message="OA verified",
                    )

                monkeypatch.setattr(
                    batch_mod, "acquire_full_text_maximized", fake_acquire_maximized
                )

                page_url, page_fetch, file_fetch, _ = _make_oa_si_hooks(doi)
                orig_si_acquire = ss_mod.StandaloneSupplementService.acquire

                def fake_si_acquire(self, target_doi, **kw):
                    if not expected_allowed:
                        assert kw.get("browser_session") is None
                    return orig_si_acquire(
                        self,
                        target_doi,
                        **kw,
                        page_fetch=page_fetch,
                        file_fetch=file_fetch,
                        metadata_lookup=lambda _d: SimpleNamespace(
                            doi=doi,
                            title="OA",
                            authors=[],
                            journal="J",
                            year=2025,
                            publisher="Nature",
                            url=page_url,
                        ),
                        pmc_lookup=lambda *_a, **_k: None,
                    )

                monkeypatch.setattr(
                    ss_mod.StandaloneSupplementService, "acquire", fake_si_acquire
                )
                monkeypatch.setattr(
                    sup_mod,
                    "acquire_supplements",
                    lambda *_a, **_k: {"status": "COMPLETED", "items": []},
                )

                with ui.column() as container:
                    containers.append(container)
                    render_acquire_page(app_ctx)
                    elems = list(container.descendants())

                public_cb, browser_cb, tab1_sel, tab2_sel = _find_browser_controls(
                    elems
                )
                labels = [
                    el.text
                    for el in elems
                    if isinstance(el, ui.label) and getattr(el, "text", None)
                ]

                if not expected_allowed:
                    assert tab1_sel.value is None
                    assert tab2_sel.value is None
                    assert tab1_sel.enabled is False
                    assert tab2_sel.enabled is False
                    assert any(
                        "仅使用公开来源" in t or "未开启「允许使用 AN 受控浏览器」" in t
                        for t in labels
                    )
                    if has_historical:
                        assert any(
                            "isolated-acq" in t and "不会启用" in t for t in labels
                        )
                else:
                    expected_prof = "isolated-acq" if has_historical else "default"
                    assert tab1_sel.enabled is True
                    assert tab2_sel.enabled is True
                    assert tab1_sel.value == expected_prof
                    assert tab2_sel.value == expected_prof

                # Tab 1 submission
                doi_box = next(
                    el
                    for el in elems
                    if isinstance(el, ui.textarea)
                    and "每行输入 DOI" in str(el._props.get("placeholder", ""))
                )
                doi_box.set_value(doi)
                tab1_submit = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button) and "启动获取任务" in (el.text or "")
                )
                await _click_button(tab1_submit)
                for job in ctx.jobs.list():
                    if job.get("kind") == "acquisition":
                        done1 = wait_job(ctx.jobs, job["id"], timeout=10.0)
                        assert done1["status"] == "COMPLETED"
                        assert done1["result"]["browser_allowed"] is expected_allowed
                        if not expected_allowed:
                            assert done1["result"]["browser_profile"] is None
                            assert done1["parameters"]["browser_profile"] is None
                        else:
                            assert done1["result"]["browser_profile"] == (
                                "isolated-acq" if has_historical else "default"
                            )

                # Tab 2 standalone SI submission
                si_doi_box = next(
                    el
                    for el in elems
                    if isinstance(el, ui.textarea)
                    and str(el._props.get("label") or "") == "输入论文 DOI（每行一条）"
                )
                si_doi_box.set_value(doi)
                tab2_submit = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button)
                    and "启动独立 SI 获取" in (el.text or "")
                )
                await _click_button(tab2_submit)
                for job in ctx.jobs.list():
                    if job.get("kind") == "si_acquisition":
                        done2 = wait_job(ctx.jobs, job["id"], timeout=10.0)
                        assert done2["status"] == "COMPLETED"
                        assert done2["result"]["browser_used"] is expected_allowed
                        if not expected_allowed:
                            assert done2["result"]["browser_profile"] is None
                            assert done2["parameters"]["browser_profile"] is None
                        else:
                            assert done2["result"]["browser_profile"] == (
                                "isolated-acq" if has_historical else "default"
                            )

                if not expected_allowed:
                    assert browser_constructions == []
                else:
                    expected_prof = "isolated-acq" if has_historical else "default"
                    assert browser_constructions
                    assert all(p == expected_prof for p in browser_constructions)
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_06_acquire_ui_toggling_policy_syncs_and_invalid_profile_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Toggling policy disables/re-enables both tabs; invalid/reparse-point profile errors without silent fallback."""
    pytest.importorskip("nicegui")
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.lease
                profile_root = tmp_path / "profiles"
                _seed_profile(profile_root, "default")
                _seed_profile(profile_root, "campus-inst")
                linked_prof = _seed_profile(profile_root, "linked-prof")
                monkeypatch.setattr(
                    defaults, "is_reparse_point", lambda p: Path(p) == linked_prof
                )

                ctx.settings.set(
                    "acquisition",
                    {
                        "public_only": False,
                        "browser_enabled": True,
                        "browser": {
                            "profile_root": str(profile_root),
                            "profile_name": "campus-inst",
                        },
                    },
                )
                with ui.column() as c1:
                    containers.append(c1)
                    render_acquire_page(app_ctx)
                    elems = list(c1.descendants())

                public_cb, browser_cb, tab1_sel, tab2_sel = _find_browser_controls(
                    elems
                )
                assert tab1_sel.value == "campus-inst"
                assert tab2_sel.value == "campus-inst"

                # Toggle public_only -> True: both selectors disabled & None
                public_cb.set_value(True)
                await asyncio.sleep(0.05)
                assert tab1_sel.value is None and tab1_sel.enabled is False
                assert tab2_sel.value is None and tab2_sel.enabled is False

                # Toggle back -> False: saved profile "campus-inst" is restored
                public_cb.set_value(False)
                await asyncio.sleep(0.05)
                assert tab1_sel.value == "campus-inst" and tab1_sel.enabled is True
                assert tab2_sel.value == "campus-inst" and tab2_sel.enabled is True

                # Reparse-point profile in settings -> explicit warning, value=None, no silent fallback
                ctx.settings.set(
                    "acquisition",
                    {
                        "public_only": False,
                        "browser_enabled": True,
                        "browser": {
                            "profile_root": str(profile_root),
                            "profile_name": "linked-prof",
                        },
                    },
                )
                with ui.column() as c2:
                    containers.append(c2)
                    render_acquire_page(app_ctx)
                    elems2 = list(c2.descendants())

                _, _, bad_tab1_sel, bad_tab2_sel = _find_browser_controls(elems2)
                assert bad_tab1_sel.value is None
                assert bad_tab2_sel.value is None
                assert "default" in bad_tab1_sel.options
                warn_labels = [
                    el.text
                    for el in elems2
                    if isinstance(el, ui.label)
                    and "an-warn-banner" in " ".join(el._classes or [])
                ]
                assert warn_labels
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_06_submit_standalone_si_and_submit_retry_restrict_stale_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)

        # Whitespace browser_session rejected synchronously
        with pytest.raises(ValueError, match="浏览器会话名称"):
            p.submit_standalone_si("10.1000/si-ws", browser_session="   ")

        # Restricted mode ignores stale browser_session and constructs 0 BrowserSessions
        ctx.settings.set(
            "acquisition",
            {
                "public_only": True,
                "browser_enabled": False,
                "browser": {"profile_name": "human-handoff"},
            },
        )
        seen_calls: list[dict[str, Any]] = []

        def fake_acquire_many(self, requests, *, context=None, **options):
            seen_calls.append(options)
            return {"status": "COMPLETED", "items": [], "browser_used": False}

        monkeypatch.setattr(
            ss_mod.StandaloneSupplementService, "acquire_many", fake_acquire_many
        )
        si_job = p.submit_standalone_si(
            "10.1000/si-restricted",
            browser_session="human-handoff",
        )
        si_done = wait_job(ctx.jobs, si_job["id"])
        assert si_done["status"] == "COMPLETED"
        assert seen_calls[0]["public_only"] is True
        assert seen_calls[0]["browser_enabled"] is False
        assert seen_calls[0]["browser_profile"] is None
        assert seen_calls[0]["browser_session"] is None
        assert si_done["parameters"]["browser_profile"] is None

        # submit_retry must NOT inherit browser_enabled=True or stale profile from preview["options"]
        # when current settings restrict browser, and must force title_translation.consent=False.
        parent_job = ctx.jobs.submit(
            "acquisition",
            "parent",
            [{"doi": "10.1000/retry-policy"}],
            lambda _ctx: {"status": "FAILED", "items": []},
            parameters={
                "library": str(ctx.library.root),
                "requests": [{"doi": "10.1000/retry-policy"}],
                "public_only": False,
                "browser_enabled": True,
                "browser": {"profile_name": "stale-parent-profile"},
                "workflow": {"title_translation": {"enabled": True, "consent": True}},
            },
        )
        wait_job(ctx.jobs, parent_job["id"])
        preview = p.retry_preview(parent_job["id"])
        assert preview["options"]["browser_enabled"] is True
        assert preview["options"]["browser"]["profile_name"] == "stale-parent-profile"

        seen_worker_opts: list[dict[str, Any]] = []
        monkeypatch.setattr(
            ctx.acquisition,
            "run",
            lambda reqs, opts, **_kw: (
                seen_worker_opts.append(opts),
                {"status": "COMPLETED", "items": []},
            )[1],
        )
        retry_job = p.submit_retry(
            preview,
            [preview["rows"][0]["id"]],
            parameters={},
            workflow={
                "auto_parse": False,
                "title_translation": {"enabled": True, "consent": True},
            },
        )
        retry_done = wait_job(ctx.jobs, retry_job["id"])
        assert retry_done["status"] == "COMPLETED"
        assert retry_done["parameters"]["browser_allowed"] is False
        assert retry_done["parameters"]["browser_profile"] is None
        assert retry_done["parameters"]["public_only"] is True
        assert retry_done["parameters"]["browser_enabled"] is False
        assert seen_worker_opts[0]["public_only"] is True
        assert seen_worker_opts[0]["browser_enabled"] is False
        assert "profile_name" not in (seen_worker_opts[0].get("browser") or {})
        assert (
            "consent" not in retry_done["parameters"]["workflow"]["title_translation"]
        )

        # save_preset_from_ui strips all consent fields & refresh
        saved = p.save_preset_from_ui(
            "r1-strip-preset",
            parameters={
                **p.default_parameters(),
                "refresh": True,
                "consent": True,
                "consent_grant": "secret-grant",
            },
            workflow={
                "auto_parse": False,
                "title_translation": {
                    "enabled": True,
                    "consent": True,
                    "consent_grant": "secret-grant-2",
                    "consent_token": "tok",
                },
            },
        )
        dumped = json.dumps(saved, ensure_ascii=False)
        for forbidden in ("consent", "consent_grant", "consent_token", "refresh"):
            assert f'"{forbidden}":' not in dumped


# ==================== ITEM 02: SINGLE-USE ATOMIC AUTO-TRANSLATION CONSENT ====================


def test_r1_02_acquire_ui_consent_resets_across_all_triggers_and_double_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test all 5 consent reset triggers in /acquire UI plus double-click single-use protection."""
    pytest.importorskip("nicegui")
    from nicegui import core, ui

    root_layout = ui.context.client.layout

    async def scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path) as app_ctx:
                ctx = app_ctx.raw_context
                p1_src = tmp_path / "p1.pdf"
                write_pdf(p1_src)
                paper = ctx.library.import_pdf(
                    p1_src, title="Uncached English Catalyst Title"
                )

                translation_calls: list[tuple[list[str], bool]] = []

                def fake_run(requests, options=None, *, on_item=None, **_kw):
                    row = {
                        "id": "item_1",
                        "status": "VERIFIED",
                        "pdf": paper["pdf_path"],
                        "request": requests[0],
                    }
                    if on_item is not None:
                        row = on_item(row)
                    return {"status": "COMPLETED", "items": [row]}

                def fake_translate(
                    ids, options=None, *, consent=False, context=None, budget=None
                ):
                    translation_calls.append((list(ids), bool(consent)))
                    if not consent:
                        return {
                            "status": "FAILED",
                            "code": "consent_required",
                            "calls": [],
                        }
                    return {"status": "COMPLETED", "items": list(ids), "calls": []}

                monkeypatch.setattr(ctx.acquisition, "run", fake_run)
                monkeypatch.setattr(ctx.translation, "translate", fake_translate)

                # Save a preset carrying enabled=True (consent stripped)
                AcquirePresenter(app_ctx.lease).save_preset_from_ui(
                    "auto-trans-preset",
                    parameters=AcquirePresenter(app_ctx.lease).default_parameters(),
                    workflow={
                        "auto_parse": False,
                        "title_translation": {
                            "enabled": True,
                            "consent": True,
                            "options": {"max_cost": 0.75},
                        },
                    },
                )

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
                enable_cb, consent_cb, cost_num, lang_sel = _find_translation_controls(
                    elems
                )
                submit_btn = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button) and "启动获取任务" in (el.text or "")
                )
                preview_btn = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button) and "解析预览" in (el.text or "")
                )
                preset_sel = next(
                    el
                    for el in elems
                    if isinstance(el, ui.select)
                    and "加载获取预设" in str(el._props.get("label") or "")
                )
                template_sel = next(
                    el
                    for el in elems
                    if isinstance(el, ui.select)
                    and isinstance(el.options, dict)
                    and "{title_original}" in el.options
                )

                # Draft load leaves consent unchecked
                assert consent_cb.value is False

                doi_box.set_value("10.1000/r1-02-a")
                enable_cb.set_value(True)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # Trigger 2: cost change + revert resets consent
                consent_cb.set_value(True)
                cost_num.set_value(1.0)
                cost_num.set_value(0.5)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # Trigger 3a: text edit + revert resets consent
                consent_cb.set_value(True)
                doi_box.set_value("10.1000/r1-02-b")
                doi_box.set_value("10.1000/r1-02-a")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # Trigger 3b: preview row toggle resets consent
                await _click_button(preview_btn)
                consent_cb.set_value(True)
                row_cbs = [
                    el
                    for el in c.descendants()
                    if isinstance(el, ui.checkbox)
                    and el not in {enable_cb, consent_cb}
                    and not el.text
                ]
                # Find the preview row checkbox inside preview_card
                assert row_cbs
                preview_row_cb = next(cb for cb in row_cbs if cb.value is True)
                # Toggle off and back on inside preview card
                for el in c.descendants():
                    if isinstance(el, ui.label) and "输入解析预览" in (el.text or ""):
                        panel = el.parent_slot.parent.parent_slot.parent
                        p_cbs = [
                            d for d in panel.descendants() if isinstance(d, ui.checkbox)
                        ]
                        if p_cbs:
                            preview_row_cb = p_cbs[0]
                            break
                preview_row_cb.set_value(False)
                preview_row_cb.set_value(True)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # Trigger 4: translation target language / template / enable toggle resets consent
                consent_cb.set_value(True)
                lang_sel.set_value("zh-TW")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                consent_cb.set_value(True)
                template_sel.set_value("{year}-{title_zh}")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                consent_cb.set_value(True)
                enable_cb.set_value(False)
                enable_cb.set_value(True)
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # Trigger 5: preset load resets consent
                consent_cb.set_value(True)
                preset_sel.set_value("auto-trans-preset")
                await asyncio.sleep(0.05)
                assert consent_cb.value is False

                # Trigger 1 + double-click: single consent + 2 rapid clicks -> at most 1 consent=True call
                consent_cb.set_value(True)
                await _click_button(submit_btn)
                await _click_button(submit_btn)
                for job in ctx.jobs.list():
                    if job.get("kind") == "acquisition":
                        wait_job(ctx.jobs, job["id"], timeout=10.0)

                assert consent_cb.value is False
                authorized_calls = [c for c in translation_calls if c[1] is True]
                assert len(authorized_calls) == 1
        finally:
            for container in containers:
                try:
                    container.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(scenario())


def test_r1_02_presenter_single_use_grant_and_post_failure_retry_cannot_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-offline-mock-transport-only")
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p = AcquirePresenter(app_ctx.lease)
        prev = p.build_preview("10.1000/r1-02-grant")
        wf = p.default_workflow()
        wf["auto_parse"] = False
        wf["title_translation"]["enabled"] = True
        wf["title_translation"]["consent"] = True

        seen_http_calls: list[list[str]] = []

        def handler(request):
            body = json.loads(request.content)
            payload = json.loads(body["input"][0]["content"][0]["text"])
            seen_http_calls.append([row["id"] for row in payload["titles"]])
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {
                                            "translations": [
                                                {
                                                    "id": row["id"],
                                                    "title": "催化剂测试标题",
                                                }
                                                for row in payload["titles"]
                                            ]
                                        },
                                        ensure_ascii=False,
                                    ),
                                }
                            ],
                        }
                    ],
                    "usage": {
                        "input_tokens": 50,
                        "output_tokens": 20,
                        "input_tokens_details": {"cached_tokens": 0},
                    },
                },
            )

        ctx.translation = TranslationService(
            ctx.library, ctx.workspace, transport=httpx.MockTransport(handler)
        )
        p1_src = tmp_path / "p1.pdf"
        write_pdf(p1_src)
        paper = ctx.library.import_pdf(p1_src, title="Single Use Grant Catalyst")

        def fail_once_or_verify(requests, options=None, *, on_item=None, **_kw):
            row = {
                "id": "item_1",
                "status": "VERIFIED",
                "pdf": paper["pdf_path"],
                "request": requests[0],
            }
            if on_item is not None:
                row = on_item(row)
            return {"status": "COMPLETED", "items": [row]}

        monkeypatch.setattr(ctx.acquisition, "run", fail_once_or_verify)

        # Grant bound to options & input: cost drift must fail closed
        drifted_grant = p.issue_translation_consent_grant(
            options=wf["title_translation"]["options"],
            text="10.1000/r1-02-grant",
        )
        wf_drifted = {
            **wf,
            "title_translation": {
                **wf["title_translation"],
                "options": {**wf["title_translation"]["options"], "max_cost": 2.0},
            },
        }
        with pytest.raises(ValueError, match="已使用|过期|变更"):
            p.submit_paper_acquisition(
                prev["rows"],
                prev["request_map"],
                parameters=p.default_parameters(),
                workflow=wf_drifted,
                consent_grant=drifted_grant,
                consent_text="10.1000/r1-02-grant",
            )

        # Valid single-use grant succeeds once, then replay fails closed
        grant = p.issue_translation_consent_grant(
            options=wf["title_translation"]["options"],
            text="10.1000/r1-02-grant",
        )
        job = p.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            parameters=p.default_parameters(),
            workflow=wf,
            consent_grant=grant,
            consent_text="10.1000/r1-02-grant",
        )
        done = wait_job(ctx.jobs, job["id"])
        assert done["status"] == "COMPLETED"
        assert seen_http_calls == [[paper["id"]]]
        assert "consent_grant" not in json.dumps(done, ensure_ascii=False)

        with pytest.raises(ValueError, match="已使用|过期|变更"):
            p.submit_paper_acquisition(
                prev["rows"],
                prev["request_map"],
                parameters=p.default_parameters(),
                workflow=wf,
                consent_grant=grant,
                consent_text="10.1000/r1-02-grant",
            )

        # Post-failure retry must NOT replay prior auto-translation consent
        seen_http_calls.clear()
        p2_src = tmp_path / "p2.pdf"
        write_pdf(p2_src, width=220, height=300)
        paper2 = ctx.library.import_pdf(p2_src, title="Uncached Retry Catalyst")
        failed_parent = ctx.jobs.submit(
            "acquisition",
            "failed-parent",
            [{"doi": "10.1000/r1-02-retry"}],
            lambda _ctx: {"status": "FAILED", "items": []},
            parameters={
                "library": str(ctx.library.root),
                "requests": [{"doi": "10.1000/r1-02-retry"}],
                "workflow": {
                    "auto_parse": False,
                    "title_translation": {"enabled": True, "consent": True},
                },
            },
        )
        wait_job(ctx.jobs, failed_parent["id"])
        retry_prev = p.retry_preview(failed_parent["id"])
        monkeypatch.setattr(
            ctx.acquisition,
            "run",
            lambda reqs, opts=None, *, on_item=None, **_kw: {
                "status": "COMPLETED",
                "items": [
                    on_item(
                        {
                            "id": "item_2",
                            "status": "VERIFIED",
                            "pdf": paper2["pdf_path"],
                            "request": reqs[0],
                        }
                    )
                ],
            },
        )
        retry_job = p.submit_retry(
            retry_prev,
            [retry_prev["rows"][0]["id"]],
            parameters=p.default_parameters(),
            workflow=wf,
        )
        retry_done = wait_job(ctx.jobs, retry_job["id"])
        assert retry_done["status"] == "PARTIAL"
        assert seen_http_calls == []
