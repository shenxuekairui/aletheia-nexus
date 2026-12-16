"""Layer 1 real-context tests for SearchPresenter, ResearchPresenter, ResultsPresenter, and SettingsPresenter."""

from __future__ import annotations

from pathlib import Path

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.processing.contracts import validate_task
from aletheia_nexus.workbench.web.drafts import DraftStore
from aletheia_nexus.workbench.web.presenters.research_presenter import (
    RESEARCH_MODE_OPTIONS,
    ResearchPresenter,
    default_strategy_for_task,
    normalize_research_mode,
    task_requires_extra_pages_consent,
)
from aletheia_nexus.workbench.web.presenters.results_presenter import (
    ResultsPresenter,
    build_source_aliases,
    format_citations_summary,
    result_version_label,
)
from aletheia_nexus.workbench.web.presenters.search_presenter import (
    SearchPresenter,
    group_hits_by_paper,
)
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter
from aletheia_nexus.workbench.web.presenters.tasks_presenter import TasksPresenter


def test_search_presenter_draft_grouping_and_real_evidence_export(tmp_path):
    pdf_path = tmp_path / "catalyst_search.pdf"
    write_pdf(
        pdf_path,
        [
            [
                (50, 730, 14, "Nickel Alloy Catalyst"),
                (50, 680, 12, "Overpotential reached 250 mV in 1 M KOH."),
            ],
            [
                (50, 730, 12, "Long-term stability overpotential remained steady."),
            ],
        ],
        title="Nickel Alloy Catalyst",
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        item = ctx.library.import_pdf(
            pdf_path,
            title="Nickel Alloy Catalyst",
            doi="10.1000/search-pack",
            tags=["HEA"],
        )
        ctx.library.save_collection("组A", [item["id"]])
        ctx.research.parse([item["id"]])

        sp = SearchPresenter(app_ctx.lease, app_ctx.drafts)
        sp.save_draft(
            {"query": "overpotential", "scope": "collection", "collection": "组A"}
        )
        assert sp.load_draft()["query"] == "overpotential"
        ids = sp.resolve_scope_ids("collection", collection_name="组A")
        assert ids == [item["id"]]
        ctx.library.save_collection("空集合", [])
        assert sp.resolve_scope_ids("collection", collection_name="空集合") == []
        assert sp.resolve_scope_ids("basket", basket_ids=[]) == []
        for scope, name in [
            ("collection", None),
            ("collection", "已删除"),
            ("handoff", None),
            ("invalid", None),
        ]:
            with pytest.raises(ValueError):
                sp.resolve_scope_ids(scope, collection_name=name)

        res = sp.run_search("overpotential", ids=ids)
        assert len(res["paper_groups"]) == 1
        assert len(group_hits_by_paper(res["hits"])[0]["hits"]) == len(res["hits"])
        assert (
            sp.is_response_current(
                expected_root=str(ctx.library.root),
                expected_token=3,
                current_token=3,
            )
            is True
        )
        assert (
            sp.is_response_current(
                expected_root=str(ctx.library.root),
                expected_token=2,
                current_token=3,
            )
            is False
        )

        # W-07: export_hits_pack produces outputs[] registrable with FileRegistry
        exported = sp.export_hits_pack(res["hits"], context_pages=1)
        outputs = exported.get("outputs") or []
        names = {Path(p).name for p in outputs}
        assert {"evidence.json", "evidence.md"} <= names
        for out_path in outputs:
            href = app_ctx.files.register(out_path)
            assert href.startswith("/an-file/")

        params = dict(
            query="overpotential",
            scope="collection",
            collection="组A",
            role="",
            section_type="",
            mode="and",
            exact=False,
            include_si=True,
            handoff_ids=[],
        )
        report = sp.scoped_search(params)
        key = report["snapshot_id"]
        chosen = sp.scoped_search(
            params,
            snapshot=key,
            export_mode="selected",
            selected=(report["hits"][-1]["id"],),
        )
        bundle = sp.export_hits_pack(chosen["hits"], search_report=chosen)
        import json

        from aletheia_nexus.content.evidence import verify_evidence_pack

        pack = json.loads((Path(bundle["directory"]) / "evidence.json").read_bytes())
        verify_evidence_pack(pack)
        assert pack["query"]["text"] == "overpotential"
        assert pack["search_context"]["exported_hits"] == 1
        assert pack["search_context"]["total_hits"] == report["total_hits"]
        assert pack["coverage"] == report["coverage"]
        with pytest.raises(ValueError, match="重新检索"):
            sp.scoped_search({**params, "include_si": False}, snapshot=key)
        ctx.library.save_collection("组A", [])
        with pytest.raises(ValueError, match="重新检索"):
            sp.scoped_search(params, snapshot=key, export_mode="all")
        assert sp.scoped_search(params)["total_hits"] == 0


def test_research_presenter_real_plan_edit_execute_and_results_contract(tmp_path):
    assert set(RESEARCH_MODE_OPTIONS) == {"local", "parsed", "hybrid"}
    assert "deepseek" not in RESEARCH_MODE_OPTIONS
    assert normalize_research_mode("deepseek") == "parsed"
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

    pdf_path = tmp_path / "catalyst_research.pdf"
    write_pdf(
        pdf_path,
        [
            [
                (50, 730, 14, "Cobalt Catalyst Study"),
                (50, 680, 12, "Overpotential was 215 mV at 10 mA cm-2 at 25 C."),
            ]
        ],
        title="Cobalt Catalyst Study",
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        item = ctx.library.import_pdf(
            pdf_path,
            title="Cobalt Catalyst Study",
            doi="10.1000/research-w03",
        )

        # Legacy draft with 'deepseek' maps to 'parsed' in memory without mutating disk file
        saved_env = app_ctx.drafts.save(
            "research_task_draft",
            {
                "goal": "提取过电位数据",
                "mode": "deepseek",
                "planning_consent": True,
                "content_consent": True,
                "extra_pages_consent": True,
                "task": {"mode": "deepseek", "objective": "提取过电位数据"},
            },
        )
        draft_file = app_ctx.drafts._slot_path("research_task_draft")
        disk_before = draft_file.read_text(encoding="utf-8")
        assert '"deepseek"' in disk_before
        assert saved_env["data"].get("planning_consent") is None

        rp = ResearchPresenter(app_ctx.lease, app_ctx.drafts)
        loaded = rp.load_draft()
        assert "planning_consent" not in loaded
        assert "content_consent" not in loaded
        assert "extra_pages_consent" not in loaded
        assert loaded["mode"] == "parsed"
        assert loaded["task"]["mode"] == "parsed"
        assert draft_file.read_text(encoding="utf-8") == disk_before

        # W-03: build_local_plan -> apply_plan_edits -> submit_execute against real validate_task
        task = rp.build_local_plan(
            "提取催化剂过电位与温度",
            [item["id"]],
            include_si=False,
            mode="local",
            extraction_strategy="source_first",
            context_pages=1,
            query="overpotential",
            rules=["仅提取原文明确报道数值"],
        )
        assert "task" not in task and "plan" not in task
        assert task["objective"] == "提取催化剂过电位与温度"
        validate_task(task)

        edited = rp.apply_plan_edits(
            task,
            extraction_strategy="direct",
            context_pages=2,
            query="215 mV",
            rules=["附带页码引用"],
        )
        assert "task" not in edited and "plan" not in edited
        assert edited["extraction_strategy"] == "direct"
        assert edited["context_pages"] == 2
        validate_task(edited)

        job = rp.submit_execute(edited)
        assert "提取催化剂过电位与温度" in job["label"]
        assert job["items"] == edited["documents"]
        stored = wait_job(ctx.jobs, job["id"])
        assert stored["status"] == "COMPLETED"
        tasks = TasksPresenter(app_ctx.lease)
        details = tasks.job_details(stored)
        assert details["status_spec"].code == "PREPARED"
        assert "尚未提取字段" in details["stage_text"]
        url = tasks.prepared_report_url(job["id"], app_ctx.files)
        assert url and url.endswith("?download=true")
        report = app_ctx.files.resolve(url.split("?")[0].split("/")[-1])
        assert "215 mV" in report.read_text(encoding="utf-8")
        assert not ResultsPresenter(ctx).list_results()

        # Produce a persisted result artifact from the validated task & package, then
        # verify ResultsPresenter real bundle & result_material_papers -> basket sync
        from aletheia_nexus.processing.engine import write_json
        from aletheia_nexus.processing.materials import build_package
        from aletheia_nexus.processing.results import make_result

        package, _ = build_package(
            edited, [ctx.research.app.check_document(edited["documents"][0], "parsed")]
        )
        source = package["documents"][0]
        block = next(b for b in source["blocks"] if "215 mV" in b["text"])
        result_obj = make_result(
            edited,
            package,
            {"provider": "deterministic-test"},
            {
                "records": [
                    {
                        "id": "rec-1",
                        "subject": "Co-catalyst",
                        "stage": "testing",
                        "fields": {
                            "finding": {
                                "value": "215 mV",
                                "raw_value": "215 mV",
                                "unit": "mV",
                                "status": "reported",
                                "nature": "reported",
                                "context": "OER",
                                "step_ids": [],
                                "citations": [
                                    {
                                        "source_id": source["id"],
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
                "requests": [],
            },
        )
        write_json(
            ctx.research.workspace / "research" / "runs" / "r_w03" / "r.result.json",
            result_obj,
        )

        res_pres = ResultsPresenter(app_ctx.lease)
        summaries = res_pres.list_results()
        assert len(summaries) >= 1
        result_path = summaries[0]["path"]
        bundle = res_pres.load_result(result_path)
        assert bundle["raw"]["task"]["objective"] == "提取催化剂过电位与温度"
        mapped_ids = res_pres.material_paper_ids(result_path)
        assert mapped_ids == [item["id"]]
        app_ctx.basket.set_ids(mapped_ids, mode="replace")
        assert app_ctx.basket.ids() == [item["id"]]


def test_results_aliases_and_settings_real_storage_migration(tmp_path):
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

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        stp = SettingsPresenter(app_ctx.lease)

        # W-06: real StoragePaths keys include library_state_dir, not library_state
        stor = stp.storage_status()
        assert "library_state_dir" in stor["paths"]
        assert "library_state" not in stor["paths"]

        stp.save_defaults_section("acquisition", {"include_si": True, "consent": True})
        saved_acq = ctx.settings.get("acquisition") or {}
        assert saved_acq["include_si"] is True
        assert "consent" not in saved_acq

        # Real StorageManager.change('library_state_dir', ...)
        new_idx_dir = tmp_path / "moved_index_state"
        receipt = stp.change_storage(
            "library_state_dir", str(new_idx_dir), migrate=True
        )
        assert receipt["restart_required"] is True
        assert (
            Path(receipt["paths"]["library_state_dir"]).resolve()
            == new_idx_dir.resolve()
        )
        with pytest.raises(ValueError, match="重新启动"):
            stp.api_status()
        raw_stp = SettingsPresenter(ctx)
        assert raw_stp.api_status()["locked"] is True
        with pytest.raises(ValueError, match="锁定"):
            raw_stp.save_api(base_url="https://api.deepseek.com", api_key="sk-test")

        # Keep DraftStore import used for clean boundary sanity
        _ = DraftStore(tmp_path / "ws2", tmp_path / "lib2")


def test_research_presenter_captures_table_notices_out_of_band_for_oversized_xlsx_si(
    tmp_path,
):
    from zipfile import ZIP_DEFLATED, ZipFile

    pdf_path = tmp_path / "main_paper.pdf"
    write_pdf(
        pdf_path,
        [[(50, 730, 14, "Electrocatalyst Data"), (50, 680, 12, "See SI table.")]],
        title="Electrocatalyst Data",
    )

    # Build a synthetic OOXML workbook exceeding 10,000 cells across 2 sheets
    s_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    p_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    rows_xml = "".join(
        f'<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>' for i in range(1, 10005)
    )
    xlsx_path = tmp_path / "oversized_si.xlsx"
    with ZipFile(xlsx_path, "w", ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            f'<Relationships xmlns="{p_ns}"><Relationship Id="b1" Type="{r_ns}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{s_ns}" xmlns:r="{r_ns}"><sheets>'
            '<sheet name="Overview" sheetId="1" r:id="s1"/>'
            '<sheet name="RawMeasurements" sheetId="2" r:id="s2"/>'
            "</sheets></workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{p_ns}">'
            f'<Relationship Id="s1" Type="{r_ns}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="s2" Type="{r_ns}/worksheet" Target="worksheets/sheet2.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{s_ns}"><sheetData>{rows_xml}</sheetData></worksheet>',
        )
        zf.writestr(
            "xl/worksheets/sheet2.xml",
            f'<worksheet xmlns="{s_ns}"><sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData></worksheet>',
        )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        item = ctx.library.import_pdf(
            pdf_path,
            title="Electrocatalyst Data",
            doi="10.1000/tabular-notice",
        )
        ctx.library.import_attachment(item["id"], xlsx_path, role="SUPPLEMENT")
        ctx.research.parse([item["id"]])

        rp = ResearchPresenter(app_ctx.lease, app_ctx.drafts)
        task = rp.build_local_plan(
            "提取电催化性能数据",
            [item["id"]],
            include_si=True,
            mode="local",
        )
        validate_task(task)
        assert "table_notices" not in task
        assert len(rp.last_table_notices) == 1
        notice = rp.last_table_notices[0]
        assert notice["filename"].endswith(".xlsx")
        assert notice["reason"] == "max_cells_exceeded"
        assert notice["available_sheets"] == ["Overview", "RawMeasurements"]


def test_settings_presenter_export_diagnostics_and_custom_browser_path_validation(
    tmp_path, monkeypatch
):
    import json
    import zipfile

    from aletheia_nexus.core import diagnostics

    orig_find_spec = diagnostics.importlib.util.find_spec
    monkeypatch.setattr(
        diagnostics.importlib.util,
        "find_spec",
        lambda name: None if name == "playwright" else orig_find_spec(name),
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        stp = SettingsPresenter(app_ctx.lease, files=app_ctx.files)

        # Put fake secret in env & failed task to verify redaction inside exported ZIP
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-value-123456789")
        from an_testkit.browser_fakes import browser_path_fixture

        fake_exe = browser_path_fixture(tmp_path, monkeypatch)

        # Validate custom browser.executable_path
        with pytest.raises(ValueError, match="不存在"):
            stp.save_defaults_section(
                "acquisition",
                {"browser": {"executable_path": str(tmp_path / "nope.exe")}},
            )
        stp.save_defaults_section(
            "acquisition",
            {"include_si": True, "browser": {"executable_path": str(fake_exe)}},
        )
        assert (ctx.settings.get("acquisition") or {})["browser"][
            "executable_path"
        ] == str(fake_exe)
        stp.save_defaults_section(
            "acquisition",
            {"include_si": True, "browser": {"executable_path": "   "}},
        )
        assert (ctx.settings.get("acquisition") or {})["browser"][
            "executable_path"
        ] is None

        # Export sanitized diagnostic bundle
        exported = stp.export_diagnostics()
        zip_path = Path(exported["path"])
        assert zip_path.is_file()
        assert zip_path.parent == (ctx.workspace / "exports").resolve()
        assert exported["download_url"].startswith("/an-file/")
        assert exported["download_url"].endswith("?download=true")
        token = exported["url"].rsplit("/", 1)[-1]
        assert app_ctx.files.resolve(token) == zip_path.resolve()

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            assert {"manifest.json", "doctor.json", "failed-tasks.json"} <= names
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["schema"] == "aletheia-nexus/diagnostic-bundle/v1"
            for member in names:
                content = zf.read(member).decode("utf-8", errors="replace")
                assert "sk-secret-value-123456789" not in content
        assert len(exported["redacted_items"]) >= 3

        import httpx

        update_res = stp.check_for_updates(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "tag_name": "v0.9.1",
                        "html_url": "https://github.com/shenxuekairui/aletheia-nexus/releases/tag/v0.9.1",
                    },
                )
            )
        )
        assert update_res["status"] == "update_available"
        assert update_res["update_available"] is True

        offline_res = stp.check_for_updates(
            transport=httpx.MockTransport(
                lambda req: (_ for _ in ()).throw(httpx.ConnectError("offline"))
            )
        )
        assert offline_res["status"] == "error"
        assert offline_res["update_available"] is False
