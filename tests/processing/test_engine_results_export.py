"""Processing engine result verification, revision provenance, and export tests."""

import csv
import json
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
    validate_task,
)
from aletheia_nexus.processing.engine import run_task
from aletheia_nexus.processing.materials import build_package, load_source
from aletheia_nexus.processing.provider import DeepSeekProvider, ProcessingError
from aletheia_nexus.processing.results import (
    check_response,
    make_result,
    revise_result,
    verify_result,
)
from aletheia_nexus.processing_cli import main

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "context,markdown,csv_text",
    [
        (
            "Only synthesis; testing conditions were not reported in supplied pages.",
            "Only synthesis; testing conditions were not reported in supplied pages.",
            "Only synthesis; testing conditions were not reported in supplied pages.",
        ),
        (
            '=1+1 | [external](https://example.invalid) <img src="x">',
            "=1+1 \\| \\[external\\]\\(https://example.invalid\\) &lt;img src=&quot;x&quot;&gt;",
            '\'=1+1 | [external](https://example.invalid) <img src="x">',
        ),
    ],
)
def test_context_survives_run_and_offline_exports(
    papers, tmp_path, monkeypatch, context, markdown, csv_text
):
    def generate(request):
        response = response_for(request)
        response["records"][0]["fields"]["method"]["context"] = context
        return response

    run = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(generate),
    )
    directory = Path(run["run_directory"])
    original = directory / "paper0.result.json"
    original_hash = sha256_file(original)

    def no_remote(*args, **kwargs):
        pytest.fail("offline re-export must not call a provider")

    monkeypatch.setattr(DeepSeekProvider, "generate", no_remote)
    exported = tmp_path / "reexport"
    assert main(["export", str(original), "--output-dir", str(exported)]) == 0
    for output in [directory, exported]:
        assert "<br>说明：" + markdown in (output / "report.md").read_text("utf-8")
        with (output / "table.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 1
        assert rows[0]["method.context"] == csv_text
        record = json.loads((output / "records.jsonl").read_text("utf-8"))
        assert record["fields"]["method"]["context"] == context
        assert rows[0]["result_id"] == record["result_id"]
    assert sha256_file(original) == original_hash


def test_step_relationships_survive_run_and_offline_exports(
    papers, tmp_path, monkeypatch
):
    def generate(request):
        response = response_for(request)
        first = response["records"][0]
        second_step = deepcopy(first["steps"][0])
        second_step.update(id="s2", order=2)
        first["steps"].append(second_step)
        first["fields"]["method"]["step_ids"] = ["s2"]
        # Repeated step IDs in another record must never borrow that record's
        # order or imply that its unlinked field applies to every step.
        second = deepcopy(first)
        second.update(id="r2", stage="separate procedure")
        second["steps"] = [dict(second_step, order=1)]
        second["fields"]["method"]["step_ids"] = []
        response["records"].append(second)
        return response

    mock = MockProvider(generate)
    run = run_task(
        task_for(papers[:1]),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=mock,
    )
    directory = Path(run["run_directory"])
    original = directory / "paper0.result.json"
    original_hash = sha256_file(original)
    saved = json.loads(original.read_text("utf-8"))["response"]["records"]

    def no_remote(*args, **kwargs):
        pytest.fail("offline re-export must not call a provider")

    monkeypatch.setattr(DeepSeekProvider, "generate", no_remote)
    exported = tmp_path / "reexport"
    assert main(["export", str(original), "--output-dir", str(exported)]) == 0
    for output in [directory, exported]:
        report = (output / "report.md").read_text("utf-8")
        assert report.count("关联本记录步骤：") == 1
        assert "关联本记录步骤：2" in report
        with (output / "table.csv").open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
        assert reader.fieldnames == [
            "record_id",
            "subject",
            "stage",
            "method.value",
            "method.raw_value",
            "method.unit",
            "method.status",
            "method.context",
            "result_id",
            "sources",
            "method.step_ids",
            "steps",
        ]
        assert len(rows) == 2
        for row, record in zip(rows, saved, strict=True):
            assert (
                json.loads(row["method.step_ids"])
                == record["fields"]["method"]["step_ids"]
            )
            assert json.loads(row["steps"]) == record["steps"]
            assert row["method.value"] == record["fields"]["method"]["value"]
    assert len(mock.requests) == 1
    assert sha256_file(original) == original_hash


def test_report_keeps_model_markup_literal_and_structured_value_unchanged(
    papers, tmp_path
):
    value = (
        "[open](https://example.invalid/visit) "
        "![image](https://example.invalid/pixel) "
        '<img src="https://example.invalid/html"> | Cu(OH)2 *H'
    )

    def generate(request):
        response = response_for(request)
        response["records"][0]["fields"]["method"]["value"] = value
        return response

    manifest = run_task(
        task_for(papers),
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        allow_remote=True,
        provider=MockProvider(generate),
    )
    directory = Path(manifest["run_directory"])
    report = (directory / "report.md").read_text("utf-8")
    assert "[open](https:" not in report and "![image](https:" not in report
    assert "<img" not in report
    assert r"\[open\]\(https://example.invalid/visit\)" in report
    assert r"Cu\(OH\)2 \*H" in report
    # Generated local evidence links stay usable; the JSONL preserves exact data.
    assert "[paper0 PDF p.1](file:" in report
    records = [
        json.loads(line)
        for line in (directory / "records.jsonl").read_text("utf-8").splitlines()
    ]
    assert all(record["fields"]["method"]["value"] == value for record in records)


def test_export_combines_modes_but_not_different_field_meanings(papers, tmp_path):
    paths = []
    for index, mode in enumerate(["parsed", "hybrid"]):
        task = task_for(papers, mode=mode)
        # Differing task scopes must be unioned, including sources absent from
        # the chosen results. Do not mistake a selected subset for a full batch.
        task["documents"] = task["documents"][index:]
        task["documents"].append(
            {
                "id": f"unselected{index}",
                "artifact": str(papers[index].with_suffix(".parsed.json")),
            }
        )
        run = run_task(
            task,
            base_dir=tmp_path,
            output_dir=tmp_path / "runs",
            allow_remote=True,
            provider=MockProvider(),
        )
        paths.append(str(Path(run["run_directory"]) / f"paper{index}.result.json"))
    assert main(["export", *paths, "--output-dir", str(tmp_path / "combined")]) == 0
    records = (tmp_path / "combined/records.jsonl").read_text("utf-8").splitlines()
    assert len(records) == 2
    assert len({json.loads(r)["result_id"] for r in records}) == 2
    report = (tmp_path / "combined/report.md").read_text("utf-8")
    assert "2/4 份任务文献材料" in report
    assert "本次未包含：unselected0、unselected1。" in report
    assert (
        len(
            json.loads((tmp_path / "combined/export-manifest.json").read_text("utf-8"))[
                "inputs"
            ]
        )
        == 2
    )
    task["fields"][0]["description"] = "A different scientific meaning"
    changed = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "runs",
        allow_remote=True,
        provider=MockProvider(),
    )
    assert (
        main(
            [
                "export",
                paths[0],
                str(Path(changed["run_directory"]) / "paper1.result.json"),
                "--output-dir",
                str(tmp_path / "incompatible"),
            ]
        )
        == 2
    )


def test_selected_export_formats_and_offline_override(papers, tmp_path, monkeypatch):
    task = task_for(papers)
    task["export_formats"] = ["csv"]
    mock = MockProvider()
    run = run_task(
        task,
        base_dir=tmp_path,
        output_dir=tmp_path / "runs",
        allow_remote=True,
        provider=mock,
    )
    directory = Path(run["run_directory"])
    assert run["outputs"] == ["table.csv", "task.json"]
    assert (directory / "table.csv").exists()
    assert not (directory / "report.md").exists()
    assert not (directory / "records.jsonl").exists()
    result_path = directory / "paper0.result.json"
    original = result_path.read_bytes()

    def forbidden(*a, **kw):
        raise AssertionError("offline export must not call a provider")

    monkeypatch.setattr("aletheia_nexus.processing.engine.DeepSeekProvider", forbidden)
    output = tmp_path / "jsonl-only"
    assert (
        main(
            [
                "export",
                str(result_path),
                "--output-dir",
                str(output),
                "--formats",
                "jsonl",
            ]
        )
        == 0
    )
    assert not (output / "report.md").exists()
    assert not (output / "table.csv").exists()
    records = (output / "records.jsonl").read_text("utf-8").splitlines()
    assert len(records) == 1
    manifest = json.loads((output / "export-manifest.json").read_text("utf-8"))
    assert manifest["export_formats"] == ["jsonl"]
    assert manifest["outputs"] == ["records.jsonl"]
    assert result_path.read_bytes() == original
    assert len(mock.requests) == 2


@pytest.mark.parametrize("formats", [[], ["csv", "csv"], ["xlsx"]])
def test_invalid_export_formats_rejected_before_processing(papers, formats):
    task = task_for(papers)
    task["export_formats"] = formats
    with pytest.raises(ValueError):
        validate_task(task)


@pytest.mark.parametrize("corrupt", ["page", "human_status", "step", "unknown_source"])
def test_invalid_model_references_and_confirmation_rejected(papers, tmp_path, corrupt):
    task = validate_task(task_for(papers[:1]))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    citation = response["records"][0]["fields"]["method"]["citations"][0]
    if corrupt == "page":
        citation["page"] = 999
    if corrupt == "unknown_source":
        citation["source_id"] = "other"
    if corrupt == "human_status":
        response["records"][0]["status"] = "human_confirmed"
    if corrupt == "step":
        response["records"][0]["fields"]["method"]["step_ids"] = ["wrong"]
    with pytest.raises((ProcessingError, ValueError)):
        check_response(response, task, package)


def test_corrections_and_human_revision_preserve_history(papers, tmp_path):
    task = validate_task(task_for(papers[:1]))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    block = next(b for b in package["documents"][0]["blocks"] if "180 C" in b["text"])
    task["documents"][0]["corrections"] = [
        {
            "block_id": block["id"],
            "original": block["text"],
            "replacement": "Synthetic corrected reading: 181 C.",
            "reason": "Fixture tests the overlay, not a real correction.",
            "author": "test reviewer",
            "at": "2026-10-25",
        }
    ]
    overlay_source = load_source(task["documents"][0], tmp_path, task["mode"])
    overlay, _ = build_package(task, [overlay_source])
    assert block["text"] in [b["text"] for b in overlay["documents"][0]["blocks"]]
    assert overlay["artifact_id"] != package["artifact_id"]
    result = make_result(task, overlay, {"provider": "mock"}, response)
    updated = revise_result(
        result,
        {
            "record_id": "r1",
            "replacement": deepcopy(response["records"][0]),
            "author": "human",
            "at": "2026-10-25",
            "reason": "checked source",
            "confirm": True,
        },
    )
    verify_result(updated)
    assert updated["history"][0]["parent_result_id"] == result["artifact_id"]
    assert updated["validation"]["record_states"]["r1"] == "human_confirmed"
    assert result["validation"]["record_states"]["r1"] != "human_confirmed"


@pytest.mark.parametrize("comparison", [False, True])
def test_claim_revisions_keep_source_validation_and_revoke_confirmation(
    papers, tmp_path, comparison
):
    task = validate_task(task_for(papers[:1]))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    claim = {
        "text": "The reported synthesis temperature is 180 C.",
        "nature": "reported",
        "citations": deepcopy(response["records"][0]["fields"]["method"]["citations"]),
    }
    response["claims"] = [claim]
    if comparison:
        response = {k: response[k] for k in ("claims", "issues")}
    result = make_result(
        task, package, {"provider": "mock"}, response, comparison=comparison
    )
    original = deepcopy(result)
    revision = {
        "claim_index": 0,
        "replacement": deepcopy(claim),
        "author": "human",
        "at": "2026-10-25",
        "reason": "Fixture review",
        "confirm": True,
    }
    reviewed = revise_result(result, revision)
    verify_result(reviewed)
    assert reviewed["validation"]["claim_states"]["0"] == "human_confirmed"
    assert reviewed["history"][-1]["before"] == claim
    assert reviewed["history"][-1]["parent_result_id"] == result["artifact_id"]
    assert result == original
    if not comparison:
        reviewed = revise_result(
            reviewed,
            {
                "record_id": "r1",
                "replacement": deepcopy(response["records"][0]),
                "author": "human",
                "at": "2026-10-25",
                "reason": "Fixture record review",
                "confirm": True,
            },
        )
        verify_result(reviewed)
        assert reviewed["validation"]["claim_states"]["0"] == "human_confirmed"
    revision["replacement"]["text"] = (
        "The source reports synthesis at 180 C; applicability beyond this setup is unverified."
    )
    revision["confirm"] = False
    amended = revise_result(reviewed, revision)
    verify_result(amended)
    assert amended["validation"]["claim_states"]["0"] == "review_required"
    if not comparison:
        assert amended["validation"]["record_states"]["r1"] == "human_confirmed"
    revision["replacement"]["citations"][0]["page"] = 999
    with pytest.raises(ProcessingError, match="invalid_citation"):
        revise_result(amended, revision)
    revision["claim_index"] = True
    with pytest.raises(ValueError):
        revise_result(amended, revision)


def test_assistant_revisions_revoke_confirmation_and_cannot_self_confirm(
    papers, tmp_path
):
    from aletheia_nexus.processing.results import seal_result

    task = validate_task(task_for(papers[:1]))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    response["claims"] = [
        {
            "text": "The reported synthesis temperature is 180 C.",
            "nature": "reported",
            "citations": deepcopy(
                response["records"][0]["fields"]["method"]["citations"]
            ),
        }
    ]
    result = make_result(task, package, {"provider": "mock"}, response)
    for target, identity, replacement in (
        ("record_id", "r1", response["records"][0]),
        ("claim_index", 0, response["claims"][0]),
    ):
        revision = {
            target: identity,
            "replacement": deepcopy(replacement),
            "author": "reviewer",
            "at": "2026-10-26",
            "reason": "Fixture review",
            "confirm": True,
        }
        result = revise_result(result, revision)
        revision.update(authority="assistant", author="assistant reviewer")
        with pytest.raises(ValueError, match="explicit human"):
            revise_result(result, revision)
        revision["confirm"] = False
        if target == "record_id":
            revision["replacement"]["fields"]["method"]["context"] = (
                "Assistant reviewed scope."
            )
        else:
            revision["replacement"]["text"] = (
                "Synthesis temperature was 180 C in this setup."
            )
        result = revise_result(result, revision)
        verify_result(result)
        states = result["validation"][
            "record_states" if target == "record_id" else "claim_states"
        ]
        assert states[str(identity)] == "review_required"
        assert result["history"][-1]["authority"] == "assistant"
        forged = deepcopy(result)
        forged["history"][-1]["confirm"] = True
        seal_result(forged)
        with pytest.raises(ValueError, match="explicit human"):
            verify_result(forged)


def test_issue_revision_cli_keeps_original_and_exports_corrected_diagnosis(
    papers, tmp_path
):
    task = validate_task(task_for(papers[:1]))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    response["issues"] = [
        {
            "kind": "source_ambiguous",
            "detail": "Incorrect diagnosis in fixture.",
            "source_id": "paper0",
            "page": 1,
        }
    ]
    result = make_result(task, package, {"provider": "mock"}, response)
    original = tmp_path / "original.result.json"
    original.write_text(json.dumps(result), encoding="utf-8")
    original_hash = sha256_file(original)
    revision = {
        "issue_index": 0,
        "replacement": {
            "kind": "strategy_problem",
            "detail": "The model misread the source; correction recorded.",
            "source_id": "paper0",
            "page": 1,
        },
        "authority": "assistant",
        "author": "assistant reviewer",
        "at": "2026-10-26",
        "reason": "Checked the original page; preserve the old diagnosis in history.",
        "confirm": False,
    }
    patch = tmp_path / "revision.json"
    patch.write_text(json.dumps(revision), encoding="utf-8")
    updated_path = tmp_path / "updated.result.json"
    assert (
        main(["revise", str(original), str(patch), "--output", str(updated_path)]) == 0
    )
    updated = json.loads(updated_path.read_text("utf-8"))
    verify_result(updated)
    assert sha256_file(original) == original_hash
    assert updated["history"][-1]["before"] == response["issues"][0]
    assert updated["history"][-1]["parent_result_id"] == result["artifact_id"]
    assert updated["validation"] == result["validation"]
    assert (
        main(["export", str(updated_path), "--output-dir", str(tmp_path / "export")])
        == 0
    )
    report = (tmp_path / "export/report.md").read_text("utf-8")
    assert "The model misread the source" in report
    assert "Incorrect diagnosis" not in report
    # A wrong auxiliary link is retained as unlocated, never confirmed or relinked.
    revision["replacement"]["page"] = 999
    unlocated = revise_result(updated, revision)
    verify_result(unlocated)
    assert unlocated["response"]["issues"][0]["page"] == 999
    assert unlocated["validation"]["unresolved_issue_locations"]["0"]["reason"] == (
        "page_out_of_range"
    )
    revision["replacement"]["page"] = 1
    revision.update(authority="human", confirm=True)
    with pytest.raises(ValueError, match="confirm=false"):
        revise_result(updated, revision)
    revision["confirm"] = False
    revision["claim_index"] = 0
    with pytest.raises(ValueError, match="exactly one"):
        revise_result(updated, revision)
