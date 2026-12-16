"""Deterministic workbench flows: immutable inputs, scoped search and consent."""

import runpy
from pathlib import Path

import pytest
from an_testkit.workbench import research as research

from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.processing.provider import ProcessingError


def test_parse_search_paginate_and_snapshot(research):
    assert research.search("sample")["coverage"]["searched_documents"] == 0
    parsed = research.parse(["p1", "p2"])
    assert len(parsed["items"]) == 2
    assert all(row["status"] == "PARSED" for row in parsed["items"])
    first_artifact = parsed["items"][0]["document"]["artifact"]
    unchanged = Path(first_artifact).read_bytes()
    assert research.parse(["p1"])["items"][0]["reused"]
    assert (
        research.parse(["p1"], {"new_version": True})["items"][0]["document"][
            "artifact"
        ]
        != first_artifact
    )
    assert Path(first_artifact).read_bytes() == unchanged
    report = research.search("sample", ["p1"], limit=1)
    assert report["total_hits"] >= 1
    assert report["hits"][0]["paper_id"] == "p1"
    assert research.search("sample", ["p1"], offset=report["total_hits"])["hits"] == []
    exported = research.export_evidence(report["hits"])
    assert all(Path(p).is_file() for p in exported["outputs"])
    task = research.local_plan("整理测量条件", ["p1"])
    original_pdf = research.library.get("p1")["pdf_path"]
    Path(original_pdf).rename(Path(original_pdf).with_name("改名.pdf"))
    result = research.execute(task)
    assert result["status"] == "PREPARED"
    assert result["usage"]["http_attempts"] == 0


def test_no_implicit_remote_request(research, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(ProcessingError, match="explicit_planning_consent"):
        research.plan("整理测量条件", ["p1"])
    task = research.local_plan("整理测量条件", ["p1"], mode="parsed")
    with pytest.raises(ProcessingError, match="explicit_research_consent"):
        research.execute(task)
    with pytest.raises(ProcessingError, match="explicit_human_revision"):
        research.revise("unused", {}, {}, reason="test", author="test")


def test_parse_unknown_option_rejected(research):
    with pytest.raises(ValueError, match="Unsupported"):
        research.parse(["p1"], {"renderer_command": "unsafe"})
    with pytest.raises(ValueError, match="language"):
        research.parse(["p1"], {"ocr_languages": "eng; command"})


def test_first_ai_prepare_uses_captured_parser_defaults_without_replacing_versions(
    research, monkeypatch
):
    import json

    from aletheia_nexus.workbench import research as module

    original_parse = module.parse_document
    calls = []

    def observed_parse(*args, **kwargs):
        calls.append(kwargs["config"].as_dict())
        return original_parse(*args, **kwargs)

    monkeypatch.setattr(module, "parse_document", observed_parse)
    defaults = {"max_pages": 1, "heading_font_ratio": 1.7, "ocr": False}
    captured = {**research.parser_options(), **defaults}
    defaults["max_pages"] = 20  # Subsequent settings changes cannot alter this job.
    task = research.local_plan("整理条件", ["p1"], parse_options=captured)
    artifact = Path(task["documents"][0]["artifact"])
    before = artifact.read_bytes()
    parsed = json.loads(before)
    assert calls[0]["max_pages"] == 1
    assert calls[0]["heading_font_ratio"] == 1.7
    assert parsed["parser"]["configuration"]["max_pages"] == 1
    assert research.library.get("p1")["metadata"]["parse_options"] == captured
    assert research.versions("p1")[0]["versions"][0]["options"] == captured
    reused = research.local_plan(
        "沿用既有版本", ["p1"], parse_options={"max_pages": 20}
    )
    assert reused["documents"][0]["artifact"] == str(artifact)
    assert artifact.read_bytes() == before
    assert len(calls) == 1


def test_metadata_planning_passes_parser_defaults_before_any_model_call(
    research, monkeypatch
):
    monkeypatch.setattr(
        "aletheia_nexus.workbench.research.draft_task",
        lambda app, request, **kwargs: request,
    )
    research.plan(
        "核对条件",
        ["p2"],
        consent=True,
        parse_options={"max_pages": 1, "merge_paragraph_lines": False},
    )
    options = research.library.get("p2")["metadata"]["parse_options"]
    assert options["max_pages"] == 1
    assert options["merge_paragraph_lines"] is False
    with pytest.raises(ValueError, match="Unsupported parsing"):
        research.local_plan("参数检查", ["p1"], parse_options={"unsafe": True})


@pytest.mark.parametrize("budget,expected_calls", [(0.001, 0), (0.5, 1)])
def test_failed_planning_ledger_remains_in_persistent_workbench_task(
    research, monkeypatch, tmp_path, budget, expected_calls
):
    import json
    import time

    import httpx

    from aletheia_nexus.workbench.jobs import TaskManager

    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-key-no-real-http")
    requests = []

    def denied(http_request):
        requests.append(http_request)
        return httpx.Response(403, json={"error": "denied synthetic request"})

    directory = tmp_path / "job-state"
    manager = TaskManager(directory)
    job = manager.submit(
        "research",
        "规划失败账本",
        ["p1"],
        lambda context: research.plan(
            "核对条件",
            ["p1"],
            consent=True,
            planning_max_cost=budget,
            context=context,
            transport=httpx.MockTransport(denied),
        ),
    )
    deadline = time.monotonic() + 5
    while manager.get(job["id"])["status"] not in {"FAILED", "CANCELLED", "COMPLETED"}:
        assert time.monotonic() < deadline, manager.get(job["id"])
        time.sleep(0.01)
    manager.close(wait=True)
    reopened = TaskManager(directory)
    try:
        receipt = reopened.get(job["id"])
        assert receipt["status"] == "FAILED"
        manifest = json.loads(
            Path(receipt["planning_manifest"]).read_text(encoding="utf-8")
        )
        assert receipt["planning_run_id"] == manifest["run_id"]
        assert receipt["planning_status"] == manifest["status"] == "FAILED"
        assert receipt["planning_calls"] == manifest["calls"]
        assert receipt["planning_usage"] == manifest["usage"]
        assert (
            len(requests)
            == receipt["planning_usage"]["http_attempts"]
            == expected_calls
        )
        assert receipt["billing_uncertain"] == bool(expected_calls)
        assert any(
            r["item_id"] == "planning:" + manifest["run_id"] for r in receipt["records"]
        )
        assert "synthetic-key-no-real-http" not in json.dumps(receipt)
    finally:
        reopened.close(wait=True)


def test_legacy_parsed_artifact_discovered_without_reparse(research, monkeypatch):
    from aletheia_nexus.content.service import parse_document

    original = research.library.get("p1")
    artifact = Path(original["pdf_path"]).with_suffix(".parsed.json")
    parse_document(
        original["pdf_path"],
        sidecar_path=original["sidecar_path"],
        output_path=artifact,
    )
    before = artifact.read_bytes()
    monkeypatch.setattr(
        research.app,
        "prepare_documents",
        lambda *_: pytest.fail("Search must not reparse an existing library"),
    )
    report = research.search("sample", ["p1"])
    assert report["hits"] and report["coverage"]["searched_documents"] == 1
    assert artifact.read_bytes() == before


def test_selecting_old_version_changes_future_plans_only(research):
    first = research.parse(["p1"])["items"][0]["document"]
    old_task = research.local_plan("整理测量条件", ["p1"])
    second = research.parse(["p1"], {"new_version": True})["items"][0]["document"]
    assert (
        research.local_plan("整理测量条件", ["p1"])["documents"][0]["artifact"]
        == second["artifact"]
    )
    research.library.update_metadata("p1", ocr_status="USED")
    research.select_version("p1", first["artifact"])
    assert research.library.get("p1")["metadata"]["ocr_status"] == "NOT_REQUESTED"
    assert (
        research.local_plan("整理测量条件", ["p1"])["documents"][0]["artifact"]
        == first["artifact"]
    )
    assert old_task["documents"][0]["artifact"] == first["artifact"]
    assert Path(first["artifact"]).is_file() and Path(second["artifact"]).is_file()
    with pytest.raises(ValueError, match="Unknown"):
        research.select_version("p1", "arbitrary-path.parsed.json")


def test_same_pdf_bytes_with_distinct_source_declarations_keep_distinct_ids(research):
    first = research.library.get("p1")
    other = register_local_pdf(
        first["pdf_path"],
        output_dir=research.library.root / "other",
        title="Independent local title declaration",
    )
    research.library.rows.append(
        {
            "id": "p3",
            "pdf_path": str(other),
            "sidecar_path": str(acquisition_sidecar_path(other)),
            "attachments": [],
        }
    )
    task = research.local_plan("比较来源声明", ["p1", "p3"])
    assert [d["id"] for d in task["documents"]] == ["p1", "p3"]
    assert task["documents"][0]["pdf"] == task["documents"][1]["pdf"]
    assert task["documents"][0]["sidecar"] != task["documents"][1]["sidecar"]
    assert research.execute(task)["status"] == "PREPARED"
    si = register_local_pdf(
        research.library.get("p2")["pdf_path"],
        output_dir=research.library.root / "SI",
        title="Declared fixture supplement",
        role="SUPPLEMENT",
        parent_pdf=first["pdf_path"],
        parent_sidecar=first["sidecar_path"],
    )
    first["attachments"].append(
        {
            "id": "si_same_bytes_test",
            "path": str(si),
            "role": "SUPPLEMENT",
            "sidecar_path": str(acquisition_sidecar_path(si)),
        }
    )
    prepared = research.prepare(["p1", "p3"], include_si=True)
    task.update(
        documents=research._clean_documents(prepared["documents"]),
        mode="parsed",
        allow_remote=True,
    )
    calls = []
    original_authorize = research.app.authorize
    research.app.authorize = lambda *args, **kwargs: calls.append(True)
    try:
        with pytest.raises(
            ProcessingError, match="supplement_parent_ambiguous_same_pdf_bytes"
        ):
            research.execute(task, consent=True)
        assert not calls
    finally:
        research.app.authorize = original_authorize


def test_human_revision_and_unicode_export_name(research, monkeypatch):
    import hashlib
    import json
    import zipfile
    from copy import deepcopy

    from aletheia_nexus.processing.engine import write_json
    from aletheia_nexus.processing.materials import build_package
    from aletheia_nexus.processing.results import make_result
    from aletheia_nexus.workbench.revisions import (
        revised_field,
        revision_history_rows,
    )

    task = research.local_plan("整理测量条件", ["p1"])
    package, _ = build_package(
        task, [research.app.check_document(task["documents"][0], "parsed")]
    )
    source = package["documents"][0]
    block = next(b for b in source["blocks"] if "sample" in b["text"])
    field = {
        "value": "25 C",
        "raw_value": "25 C",
        "unit": None,
        "status": "reported",
        "nature": "reported",
        "context": "measurement",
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
    record = {
        "id": "r1",
        "subject": "sample",
        "stage": "measurement",
        "fields": {"finding": field},
        "steps": [],
    }
    response = {"records": [record], "claims": [], "issues": [], "requests": []}
    result = make_result(task, package, {"provider": "deterministic-test"}, response)
    path = research.workspace / "research" / "runs" / "fixture" / "p1.result.json"
    write_json(path, result)
    parent_bytes = path.read_bytes()
    citation = research.citation_document(str(path), source["id"])
    assert Path(citation["pdf"]).is_file()
    replacement = deepcopy(record)
    replacement["fields"]["finding"] = revised_field(
        field,
        "string",
        {
            "value": "25 °C",
            "raw_value": "25 C",
            "unit": "°C",
            "status": "normalized",
            "nature": "reported",
            "context": "measurement; standardized temperature notation",
        },
    )
    revised = research.revise(
        str(path),
        {"record_id": "r1"},
        replacement,
        reason="已核对合成夹具原文",
        author="研究者",
        confirm=True,
        human=True,
    )
    assert (
        research.read_result(revised["result"])["validation"]["record_states"]["r1"]
        == "human_confirmed"
    )
    child = research.read_result(revised["result"])
    saved_field = child["response"]["records"][0]["fields"]["finding"]
    assert saved_field["raw_value"] == "25 C"
    assert saved_field["unit"] == "°C" and saved_field["status"] == "normalized"
    assert saved_field["citations"] == field["citations"]
    history = revision_history_rows(child)
    assert history[0]["version"] == "第 2 版"
    assert history[0]["id"] == child["artifact_id"]
    assert history[0]["authority"] == "人工修订"
    assert history[0]["confirmed"] == "人工已确认"
    assert history[0]["at"] == child["history"][0]["at"]
    exported = research.export([revised["result"]], name="验收结果")
    assert exported["display_name"] == "验收结果"
    assert all(Path(p).is_file() for p in exported["outputs"])
    native = json.loads(Path(exported["native_manifest"]).read_text(encoding="utf-8"))
    assert native["status"] == "COMPLETED"
    copied_result = Path(exported["directory"]) / native["results"][0]["result_file"]
    assert copied_result.read_bytes() == Path(revised["result"]).read_bytes()
    with zipfile.ZipFile(exported["native_bundle"]) as archive:
        for entry in native["files"]:
            assert (
                hashlib.sha256(archive.read(entry["path"])).hexdigest()
                == entry["sha256"]
            )
        assert any(name.endswith("package.json") for name in archive.namelist())
        assert any(name.endswith("history.json") for name in archive.namelist())
        assert any(name.endswith("task.json") for name in archive.namelist())
    assert path.read_bytes() == parent_bytes
    source_bytes = {
        Path(pdf): Path(pdf).read_bytes()
        for pdf in [
            research.library.get("p1")["pdf_path"],
            *(document["pdf"] for document in task["documents"]),
        ]
    }
    human_version = Path(revised["result"]).read_bytes()
    assistant_entry = research.app.revise_research_result
    delegated = []

    def tracked_assistant(*args, **kwargs):
        delegated.append((args, kwargs))
        return assistant_entry(*args, **kwargs)

    monkeypatch.setattr(research.app, "revise_research_result", tracked_assistant)
    for invalid_confirm in (True, None, 0, "false"):
        with pytest.raises(ValueError, match="人工科学确认不能用于"):
            research.revise(
                revised["result"],
                {"record_id": "r1"},
                replacement,
                reason="AI 辅助核对格式",
                author="自动化验收",
                authority="assistant",
                confirm=invalid_confirm,
            )
    assert not delegated
    assisted = research.revise(
        revised["result"],
        {"record_id": "r1"},
        replacement,
        reason="AI 辅助核对格式，仍需人工核实科学内容",
        author="自动化验收",
        authority="assistant",
    )
    assert len(delegated) == 1
    assert delegated[0][1] == {"client_identity": "自动化验收"}
    assert "confirm" not in delegated[0][0][1]
    assert assisted["authority"] == "assistant" and assisted["confirmed"] is False
    assert assisted["network_access"] is False
    assistant_child = research.read_result(assisted["result"])
    assert assistant_child["history"][-1]["authority"] == "assistant"
    assert assistant_child["history"][-1]["author"] == "自动化验收"
    assert not assistant_child["history"][-1]["confirm"]
    assert assistant_child["validation"]["record_states"]["r1"] != "human_confirmed"
    assert revision_history_rows(assistant_child)[-1]["authority"] == "AI 修订"
    assert Path(revised["result"]).read_bytes() == human_version
    assert path.read_bytes() == parent_bytes
    assert all(pdf.read_bytes() == before for pdf, before in source_bytes.items())


def test_extra_pages_require_fresh_execution_consent(research, monkeypatch):
    task = research.local_plan("整理测量条件", ["p1"], mode="parsed")
    assert task["budget"]["max_supplement_rounds"] == 0
    task["budget"]["max_supplement_rounds"] = 1
    calls = []
    monkeypatch.setattr(
        research.app,
        "execute_research_task",
        lambda *args, **kwargs: calls.append(True) or {"status": "COMPLETED"},
    )
    with pytest.raises(ProcessingError, match="supplement_page_consent"):
        research.execute(task, consent=True)
    assert not calls
    assert (
        research.execute(task, consent=True, allow_extra_pages=True)["status"]
        == "COMPLETED"
    )
    assert calls == [True]


def test_material_request_adds_explicit_si_to_new_unapproved_plan(research):
    from copy import deepcopy

    from aletheia_nexus.processing.engine import write_json
    from aletheia_nexus.processing.materials import build_package
    from aletheia_nexus.processing.results import make_result

    task = research.local_plan("核对补充材料", ["p1"], mode="parsed")
    package, _ = build_package(
        task, [research.app.check_document(task["documents"][0], "parsed")]
    )
    sid = package["documents"][0]["id"]
    response = {
        "records": [],
        "claims": [],
        "issues": [
            {
                "kind": "material_insufficient",
                "detail": "需要补充信息",
                "source_id": sid,
                "page": 1,
            }
        ],
        "requests": [{"source_id": sid, "pages": [1], "reason": "核对原页与新增SI"}],
    }
    value = make_result(task, package, {"provider": "deterministic-test"}, response)
    path = research.workspace / "request.result.json"
    write_json(path, value)
    unchanged = path.read_bytes()
    no_page = deepcopy(response)
    no_page["requests"][0]["pages"] = []
    blocked = research.workspace / "missing-si.result.json"
    write_json(
        blocked, make_result(task, package, {"provider": "deterministic-test"}, no_page)
    )
    with pytest.raises(ValueError, match="尚无新增"):
        research.supplement_task(str(blocked), 0)
    original = research.library.get("p1")
    source = research.library.root / "incoming-si.pdf"
    writer = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "benchmarks/generate_v07_fixtures.py")
    )["_write_pdf"]
    writer(
        source,
        [[(50, 700, 12, "Supplementary information for the authored fixture")]],
        title="SI",
    )
    si = register_local_pdf(
        source,
        output_dir=research.library.root / "SI",
        title="Explicit SI",
        role="SUPPLEMENT",
        parent_pdf=original["pdf_path"],
        parent_sidecar=original["sidecar_path"],
    )
    original["attachments"].append(
        {
            "id": "si_fixture",
            "path": str(si),
            "role": "SUPPLEMENT",
            "sidecar_path": str(acquisition_sidecar_path(si)),
        }
    )
    prepared = research.supplement_task(str(path), 0)
    assert (
        prepared["network_access"] is False
        and prepared["authorization_required"] is True
    )
    assert prepared["task"]["id"] != task["id"]
    assert len(prepared["task"]["documents"]) == 2
    assert prepared["task"]["documents"][0]["image_pages"] == [1]
    assert prepared["task"]["budget"]["max_supplement_rounds"] == 0
    with pytest.raises(ProcessingError, match="research_consent"):
        research.execute(prepared["task"])
    assert path.read_bytes() == unchanged


def test_planning_preserves_user_limits_and_defaults_adaptive_pages_off(
    research, monkeypatch
):
    monkeypatch.setattr(
        "aletheia_nexus.workbench.research.draft_task",
        lambda app, request, **kwargs: request,
    )
    request = research.plan(
        "核对材料",
        ["p1"],
        consent=True,
        budget={
            "max_input_characters": 500,
            "max_images": 1,
            "max_output_tokens": 1024,
            "max_supplement_rounds": 2,
            "max_review_rounds": 1,
        },
    )
    assert request["research_budget"]["max_input_characters"] == 500
    assert request["research_budget"]["max_images"] == 1
    assert request["research_budget"]["max_output_tokens"] == 1024
    assert request["research_budget"]["max_review_rounds"] == 1
    assert request["research_budget"]["max_supplement_rounds"] == 0


def test_rules_and_material_selection_configure_a_valid_saved_plan(research):
    task = research.local_plan("核对测量条件", ["p1"])
    configured = research.configure_plan(
        task,
        {
            "rules": ["区分制备与性能测试", "保留原始单位"],
            "query": "sample",
            "context_pages": 0,
        },
    )
    saved = configured["task"]
    assert saved["rules"] == ["区分制备与性能测试", "保留原始单位"]
    assert saved["query"] == "sample" and saved["context_pages"] == 0
    assert Path(configured["task_file"]).is_file()
    assert research.execute(saved)["status"] == "PREPARED"
    with pytest.raises(ValueError):
        research.configure_plan(task, {"context_pages": 11})
    with pytest.raises(ValueError, match="逐行文本"):
        research.configure_plan(task, {"rules": "not a list"})


def test_parse_source_failure_isolated_and_real_metadata_recorded(research):
    Path(research.library.get("p2")["pdf_path"]).write_bytes(b"changed, invalid PDF")
    receipt = research.parse(["p1", "p2"])
    assert receipt["status"] == "PARTIAL"
    assert {r["id"]: r["status"] for r in receipt["items"]} == {
        "p1": "PARSED",
        "p2": "FAILED",
    }
    parsed = next(r for r in receipt["items"] if r["id"] == "p1")
    assert parsed["title"] == "Alpha catalysis" and parsed["document_role"] == "ARTICLE"
    assert parsed["original_pdf"] == research.library.get("p1")["pdf_path"]
    metadata = research.library.get("p1")["metadata"]
    assert metadata["ocr_status"] == "NOT_REQUESTED"
    assert metadata["ocr_diagnostics"]["ocr_text_blocks"] == 0
    task = research.local_plan("本地任务关联", ["p1"])
    run = research.execute(task)
    history = research.library.get("p1")["metadata"]["research_tasks"]
    assert history[-1]["job_id"] == run["job_id"]
    assert history[-1]["status"] == "PREPARED"
    assert (
        research.ocr_summary({"quality": {"ocr_supplemented_blocks": 4}}, {})[0]
        == "USED"
    )


def test_cancel_after_completed_paper_retains_native_diagnostics(research):
    from aletheia_nexus.workbench.jobs import TaskCancelled

    class BoundaryCancel:
        cancelled = False
        completed = False

        def checkpoint(self):
            if self.completed:
                self.cancelled = True
                raise TaskCancelled()

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            self.completed = True

    class MockProvider:
        identity = {"provider": "deterministic-test"}

        def generate(self, request, schema, images, budget, max_output_tokens):
            row = budget.reserve(0.01)
            row.update(
                status="completed", usage={"input_tokens": 1, "output_tokens": 1}
            )
            source = request["material"]["documents"][0]
            block = next(b for b in source["blocks"] if "sample" in b["text"])
            citation = {
                "source_id": source["id"],
                "page": block["page"],
                "block_id": block["id"],
                "quote": block["text"],
            }
            field = {
                "value": block["text"],
                "raw_value": block["text"],
                "unit": None,
                "status": "reported",
                "nature": "reported",
                "context": "measurement",
                "step_ids": [],
                "citations": [citation],
            }
            return {
                "records": [
                    {
                        "id": "r1",
                        "subject": "sample",
                        "stage": "measurement",
                        "fields": {"finding": field},
                        "steps": [],
                    }
                ],
                "claims": [],
                "issues": [],
                "requests": [],
            }

    task = research.local_plan("整理测量条件", ["p1", "p2"], mode="parsed")
    receipt = research.execute(
        task, context=BoundaryCancel(), consent=True, provider=MockProvider()
    )
    assert receipt["status"] == "CANCELLED"
    assert receipt["native_receipt"]["status"] == "FAILED"
    assert receipt["interruption_point"] == "completed_paper_boundary"
    assert len(receipt["native_runs"]) == 1
    rows = receipt["native_runs"][0]["items"]
    assert rows[0]["status"] == "COMPLETED", rows[0].get("error")
    assert rows[1]["status"] == "PENDING"
    assert receipt["native_runs"][0]["usage"]["http_attempts"] == 1


def test_tabular_si_prepare_search_remote_and_immutability(tmp_path):
    from an_testkit.library import make_attachment, make_verified_paper

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.research import WorkbenchResearch

    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib,
        doi="10.1000/tab.1",
        title="Catalyst Benchmark Paper",
    )
    csv_att = make_attachment(
        paper,
        suffix=".csv",
        role="SOURCE_DATA",
        filename="metrics_data.csv",
        content=b"sample,overpotential_mv\nIrO2_nano_marker,245\n",
        library=lib,
    )
    csv_sheet = Path(csv_att["path"]).stem
    tsv_att = make_attachment(
        paper,
        suffix=".tsv",
        role="SUPPLEMENT",
        filename="tafel_data.tsv",
        content=b"sample\ttafel_mv_dec\nRuO2_tsv_marker\t42.5\n",
        library=lib,
    )
    tsv_sheet = Path(tsv_att["path"]).stem
    xlsx_att = make_attachment(
        paper,
        suffix=".xlsx",
        role="SUPPLEMENT",
        library=lib,
    )
    peer_att = make_attachment(
        paper,
        suffix=".csv",
        role="PEER_REVIEW",
        filename="peer_review.csv",
        content=b"comment\nsecret_peer_review_only\n",
        library=lib,
    )
    hashes_before = {
        p: sha256_file(Path(p))
        for p in (
            paper["pdf_path"],
            paper["sidecar_path"],
            csv_att["path"],
            csv_att["source"],
            tsv_att["path"],
            tsv_att["source"],
            xlsx_att["path"],
            xlsx_att["source"],
            peer_att["path"],
            peer_att["source"],
        )
    }

    service = WorkbenchResearch(lib, tmp_path / "workspace")
    try:
        without_si = service.prepare([paper["id"]], include_si=False)
        assert without_si["table_notices"] == []
        assert not without_si["documents"][0].get("notes")

        prepared = service.prepare([paper["id"]], include_si=True)
        assert prepared["unparsed"] == []
        assert prepared["table_notices"] == []
        assert len(prepared["documents"]) == 1
        notes_joined = "\n".join(prepared["documents"][0].get("notes") or [])
        assert f"{csv_sheet}!A2=IrO2_nano_marker" in notes_joined
        assert f"{csv_sheet}!B2=245" in notes_joined
        assert f"{tsv_sheet}!A2=RuO2_tsv_marker" in notes_joined
        assert f"{tsv_sheet}!B2=42.5" in notes_joined
        assert "Data!A2=alpha" in notes_joined
        assert "Data!B2=1.25" in notes_joined
        assert "secret_peer_review_only" not in notes_joined

        # Local search finds tabular SI cells with exact sheet!cell coordinates
        csv_search = service.search("IrO2_nano_marker", [paper["id"]], include_si=True)
        assert csv_search["total_hits"] == 1
        hit = csv_search["hits"][0]
        assert hit["paper_id"] == paper["id"]
        assert hit["role"] == "SUPPLEMENT"
        assert hit["sheet"] == csv_sheet
        assert hit["coordinate"] == f"{csv_sheet}!A2"
        assert f"{csv_sheet}!A2=IrO2_nano_marker" in hit["text"]

        xlsx_search = service.search("alpha", [paper["id"]], include_si=True)
        assert any(h.get("coordinate") == "Data!A2" for h in xlsx_search["hits"])
        assert (
            service.search("IrO2_nano_marker", [paper["id"]], include_si=False)[
                "total_hits"
            ]
            == 0
        )
        assert (
            service.search(
                "IrO2_nano_marker", [paper["id"]], include_si=True, role="ARTICLE"
            )["total_hits"]
            == 0
        )
        assert (
            service.search("secret_peer_review_only", [paper["id"]], include_si=True)[
                "total_hits"
            ]
            == 0
        )

        # Exporting tabular search evidence succeeds cleanly
        exported = service.export_evidence(csv_search["hits"])
        assert all(Path(p).is_file() for p in exported["outputs"])
        evidence_md = Path(exported["directory"], "evidence.md").read_text("utf-8")
        assert f"{csv_sheet}!A2" in evidence_md

        # Local plan and remote mock execution propagate tabular coordinate notes
        task = service.local_plan(
            "Extract overpotential", [paper["id"]], include_si=True, mode="parsed"
        )
        assert "table_notices" not in task
        assert any(
            f"{csv_sheet}!A2=IrO2_nano_marker" in n
            for n in task["documents"][0].get("notes", [])
        )

        captured_requests = []

        class MockProvider:
            identity = {"provider": "deterministic-tabular"}

            def generate(self, request, schema, images, budget, max_output_tokens):
                captured_requests.append(request)
                budget.reserve(0.0).update(status="completed", estimated_cost=0)
                doc = request["material"]["documents"][0]
                return {
                    "records": [
                        {
                            "id": "r1",
                            "subject": "IrO2_nano_marker",
                            "stage": "measurement",
                            "fields": {
                                "finding": {
                                    "value": "245 mV",
                                    "raw_value": "245",
                                    "unit": "mV",
                                    "status": "normalized",
                                    "nature": "reported",
                                    "context": f"Cited from {csv_sheet}!B2",
                                    "step_ids": [],
                                    "citations": [
                                        {
                                            "source_id": doc["id"],
                                            "page": 1,
                                            "block_id": None,
                                            "quote": f"{csv_sheet}!B2=245",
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

        receipt = service.execute(task, consent=True, provider=MockProvider())
        assert receipt["status"] == "COMPLETED"
        assert captured_requests
        sent_notes = "\n".join(
            captured_requests[0]["material"]["documents"][0]["notes"]
        )
        assert f"{csv_sheet}!B2=245" in sent_notes
        assert "Data!B2=1.25" in sent_notes

        assert {p: sha256_file(Path(p)) for p in hashes_before} == hashes_before
    finally:
        service.close()


def test_tabular_si_security_tamper_and_symlink_rejections(tmp_path):
    import json

    from an_testkit.library import make_attachment, make_verified_paper

    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.research import WorkbenchResearch

    lib = LibraryService(tmp_path / "lib")
    paper_a = make_verified_paper(lib, doi="10.1000/sec.a", title="Paper A")
    paper_b = make_verified_paper(lib, doi="10.1000/sec.b", title="Paper B")

    # 1. File bytes tampered -> attachment_hash_mismatch
    tampered_bytes = make_attachment(
        paper_a,
        suffix=".csv",
        filename="tampered_bytes.csv",
        content=b"a,b\n1,2\n",
        library=lib,
    )
    Path(tampered_bytes["path"]).write_bytes(b"a,b\n1,999\n")

    # 2. Missing .attachment.json sidecar
    missing_receipt = make_attachment(
        paper_a,
        suffix=".csv",
        filename="missing_receipt.csv",
        content=b"a,b\n3,4\n",
        library=lib,
    )
    Path(missing_receipt["source"]).unlink()

    # 3. Parent pdf_sha256 mismatch in .attachment.json
    wrong_parent = make_attachment(
        paper_a,
        suffix=".tsv",
        filename="wrong_parent.tsv",
        content=b"a\tb\n5\t6\n",
        library=lib,
    )
    wp_path = Path(wrong_parent["source"])
    wp_payload = json.loads(wp_path.read_text("utf-8"))
    wp_payload["parent"]["pdf_sha256"] = paper_b["pdf_sha256"]
    wp_payload["parent"]["article_id"] = paper_b["article_id"]
    wp_path.write_text(json.dumps(wp_payload), encoding="utf-8")

    # 4. Invalid UTF-8 CSV fails closed
    bad_utf8 = make_attachment(
        paper_a,
        suffix=".csv",
        filename="bad_utf8.csv",
        content=b"a,b\n1,\xff\xfe\n",
        library=lib,
    )

    service = WorkbenchResearch(lib, tmp_path / "workspace")
    try:
        prepared = service.prepare([paper_a["id"]], include_si=True)
        assert len(prepared["documents"]) == 1
        assert len(prepared["unparsed"]) == 4
        err_by_id = {row["id"]: row for row in prepared["unparsed"]}
        assert (
            err_by_id[tampered_bytes["id"]]["error"]
            == "attachment hash does not match its registry"
        )
        assert err_by_id[missing_receipt["id"]]["error"] == "FileNotFoundError"
        assert err_by_id[wrong_parent["id"]]["error"] == "source_identity_mismatch"
        assert err_by_id[bad_utf8["id"]]["error"] == "UnicodeDecodeError"
        assert not prepared["documents"][0].get("notes")
    finally:
        service.close()

    # 5. Symlink tabular SI rejected even inside library root
    lib2 = LibraryService(tmp_path / "lib2")
    paper2 = make_verified_paper(lib2, doi="10.1000/sec.c", title="Paper C")
    valid_csv = make_attachment(
        paper2,
        suffix=".csv",
        filename="real.csv",
        content=b"k,v\nx,1\n",
        library=lib2,
    )
    outside = tmp_path / "outside.csv"
    outside.write_text("k,v\ny,2\n", encoding="utf-8")
    att_path = Path(valid_csv["path"])
    att_path.unlink()
    try:
        att_path.symlink_to(outside)
    except OSError:
        pytest.skip("OS does not allow this account to create symlinks")

    service2 = WorkbenchResearch(lib2, tmp_path / "ws2")
    try:
        res = service2.prepare([paper2["id"]], include_si=True)
        assert len(res["unparsed"]) == 1
        assert (
            res["unparsed"][0]["error"]
            == "symbolic links are not permitted for library files"
        )
        assert not res["documents"][0].get("notes")
    finally:
        service2.close()


def test_tabular_si_search_toctou_detects_post_session_tamper(tmp_path):
    from an_testkit.library import make_attachment, make_verified_paper

    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.research import WorkbenchResearch

    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(lib, doi="10.1000/toctou.1", title="TOCTOU Paper")
    csv_att = make_attachment(
        paper,
        suffix=".csv",
        filename="data.csv",
        content=b"key,val\nto_find,42\n",
        library=lib,
    )
    service = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        service.parse([paper["id"]])
        first = service.search("to_find", [paper["id"]], include_si=True)
        assert first["total_hits"] == 1
        Path(csv_att["path"]).write_text("key,val\ntampered,99\n", encoding="utf-8")
        with pytest.raises(ProcessingError, match="source_changed"):
            service.search("to_find", [paper["id"]], include_si=True)
    finally:
        service.close()


def test_tabular_si_oversized_emits_out_of_band_table_notices(tmp_path, monkeypatch):
    from an_testkit.library import make_attachment, make_verified_paper

    from aletheia_nexus.processing.contracts import validate_task
    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.research import WorkbenchResearch

    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(lib, doi="10.1000/big.1", title="Oversized SI Paper")
    clean_paper = make_verified_paper(lib, doi="10.1000/clean.1", title="Clean Paper")
    rows_csv = "a,b\n" + "".join(f"r{i},{i}\n" for i in range(5500))
    big_csv = make_attachment(
        paper,
        suffix=".csv",
        filename="huge_table.csv",
        content=rows_csv.encode("utf-8"),
        library=lib,
    )
    assert Path(big_csv["path"]).is_file()

    service = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        prepared = service.prepare([paper["id"]], include_si=True)
        assert len(prepared["documents"]) == 1
        assert prepared["unparsed"] == []
        assert len(prepared["table_notices"]) == 1
        notice = prepared["table_notices"][0]
        assert notice["paper_id"] == paper["id"]
        assert notice["filename"] == Path(big_csv["path"]).name
        assert notice["reason"] == "max_cells_exceeded"
        assert notice["available_sheets"] == [Path(big_csv["path"]).stem]
        assert "max_cells" in notice["detail"]
        assert service.last_table_notices == prepared["table_notices"]

        # local_plan stays validate_task-clean while preserving out-of-band notices
        task = service.local_plan("Analyze data", [paper["id"]], include_si=True)
        assert "table_notices" not in task
        validate_task(task)
        assert service.last_table_notices == prepared["table_notices"]

        configured = service.configure_plan(
            task, {"extraction_strategy": "source_first"}
        )
        assert "table_notices" not in configured["task"]
        validate_task(configured["task"])
        assert configured["table_notices"] == prepared["table_notices"]

        monkeypatch.setattr(
            "aletheia_nexus.workbench.research.draft_task",
            lambda app, request, **kwargs: {
                "task": validate_task(
                    {
                        **task,
                        "mode": "hybrid",
                        "allow_remote": True,
                        "extraction_strategy": "source_first",
                    }
                ),
                "task_fingerprint": "fp",
                "documents": [],
                "plan": "plan",
                "remote_enabled": True,
            },
        )
        planned = service.plan(
            "Analyze data", [paper["id"]], include_si=True, consent=True
        )
        assert "table_notices" not in planned["task"]
        validate_task(planned["task"])
        assert planned["table_notices"] == prepared["table_notices"]

        # Subsequent plan without oversized tables resets last_table_notices
        clean_task = service.local_plan(
            "Analyze clean", [clean_paper["id"]], include_si=True
        )
        validate_task(clean_task)
        assert service.last_table_notices == []
    finally:
        service.close()


def test_tabular_si_accepts_si_and_data_roles_and_rejects_internal_symlink(tmp_path):
    import json

    from an_testkit.library import make_attachment, make_verified_paper

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.workbench.library import LibraryService
    from aletheia_nexus.workbench.research import WorkbenchResearch

    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(lib, doi="10.1000/roles.1", title="Roles Paper")
    si_dir = Path(paper["pdf_path"]).parent / "SI"
    (si_dir / "json").mkdir(parents=True, exist_ok=True)
    extra_rows = []
    for role, fname, cell_val in (
        ("SI", "si_role.csv", "si_role_marker"),
        ("DATA", "data_role.tsv", "data_role_marker"),
    ):
        fpath = si_dir / fname
        content = (
            f"k,v\n{cell_val},1\n"
            if fname.endswith(".csv")
            else f"k\tv\n{cell_val}\t2\n"
        )
        fpath.write_text(content, encoding="utf-8")
        digest = sha256_file(fpath)
        rpath = si_dir / "json" / f"{fname}.attachment.json"
        rpath.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/local-attachment/v1",
                    "status": "REGISTERED",
                    "role": role,
                    "sha256": digest,
                    "parent": {
                        "paper_id": paper["id"],
                        "article_id": paper["article_id"],
                        "pdf_sha256": paper["pdf_sha256"],
                    },
                }
            ),
            encoding="utf-8",
        )
        extra_rows.append(
            {
                "id": f"att_{role.lower()}",
                "role": role,
                "path": str(fpath),
                "sha256": digest,
                "parent_id": paper["id"],
                "parent_sha256": paper["pdf_sha256"],
                "source": str(rpath),
            }
        )

    class AugmentedLibrary:
        def __init__(self, inner):
            self._inner = inner
            self.root = inner.root

        def scan(self):
            res = self._inner.scan()
            for item in res["items"]:
                if item["id"] == paper["id"]:
                    item["attachments"].extend(extra_rows)
            return res

        def update_metadata(self, paper_id, **fields):
            return self._inner.update_metadata(paper_id, **fields)

    service = WorkbenchResearch(AugmentedLibrary(lib), tmp_path / "ws")
    try:
        prepared = service.prepare([paper["id"]], include_si=True)
        assert prepared["unparsed"] == []
        joined = "\n".join(prepared["documents"][0]["notes"])
        assert "si_role!A2=si_role_marker" in joined
        assert "data_role!A2=data_role_marker" in joined
    finally:
        service.close()

    # Internal symlink pointing inside library root is still rejected
    lib2 = LibraryService(tmp_path / "lib2")
    p2 = make_verified_paper(lib2, doi="10.1000/roles.2", title="Internal Sym")
    real_csv = make_attachment(
        p2, suffix=".csv", filename="real.csv", content=b"a,b\n1,2\n", library=lib2
    )
    target_inside = lib2.root / "target_inside.csv"
    target_inside.write_text("a,b\n1,2\n", encoding="utf-8")
    att_p = Path(real_csv["path"])
    att_p.unlink()
    try:
        att_p.symlink_to(target_inside)
    except OSError:
        pytest.skip("OS does not allow this account to create symlinks")
    s2 = WorkbenchResearch(lib2, tmp_path / "ws2")
    try:
        prep2 = s2.prepare([p2["id"]], include_si=True)
        assert len(prep2["unparsed"]) == 1
        assert (
            prep2["unparsed"][0]["error"]
            == "symbolic links are not permitted for library files"
        )
    finally:
        s2.close()


def test_skip_is_a_durable_file_boundary_and_finished_count_reaches_total(research):
    class Context:
        updates = []
        records = []

        def checkpoint(self):
            pass

        def should_skip(self, item_id):
            return item_id == "p1"

        def progress(self, current, total, **details):
            self.updates.append((current, total, details))

        def record(self, item_id, status, **details):
            self.records.append((item_id, status))

    context = Context()
    result = research.parse(["p1", "p2"], context=context)
    assert result["status"] == "PARTIAL"
    assert context.records == [("p1", "SKIPPED"), ("p2", "PARSED")]
    assert context.updates[-1][:2] == (2, 2)
    assert not research.versions("p1")[0]["versions"]
    assert research.versions("p2")[0]["versions"]


def test_version_projection_has_gated_title_and_role_without_changing_identity(
    research,
):
    research.parse(["p1"])
    material = research.versions("p1")[0]
    assert material["title"] == "Alpha catalysis"
    assert material["document_role"] == "ARTICLE"
    assert material["id"] == "p1"
    document = material["versions"][0]["document"]
    assert material["active_artifact"] == document["artifact"]
    assert document["id"] == material["id"]
    pdf = Path(research.library.get("p1")["pdf_path"])
    pdf.write_bytes(pdf.read_bytes() + b" changed after the trusted version")
    with pytest.raises((ValueError, RuntimeError)):
        research.versions("p1")


def test_parse_cache_invalidates_on_parser_version_bump_while_historical_plans_stay_bound(
    research, monkeypatch
):
    import aletheia_nexus.content.parser as content_parser

    first = research.parse(["p1"])
    first_row = first["items"][0]
    first_artifact = Path(first_row["document"]["artifact"])
    first_bytes = first_artifact.read_bytes()
    assert first_row["reused"] is False

    # Same parser version & options -> reused
    second = research.parse(["p1"])
    assert second["items"][0]["reused"] is True
    assert second["items"][0]["document"]["artifact"] == str(first_artifact)

    # Freeze a historical plan pointing at the old artifact
    historical_plan = research.local_plan("历史研究绑定校验", ["p1"])
    assert historical_plan["documents"][0]["artifact"] == str(first_artifact)

    # Upgrade PARSER_VERSION -> active parse() MUST create a new immutable artifact
    # even with new_version=False, while keeping old artifact untouched in history
    monkeypatch.setattr(content_parser, "PARSER_VERSION", "3.10.99-test")
    upgraded = research.parse(["p1"])
    upgraded_row = upgraded["items"][0]
    upgraded_artifact = Path(upgraded_row["document"]["artifact"])
    assert upgraded_row["reused"] is False
    assert upgraded_artifact != first_artifact
    assert upgraded_row["parser"]["version"] == "3.10.99-test"
    assert first_artifact.read_bytes() == first_bytes

    versions = research.versions("p1")[0]["versions"]
    artifacts = [v["document"]["artifact"] for v in versions]
    assert str(first_artifact) in artifacts and str(upgraded_artifact) in artifacts
    assert versions[-1]["parser_version"] == "3.10.99-test"
    assert (
        versions[-1]["execution_fingerprint"]
        == upgraded_row["parser"]["execution_fingerprint"]
    )

    # Historical task remains bound to first_artifact; executing it never overwrites or reparses
    assert historical_plan["documents"][0]["artifact"] == str(first_artifact)
    assert research.execute(historical_plan)["status"] == "PREPARED"
    assert first_artifact.read_bytes() == first_bytes


def test_missing_derived_artifact_invalidates_cache_and_reparses_cleanly(
    research, monkeypatch
):
    import aletheia_nexus.content.parser as content_parser

    first = research.parse(["p1"])
    old_artifact = Path(first["items"][0]["document"]["artifact"])
    assert old_artifact.is_file()

    # Delete ONLY the old derived parsed artifact; original library PDF stays intact
    old_artifact.unlink()
    assert not old_artifact.exists()

    # Normal parse (new_version=False) on same version must recover by re-parsing
    recovered = research.parse(["p1"])
    rec_row = recovered["items"][0]
    assert rec_row["status"] == "PARSED"
    assert rec_row["reused"] is False
    rec_artifact = Path(rec_row["document"]["artifact"])
    assert rec_artifact.is_file() and rec_artifact != old_artifact

    # Also test after parser version bump with deleted prior derived artifact
    rec_artifact.unlink()
    monkeypatch.setattr(content_parser, "PARSER_VERSION", "3.10.100-test")
    upgraded = research.parse(["p1"])
    upg_row = upgraded["items"][0]
    assert upg_row["status"] == "PARSED"
    assert upg_row["reused"] is False
    assert upg_row["parser"]["version"] == "3.10.100-test"
    assert Path(upg_row["document"]["artifact"]).is_file()


def test_shared_result_reader_lists_each_paper_under_a_common_goal(research):
    class Provider:
        identity = {"provider": "self-authored-local-fixture"}

        def generate(self, request, schema, images, budget, max_output_tokens):
            return {
                "records": [],
                "claims": [],
                "requests": [],
                "issues": [
                    {
                        "kind": "material_insufficient",
                        "detail": "Local mock; no scientific or network claim.",
                        "source_id": request["material"]["documents"][0]["id"],
                        "page": 1,
                    }
                ],
            }

    task = research.local_plan("Common task objective", ["p1", "p2"], mode="parsed")
    research.execute(task, consent=True, provider=Provider())
    rows = research.results()
    assert len(rows) == 2
    assert {r["title"] for r in rows} == {"Alpha catalysis", "Beta measurement"}
    assert {r["objective"] for r in rows} == {"Common task objective"}
    assert all(r["run"] for r in rows)


def test_native_comparison_projection_keeps_real_type_scope_and_claim_count(research):
    class Provider:
        identity = {"provider": "self-authored-local-fixture"}

        def generate(self, request, schema, images, budget, max_output_tokens):
            document = request["material"]["documents"][0]
            if request["phase"] == "cross_document_synthesis":
                block = document["blocks"][0]
                return {
                    "claims": [
                        {
                            "text": "Synthetic comparison delivery, not scientific scoring.",
                            "nature": "ai_synthesis",
                            "citations": [
                                {
                                    "source_id": document["id"],
                                    "block_id": block["id"],
                                    "page": block["page"],
                                    "quote": block["text"],
                                }
                            ],
                        }
                    ],
                    "issues": [],
                }
            return {
                "records": [],
                "claims": [],
                "requests": [],
                "issues": [
                    {
                        "kind": "material_insufficient",
                        "detail": "Local mock only.",
                        "source_id": document["id"],
                        "page": 1,
                    }
                ],
            }

    task = research.local_plan(
        "Mock cross-paper acceptance", ["p1", "p2"], mode="parsed"
    )
    task["synthesize"] = True
    research.execute(task, consent=True, provider=Provider())
    rows = research.results()
    comparison = next(row for row in rows if row["comparison"])
    assert comparison["paper_count"] == 2
    assert comparison["records"] == 0 and comparison["claims"] == 1
    assert research.read_result(comparison["path"])["comparison"] is True
    singles = [row for row in rows if not row["comparison"]]
    assert len(singles) == 2 and all(row["paper_count"] == 1 for row in singles)
