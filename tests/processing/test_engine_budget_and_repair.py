"""Processing engine budgets, supplement rounds, review, and repair tests."""

import base64
import json
import shutil
from copy import deepcopy
from pathlib import Path

import pytest
from an_testkit.processing import (
    MockProvider,
    response_for,
    review_for,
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
    check_response,
    verify_result,
)

ROOT = Path(__file__).resolve().parents[2]


def test_exhausted_supplement_rounds_reuse_exact_task_but_allow_budget_change(
    papers, tmp_path, monkeypatch
):
    # This tests cache and budget semantics, independently of optional Poppler.
    # Real rendering is exercised by the conditional page-vision tests below.
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
        "AAAADUlEQVR4nGNgYGBgAAAABQABpfZFQAAAAABJRU5ErkJggg=="
    )
    rendered = []

    def render_fixture(pdf, page):
        rendered.append(page)
        return png

    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page", render_fixture
    )
    task = task_for(papers[:1], mode="hybrid")
    task["documents"][0]["image_pages"] = []
    task["budget"].update(max_supplement_rounds=0, max_calls=3)

    def generate(request):
        response = response_for(request)
        if not request.get("evidence_update"):
            response["requests"] = [
                {
                    "source_id": "paper0",
                    "pages": [2],
                    "reason": "Read original test page",
                }
            ]
        return response

    provider = MockProvider(generate)
    output = tmp_path / "supplement-cache"

    def run(config):
        return run_task(
            config,
            base_dir=tmp_path,
            output_dir=output,
            allow_remote=True,
            provider=provider,
        )

    first = run(task)
    assert first["status"] == "PARTIAL"
    assert first["items"][0]["supplement_status"] == "round_budget_exhausted"
    assert len(provider.requests) == 1
    cached = run(task)
    assert cached["items"][0]["reused"] and len(provider.requests) == 1
    assert cached["items"][0]["supplement_status"] == "round_budget_exhausted"
    expanded = deepcopy(task)
    expanded["budget"]["max_supplement_rounds"] = 1
    completed = run(expanded)
    assert completed["status"] == "COMPLETED" and not completed["items"][0]["reused"]
    assert len(provider.requests) == 3  # New task: initial read, then requested page.
    assert provider.requests[-1]["evidence_update"]["current_coverage"][0][
        "current_image_pages"
    ] == [2]
    assert rendered == [2]


def test_missing_supplement_renderer_keeps_partial_result_without_another_model_call(
    papers, tmp_path, monkeypatch
):
    # Keep the real render_page preflight: missing optional system tooling must
    # not become a claimed image, a discarded candidate or a new model call.
    native_which = shutil.which
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.shutil.which",
        lambda name: None if name == "pdftoppm" else native_which(name),
    )
    task = task_for(papers[:1], mode="hybrid")
    task["documents"][0]["image_pages"] = []
    task["budget"].update(max_supplement_rounds=1, max_calls=3)

    def generate(request):
        response = response_for(request)
        response["requests"] = [
            {"source_id": "paper0", "pages": [2], "reason": "Read test page"}
        ]
        return response

    provider = MockProvider(generate)
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "without-renderer",
        allow_remote=True,
        provider=provider,
    )
    assert manifest["status"] == "PARTIAL"
    assert manifest["items"][0]["supplement_status"] == "page_renderer_unavailable"
    assert len(provider.requests) == 1
    result = json.loads(
        (Path(manifest["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    verify_result(result)
    assert result["response"]["records"]
    assert result["response"]["requests"][0]["pages"] == [2]
    assert result["package"]["images"] == []


def test_model_review_preserves_lineage_and_reuses_without_new_calls(papers, tmp_path):
    task = task_for(papers[:1])
    task["budget"]["max_review_rounds"] = 1

    def generate(request):
        if request["phase"] == "evidence_review":
            return review_for(request)
        return response_for(request)

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert [r["phase"] for r in mock.requests] == [
        "document_extraction",
        "evidence_review",
        "evidence_review",
    ]
    assert run["items"][0]["model_reviews"][0]["revision_mode"] == "unchanged"
    assert run["items"][0]["model_reviews"][0]["scientific_support"] == "not-verified"
    directory = Path(run["run_directory"])
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    verify_result(result)
    assert result["validation"]["record_states"] == {"r1": "source_located"}
    assert result["history"] == []
    cached = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert cached["items"][0]["reused"]
    assert len(mock.requests) == 3
    for suffix in ("input", "feedback", "output"):
        name = f"paper0.review1.{suffix}.json"
        assert (Path(cached["run_directory"]) / name).read_bytes() == (
            directory / name
        ).read_bytes()


def test_review_omits_unrequested_procedures_and_keeps_resolved_advice_in_history(
    papers, tmp_path
):
    task = task_for(papers[:1])
    task["include_steps"] = False
    task["fields"] *= 4
    task["fields"] = [
        dict(field, id=f"field{i}") for i, field in enumerate(task["fields"])
    ]
    task["budget"]["max_review_rounds"] = 1
    old_issue = {
        "kind": "strategy_problem",
        "detail": "The first draft omits the precursor ratio; restore it from page 1.",
        "source_id": "paper0",
        "page": 1,
    }

    def generate(request):
        if request["phase"] == "evidence_review":
            review = review_for(request)
            if any(t["kind"] == "field" for t in request["targets"]):
                review["issues"] = [old_issue]
                for check in review["checks"]:
                    check["verdict"] = "revise"
            return review
        response = response_for(request)
        response["records"][0]["steps"] = []
        for field in response["records"][0]["fields"].values():
            field["step_ids"] = []
            if request["phase"] == "document_extraction":
                field["value"] = "Synthesis lasted 6 h at 180 C."
                field["raw_value"] = field["value"]
        if request["phase"] == "document_revision":
            assert request["revision_mode"] == "targeted"
            return {
                "replacements": {
                    f"record:0/field:{fid}": value
                    for fid, value in response["records"][0]["fields"].items()
                },
                "issues": [],
                "requests": [],
            }
        return response

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    reviews = [r for r in mock.requests if r["phase"] == "evidence_review"]
    assert len(reviews) == 2  # Four fields together, then task coverage.
    assert not any(t["kind"] == "procedure" for r in reviews for t in r["targets"])
    directory = Path(run["run_directory"])
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    assert result["response"]["issues"] == []
    assert "1:2" in result["response"]["records"][0]["fields"]["field0"]["value"]
    feedback = json.loads(
        (directory / "paper0.review1.feedback.json").read_text("utf-8")
    )
    assert old_issue in feedback["issues"]
    assert run["items"][0]["model_reviews"][0]["scientific_support"] == "not-verified"
    verify_result(result)
    cached = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert cached["items"][0]["reused"]
    assert len(mock.requests) == 4
    assert (
        Path(cached["run_directory"]) / "paper0.review1.feedback.json"
    ).read_bytes() == (directory / "paper0.review1.feedback.json").read_bytes()


@pytest.mark.parametrize("failure", ["coverage", "citation", "budget", "revision"])
def test_failed_review_retains_valid_result_and_is_not_cached(
    papers, tmp_path, failure
):
    task = task_for(papers[:1])
    task["budget"].update(max_review_rounds=1, max_repair_rounds=0)
    if failure == "budget":
        task["budget"]["max_calls"] = 1

    def generate(request):
        if request["phase"] == "evidence_review":
            audit = review_for(request)
            if failure == "coverage":
                audit["checks"].pop()
            if failure == "citation":
                audit["checks"][0]["citations"] = [
                    {
                        "source_id": "paper0",
                        "page": 999,
                        "block_id": None,
                        "quote": "invented",
                    }
                ]
            if failure == "revision":
                for check in audit["checks"]:
                    if check["target_id"].startswith("record:"):
                        check["verdict"] = "revise"
            return audit
        if request["phase"] == "document_revision":
            raise ProcessingError("network_error")
        return response_for(request)

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert run["status"] == "PARTIAL"
    row = run["items"][0]
    assert (
        row["review_status"]
        == {
            "coverage": "incomplete_model_review",
            "citation": "invalid_citation",
            "budget": "call_budget_exhausted",
            "revision": "network_error",
        }[failure]
    )
    directory = Path(run["run_directory"])
    result = json.loads((directory / row["result"]).read_text("utf-8"))
    assert result["response"] == response_for(mock.requests[0])
    verify_result(result)
    assert not list((tmp_path / "out" / "cache").glob("*.json"))


@pytest.mark.parametrize("resolved", [True, False])
def test_diagnostic_only_revision_preserves_answers_and_reuses_result(
    papers, tmp_path, resolved
):
    task = task_for(papers[:1])
    task["budget"]["max_review_rounds"] = 1

    def generate(request):
        if request["phase"] == "evidence_review":
            return review_for(request)
        if request["phase"] == "document_revision":
            assert request["revision_mode"] == "targeted"
            candidate = request["candidate"]
            return {
                "replacements": {},
                "issues": [] if resolved else candidate["issues"],
                "requests": [] if resolved else candidate["requests"],
            }
        response = response_for(request)
        response["issues"] = [
            {
                "kind": "strategy_problem",
                "detail": "Recheck whether the precursor ratio is included.",
                "source_id": "paper0",
                "page": 1,
            }
        ]
        response["requests"] = [
            {
                "source_id": "paper0",
                "pages": [1],
                "reason": "Recheck the already supplied synthesis page.",
            }
        ]
        return response

    output = tmp_path / "out"
    mock = MockProvider(generate)
    run = run_task(
        task, base_dir=tmp_path, output_dir=output, allow_remote=True, provider=mock
    )
    assert len(mock.requests) == 4
    assert run["status"] == ("COMPLETED" if resolved else "PARTIAL")
    directory = Path(run["run_directory"])
    before = json.loads((directory / "paper0.review1.input.json").read_text("utf-8"))
    after = json.loads((directory / "paper0.review1.output.json").read_text("utf-8"))
    expected = deepcopy(before)
    if resolved:
        expected.update(issues=[], requests=[])
    assert after == expected  # Only the model may clear current diagnostics.
    assert before["issues"] and before["requests"]  # History remains intact.
    repeat = run_task(
        task, base_dir=tmp_path, output_dir=output, allow_remote=True, provider=mock
    )
    assert repeat["status"] == run["status"]
    assert repeat["items"][0]["reused"] and len(mock.requests) == 4


@pytest.mark.parametrize("cache_fault", ["patch", "version"])
def test_targeted_review_preserves_supported_fields_and_replays_cached_patch(
    papers, tmp_path, cache_fault
):
    task = task_for(papers[:1])
    task["include_claims"] = False
    task["fields"].append(
        {
            "id": "context",
            "type": "string",
            "description": "Retain reported context and limitations",
        }
    )
    task["budget"].update(max_review_rounds=1, max_repair_rounds=0)

    def generate(request):
        if request["phase"] == "document_extraction":
            assert "return claims: []" in request["instruction"]
        else:
            # Review checks and targeted replacements have their own schemas.
            assert "instruction" not in request
        if request["phase"] == "evidence_review":
            review = review_for(request)
            for check in review["checks"]:
                if check["target_id"] == "record:0/field:method":
                    check.update(
                        verdict="revise",
                        detail="Restore precursor ratio to this existing field; no record is missing.",
                    )
            return review
        answer = response_for(request)
        if request["phase"] == "document_revision":
            assert request["revision_mode"] == "targeted"
            assert request["base_candidate_sha256"] == digest(request["candidate"])
            return {
                "replacements": {
                    "record:0/field:method": answer["records"][0]["fields"]["method"]
                },
                "issues": [],
                "requests": [],
            }
        answer["records"][0]["fields"]["method"].update(
            value="6 h at 180 C", raw_value="6 h at 180 C"
        )
        return answer

    output = tmp_path / "out"
    mock = MockProvider(generate)
    run = run_task(
        task, base_dir=tmp_path, output_dir=output, allow_remote=True, provider=mock
    )
    directory = Path(run["run_directory"])
    before = json.loads((directory / "paper0.review1.input.json").read_text("utf-8"))
    after = json.loads((directory / "paper0.review1.output.json").read_text("utf-8"))
    expected = deepcopy(before)
    expected["records"][0]["fields"]["method"] = response_for(mock.requests[0])[
        "records"
    ][0]["fields"]["method"]
    assert (
        after == expected
    )  # Whole untouched compound field, steps and metadata survive.
    assert "1:2" in after["records"][0]["fields"]["method"]["value"]
    repeat = run_task(
        task, base_dir=tmp_path, output_dir=output, allow_remote=True, provider=mock
    )
    assert repeat["items"][0]["reused"] and len(mock.requests) == 4
    cache_file = next((output / "cache").glob("*.json"))
    cached = json.loads(cache_file.read_text("utf-8"))
    trace = cached["model_reviews"][0]
    if cache_fault == "version":
        trace["version"] = "evidence-review/4"
    else:
        name = next(n for n in cached["review_artifacts"] if n.endswith(".patch.json"))
        patch = cached["review_artifacts"][name]
        patch["replacements"]["record:0/field:method"]["context"] = (
            "Changed after review"
        )
        trace["patch_sha256"] = digest(
            patch
        )  # Hash alone must not replace replay validation.
    cache_file.write_text(json.dumps(cached), "utf-8")
    fresh = MockProvider(generate)
    rerun = run_task(
        task, base_dir=tmp_path, output_dir=output, allow_remote=True, provider=fresh
    )
    assert not rerun["items"][0].get("reused") and len(fresh.requests) == 4


@pytest.mark.parametrize("repair", [True, False])
def test_procedure_revision_checks_associations_before_atomic_acceptance(
    papers, tmp_path, repair
):
    task = task_for(papers[:1])
    task["budget"].update(max_review_rounds=1, max_repair_rounds=int(repair))

    def generate(request):
        if request["phase"] == "evidence_review":
            review = review_for(request)
            for check in review["checks"]:
                if check["target_id"] == "record:0/steps":
                    check["verdict"] = "revise"
            return review
        if request["phase"] == "document_revision":
            step = {
                **deepcopy(request["candidate"]["records"][0]["steps"][0]),
                "id": "replacement-step",
            }
            if "validation_feedback" in request:
                assert (
                    request["validation_feedback"]["code"] == "invalid_step_reference"
                )
                assert "replacements" in request["unvalidated_candidate"]
            return {
                "replacements": {
                    "record:0/steps": {
                        "steps": [step],
                        "field_step_ids": {
                            "method": [
                                "replacement-step"
                                if "validation_feedback" in request
                                else "s1"
                            ]
                        },
                    }
                },
                "issues": [],
                "requests": [],
            }
        return response_for(request)

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    row = run["items"][0]
    directory = Path(run["run_directory"])
    result = json.loads((directory / row["result"]).read_text("utf-8"))
    before = response_for(mock.requests[0])
    if repair:
        expected = deepcopy(before)
        expected["records"][0]["steps"][0]["id"] = "replacement-step"
        expected["records"][0]["fields"]["method"]["step_ids"] = ["replacement-step"]
        assert result["response"] == expected
        assert run["status"] == "COMPLETED"
    else:
        assert result["response"] == before
        assert row["review_status"] == "invalid_step_reference"
        assert not list((tmp_path / "out" / "cache").glob("*.json"))
    verify_result(result)
    assert (directory / "paper0.review1.candidate.json").is_file()


def test_coverage_adds_requested_record_through_explicit_full_revision(
    papers, tmp_path
):
    task = task_for(papers[:1])
    task["budget"]["max_review_rounds"] = 1

    def generate(request):
        if request["phase"] == "evidence_review":
            review = review_for(request)
            for check in review["checks"]:
                if check["target_id"] == "coverage":
                    check.update(
                        verdict="revise",
                        detail="Requested testing stage has no record; existing field edits cannot add it.",
                    )
            return review
        answer = response_for(request)
        if request["phase"] == "document_revision":
            assert request["revision_mode"] == "full_coverage"
            testing = deepcopy(answer["records"][0])
            testing.update(id="test-stage", stage="testing")
            block = next(
                b
                for b in request["material"]["documents"][0]["blocks"]
                if "Testing was performed" in b["text"]
            )
            citation = {
                "source_id": "paper0",
                "block_id": block["id"],
                "page": block["page"],
                "quote": block["text"],
            }
            testing["fields"]["method"].update(
                value=block["text"],
                raw_value=block["text"],
                context="Testing",
                citations=[citation],
            )
            testing["steps"][0].update(description=block["text"], citations=[citation])
            answer["records"].append(testing)
        return answer

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    directory = Path(run["run_directory"])
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    assert [r["stage"] for r in result["response"]["records"]] == [
        "synthesis",
        "testing",
    ]
    assert (
        result["response"]["records"][0] == response_for(mock.requests[0])["records"][0]
    )
    assert run["items"][0]["model_reviews"][0]["revision_mode"] == "full_coverage"
    assert not (directory / "paper0.review1.patch.json").exists()
    verify_result(result)


def test_later_review_failure_keeps_last_successful_targeted_revision(papers, tmp_path):
    task = task_for(papers[:1])
    task["budget"].update(max_review_rounds=2, max_repair_rounds=0)
    revised_once = False

    def generate(request):
        nonlocal revised_once
        if request["phase"] == "evidence_review":
            if revised_once:
                raise ProcessingError("network_error")
            review = review_for(request)
            for check in review["checks"]:
                if check["target_id"] == "record:0/field:method":
                    check["verdict"] = "revise"
            return review
        answer = response_for(request)
        if request["phase"] == "document_revision":
            revised_once = True
            return {
                "replacements": {
                    "record:0/field:method": answer["records"][0]["fields"]["method"]
                },
                "issues": [],
                "requests": [],
            }
        answer["records"][0]["fields"]["method"].update(
            value="Incomplete method", raw_value="Incomplete method"
        )
        return answer

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert run["status"] == "PARTIAL"
    directory = Path(run["run_directory"])
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    accepted = json.loads((directory / "paper0.review1.output.json").read_text("utf-8"))
    assert result["response"] == accepted
    assert "1:2" in accepted["records"][0]["fields"]["method"]["value"]
    assert run["items"][0]["model_reviews"][1]["status"] == "FAILED"
    verify_result(result)


@pytest.mark.skipif(
    not shutil.which("pdftoppm"), reason="Poppler optional for page vision"
)
def test_page_tiles_have_real_overlapping_crops_and_enforce_image_budget(
    papers, tmp_path
):
    import struct

    task = task_for(papers[:1], mode="direct")
    task["documents"] = [
        {
            "id": "paper0",
            "pdf": str(papers[0]),
            "pages": [1],
            "image_layout": "page_and_tiles",
        }
    ]
    task["budget"]["max_images"] = 4
    normalized = validate_task(task)
    source = load_source(normalized["documents"][0], tmp_path, "direct")
    with pytest.raises(ProcessingError, match="image_budget_exceeded"):
        build_package(normalized, [source])
    normalized["budget"]["max_images"] = 5
    before = sha256_file(papers[0])
    package, images = build_package(normalized, [source])
    assert len(images) == len(package["images"]) == 5
    assert len({i["sha256"] for i in images}) == 5
    assert images[0]["region"] == [0, 0, 1, 1]
    width, height = struct.unpack(">II", images[0]["bytes"][16:24])
    for image in images[1:]:
        w, h = struct.unpack(">II", image["bytes"][16:24])
        x0, y0, x1, y1 = image["region"]
        assert (w, h) == (round((x1 - x0) * width), round((y1 - y0) * height))
        assert 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1
        assert image["page"] == 1 and image["view"] == "tile"
    assert images[1]["region"][2] > images[2]["region"][0]
    assert images[1]["region"][3] > images[3]["region"][1]
    assert sha256_file(papers[0]) == before
    assert not package["documents"][0]["blocks"]


@pytest.mark.parametrize("extra", ["steps", "step_ids"])
def test_no_steps_contract_repairs_without_silent_deletion_or_old_cache(
    papers, tmp_path, extra
):
    legacy_task = task_for(papers[:1], "organize")
    old_run = run_task(
        legacy_task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(),
    )
    old_file = Path(old_run["run_directory"]) / "paper0.result.json"
    old_hash = sha256_file(old_file)
    task = {**legacy_task, "include_steps": False}
    schema = response_schema(validate_task(task))
    record_schema = schema["properties"]["records"]["items"]["properties"]
    assert record_schema["steps"]["maxItems"] == 0
    assert (
        record_schema["fields"]["properties"]["method"]["properties"]["step_ids"][
            "maxItems"
        ]
        == 0
    )

    def generate(request):
        assert request["include_steps"] is False
        response = response_for(request)
        record = response["records"][0]
        if extra == "steps":
            record["fields"]["method"]["step_ids"] = []
        else:
            record["steps"] = []
        if "validation_feedback" in request:
            feedback = request["validation_feedback"]
            assert feedback["code"] == "invalid_model_output"
            assert extra in feedback["validation"]
            record["steps"] = []
            record["fields"]["method"]["step_ids"] = []
        return response

    mock = MockProvider(generate)
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert run["status"] == "COMPLETED"
    assert (
        len(mock.requests) == 2
    )  # Changed output contract cannot reuse the old result.
    directory = Path(run["run_directory"])
    candidate = json.loads((directory / "paper0.0.candidate.json").read_text("utf-8"))
    rejected_record = candidate["records"][0]
    assert (
        rejected_record["steps"]
        if extra == "steps"
        else rejected_record["fields"]["method"]["step_ids"]
    )
    result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
    verify_result(result)
    assert not result["response"]["records"][0]["steps"]
    assert not result["response"]["records"][0]["fields"]["method"]["step_ids"]
    assert "180 C" in (directory / "table.csv").read_text("utf-8-sig")
    repeat = MockProvider(
        lambda _: pytest.fail("compatible no-step result should reuse")
    )
    reused = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=repeat,
    )
    assert reused["items"][0]["reused"]
    assert not reused["calls"]
    # Old results are still valid and have not been rewritten to remove their steps.
    verify_result(json.loads(old_file.read_text("utf-8")))
    assert sha256_file(old_file) == old_hash


def test_field_only_contract_never_silently_discards_model_claims(papers, tmp_path):
    task = {**task_for(papers[:1]), "include_claims": False}
    task["budget"]["max_repair_rounds"] = 0

    def generate(request):
        response = response_for(request)
        response["claims"] = [
            {
                "text": "An unrequested conclusion.",
                "nature": "ai_synthesis",
                "citations": [],
            }
        ]
        return response

    mock = MockProvider(generate)
    result = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert result["status"] == "FAILED"
    assert result["items"][0]["error"] == "invalid_model_output"
    assert len(mock.requests) == 1
    candidate = json.loads(
        (Path(result["run_directory"]) / "paper0.0.candidate.json").read_text("utf-8")
    )
    assert candidate["claims"][0]["text"] == "An unrequested conclusion."
    with pytest.raises(ValueError, match="include_claims: invalid type"):
        validate_task({**task, "include_claims": "false"})


def test_no_steps_contract_failure_stays_explicit(papers, tmp_path):
    task = {**task_for(papers[:1]), "include_steps": False}
    mock = MockProvider()
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert run["status"] == "FAILED"
    assert len(mock.requests) == 2
    assert run["items"][0]["error"] == "invalid_model_output"
    assert not (Path(run["run_directory"]) / "paper0.result.json").exists()
    report = (Path(run["run_directory"]) / "report.md").read_text("utf-8")
    assert "0/1 份任务文献材料" in report
    assert "本次未包含：paper0。" in report
    with pytest.raises(ValueError, match="include_steps: invalid type"):
        validate_task({**task, "include_steps": "false"})


@pytest.mark.parametrize("mode", ["parsed", "hybrid"])
def test_requested_page_adds_real_material_then_reuses_final_result(
    papers, tmp_path, monkeypatch, mode
):
    task = task_for(papers[:1], mode=mode)
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page",
        lambda pdf, page: b"fake-png-fixture" + str(page).encode(),
    )
    task["documents"][0]["pages"] = [1]

    def generate(request):
        response = response_for(request)
        if len(request["material"]["documents"][0]["pages_requested"]) == 1:
            assert "evidence_update" not in request
            response["issues"] = [
                {
                    "kind": "material_insufficient",
                    "detail": "Old candidate: testing page was not supplied",
                    "source_id": "paper0",
                    "page": 2,
                }
            ]
            response["requests"] = [
                {
                    "source_id": "paper0",
                    "pages": [2],
                    "reason": "Need testing and limitations",
                }
            ]
        else:
            assert "previous_candidate" not in request
            assert "Old candidate" not in json.dumps(request)
            update = request["evidence_update"]
            assert update["previous_package_id"] == request["material"]["parent_id"]
            assert update["requested_context"] == [
                {
                    "source_id": "paper0",
                    "pages": [2],
                    "reason": "Need testing and limitations",
                }
            ]
            assert update["current_coverage"] == [
                {
                    "source_id": "paper0",
                    "current_text_pages": [1, 2],
                    "added_text_pages": [2],
                    "current_image_pages": [2] if mode == "hybrid" else [],
                    "added_image_pages": [2] if mode == "hybrid" else [],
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
    assert manifest["status"] == "COMPLETED"
    assert len(mock.requests) == 2
    directory = Path(manifest["run_directory"])
    assert "Old candidate" in (directory / "paper0.0.candidate.json").read_text("utf-8")
    assert "Old candidate" not in (directory / "paper0.result.json").read_text("utf-8")
    assert any(
        "25 C" in b["text"]
        for b in mock.requests[1]["material"]["documents"][0]["blocks"]
    )
    assert (
        mock.requests[1]["material"]["parent_id"]
        == mock.requests[0]["material"]["artifact_id"]
    )
    reused = MockProvider(generate)
    replay = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=reused,
    )
    assert replay["status"] == "COMPLETED"
    assert not reused.requests
    if mode == "hybrid":
        directory = Path(replay["run_directory"])
        result = json.loads((directory / "paper0.result.json").read_text("utf-8"))
        for item in result["package"]["images"]:
            assert (
                (directory / (item["sha256"] + ".png"))
                .read_bytes()
                .startswith(b"fake-png-fixture")
            )


def test_useless_repeated_requests_stop_and_remain_partial(papers, tmp_path):
    def generate(request):
        response = response_for(request)
        response["requests"] = [
            {
                "source_id": "paper0",
                "pages": [1],
                "reason": "Cannot understand the existing text",
            }
        ]
        return response

    mock = MockProvider(generate)
    manifest = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 1
    assert manifest["status"] == "PARTIAL"
    assert manifest["items"][0]["supplement_status"] == "no_new_material"
    cached_mock = MockProvider(generate)
    cached = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=cached_mock,
    )
    assert not cached_mock.requests
    assert cached["status"] == "PARTIAL"
    assert cached["items"][0]["supplement_status"] == "no_new_material"


@pytest.mark.parametrize("supplement_rounds", [0, 1])
def test_material_request_without_pages_preserves_result_and_waits_for_input(
    papers, tmp_path, supplement_rounds
):
    task = task_for(papers[:1])
    task["budget"]["max_supplement_rounds"] = supplement_rounds
    material_request = {
        "source_id": "paper0",
        "pages": [],
        "reason": "Please provide the supplementary methods; their pages are unknown.",
    }

    def generate(request):
        response = response_for(request)
        response["requests"] = [deepcopy(material_request)]
        return response

    mock = MockProvider(generate)
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 1
    assert manifest["status"] == "PARTIAL"
    assert manifest["items"][0]["supplement_status"] == "needs_input"
    result = json.loads(
        (Path(manifest["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    assert result["response"] == generate(mock.requests[0])
    verify_result(result)
    report = (Path(manifest["run_directory"]) / "report.md").read_text("utf-8")
    assert "待补充材料" in report and material_request["reason"] in report
    cached_mock = MockProvider(generate)
    cached = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=cached_mock,
    )
    assert not cached_mock.requests
    assert cached["status"] == "PARTIAL" and cached["items"][0]["reused"]
    assert cached["items"][0]["supplement_status"] == "needs_input"

    # Empty pages do not relax source identity, page bounds or explanation rules.
    for invalid in (
        {**material_request, "source_id": "not-supplied"},
        {**material_request, "pages": [999]},
        {**material_request, "reason": " "},
    ):
        response = deepcopy(result["response"])
        response["requests"] = [invalid]
        with pytest.raises(ProcessingError, match="invalid_supplement_request"):
            check_response(response, result["task"], result["package"])


def test_material_request_does_not_block_known_page_supplement(papers, tmp_path):
    task = task_for(papers[:1])
    task["documents"][0]["pages"] = [1]

    def generate(request):
        response = response_for(request)
        response["requests"] = [
            {"source_id": "paper0", "pages": [], "reason": "Need the missing SI"}
        ]
        if 2 not in request["material"]["documents"][0]["pages_requested"]:
            response["requests"].append(
                {"source_id": "paper0", "pages": [2], "reason": "Read the limitations"}
            )
        return response

    mock = MockProvider(generate)
    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 2
    assert mock.requests[1]["material"]["documents"][0]["pages_requested"] == [1, 2]
    assert manifest["status"] == "PARTIAL"
    assert manifest["items"][0]["supplement_status"] == "needs_input"


@pytest.mark.parametrize(
    "initial_wait,new_page", [(False, False), (False, True), (True, True)]
)
def test_review_material_requests_cache_only_when_no_new_page_is_needed(
    papers, tmp_path, monkeypatch, initial_wait, new_page
):
    task = task_for(papers[:1], mode="hybrid")
    task["documents"][0]["pages"] = [1]
    task["budget"].update(max_review_rounds=1, max_repair_rounds=0)
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page",
        lambda pdf, page: b"fake-png-fixture" + str(page).encode(),
    )
    material_request = {
        "source_id": "paper0",
        "pages": [],
        "reason": "Need the missing SI",
    }
    final_requests = [material_request]
    if new_page:
        final_requests.append(
            {"source_id": "paper0", "pages": [2], "reason": "Read the testing page"}
        )

    def generate(request):
        if request["phase"] == "evidence_review":
            review = review_for(request)
            if any(target["kind"] == "field" for target in request["targets"]):
                review["requests"] = deepcopy(final_requests)
            return review
        if request["phase"] == "document_revision":
            assert request["revision_mode"] == "targeted"
            return {
                "replacements": {},
                "issues": [],
                "requests": deepcopy(final_requests),
            }
        response = response_for(request)
        if initial_wait:
            response["requests"] = [deepcopy(material_request)]
        return response

    kwargs = dict(base_dir=tmp_path, output_dir=tmp_path / "out", allow_remote=True)
    mock = MockProvider(generate)
    run = run_task(task, provider=mock, **kwargs)
    row = run["items"][0]
    assert run["status"] == "PARTIAL"
    assert len(mock.requests) == 4
    assert row["model_reviews"][0]["status"] == "COMPLETED"
    assert all(
        request["material"]["documents"][0]["pages_requested"] == [1]
        for request in mock.requests
    )  # Review requests do not start another automatic reading round.
    result = json.loads(
        (Path(run["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    assert result["response"]["records"] == response_for(mock.requests[0])["records"]
    assert result["response"]["requests"] == final_requests
    verify_result(result)
    if new_page:
        assert row.get("supplement_status") not in {"needs_input", "no_new_material"}
        assert not list((tmp_path / "out" / "cache").glob("*.json"))
    else:
        assert row["supplement_status"] == "needs_input"

    resumed_mock = MockProvider(generate)
    resumed = run_task(task, provider=resumed_mock, **kwargs)
    assert resumed["status"] == "PARTIAL"
    assert resumed["items"][0]["reused"] is (not new_page)
    assert len(resumed_mock.requests) == (4 if new_page else 0)


def test_failure_after_supplement_preserves_previous_candidate(papers, tmp_path):
    task = task_for(papers[:1])
    task["documents"][0]["pages"] = [1]

    def generate(request):
        if len(request["material"]["documents"][0]["pages_requested"]) > 1:
            raise ProcessingError("network_error")
        response = response_for(request)
        response["requests"] = [
            {"source_id": "paper0", "pages": [2], "reason": "Need context"}
        ]
        return response

    manifest = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(generate),
    )
    assert manifest["status"] == "PARTIAL"
    assert manifest["items"][0]["supplement_status"] == "network_error"
    result = json.loads(
        (Path(manifest["run_directory"]) / "paper0.result.json").read_text("utf-8")
    )
    assert result["package"]["documents"][0]["pages_requested"] == [1]
    assert result["response"]["records"]


@pytest.mark.parametrize(
    "scope", ["other_document", "unselected_page", "changed_symbol"]
)
def test_quote_location_feedback_preserves_source_scope_and_symbols(
    papers, tmp_path, scope
):
    task = validate_task(task_for(papers))
    sources = [load_source(c, tmp_path, task["mode"]) for c in task["documents"]]
    package, _ = build_package(task, sources)
    answer = response_for({"material": package, "fields": task["fields"]})
    citation = answer["records"][0]["fields"]["method"]["citations"][0]
    source = package["documents"][0]
    if scope == "other_document":
        # An identical quote in another document must not repair this source ID.
        source["blocks"] = []
    elif scope == "unselected_page":
        source["pages_requested"] = [2]
    else:
        # Minus and approximation signs are scientifically distinct.
        block = next(b for b in source["blocks"] if b["id"] == citation["block_id"])
        block["text"] = "Temperature was ~95 °C."
        citation["quote"] = "Temperature was −95 °C."
    if scope == "changed_symbol":
        checked = check_response(answer, task, package)
        assert checked["record_states"] == {"r1": "review_required"}
        assert checked["citations"][-1]["reading"] == "parsed-quotation-unverified"
        assert citation["quote"] == "Temperature was −95 °C."
        assert block["text"] == "Temperature was ~95 °C."
    else:
        with pytest.raises(ProcessingError) as caught:
            check_response(answer, task, package)
        assert all(
            not e["exact_quote_locations"] for e in caught.value.diagnostics["errors"]
        )


@pytest.mark.parametrize("defect", ["missing_unit", "unknown_step"])
def test_field_repair_identifies_field_and_keeps_original_candidate(
    papers, tmp_path, defect
):
    def generate(request):
        answer = response_for(request)
        field = answer["records"][0]["fields"]["method"]
        field.update(
            value=None,
            raw_value=None,
            unit="h",
            status="not_reported",
            context="No duration reported in supplied scope.",
            citations=[],
            step_ids=[],
        )
        if defect == "unknown_step":
            field.update(unit=None, step_ids=["not-a-real-step"])
        if "validation_feedback" in request:
            feedback = request["validation_feedback"]
            assert feedback["record_id"] == "r1"
            assert feedback["field_id"] == "method"
            rejected = request["unvalidated_candidate"]["records"][0]["fields"][
                "method"
            ]
            if defect == "missing_unit":
                assert feedback["code"] == "invented_missing_value"
                assert "JSON null" in feedback["validation"]
                assert rejected["unit"] == "h"
            else:
                assert feedback["code"] == "invalid_step_reference"
                assert feedback["unknown_step_ids"] == ["not-a-real-step"]
                assert feedback["available_step_ids"] == ["s1"]
                assert rejected["step_ids"] == ["not-a-real-step"]
                field["step_ids"] = []
            field["unit"] = None
        return answer

    mock = MockProvider(generate)
    run = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    assert len(mock.requests) == 2
    assert run["status"] == "COMPLETED"
    rejected = list(Path(run["run_directory"]).glob("*.rejected.json"))
    assert len(rejected) == 1
    expected = (
        "invented_missing_value"
        if defect == "missing_unit"
        else "invalid_step_reference"
    )
    assert run["items"][0]["output_repairs"][0]["error"] == expected


def test_prose_summary_keeps_source_quotes_without_fake_literal_value(papers, tmp_path):
    task = validate_task(task_for(papers[:1], "organize"))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    answer = response_for({"material": package, "fields": task["fields"]})
    field = answer["records"][0]["fields"]["method"]
    field.update(
        value="A heated synthesis was reported.", raw_value=None, nature="ai_synthesis"
    )
    assert (
        check_response(answer, task, package)["record_states"]["r1"]
        == "review_required"
    )
    for status in ("reported", "normalized"):
        context_only = deepcopy(answer)
        context_only["records"][0]["fields"]["method"].update(
            value=None, raw_value=field["value"], context=field["value"], status=status
        )
        unchanged = deepcopy(context_only)
        with pytest.raises(ProcessingError, match="missing_original_value"):
            check_response(context_only, task, package)
        assert context_only == unchanged
    task["fields"][0]["type"] = "number"
    field.update(value=180, nature="reported")
    with pytest.raises(ProcessingError, match="missing_original_value"):
        check_response(answer, task, package)
    field["raw_value"] = "180 C"
    check_response(answer, task, package)
    field.update(status="normalized", raw_value=None)
    with pytest.raises(ProcessingError, match="missing_original_value"):
        check_response(answer, task, package)


def test_quote_ligatures_do_not_collapse_scientific_symbols():
    from aletheia_nexus.processing.results import _quotation

    assert _quotation("signiﬁcant\n ﬂow") == "significant flow"
    assert _quotation("CO₂ 10⁻³ −0.5 °C") != _quotation("CO2 10-3 -0.5 C")
