"""Layer 1 tests for SearchPresenter, ResearchPresenter, ResultsPresenter, and SettingsPresenter."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aletheia_nexus.workbench.web.drafts import DraftStore
from aletheia_nexus.workbench.web.presenters.research_presenter import (
    ResearchPresenter,
    default_strategy_for_task,
    task_requires_extra_pages_consent,
)
from aletheia_nexus.workbench.web.presenters.results_presenter import (
    build_source_aliases,
    format_citations_summary,
    result_version_label,
)
from aletheia_nexus.workbench.web.presenters.search_presenter import (
    SearchPresenter,
    group_hits_by_paper,
)
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter


def test_search_presenter_draft_and_grouping(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    ctx = SimpleNamespace(
        library=SimpleNamespace(root=lib, collections=lambda: {"组A": ["d1"]}),
        research=SimpleNamespace(
            search=lambda q, **kw: {
                "hits": [
                    {"paper_id": "d1", "title": "Paper 1", "page": 2, "quote": q},
                    {"paper_id": "d1", "title": "Paper 1", "page": 4, "quote": q},
                ]
            }
        ),
    )
    sp = SearchPresenter(ctx, DraftStore(ws, lib))
    sp.save_draft({"query": "overpotential", "scope": "all"})
    assert sp.load_draft()["query"] == "overpotential"
    res = sp.run_search("overpotential")
    assert len(res["paper_groups"]) == 1
    assert len(group_hits_by_paper(res["hits"])[0]["hits"]) == 2
    assert (
        sp.is_response_current(
            expected_root=str(lib), expected_token=3, current_token=3
        )
        is True
    )
    assert (
        sp.is_response_current(
            expected_root=str(lib), expected_token=2, current_token=3
        )
        is False
    )


def test_research_presenter_strategy_defaults_and_consent_gates(tmp_path):
    assert default_strategy_for_task(None, is_new=True) == "source_first"
    assert default_strategy_for_task({"goal": "legacy"}, is_new=False) == "direct"
    with pytest.raises(ValueError, match="提取策略"):
        default_strategy_for_task({"extraction_strategy": "retired_v0"}, is_new=False)

    assert (
        task_requires_extra_pages_consent({"budget": {"max_supplement_rounds": 2}})
        is True
    )
    assert (
        task_requires_extra_pages_consent({"budget": {"max_supplement_rounds": 0}})
        is False
    )

    drafts = DraftStore(tmp_path / "ws", tmp_path / "lib")
    drafts.save(
        "research_task_draft",
        {
            "goal": "x",
            "planning_consent": True,
            "content_consent": True,
            "extra_pages_consent": True,
        },
    )
    rp = ResearchPresenter(SimpleNamespace(), drafts)
    loaded = rp.load_draft()
    assert "planning_consent" not in loaded
    assert "content_consent" not in loaded
    assert "extra_pages_consent" not in loaded


def test_results_aliases_and_settings_lock():
    result = {
        "sources": [
            {
                "id": "src_main_1",
                "identity": {
                    "document_role": "ARTICLE",
                    "title": "Alloy A",
                    "pdf_sha256": "a" * 64,
                },
            },
            {
                "id": "src_si_1",
                "identity": {
                    "document_role": "SUPPLEMENT",
                    "title": "SI A",
                    "parent": {"pdf_sha256": "a" * 64},
                },
            },
        ]
    }
    aliases = build_source_aliases(result)
    assert aliases["src_main_1"]["alias"] == "文献1"
    assert aliases["src_si_1"]["alias"] == "文献1的SI1"
    cit_str = format_citations_summary([{"source_id": "src_si_1", "page": 3}], aliases)
    assert cit_str == "文献1的SI1 第3页"
    assert "跨论文比较 · 2 篇" in result_version_label(
        {"comparison": True, "paper_count": 2, "goal": "对比", "revisions": 1}
    )

    stored = {}
    ctx = SimpleNamespace(
        can_change_api_configuration=lambda: False,
        api_settings=SimpleNamespace(
            status=lambda: {"configured": False, "source": "missing"}
        ),
        settings=SimpleNamespace(
            get=lambda k, d=None: stored.get(k, d),
            set=lambda k, v: stored.__setitem__(k, v),
        ),
    )
    stp = SettingsPresenter(ctx)
    assert stp.api_status()["locked"] is True
    with pytest.raises(ValueError, match="锁定"):
        stp.save_api(base_url="https://api.deepseek.com", api_key="sk-test")
    stp.save_defaults_section("acquisition", {"include_si": True, "consent": True})
    assert "consent" not in stored["acquisition"]
