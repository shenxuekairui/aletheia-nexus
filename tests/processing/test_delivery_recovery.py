"""Self-authored fixtures for metadata-only delivery recovery, not science scores."""

import csv
import io
import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from an_testkit.processing import MockProvider, response_for, task_for
from an_testkit.processing import papers as papers

from aletheia_nexus.processing.contracts import response_schema, validate_task
from aletheia_nexus.processing.engine import run_task
from aletheia_nexus.processing.materials import build_package, load_source
from aletheia_nexus.processing.provider import (
    CallBudget,
    DeepSeekProvider,
    ProcessingError,
    ProjectedResponse,
    decode_response,
    project_response,
    raw_response_value,
)
from aletheia_nexus.processing.results import (
    check_response,
    make_result,
    revise_result,
    verify_result,
)
from aletheia_nexus.processing.review import (
    apply_revision,
    review_targets,
    revision_schema,
)


def material(papers, tmp_path):
    task = validate_task(task_for(papers[:1]))
    source = load_source(task["documents"][0], tmp_path, task["mode"])
    package, _ = build_package(task, [source])
    response = response_for({"material": package, "fields": task["fields"]})
    return task, package, response


def test_missing_field_step_links_native_transport_keeps_raw_and_replays(
    papers, tmp_path, monkeypatch
):
    task, package, raw = material(papers, tmp_path)
    del raw["records"][0]["fields"]["method"]["step_ids"]
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-key")

    def handler(request):
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": json.dumps(raw)}],
                    }
                ],
            },
        )

    adapter = DeepSeekProvider(
        {"name": "deepseek-flash"},
        enabled=True,
        transport=httpx.MockTransport(handler),
    )
    schema = response_schema(task)
    budget = CallBudget(1)
    projected = adapter.generate(
        {"phase": "document_extraction"}, schema, [], budget, 1000
    )
    assert isinstance(projected, ProjectedResponse)
    assert raw_response_value(projected) == raw
    expected = deepcopy(raw)
    expected["records"][0]["fields"]["method"]["step_ids"] = []
    assert projected == expected
    assert projected.metadata["changes"] == [
        {
            "operation": "add",
            "path": ["records", 0, "fields", "method", "step_ids"],
            "value": [],
            "reason": "unprovided_field_step_links",
        }
    ]
    replayed = decode_response(projected.metadata["raw_text"], schema)
    assert replayed == projected and replayed.metadata == projected.metadata
    assert len(budget.calls) == 1
    check_response(projected, task, package)


@pytest.mark.parametrize(
    "fault", ["record_steps", "explicit_null", "scientific_value", "unknown_step"]
)
def test_metadata_recovery_does_not_invent_steps_values_or_fix_bad_links(
    papers, tmp_path, fault
):
    task, package, raw = material(papers, tmp_path)
    if fault == "record_steps":
        del raw["records"][0]["steps"]
    elif fault == "explicit_null":
        raw["records"][0]["fields"]["method"]["step_ids"] = None
    elif fault == "scientific_value":
        del raw["records"][0]["fields"]["method"]["value"]
    else:
        raw["records"][0]["fields"]["method"]["step_ids"] = ["not_a_supplied_step"]
        with pytest.raises(ProcessingError, match="invalid_step_reference"):
            check_response(project_response(raw, response_schema(task)), task, package)
        return
    with pytest.raises(ValueError):
        project_response(raw, response_schema(task))


def test_unlocated_issue_and_unlinked_field_survive_cache_revision_and_exports(
    papers, tmp_path
):
    task = task_for(papers[:1])
    issue = {
        "kind": "source_ambiguous",
        "detail": "Synthetic diagnosis remains unverified.",
        "source_id": "paper0",
        "page": 999,
    }

    def generate(request):
        response = response_for(request)
        del response["records"][0]["fields"]["method"]["step_ids"]
        response["issues"] = [deepcopy(issue)]
        return response

    mock = MockProvider(generate)
    output = tmp_path / "out"
    kwargs = dict(
        base_dir=tmp_path, output_dir=output, allow_remote=True, provider=mock
    )
    first = run_task(task, **kwargs)
    item = first["items"][0]
    assert item["status"] == "PARTIAL" and len(mock.requests) == 1
    run = Path(first["run_directory"])
    result = json.loads((run / item["result"]).read_text("utf-8"))
    verify_result(result)
    assert result["response"]["issues"] == [issue]
    assert result["response"]["records"][0]["fields"]["method"]["step_ids"] == []
    assert (
        result["validation"]["unresolved_issue_locations"]["0"]["reason"]
        == "page_out_of_range"
    )
    assert result["validation"]["record_states"]["r1"] == "review_required"
    metadata = json.loads(
        (run / item["response_metadata"][0]["file"]).read_text("utf-8")
    )
    assert (
        "step_ids"
        not in json.loads(metadata["raw_text"])["records"][0]["fields"]["method"]
    )
    cached = run_task(task, **kwargs)
    assert cached["items"][0]["reused"] and len(mock.requests) == 1
    assert (
        Path(cached["run_directory"]) / item["response_metadata"][0]["file"]
    ).read_bytes() == (run / item["response_metadata"][0]["file"]).read_bytes()
    report = (run / "report.md").read_text("utf-8")
    assert "提示位置未定位" in report and "#page=999" not in report
    exported = json.loads((run / "records.jsonl").read_text("utf-8").splitlines()[0])
    assert exported["unresolved_issues"][0]["issue"] == issue
    _assert_table_csv_excludes_unlocated_page(
        (run / "table.csv").read_text("utf-8"),
        invalid_page=999,
        issue_detail=issue["detail"],
    )
    corrected = revise_result(
        result,
        {
            "issue_index": 0,
            "replacement": {**issue, "page": 1},
            "authority": "assistant",
            "author": "Synthetic reviewer",
            "at": "2026-10-30",
            "reason": "Corrected only the fixture location",
            "confirm": False,
        },
    )
    verify_result(corrected)
    assert "unresolved_issue_locations" not in corrected["validation"]
    assert corrected["history"][-1]["before"] == issue
    assert result["response"]["issues"] == [issue]


def test_targeted_field_revision_defaults_only_missing_association_metadata(
    papers, tmp_path
):
    task, package, candidate = material(papers, tmp_path)
    tid = "record:0/field:method"
    review = {
        "checks": [
            {
                "target_id": tid,
                "verdict": "revise",
                "detail": "Synthetic metadata revision",
                "citations": [],
            }
        ],
        "issues": [],
        "requests": [],
    }
    field = deepcopy(candidate["records"][0]["fields"]["method"])
    del field["step_ids"]
    raw = {"replacements": {tid: field}, "issues": [], "requests": []}
    projected = project_response(
        raw, revision_schema(task, candidate, review), review_targets(candidate)
    )
    assert projected.metadata["changes"][0]["path"] == ["replacements", tid, "step_ids"]
    assert raw_response_value(projected) == raw
    revised = apply_revision(candidate, projected, task, review)
    assert revised["records"][0]["fields"]["method"]["step_ids"] == []
    assert revised["records"][0]["steps"] == candidate["records"][0]["steps"]
    check_response(revised, task, package)


def test_unknown_issue_source_keeps_original_but_citations_and_requests_still_fail(
    papers, tmp_path
):
    task, package, response = material(papers, tmp_path)
    issue = {
        "kind": "conflict",
        "detail": "Synthetic unresolved warning",
        "source_id": "unknown-paper",
        "page": 1,
    }
    response["issues"] = [issue]
    result = make_result(task, package, {"provider": "mock"}, response)
    verify_result(result)
    assert result["response"]["issues"] == [issue]
    assert (
        result["validation"]["unresolved_issue_locations"]["0"]["reason"]
        == "unknown_source"
    )
    assert result["validation"]["record_states"]["r1"] == "conflict"
    bad = deepcopy(response)
    bad["records"][0]["fields"]["method"]["citations"][0]["source_id"] = "unknown-paper"
    with pytest.raises(ProcessingError, match="invalid_citation"):
        check_response(bad, task, package)
    bad = deepcopy(response)
    bad["requests"] = [
        {"source_id": "paper0", "pages": [999], "reason": "Do not read beyond source"}
    ]
    with pytest.raises(ProcessingError, match="invalid_supplement_request"):
        check_response(bad, task, package)


def _assert_citation_excludes_page(
    citation: dict[str, object], invalid_page: int
) -> None:
    page_marker = str(invalid_page)
    page = citation.get("page")
    if page is not None:
        assert page != invalid_page
        assert str(page).strip() != page_marker
    pages = citation.get("pages")
    if isinstance(pages, list):
        assert invalid_page not in pages
        assert page_marker not in {str(item).strip() for item in pages}
    for key in ("url", "href", "locator", "link", "source_url"):
        val = citation.get(key)
        if isinstance(val, str):
            assert f"#page={invalid_page}" not in val


def _assert_table_csv_excludes_unlocated_page(
    csv_text: str, *, invalid_page: int, issue_detail: str
) -> None:
    """Verify invalid unlocated pages do not leak into table.csv citations or fields."""
    rows = list(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))
    assert rows
    page_anchor = f"#page={invalid_page}"
    for row in rows:
        sources = json.loads(row["sources"])
        for citation in sources:
            _assert_citation_excludes_page(citation, invalid_page)
        steps = json.loads(row["steps"])
        for step in steps:
            for citation in step.get("citations", []):
                _assert_citation_excludes_page(citation, invalid_page)
        for value in row.values():
            text = value or ""
            assert issue_detail not in text
            assert page_anchor not in text


def test_table_csv_citation_check_ignores_sha256_999_and_rejects_invalid_page_citation():
    def render_csv(
        *,
        result_id: str,
        sources: list[dict[str, object]],
        steps: list[dict[str, object]],
        field_value: str = "0.999 mA",
    ) -> str:
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=["record_id", "method.value", "result_id", "sources", "steps"],
        )
        writer.writeheader()
        writer.writerow(
            {
                "record_id": "r1",
                "method.value": field_value,
                "result_id": result_id,
                "sources": json.dumps(sources, ensure_ascii=False),
                "steps": json.dumps(steps, ensure_ascii=False),
            }
        )
        return "\ufeff" + buf.getvalue()

    sha_with_999 = "90489343de9997b191fc1e11358faa7403a60795dc75f27315c78e1f1b3f35"
    valid_csv = render_csv(
        result_id=sha_with_999,
        field_value="0.999 mA",
        sources=[
            {
                "source_id": "paper0",
                "page": 1,
                "quote": "Current measured at 0.999 mA and 999 K",
            }
        ],
        steps=[
            {
                "step_id": "s1",
                "citations": [
                    {
                        "source_id": "paper0",
                        "page": 1,
                        "quote": "Recorded 999 cycles",
                    }
                ],
            }
        ],
    )
    _assert_table_csv_excludes_unlocated_page(
        valid_csv,
        invalid_page=999,
        issue_detail="Synthetic diagnosis remains unverified.",
    )

    bad_sources_csv = render_csv(
        result_id=sha_with_999,
        sources=[{"source_id": "paper0", "page": 999, "quote": "Invalid citation"}],
        steps=[],
    )
    with pytest.raises(AssertionError):
        _assert_table_csv_excludes_unlocated_page(
            bad_sources_csv,
            invalid_page=999,
            issue_detail="Synthetic diagnosis remains unverified.",
        )

    bad_sources_str_csv = render_csv(
        result_id=sha_with_999,
        sources=[{"source_id": "paper0", "page": "999", "quote": "Invalid citation"}],
        steps=[],
    )
    with pytest.raises(AssertionError):
        _assert_table_csv_excludes_unlocated_page(
            bad_sources_str_csv,
            invalid_page=999,
            issue_detail="Synthetic diagnosis remains unverified.",
        )

    bad_steps_csv = render_csv(
        result_id=sha_with_999,
        sources=[],
        steps=[
            {
                "step_id": "s1",
                "citations": [
                    {"source_id": "paper0", "page": 999, "quote": "Invalid step cite"}
                ],
            }
        ],
    )
    with pytest.raises(AssertionError):
        _assert_table_csv_excludes_unlocated_page(
            bad_steps_csv,
            invalid_page=999,
            issue_detail="Synthetic diagnosis remains unverified.",
        )

    bad_anchor_csv = render_csv(
        result_id=sha_with_999,
        sources=[
            {
                "source_id": "paper0",
                "page": 1,
                "url": "paper0.pdf#page=999",
                "quote": "Valid quote",
            }
        ],
        steps=[],
    )
    with pytest.raises(AssertionError):
        _assert_table_csv_excludes_unlocated_page(
            bad_anchor_csv,
            invalid_page=999,
            issue_detail="Synthetic diagnosis remains unverified.",
        )

    leaked_detail_csv = render_csv(
        result_id=sha_with_999,
        sources=[],
        steps=[],
        field_value="Synthetic diagnosis remains unverified.",
    )
    with pytest.raises(AssertionError):
        _assert_table_csv_excludes_unlocated_page(
            leaked_detail_csv,
            invalid_page=999,
            issue_detail="Synthetic diagnosis remains unverified.",
        )
