"""Round-1 regression tests for Item 06 (browser policy) and Item 02 (workflow auto-translation)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from an_testkit.library import make_verified_paper
from an_testkit.pdf import pdf_bytes, write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.acquire.access import browser as browser_mod
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.services import browser_policy
from aletheia_nexus.services import standalone_supplements as ss_mod
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.services.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.workbench import supplements as sup_mod
from aletheia_nexus.workbench.acquisition_workflow import (
    acquisition_worker,
    reacquire_supplements_for_papers,
    translate_missing_english,
)
from aletheia_nexus.workbench.defaults import (
    browser_access_allowed,
    resolve_browser_profile_selector,
    validate_browser_profile_policy,
)
from aletheia_nexus.workbench.translation import TranslationService
from aletheia_nexus.workbench.web.presenters.library_presenter import LibraryPresenter

POLICY_MATRIX = [
    (True, False, False),
    (True, True, False),
    (False, False, False),
    (False, True, True),
]


def _seed_historical_profile(root: Path, name: str = "human-handoff") -> Path:
    prof = root / name
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "Preferences").write_text('{"historical": true}', encoding="utf-8")
    return prof


def _fake_oa_si_hooks(doi: str, *, payload_bytes: bytes | None = None):
    body = payload_bytes or pdf_bytes(title=f"SI for {doi}")
    page_url = f"https://www.nature.com/articles/{doi.split('/', 1)[1]}"
    file_url = f"https://www.nature.com/files/{doi.split('/', 1)[1]}-si.pdf"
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
        part = Path(output_dir) / "dl.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(body)
        return SimpleNamespace(
            local_path=part,
            sha256=hashlib.sha256(body).hexdigest(),
            final_url=url,
        )

    return page_url, page_fetch, file_fetch


@pytest.mark.parametrize("public_only,browser_enabled,expected_allowed", POLICY_MATRIX)
@pytest.mark.parametrize("has_historical", [False, True])
def test_r1_06_policy_resolver_matrix_empty_and_historical(
    tmp_path: Path,
    public_only: bool,
    browser_enabled: bool,
    expected_allowed: bool,
    has_historical: bool,
) -> None:
    profile_root = tmp_path / "profiles"
    if has_historical:
        _seed_historical_profile(profile_root, "human-handoff")
        _seed_historical_profile(profile_root, "isolated-inst")

    params: dict = {
        "public_only": public_only,
        "browser_enabled": browser_enabled,
    }
    if has_historical:
        params["browser"] = {
            "profile_root": str(profile_root),
            "profile_name": "isolated-inst",
        }
    else:
        params["browser"] = {"profile_root": str(profile_root)}

    assert browser_access_allowed(params) is expected_allowed
    info = resolve_browser_profile_selector(params)
    assert info["browser_allowed"] is expected_allowed

    if not expected_allowed:
        assert info["selected"] is None
        assert info["profiles"] == {}
    else:
        expected_name = "isolated-inst" if has_historical else "default"
        assert info["selected"] == expected_name
        assert expected_name in info["profiles"]


def test_r1_06_policy_resolver_empty_config_and_invalid_profiles_never_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert browser_access_allowed({}) is False
    assert browser_access_allowed(None) is False
    empty_info = resolve_browser_profile_selector({})
    assert empty_info["browser_allowed"] is False
    assert empty_info["selected"] is None
    assert empty_info["profiles"] == {}

    profile_root = tmp_path / "profiles"
    _seed_historical_profile(profile_root, "default")
    _seed_historical_profile(profile_root, "linked-prof")
    file_prof = profile_root / "file-prof"
    file_prof.write_text("not a dir", encoding="utf-8")

    # Invalid profile name must NOT silently fall back to "default"
    bad_name = resolve_browser_profile_selector(
        {
            "public_only": False,
            "browser_enabled": True,
            "browser": {"profile_root": str(profile_root), "profile_name": "../escape"},
        }
    )
    assert bad_name["browser_allowed"] is True
    assert bad_name["selected"] is None
    assert bad_name["valid"] is False
    assert bad_name["warnings"]

    # Reparse-point / junction profile must NOT silently fall back to "default"
    linked_path = profile_root / "linked-prof"
    monkeypatch.setattr(
        browser_policy, "is_reparse_point", lambda p: Path(p) == linked_path
    )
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

    with pytest.raises(ValueError, match="符号链接|目录联接"):
        validate_browser_profile_policy("linked-prof", profile_root=profile_root)

    with pytest.raises(ValueError, match="不是目录"):
        validate_browser_profile_policy("file-prof", profile_root=profile_root)

    with pytest.raises(ValueError, match="profile_name"):
        validate_browser_profile_policy("../escape", profile_root=profile_root)


@pytest.mark.parametrize(
    "public_only,browser_enabled,expected_allowed,has_historical,batch_size",
    [
        (True, True, False, True, 1),
        (False, False, False, True, 1),
        (False, True, True, False, 1),
        (False, True, True, True, 1),
        (True, True, False, True, 2),
        (False, True, True, True, 2),
    ],
)
def test_r1_06_reacquire_si_single_and_batch_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    public_only: bool,
    browser_enabled: bool,
    expected_allowed: bool,
    has_historical: bool,
    batch_size: int,
) -> None:
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        profile_root = tmp_path / "profiles"
        if has_historical:
            _seed_historical_profile(profile_root, "human-handoff")
            _seed_historical_profile(profile_root, "isolated-si")

        p1 = make_verified_paper(
            ctx.library, doi="10.1000/r1-06-a", title="R1 06 Paper A", folder="cat"
        )
        if batch_size == 1:
            target_ids = [p1["id"]]
        else:
            p2 = make_verified_paper(
                ctx.library, doi="10.1000/r1-06-b", title="R1 06 Paper B", folder="cat"
            )
            target_ids = [p1["id"], p2["id"]]

        if has_historical:
            ctx.settings.set(
                "acquisition",
                {
                    "public_only": public_only,
                    "browser_enabled": browser_enabled,
                    "browser": {
                        "profile_root": str(profile_root),
                        "profile_name": "isolated-si",
                    },
                },
            )
        else:
            ctx.settings.set(
                "acquisition",
                {
                    "public_only": public_only,
                    "browser_enabled": browser_enabled,
                },
            )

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

        seen_browser_sessions: list[Any] = []
        orig_acq = sup_mod.acquire_supplements

        def fake_acq(main_pdf, **kw):
            seen_browser_sessions.append(kw.get("browser_session"))
            doi = (
                "10.1000/r1-06-a"
                if p1["pdf_path"] == str(main_pdf)
                else "10.1000/r1-06-b"
            )
            page_url, page_fetch, file_fetch = _fake_oa_si_hooks(doi)
            kw.pop("browser_session", None)
            return orig_acq(
                main_pdf,
                **kw,
                page_urls=[page_url],
                page_fetch=page_fetch,
                file_fetch=file_fetch,
            )

        monkeypatch.setattr(sup_mod, "acquire_supplements", fake_acq)

        # Even if a stale/default "human-handoff" string is passed to presenter or backend,
        # restricted modes must construct 0 BrowserSessions and execute public OA/SI normally.
        job = LibraryPresenter(ctx).submit_reacquire_si(
            target_ids,
            browser_profile="human-handoff",
        )
        done = wait_job(ctx.jobs, job["id"], timeout=10.0)
        assert done["status"] == "COMPLETED"
        assert done["result"]["browser_used"] is expected_allowed

        if not expected_allowed:
            assert browser_constructions == []
            assert browser_entries == []
            assert seen_browser_sessions == [None] * batch_size
            assert done["parameters"]["browser_profile"] is None
            assert done["result"]["browser_profile"] is None
        else:
            assert browser_constructions == ["human-handoff"]
            assert browser_entries == ["human-handoff"]
            assert all(
                s is not None and s.config.profile_name == "human-handoff"
                for s in seen_browser_sessions
            )
            assert done["parameters"]["browser_profile"] == "human-handoff"
            assert done["result"]["browser_profile"] == "human-handoff"


@pytest.mark.parametrize("batch_size", [1, 2])
def test_r1_06_reacquire_si_empty_settings_direct_blocks_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch_size: int,
) -> None:
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        p1 = make_verified_paper(
            ctx.library, doi="10.1000/r1-06-a", title="R1 06 Paper A", folder="cat"
        )
        if batch_size == 1:
            target_ids = [p1["id"]]
        else:
            p2 = make_verified_paper(
                ctx.library, doi="10.1000/r1-06-b", title="R1 06 Paper B", folder="cat"
            )
            target_ids = [p1["id"], p2["id"]]

        ctx.settings.set("acquisition", {})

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

        seen_browser_sessions: list[Any] = []
        orig_acq = sup_mod.acquire_supplements

        def fake_acq(main_pdf, **kw):
            seen_browser_sessions.append(kw.get("browser_session"))
            doi = (
                "10.1000/r1-06-a"
                if p1["pdf_path"] == str(main_pdf)
                else "10.1000/r1-06-b"
            )
            page_url, page_fetch, file_fetch = _fake_oa_si_hooks(doi)
            kw.pop("browser_session", None)
            return orig_acq(
                main_pdf,
                **kw,
                page_urls=[page_url],
                page_fetch=page_fetch,
                file_fetch=file_fetch,
            )

        monkeypatch.setattr(sup_mod, "acquire_supplements", fake_acq)

        direct = reacquire_supplements_for_papers(
            ctx, target_ids, browser_profile="human-handoff"
        )
        assert direct["status"] == "COMPLETED"
        assert direct["browser_used"] is False
        assert browser_constructions == []
        assert seen_browser_sessions == [None] * batch_size


def test_r1_06_reacquire_si_rejects_reparse_point_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        paper = make_verified_paper(
            ctx.library, doi="10.1000/r1-06-link", title="Link Test", folder="cat"
        )
        profile_root = tmp_path / "profiles"
        _seed_historical_profile(profile_root, "default")
        bad_prof = _seed_historical_profile(profile_root, "bad-link")
        ctx.settings.set(
            "acquisition",
            {
                "public_only": False,
                "browser_enabled": True,
                "browser": {
                    "profile_root": str(profile_root),
                    "profile_name": "bad-link",
                },
            },
        )
        monkeypatch.setattr(
            browser_policy, "is_reparse_point", lambda p: Path(p) == bad_prof
        )
        with patch.object(browser_mod, "BrowserSession") as mock_bs:
            with pytest.raises(ValueError, match="符号链接|目录联接"):
                LibraryPresenter(ctx).submit_reacquire_si([paper["id"]])
            with pytest.raises(ValueError, match="符号链接|目录联接"):
                reacquire_supplements_for_papers(ctx, [paper["id"]])
            assert mock_bs.call_count == 0


@pytest.mark.parametrize(
    "public_only,browser_enabled,expected_allowed,has_historical",
    [
        (True, True, False, True),
        (False, False, False, False),
        (False, True, True, False),
        (False, True, True, True),
    ],
)
def test_r1_06_standalone_si_matrix_and_receipt_binding_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    public_only: bool,
    browser_enabled: bool,
    expected_allowed: bool,
    has_historical: bool,
) -> None:
    lib = LibraryService(tmp_path / "lib")
    svc = StandaloneSupplementService(lib)
    doi = "10.1000/standalone-r1-06"
    title = "Standalone R1 06 Paper"
    paper = make_verified_paper(lib, doi=doi, title=title, folder="cat")
    si_bytes = pdf_bytes(title="Standalone SI Payload")
    page_url, page_fetch, file_fetch = _fake_oa_si_hooks(doi, payload_bytes=si_bytes)

    profile_root = tmp_path / "profiles"
    if has_historical:
        _seed_historical_profile(profile_root, "human-handoff")
        _seed_historical_profile(profile_root, "isolated-sa")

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

    # Mock discovery/metadata offline while running real StandaloneSupplementService flow
    res: dict[str, Any]
    if expected_allowed and has_historical:
        res = svc.acquire_many(
            [{"doi": doi, "title": title}],
            public_only=public_only,
            browser_enabled=browser_enabled,
            browser_config=BrowserAccessConfig(
                profile_root=str(profile_root),
                profile_name="isolated-sa",
            ),
            metadata_lookup=lambda _d: SimpleNamespace(
                doi=doi,
                title=title,
                url=page_url,
                authors=[],
                journal="J",
                year=2026,
                publisher="P",
            ),
            pmc_lookup=lambda _d, _t: None,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
        )
    else:
        res = svc.acquire_many(
            [{"doi": doi, "title": title}],
            public_only=public_only,
            browser_enabled=browser_enabled,
            browser_profile="isolated-sa" if has_historical else "human-handoff",
            metadata_lookup=lambda _d: SimpleNamespace(
                doi=doi,
                title=title,
                url=page_url,
                authors=[],
                journal="J",
                year=2026,
                publisher="P",
            ),
            pmc_lookup=lambda _d, _t: None,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
        )

    assert res["status"] == "COMPLETED"
    assert res["browser_used"] is expected_allowed

    if not expected_allowed:
        assert browser_constructions == []
        assert res["browser_profile"] is None
    else:
        expected_prof = "isolated-sa" if has_historical else "human-handoff"
        assert browser_constructions == [expected_prof]
        assert res["browser_profile"] == expected_prof

    # Also verify stale string browser_session without browser_enabled=True constructs 0 BrowserSessions
    browser_constructions.clear()
    no_perm = svc.acquire_many(
        [{"doi": doi, "title": title}],
        browser_session="human-handoff",
        metadata_lookup=lambda _d: SimpleNamespace(
            doi=doi,
            title=title,
            url=page_url,
            authors=[],
            journal="J",
            year=2026,
            publisher="P",
        ),
        pmc_lookup=lambda _d, _t: None,
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert no_perm["status"] == "COMPLETED"
    assert no_perm["browser_used"] is False
    assert browser_constructions == []

    # Verify receipt provenance, deduplication, and parent paper binding
    saved_item = res["items"][0]["items"][0]
    receipt_data = json.loads(Path(saved_item["source_record"]).read_text("utf-8"))
    if expected_allowed:
        assert receipt_data["browser_profile"] == (
            "isolated-sa" if has_historical else "human-handoff"
        )
    else:
        assert receipt_data["browser_profile"] is None

    bound = svc.bind(paper["pdf_path"])
    assert bound["status"] == "COMPLETED"
    assert len(bound["items"]) == 1
    assert bound["items"][0]["parent_id"] == paper["id"]
    assert bound["items"][0]["sha256"] == saved_item["sha256"]

    # Re-acquiring deduplicates to REUSED without creating a second standalone entry
    res_dup = svc.acquire_many(
        [{"doi": doi, "title": title}],
        public_only=True,
        browser_enabled=False,
        metadata_lookup=lambda _d: SimpleNamespace(
            doi=doi,
            title=title,
            url=page_url,
            authors=[],
            journal="J",
            year=2026,
            publisher="P",
        ),
        pmc_lookup=lambda _d, _t: None,
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert res_dup["items"][0]["items"][0]["status"] == "REUSED"
    assert len(svc.list()["items"]) == 1

    # Invalid/reparse-point profile when browser is enabled must fail closed
    if expected_allowed:
        monkeypatch.setattr(
            ss_mod.StandaloneSupplementService,
            "acquire",
            lambda *a, **kw: pytest.fail("must validate profile before acquire"),
        )
        with pytest.raises(ValueError, match="profile_name"):
            svc.acquire_many(
                [{"doi": doi}],
                public_only=False,
                browser_enabled=True,
                browser_profile="../escape",
            )


@pytest.mark.parametrize(
    "public_only,browser_enabled,expected_allowed,has_historical",
    [
        (True, True, False, True),
        (False, False, False, False),
        (False, True, True, False),
        (False, True, True, True),
    ],
)
def test_r1_06_acquisition_worker_policy_matrix(
    tmp_path: Path,
    public_only: bool,
    browser_enabled: bool,
    expected_allowed: bool,
    has_historical: bool,
) -> None:
    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib, doi="10.1000/wf-policy", title="Workflow Policy Paper", folder="cat"
    )
    profile_root = tmp_path / "profiles"
    if has_historical:
        _seed_historical_profile(profile_root, "isolated-wf")

    seen_options: list[dict] = []

    class FakeAcq:
        def run(self, requests, options, **_kwargs):
            seen_options.append(options)
            return {
                "status": "COMPLETED",
                "items": [
                    {
                        "id": paper["id"],
                        "status": "VERIFIED",
                        "pdf_path": paper["pdf_path"],
                        "request": requests[0],
                    }
                ],
            }

    ctx = SimpleNamespace(
        library=lib,
        acquisition=FakeAcq(),
        translation=SimpleNamespace(),
        research=SimpleNamespace(),
    )
    opts: dict = {
        "public_only": public_only,
        "browser_enabled": browser_enabled,
        "include_si": False,
        "browser": {
            "profile_name": "isolated-wf" if has_historical else "human-handoff",
            **({"profile_root": str(profile_root)} if has_historical else {}),
        },
    }
    worker = acquisition_worker(
        ctx,
        [{"doi": "10.1000/wf-policy", "folder": "cat"}],
        opts,
        {"auto_parse": False, "title_translation": {"enabled": False}},
    )
    report = worker(
        SimpleNamespace(
            checkpoint=lambda **_: None,
            progress=lambda *a, **k: None,
            record=lambda *a, **k: None,
            should_skip=lambda *_: False,
        )
    )
    assert report["status"] == "COMPLETED"
    assert report["browser_allowed"] is expected_allowed
    assert len(seen_options) == 1
    if not expected_allowed:
        assert seen_options[0]["public_only"] is True
        assert seen_options[0]["browser_enabled"] is False
        assert "profile_name" not in seen_options[0]["browser"]
        assert report["browser_profile"] is None
    else:
        expected_prof = "isolated-wf" if has_historical else "human-handoff"
        assert seen_options[0]["public_only"] is False
        assert seen_options[0]["browser_enabled"] is True
        assert seen_options[0]["browser"]["profile_name"] == expected_prof
        assert report["browser_profile"] == expected_prof


def test_r1_02_acquisition_worker_consumes_auto_translation_consent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    lib = LibraryService(tmp_path / "lib")
    p1_src = tmp_path / "p1.pdf"
    p2_src = tmp_path / "p2.pdf"
    write_pdf(p1_src, width=210, height=300)
    write_pdf(p2_src, width=220, height=300)
    r1 = lib.import_pdf(p1_src, title="First English Catalyst Title")
    r2 = lib.import_pdf(p2_src, title="Second English Catalyst Title")

    seen_calls: list[list[str]] = []

    def handler(request):
        body = json.loads(request.content)
        payload = json.loads(body["input"][0]["content"][0]["text"])
        seen_calls.append([row["id"] for row in payload["titles"]])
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
                                            {"id": row["id"], "title": "中文测试译名"}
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
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            },
        )

    trans_svc = TranslationService(
        lib, tmp_path / "ws", transport=httpx.MockTransport(handler)
    )

    class FakeAcq:
        def run(self, requests, options, *, on_item=None, **_kwargs):
            rows = []
            for r in (r1, r2):
                item = {
                    "id": r["id"],
                    "status": "VERIFIED",
                    "pdf_path": r["pdf_path"],
                    "request": {"title": r["title"]},
                }
                rows.append(on_item(item) if on_item else item)
            return {"status": "COMPLETED", "items": rows}

    ctx = SimpleNamespace(
        library=lib,
        acquisition=FakeAcq(),
        translation=trans_svc,
        research=SimpleNamespace(),
    )
    stub_context = SimpleNamespace(
        checkpoint=lambda **_: None,
        progress=lambda *a, **k: None,
        record=lambda *a, **k: None,
        should_skip=lambda *_: False,
    )
    postprocess = {
        "auto_parse": False,
        "title_translation": {"enabled": True, "consent": True},
    }
    worker = acquisition_worker(
        ctx,
        [{"title": r1["title"]}, {"title": r2["title"]}],
        {"public_only": True, "browser_enabled": False, "include_si": False},
        postprocess,
    )
    # Caller's postprocess dict must not be mutated (deepcopy)
    assert postprocess["title_translation"]["consent"] is True

    first_report = worker(stub_context)
    assert first_report["status"] == "COMPLETED"
    assert seen_calls == [[r1["id"]], [r2["id"]]]
    assert '"consent"' not in json.dumps(first_report, ensure_ascii=False)

    # Re-invoking the same worker closure on an uncached paper must fail closed
    p3_src = tmp_path / "p3.pdf"
    write_pdf(p3_src, width=230, height=300)
    r3 = lib.import_pdf(p3_src, title="Uncached Third Catalyst Title")
    p4_src = tmp_path / "p4.pdf"
    write_pdf(p4_src, width=240, height=300)
    r4 = lib.import_pdf(p4_src, title="Uncached Fourth Catalyst Title")

    class ReplayAcq:
        def run(self, requests, options, *, on_item=None, **_kwargs):
            rows = []
            for r in (r3,):
                item = {
                    "id": r["id"],
                    "status": "VERIFIED",
                    "pdf_path": r["pdf_path"],
                    "request": {"title": r["title"]},
                }
                rows.append(on_item(item) if on_item else item)
            return {"status": "COMPLETED", "items": rows}

    seen_calls.clear()
    ctx.acquisition = ReplayAcq()
    second_report = worker(stub_context)
    assert second_report["status"] == "PARTIAL"
    assert seen_calls == []

    # translate_missing_english also consumes consent once per dict
    cfg = {"enabled": True, "consent": True}
    t_first = translate_missing_english(ctx, [r4["id"]], cfg, stub_context)
    assert t_first["status"] == "COMPLETED"
    assert "consent" not in cfg
    assert seen_calls == [[r4["id"]]]

    # Also verify optional consent_grant forwarding into create_budget (single-use)
    from aletheia_nexus.core.consent import issue_consent_grant
    from aletheia_nexus.workbench.translation import translation_options

    seen_calls.clear()
    p5_src = tmp_path / "p5.pdf"
    write_pdf(p5_src, width=250, height=300)
    r5 = lib.import_pdf(p5_src, title="Uncached Fifth Catalyst Title")
    p6_src = tmp_path / "p6.pdf"
    write_pdf(p6_src, width=260, height=300)
    r6 = lib.import_pdf(p6_src, title="Uncached Sixth Catalyst Title")

    class SinglePaperAcq:
        def __init__(self, target):
            self.target = target

        def run(self, requests, options, *, on_item=None, **_kwargs):
            item = {
                "id": self.target["id"],
                "status": "VERIFIED",
                "pdf_path": self.target["pdf_path"],
                "request": {"title": self.target["title"]},
            }
            row = on_item(item) if on_item else item
            return {"status": "COMPLETED", "items": [row]}

    grant = issue_consent_grant(
        "acquire_title_translation",
        trans_svc._budget_configuration(translation_options({})),
    )
    ctx.acquisition = SinglePaperAcq(r5)
    grant_worker = acquisition_worker(
        ctx,
        [{"title": r5["title"]}],
        {"public_only": True, "browser_enabled": False, "include_si": False},
        {
            "auto_parse": False,
            "title_translation": {
                "enabled": True,
                "consent": True,
                "consent_grant": grant,
            },
        },
    )
    # Using the same grant in a second worker must fail closed once first consumes it
    replay_worker = acquisition_worker(
        ctx,
        [{"title": r6["title"]}],
        {"public_only": True, "browser_enabled": False, "include_si": False},
        {
            "auto_parse": False,
            "title_translation": {
                "enabled": True,
                "consent": True,
                "consent_grant": grant,
            },
        },
    )
    grant_report = grant_worker(stub_context)
    assert grant_report["status"] == "COMPLETED"
    assert seen_calls == [[r5["id"]]]
    assert '"consent"' not in json.dumps(grant_report, ensure_ascii=False)
    assert "consent_grant" not in json.dumps(grant_report, ensure_ascii=False)

    seen_calls.clear()
    ctx.acquisition = SinglePaperAcq(r6)
    replay_report = replay_worker(stub_context)
    assert replay_report["status"] == "PARTIAL"
    assert seen_calls == []


def test_r1_06_acquisition_service_and_batch_zero_browser_in_restricted_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AcquisitionService.run() and acquire_full_text_batch_maximized() must construct 0 BrowserSessions when restricted."""
    from aletheia_nexus.acquire.access import batch as batch_mod
    from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.workbench import acquisition as acq_mod
    from aletheia_nexus.workbench.acquisition import AcquisitionService

    lib_dir = tmp_path / "lib"
    lib = LibraryService(lib_dir)
    service = AcquisitionService(lib_dir, library=lib)
    doi = "10.1000/acq-svc-oa"
    pdf_path = lib_dir / "oa-paper.pdf"
    write_pdf(pdf_path, [[(50, 720, 12, f"Verified {doi}")]], title="OA Main Paper")
    sidecar = acquisition_sidecar_path(pdf_path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {"doi": doi, "expected_title": "OA Main Paper"},
                "candidate": {"url": "https://www.nature.com/articles/acq-svc-oa"},
                "retrieval": {
                    "sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest()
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

    browser_constructions: list[object] = []

    class ForbiddenBrowserSession:
        def __init__(self, *args, **kwargs):
            browser_constructions.append((args, kwargs))
            raise AssertionError(
                "BrowserSession must not be constructed when restricted"
            )

    monkeypatch.setattr(browser_mod, "BrowserSession", ForbiddenBrowserSession)
    monkeypatch.setattr(batch_mod, "BrowserSession", ForbiddenBrowserSession)
    monkeypatch.setattr(acq_mod, "BrowserSession", ForbiddenBrowserSession)

    seen_item_calls: list[dict[str, Any]] = []

    def fake_acquire_maximized(value, **kwargs):
        seen_item_calls.append(kwargs)
        assert kwargs.get("browser_session") is None
        return SimpleNamespace(
            doi=doi,
            status=MaximizedAcquisitionStatus.VERIFIED,
            verified_path=pdf_path,
            verified_result=None,
            browser_attempts=(),
            elsevier_attempt=None,
            base_result=None,
            message="Public OA succeeded",
        )

    monkeypatch.setattr(
        batch_mod, "acquire_full_text_maximized", fake_acquire_maximized
    )

    # 1. Direct acquire_full_text_batch_maximized with public_only=True
    batch_res = batch_mod.acquire_full_text_batch_maximized(
        [doi],
        output_dir=lib_dir,
        browser_config=BrowserAccessConfig(profile_name="human-handoff"),
        public_only=True,
        refresh=True,
    )
    assert batch_res.verified_count == 1
    assert browser_constructions == []

    # 2. Direct acquire_full_text_batch_maximized with browser_enabled=False
    batch_res_disabled = batch_mod.acquire_full_text_batch_maximized(
        [doi],
        output_dir=lib_dir,
        browser_config=BrowserAccessConfig(profile_name="human-handoff"),
        public_only=False,
        browser_enabled=False,
        refresh=True,
    )
    assert batch_res_disabled.verified_count == 1
    assert browser_constructions == []

    # 3. AcquisitionService.run() with public_only=True and stale profile
    run_res = service.run(
        [doi],
        {
            "public_only": True,
            "browser_enabled": False,
            "include_si": False,
            "browser": {"profile_name": "human-handoff"},
            "resume": False,
        },
        refresh=True,
    )
    assert run_res["status"] == "COMPLETED"
    assert run_res["items"][0]["status"] == "VERIFIED"
    assert browser_constructions == []

    # 4. acquisition_worker() across all 3 restricted modes with real AcquisitionService.run
    for restricted_opts in (
        {
            "public_only": True,
            "browser_enabled": False,
            "include_si": False,
            "resume": False,
        },
        {
            "public_only": True,
            "browser_enabled": True,
            "include_si": False,
            "resume": False,
        },
        {
            "public_only": False,
            "browser_enabled": False,
            "include_si": False,
            "resume": False,
        },
    ):
        worker = acquisition_worker(
            SimpleNamespace(
                library=lib,
                acquisition=service,
                translation=SimpleNamespace(),
                research=SimpleNamespace(),
            ),
            [{"doi": doi}],
            {**restricted_opts, "browser": {"profile_name": "human-handoff"}},
            {"auto_parse": False, "title_translation": {"enabled": False}},
            refresh=True,
        )
        wf_res = worker(
            SimpleNamespace(
                checkpoint=lambda **_: None,
                progress=lambda *a, **k: None,
                record=lambda *a, **k: None,
                should_skip=lambda *_: False,
            )
        )
        assert wf_res["status"] == "COMPLETED"
        assert wf_res["browser_allowed"] is False
        assert wf_res["browser_profile"] is None
        assert browser_constructions == []
