"""Processing engine cross-paper comparison, deduplication, and inventory tests."""

import csv
import json
import runpy
from copy import deepcopy
from pathlib import Path

import pytest
from an_testkit.processing import (
    MockProvider,
    response_for,
    task_for,
)
from an_testkit.processing import papers as papers

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.processing.contracts import (
    digest,
    response_schema,
    validate_task,
)
from aletheia_nexus.processing.engine import run_task
from aletheia_nexus.processing.materials import build_package, load_source
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import (
    make_result,
    revise_result,
    verify_result,
)
from aletheia_nexus.processing_cli import main

ROOT = Path(__file__).resolve().parents[2]


def test_duplicate_record_names_get_local_ids_without_repeating_extraction(
    papers, tmp_path
):
    def generate(request):
        answer = response_for(request)
        second = deepcopy(answer["records"][0])
        second["stage"] = "different-stage"
        answer["records"].append(second)
        return answer

    mock = MockProvider(generate)
    task = task_for(papers[:1])
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert run["status"] == "COMPLETED" and len(mock.requests) == 1
    directory = Path(run["run_directory"])
    original = json.loads((directory / "paper0.0.candidate.json").read_text("utf-8"))
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    records = result["response"]["records"]
    assert len({r["id"] for r in records}) == 2
    assert records[0] == original["records"][0]
    assert {k: v for k, v in records[1].items() if k != "id"} == {
        k: v for k, v in original["records"][1].items() if k != "id"
    }
    assert run["items"][0]["record_id_adjustments"][0]["candidate_sha256"] == digest(
        original
    )
    verify_result(result)
    cached = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert cached["items"][0]["reused"] and len(mock.requests) == 1
    assert (
        cached["items"][0]["record_id_adjustments"]
        == run["items"][0]["record_id_adjustments"]
    )


def test_field_only_extraction_keeps_comparison_and_invalidates_old_cache(
    papers, tmp_path
):
    legacy_task = task_for(papers, "compare")

    def generate(request):
        if request["phase"] == "cross_document_synthesis":
            assert "include_claims" not in request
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
    previous = run_task(legacy_task, provider=MockProvider(generate), **kwargs)
    previous_file = Path(previous["run_directory"]) / "paper0.result.json"
    previous_hash = sha256_file(previous_file)
    task = {**legacy_task, "include_claims": False}
    assert "maxItems" not in response_schema(legacy_task)["properties"]["claims"]
    assert response_schema(task)["properties"]["claims"]["maxItems"] == 0
    assert (
        "maxItems" not in response_schema(task, comparison=True)["properties"]["claims"]
    )
    mock = MockProvider(generate)
    result = run_task(task, provider=mock, **kwargs)
    assert result["status"] == "COMPLETED"
    assert len(mock.requests) == 3
    assert all(r["include_claims"] is False for r in mock.requests[:2])
    assert all("configured fields" in r["instruction"] for r in mock.requests[:2])
    saved = json.loads(
        (Path(result["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    verify_result(saved)
    assert saved["response"]["records"][0]["fields"]["method"]["value"]
    assert saved["response"]["claims"] == []
    repeat = run_task(
        task,
        provider=MockProvider(lambda _: pytest.fail("reuse field-only result")),
        **kwargs,
    )
    assert not repeat["calls"]
    assert sha256_file(previous_file) == previous_hash
    verify_result(json.loads(previous_file.read_text("utf-8")))


def test_compare_uses_original_citations(papers, tmp_path):
    def generate(request):
        if "extractions" in request:
            return {
                "claims": [
                    {
                        "text": "Both examples report synthesis conditions, not testing conditions.",
                        "nature": "ai_synthesis",
                        "citations": [
                            r["records"][0]["fields"]["method"]["citations"][0]
                            for r in request["extractions"]
                        ],
                    }
                ],
                "issues": [],
            }
        return response_for(request)

    mock = MockProvider(generate)
    manifest = run_task(
        task_for(papers, "compare"),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert manifest["status"] == "COMPLETED"
    assert manifest["comparison"]["status"] == "COMPLETED"
    assert len(mock.requests) == 3
    claims = [
        json.loads(line)
        for line in (Path(manifest["run_directory"]) / "claims.jsonl")
        .read_text("utf-8")
        .splitlines()
    ]
    assert len(claims) == 1
    assert {c["source_id"] for c in claims[0]["citations"]} == {"paper0", "paper1"}
    assert claims[0]["state"] == "review_required"
    assert claims[0]["schema"] == "aletheia-nexus/research-claim/v1"
    assert claims[0]["result_id"] and len(claims[0]["source_documents"]) == 2
    directory = Path(manifest["run_directory"])
    assert "claims.csv" in manifest["outputs"]
    with (directory / "claims.csv").open(encoding="utf-8-sig", newline="") as stream:
        comparison_rows = list(csv.DictReader(stream))
    assert len(comparison_rows) == 1
    assert comparison_rows[0]["text"] == claims[0]["text"]
    assert json.loads(comparison_rows[0]["sources"]) == claims[0]["citations"]
    assert comparison_rows[0]["state"] == "review_required"
    resumed = MockProvider(generate)
    replay = run_task(
        task_for(papers, "compare"),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=resumed,
    )
    assert replay["comparison"]["reused"] and not resumed.requests


@pytest.mark.parametrize(
    "mode,limit,corrupt,error",
    [
        ("direct", 2, False, None),
        ("hybrid", 2, False, None),
        ("direct", 1, False, "image_budget_exceeded"),
        ("direct", 2, True, "comparison_image_changed"),
    ],
)
def test_comparison_sends_images_checks_budget_and_keeps_individual_results(
    papers, tmp_path, monkeypatch, mode, limit, corrupt, error
):
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page",
        lambda pdf, page: b"\x89PNG\r\n\x1a\n" + pdf.name.encode(),
    )
    task = task_for(papers, "compare", mode)
    task["budget"]["max_images"] = limit
    for document in task["documents"]:
        document.update(pages=[1], image_pages=[1])

    class ImageProvider(MockProvider):
        def generate(self, request, schema, images, budget, max_output_tokens):
            self.requests.append(deepcopy(request))
            budget.reserve(None).update(status="completed")
            assert {(i["source_id"], i["page"]) for i in images} == {
                (i["source_id"], i["page"]) for i in request["material"]["images"]
            }
            assert all(i["bytes"].startswith(b"\x89PNG") for i in images)
            if "extractions" in request:
                assert len(images) == 2
                return {
                    "claims": [
                        {
                            "text": "Both source pages report conditions.",
                            "nature": "ai_synthesis",
                            "citations": [
                                r["records"][0]["fields"]["method"]["citations"][0]
                                for r in request["extractions"]
                            ],
                        }
                    ],
                    "issues": [],
                }
            synthetic = deepcopy(request)
            if not synthetic["material"]["documents"][0]["blocks"]:
                synthetic["material"]["documents"][0]["blocks"] = [
                    {"id": None, "page": 1, "text": "Synthesis lasted 6 h at 180 C."}
                ]
            response = response_for(synthetic)
            for record in response["records"]:
                record["fields"]["method"]["citations"][0]["block_id"] = None
                record["steps"][0]["citations"][0]["block_id"] = None
            if corrupt:
                for path in (tmp_path / "out/runs").rglob("*.png"):
                    path.write_bytes(b"changed after rendering")
            return response

    provider = ImageProvider()
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=provider,
    )
    assert all(row["status"] == "COMPLETED" for row in manifest["items"])
    assert all(
        (Path(manifest["run_directory"]) / row["result"]).exists()
        for row in manifest["items"]
    )
    if error:
        assert manifest["status"] == "PARTIAL"
        assert manifest["comparison"]["error"] == error
        assert len(provider.requests) == 2
    else:
        assert manifest["comparison"]["status"] == "COMPLETED"
        assert len(provider.requests) == 3
        comparison = json.loads(
            (Path(manifest["run_directory"]) / "comparison.result.json").read_text(
                "utf-8"
            )
        )
        assert comparison["package"]["builder_version"] == 2
        reused = ImageProvider()
        replay = run_task(
            task,
            base_dir=tmp_path,
            output_dir=tmp_path / "out",
            allow_remote=True,
            provider=reused,
        )
        assert replay["comparison"]["reused"] and not reused.requests


def test_output_review_inventory_preserves_failures_and_binds_originals(
    papers, tmp_path, monkeypatch
):
    evaluation = runpy.run_path(str(ROOT / "benchmarks/score_v08_review.py"))

    def generate(request):
        if request["material"]["documents"][0]["id"] == "paper1":
            raise ProcessingError("model_refusal")
        response = response_for(request)
        response["claims"] = [
            {
                "text": "Source reports a procedure.",
                "nature": "reported",
                "citations": deepcopy(
                    response["records"][0]["fields"]["method"]["citations"]
                ),
            }
        ]
        return response

    run = run_task(
        task_for(papers),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(generate),
    )
    directory = Path(run["run_directory"])
    inventory = evaluation["output_inventory"]([directory])
    assert len(inventory["outputs"]) == 3
    assert {o["kind"] for o in inventory["outputs"]} == {"field", "step", "claim"}
    assert inventory["runs"][0]["items"][1]["status"] == "FAILED"
    plan = {
        "schema": "aletheia-nexus/evaluation-plan/v1",
        "split": "development",
        "reference_authority": "assistant",
        "frozen_at": "2026-10-25",
        "output_audit_policy": "all_emitted",
        "cases": [
            {
                "id": "method",
                "record_id": "r1",
                "kind": "field",
                "expected_present": True,
            }
        ],
    }
    plan_path, draft_path = tmp_path / "plan.json", tmp_path / "review.json"
    plan_path.write_text(json.dumps(plan), "utf-8")
    monkeypatch.setattr(
        "sys.argv",
        [
            "score_v08_review.py",
            str(plan_path),
            "--run-dir",
            str(directory),
            "--prepare-output-review",
            "--output",
            str(draft_path),
        ],
    )
    assert evaluation["main"]() == 0
    draft = json.loads(draft_path.read_text("utf-8"))
    assert draft["draft"] and draft["reviewer_kind"] == "pending_review"
    assert len(draft["output_judgments"]) == 3
    assert all(j["correct"] is None for j in draft["output_judgments"])
    with pytest.raises(ValueError, match="draft"):
        evaluation["score"](plan, draft, inventory=inventory)
    papers[0].write_bytes(papers[0].read_bytes() + b"\nchanged")
    with pytest.raises(ValueError, match="original PDF missing or changed"):
        evaluation["output_inventory"]([directory])


@pytest.mark.parametrize("formats", [["csv"], ["markdown", "jsonl"]])
def test_comparison_only_csv_preserves_revision_provenance_and_safe_text(
    papers, tmp_path, formats
):
    task = validate_task({**task_for(papers[:1]), "export_formats": formats})
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    citation = response["records"][0]["fields"]["method"]["citations"][0]
    original = make_result(
        task,
        package,
        {"provider": "mock"},
        {
            "claims": [
                {
                    "text": "Initial reading",
                    "nature": "ai_synthesis",
                    "citations": [citation],
                }
            ],
            "issues": [],
        },
        comparison=True,
    )
    revision = {
        "claim_index": 0,
        "replacement": {
            "text": '=HYPERLINK("https://example.invalid","not an active formula")\n第二行, quoted',
            "nature": "ai_synthesis",
            "citations": [citation],
        },
        "author": "test assistant",
        "authority": "assistant",
        "at": "2026-10-26",
        "reason": "Test reviewed comparison export",
        "confirm": False,
    }
    revised = revise_result(original, revision)
    source_file = tmp_path / "comparison.json"
    source_file.write_text(json.dumps(revised), encoding="utf-8")
    before = sha256_file(source_file)
    output = tmp_path / "comparison-export"
    assert main(["export", str(source_file), "--output-dir", str(output)]) == 0
    assert sha256_file(source_file) == before
    if "csv" in formats:
        assert b"\r\r\n" not in (output / "claims.csv").read_bytes()
        with (output / "claims.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 1
        assert rows[0]["text"] == "'" + revision["replacement"]["text"]
        assert rows[0]["claim_index"] == "0"
        assert rows[0]["result_id"] == revised["artifact_id"]
        assert rows[0]["nature"] == "ai_synthesis"
        assert rows[0]["state"] == "review_required"
        assert json.loads(rows[0]["sources"]) == [citation]
        assert not (output / "claims.jsonl").exists()
    else:
        assert not (output / "claims.csv").exists()
        exported = json.loads((output / "claims.jsonl").read_text("utf-8"))
        assert exported["text"] == revision["replacement"]["text"]
        assert exported["state"] == "review_required"
