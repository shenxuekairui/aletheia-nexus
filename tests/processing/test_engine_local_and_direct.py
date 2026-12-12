"""Processing engine local mode, direct page/SI inputs, caching, and CLI adapter tests."""

import json
import shutil
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from an_testkit.processing import (
    MockProvider,
    response_for,
    task_for,
)
from an_testkit.processing import papers as papers

from aletheia_nexus.content import parse_document
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.processing.contracts import (
    validate_task,
)
from aletheia_nexus.processing.engine import run_task
from aletheia_nexus.processing.materials import build_package, load_source
from aletheia_nexus.processing.provider import DeepSeekProvider, ProcessingError
from aletheia_nexus.processing.results import (
    check_response,
    verify_result,
)
from aletheia_nexus.processing_cli import main

ROOT = Path(__file__).resolve().parents[2]


def test_local_task_with_review_budget_still_never_calls_provider(papers, tmp_path):
    task = task_for(papers[:1], mode="local")
    task["budget"]["max_review_rounds"] = 2
    mock = MockProvider()
    run = run_task(task, base_dir=tmp_path, output_dir=tmp_path / "out", provider=mock)
    assert run["status"] == "PREPARED"
    assert mock.requests == []


@pytest.mark.parametrize("kind", ["organize", "extract", "procedure"])
def test_three_task_capabilities_use_same_engine_and_keep_sources(
    papers, tmp_path, kind
):
    task = task_for(papers, kind)
    hashes = {
        p: sha256_file(p)
        for pdf in papers
        for p in [pdf, pdf.with_suffix(".parsed.json")]
    }
    mock = MockProvider()
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert manifest["status"] == "COMPLETED"
    directory = Path(manifest["run_directory"])
    assert len(mock.requests) == 2
    assert len((directory / "records.jsonl").read_text("utf-8").splitlines()) == 2
    assert "180 C" in (directory / "table.csv").read_text("utf-8-sig")
    assert "PDF p.1" in (directory / "report.md").read_text("utf-8")
    assert all(sha256_file(p) == h for p, h in hashes.items())
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    assert "human_confirmed" not in result["validation"]["record_states"].values()
    assert result["validation"]["scientific_support"] == "not-verified"


def test_local_never_touches_provider_or_environment(papers, tmp_path, monkeypatch):
    def forbidden(*a, **kw):
        raise AssertionError("remote provider called")

    monkeypatch.setattr("aletheia_nexus.processing.engine.DeepSeekProvider", forbidden)
    mock = MockProvider(forbidden)
    manifest = run_task(
        task_for(papers, mode="local"),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        provider=mock,
    )
    assert manifest["status"] == "PREPARED"
    assert manifest["usage"]["http_attempts"] == 0
    assert not mock.requests
    directory = Path(manifest["run_directory"])
    assert "180 C" in (directory / "report.md").read_text("utf-8")
    assert not (directory / "records.jsonl").exists()


@pytest.mark.parametrize(
    "task_gate,run_gate", [(False, True), (True, False), (False, False)]
)
def test_both_remote_gates_required(papers, tmp_path, task_gate, run_gate):
    task = task_for(papers)
    task["allow_remote"] = task_gate
    with pytest.raises(ProcessingError, match="remote_disabled"):
        run_task(
            task,
            base_dir=tmp_path,
            output_dir=tmp_path / "out",
            provider=MockProvider(),
            allow_remote=run_gate,
        )


def test_failed_document_recovers_without_repeating_success(papers, tmp_path):
    def fail_second(request):
        if request["material"]["documents"][0]["id"] == "paper1":
            raise ProcessingError("network_error")
        return response_for(request)

    task = task_for(papers)
    first = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(fail_second),
    )
    assert first["status"] == "PARTIAL"
    report = (Path(first["run_directory"]) / "report.md").read_text("utf-8")
    assert "1/2 份任务文献材料" in report
    assert "本次未包含：paper1。" in report
    assert "不表示原文未报告所需信息" in report
    mock = MockProvider()
    resumed = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert resumed["status"] == "COMPLETED"
    assert len(mock.requests) == 1
    assert resumed["items"][0]["reused"]
    assert "本次未包含" not in (Path(resumed["run_directory"]) / "report.md").read_text(
        "utf-8"
    )


@pytest.mark.parametrize("change", ["material_projection", "extraction", "comparison"])
def test_changed_request_recomputes_only_affected_work(
    papers, tmp_path, monkeypatch, change
):
    from aletheia_nexus.processing import engine

    task = task_for(papers, "compare")

    def generate(request):
        if request["phase"] == "cross_document_synthesis":
            return {
                "claims": [
                    {
                        "text": "Both sources report the supplied synthesis method.",
                        "nature": "ai_synthesis",
                        "citations": request["extractions"][0]["records"][0]["fields"][
                            "method"
                        ]["citations"],
                    }
                ],
                "issues": [],
            }
        return response_for(request)

    kwargs = dict(base_dir=tmp_path, output_dir=tmp_path / "out", allow_remote=True)
    initial = run_task(task, provider=MockProvider(generate), **kwargs)
    old_file = Path(initial["run_directory"]) / "paper0.result.json"
    old_hash = sha256_file(old_file)
    original_request = engine._request

    def changed_request(*args, **kwargs):
        request = original_request(*args, **kwargs)
        if change == "material_projection":
            document = request["material"]["documents"][0]
            document["notes"] = [*document["notes"], "Keep source roles explicit."]
        elif (change == "extraction" and request["phase"] == "document_extraction") or (
            change == "comparison" and request["phase"] == "cross_document_synthesis"
        ):
            request["instruction"] = (
                request.get("instruction", "") + " Retain source roles."
            )
        return request

    monkeypatch.setattr(engine, "_request", changed_request)
    mock = MockProvider(generate)
    updated = run_task(task, provider=mock, **kwargs)
    assert updated["status"] == "COMPLETED"
    # A changed extraction request with an identical resulting artifact leaves
    # the comparison's actual input unchanged, so only the documents rerun.
    assert updated["comparison"]["reused"] == (change == "extraction")
    assert (
        len(mock.requests)
        == {"material_projection": 3, "extraction": 2, "comparison": 1}[change]
    )
    assert all(row["reused"] == (change == "comparison") for row in updated["items"])
    repeat = run_task(
        task,
        provider=MockProvider(lambda _: pytest.fail("reuse unchanged requests")),
        **kwargs,
    )
    assert not repeat["calls"]
    assert sha256_file(old_file) == old_hash
    verify_result(json.loads(old_file.read_text("utf-8")))


@pytest.mark.parametrize("change", ["objective", "field", "notes", "provider"])
def test_changed_inputs_never_reuse_cache(papers, tmp_path, change):
    task = task_for(papers[:1])
    run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(),
    )
    mock = MockProvider(version="2" if change == "provider" else "1")
    if change == "objective":
        task["objective"] += " A different objective."
    if change == "field":
        task["fields"][0]["description"] += " New meaning."
    if change == "notes":
        task["documents"][0]["notes"] = ["Review atmosphere."]
    result = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 1 and not result["items"][0]["reused"]


def test_hybrid_image_only_page_is_citable_without_expanding_text_scope(
    papers, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page",
        lambda pdf, page: b"fake-png-fixture" + str(page).encode(),
    )
    task = task_for(papers[:1], mode="hybrid")
    task["documents"][0].update(pages=[1], image_pages=[2])
    original = papers[0].with_suffix(".parsed.json")
    original_hash = sha256_file(original)

    def generate(request):
        document = request["material"]["documents"][0]
        assert {b["page"] for b in document["blocks"]} == {1}
        assert [i["page"] for i in request["material"]["images"]] == [2]
        response = response_for(request)
        response["claims"] = [
            {
                "text": "The testing page reports 25 C under nitrogen.",
                "nature": "reported",
                "citations": [
                    {
                        "source_id": "paper0",
                        "block_id": None,
                        "page": 2,
                        "quote": "Testing was performed at 25 C under nitrogen for 2 h.",
                    }
                ],
            }
        ]
        return response

    mock = MockProvider(generate)
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert manifest["status"] == "COMPLETED"
    assert len(mock.requests) == 1
    result = json.loads(
        (Path(manifest["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    document = result["package"]["documents"][0]
    assert document["pages_requested"] == [1, 2]
    assert document["omitted_pages"] == []
    assert {b["page"] for b in document["blocks"]} == {1}
    assert result["validation"]["citations"][-1]["reading"] == "visual-unverified"
    assert result["validation"]["scientific_support"] == "not-verified"

    # A supplied page remains usable, but an unavailable block is not certified.
    invalid = deepcopy(result["response"])
    page_two = next(
        b for b in json.loads(original.read_text("utf-8"))["blocks"] if b["page"] == 2
    )
    invalid["claims"][0]["citations"][0].update(
        block_id=page_two["id"], quote=page_two["text"]
    )
    checked = check_response(invalid, result["task"], result["package"])
    assert checked["citations"][-1]["reading"] == "page-unverified"
    assert checked["citations"][-1]["bbox"] is None
    assert checked["claim_states"] == {"0": "review_required"}
    replay = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert replay["items"][0]["reused"]
    assert len(mock.requests) == 1
    assert sha256_file(original) == original_hash


def test_direct_supplement_reports_image_coverage_without_inventing_text(
    papers, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page",
        lambda pdf, page: b"fake-png-fixture" + str(page).encode(),
    )
    task = task_for(papers[:1], mode="direct")
    task["documents"][0].update(pages=[1], image_pages=[1])

    def generate(request):
        document = request["material"]["documents"][0]
        assert document["blocks"] == []
        synthetic = deepcopy(request)
        synthetic["material"]["documents"][0]["blocks"] = [
            {"id": None, "page": 1, "text": "Synthesis lasted 6 h at 180 C."}
        ]
        response = response_for(synthetic)
        if "evidence_update" not in request:
            response["requests"] = [
                {"source_id": "paper0", "pages": [2], "reason": "Read testing page"}
            ]
        else:
            assert "previous_candidate" not in request
            assert request["evidence_update"]["current_coverage"] == [
                {
                    "source_id": "paper0",
                    "current_text_pages": [],
                    "added_text_pages": [],
                    "current_image_pages": [1, 2],
                    "added_image_pages": [2],
                    "omitted_pages": [],
                }
            ]
        return response

    mock = MockProvider(generate)
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert manifest["status"] == "COMPLETED" and len(mock.requests) == 2
    result = json.loads(
        (Path(manifest["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    assert result["validation"]["scientific_support"] == "not-verified"


def test_original_pdf_change_fails_before_model(papers, tmp_path):
    task = task_for(papers[:1])
    papers[0].write_bytes(papers[0].read_bytes() + b"\nchanged\n")
    mock = MockProvider()
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert manifest["status"] == "FAILED"
    assert not mock.requests


def test_linked_si_is_grouped_with_main_and_keeps_local_page_numbers(papers, tmp_path):
    si = register_local_pdf(
        ROOT / "benchmarks/v07_fixtures/two_column_article.pdf",
        output_dir=tmp_path / "si",
        title="Test SI",
        role="SUPPLEMENT",
        parent_pdf=papers[0],
    )
    parse_document(si)
    task = task_for([papers[0], si])
    mock = MockProvider()
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 1
    assert manifest["items"][1]["status"] == "ATTACHED"
    assert (
        mock.requests[0]["material"]["documents"][1]["source"]["document_role"]
        == "SUPPLEMENT"
    )


@pytest.mark.skipif(
    not shutil.which("pdftoppm"), reason="Poppler optional for page vision"
)
def test_direct_page_images_need_no_parsed_artifact(papers, tmp_path):
    task = task_for(papers[:1], mode="direct")
    task["documents"] = [{"id": "paper0", "pdf": str(papers[0]), "pages": [1]}]
    normalized = validate_task(task)
    source = load_source(task["documents"][0], tmp_path, "direct")
    package, images = build_package(normalized, [source])
    assert package["documents"][0]["blocks"] == []
    assert package["documents"][0]["parsed_artifact_id"] is None
    assert images[0]["bytes"].startswith(b"\x89PNG")
    assert package["documents"][0]["omitted_pages"] == [2]


def test_real_adapter_with_mock_http_and_cli_export(papers, tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-secret-never-persist")
    seen = []

    def transport(request):
        body = json.loads(request.content)
        seen.append(body)
        response = response_for(json.loads(body["input"][0]["content"][0]["text"]))
        return httpx.Response(
            200,
            json={
                "id": "test-response",
                "model": "deepseek-flash",
                "status": "completed",
                "usage": {"input_tokens": 12, "output_tokens": 25},
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": json.dumps(response)}
                        ],
                    }
                ],
            },
        )

    task = task_for(papers[:1])
    task["model"] = {"name": "deepseek-flash", "min_interval_seconds": 0}
    provider = DeepSeekProvider(
        task["model"], enabled=True, transport=httpx.MockTransport(transport)
    )
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=provider,
    )
    assert manifest["status"] == "COMPLETED"
    assert seen[0]["store"] is False
    assert seen[0]["text"]["format"]["type"] == "json_schema"
    assert "locators" not in seen[0]["input"][0]["content"][0]["text"]
    directory = Path(manifest["run_directory"])
    assert (
        main(
            [
                "export",
                str(directory / "paper0.result.json"),
                "--output-dir",
                str(tmp_path / "export"),
            ]
        )
        == 0
    )
    assert "file:///" in (tmp_path / "export/report.md").read_text("utf-8")
    papers[0].write_bytes(papers[0].read_bytes() + b"\nchanged after extraction")
    assert (
        main(
            [
                "export",
                str(directory / "paper0.result.json"),
                "--output-dir",
                str(tmp_path / "changed-source-export"),
            ]
        )
        == 0
    )
    assert "file:///" not in (tmp_path / "changed-source-export/report.md").read_text(
        "utf-8"
    )
    assert all(
        "test-secret-never-persist" not in p.read_text("utf-8")
        for p in (tmp_path / "out").rglob("*.json")
    )


def test_interruption_checkpoints_and_resume(papers, tmp_path):
    def interrupt(row):
        raise KeyboardInterrupt

    task = task_for(papers)
    with pytest.raises(KeyboardInterrupt):
        run_task(
            task,
            base_dir=tmp_path,
            output_dir=tmp_path / "out",
            allow_remote=True,
            provider=MockProvider(),
            progress=interrupt,
        )
    manifest = json.loads(
        next((tmp_path / "out/runs").glob("*/manifest.json")).read_text("utf-8")
    )
    assert manifest["interrupted"]
    mock = MockProvider()
    resumed = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert resumed["status"] == "COMPLETED" and len(mock.requests) == 1


@pytest.mark.parametrize("defect", ["quote", "empty_quote", "missing_citations"])
def test_unmatched_reading_preserves_output_without_spending_on_repairs(
    papers, tmp_path, defect
):
    def generate(request):
        answer = response_for(request)
        field = answer["records"][0]["fields"]["method"]
        if defect == "missing_citations":
            field["citations"] = []
        else:
            field["citations"][0]["quote"] = "999 C" if defect == "quote" else ""
        answer["claims"] = [
            {
                "text": "A reading requiring source review",
                "nature": "reported",
                "citations": deepcopy(field["citations"]),
            }
        ]
        return answer

    mock = MockProvider(generate)
    run = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 1 and run["status"] == "COMPLETED"
    directory = Path(run["run_directory"])
    assert not list(directory.glob("*.rejected.json"))
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    assert result["response"] == generate(mock.requests[0])
    assert result["validation"]["record_states"] == {"r1": "review_required"}
    assert result["validation"]["claim_states"] == {"0": "review_required"}
    assert result["validation"]["scientific_support"] == "not-verified"
    if defect != "missing_citations":
        assert result["validation"]["citations"][-1]["reading"] == (
            "parsed-quotation-unverified"
        )
    verify_result(result)


@pytest.mark.parametrize("defect", ["wrong_block", "wrong_page", "page_only"])
@pytest.mark.parametrize("exact_quote", [True, False])
def test_imprecise_block_preserves_or_recovers_real_page_link(
    papers, tmp_path, defect, exact_quote
):
    def generate(request):
        answer = response_for(request)
        citation = answer["records"][0]["fields"]["method"]["citations"][0]
        if defect == "wrong_block":
            citation["block_id"] = "nonexistent-block"
        elif defect == "wrong_page":
            citation["page"] = 2
        else:
            citation["block_id"] = None
        if not exact_quote:
            citation["quote"] += " [visual interpretation]"
        return answer

    mock = MockProvider(generate)
    run = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert run["status"] == "COMPLETED" and len(mock.requests) == 1
    directory = Path(run["run_directory"])
    original = json.loads((directory / "paper0.0.candidate.json").read_text("utf-8"))
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    if exact_quote:
        proof = result["citation_source_resolution"]
        assert proof["version"] == 2
        restored = deepcopy(result["response"])
        for change in proof["changes"]:
            assert change["before"]["quote"] == change["after"]["quote"]
            parent = restored
            for key in change["path"][:-1]:
                parent = parent[key]
            parent[change["path"][-1]] = change["before"]
        assert restored == original
        reading = "source-location-unverified"
    else:
        assert result["response"] == original
        assert "citation_source_resolution" not in result
        reading = "page-unverified"
    assert result["validation"]["record_states"] == {"r1": "review_required"}
    assert any(c["reading"] == reading for c in result["validation"]["citations"])
    assert result["validation"]["scientific_support"] == "not-verified"
    verify_result(result)
