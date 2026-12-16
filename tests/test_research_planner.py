"""Planning requests, consent, billing and durable progress across retries."""

import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from an_testkit.research import app as app
from an_testkit.research import draft_for, envelope, setup_request

from aletheia_nexus.processing.contracts import TASK_SCHEMA
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.research_planner import bind_draft, draft_task


def test_planning_metadata_only_separate_account_and_no_code_execution(
    app, monkeypatch
):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key-never-persist")
    sent = []

    def handle(http_request):
        payload = json.loads(http_request.content)
        sent.append(payload)
        text = json.dumps(payload, ensure_ascii=False)
        assert "25 C" not in text and str(service.workspace) not in text
        assert "materials" not in text
        draft = draft_for(request)
        draft["objective"] += "; $(Remove-Item /)"
        return httpx.Response(200, json=envelope(draft))

    token = service.authorize("plan", request)
    result = draft_task(
        service, request, authorization=token, transport=httpx.MockTransport(handle)
    )
    assert len(sent) == 1
    assert result["task"]["documents"] == request["documents"]
    assert result["task"]["extraction_strategy"] == "source_first"
    assert result["task"]["budget"] == request["research_budget"]
    assert "至少2次模型调用" in result["plan"]
    manifest = json.loads(
        (Path(result["planning_directory"]) / "manifest.json").read_text()
    )
    assert manifest["status"] == "COMPLETED" and len(manifest["calls"]) == 1
    assert manifest["calls"][0]["phase"] == "task_planning"
    assert not (service.workspace / "research").exists()
    assert all(
        "test-key-never-persist" not in p.read_text(encoding="utf-8")
        for p in service.workspace.rglob("*.json")
    )


def test_planner_invalid_json_one_repair_and_scope_cannot_expand(app, monkeypatch):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    sent = []

    def handle(http_request):
        sent.append(json.loads(http_request.content))
        if len(sent) == 1:
            return httpx.Response(200, json=envelope({"not": "a task"}))
        return httpx.Response(200, json=envelope(draft_for(request)))

    result = draft_task(
        service,
        request,
        authorization=service.authorize("plan", request),
        transport=httpx.MockTransport(handle),
    )
    assert len(sent) == 2 and result["task"]["schema"] == TASK_SCHEMA
    changed = draft_for(request)
    changed["documents"].append({"id": "other"})
    with pytest.raises(ValueError):
        bind_draft(changed, request)


@pytest.mark.parametrize(
    "status,expected,attempts",
    [
        (401, "authentication_failed", 1),
        (403, "permission_denied", 1),
        (429, "rate_limited", 2),
        (500, "service_error", 2),
    ],
)
def test_planning_error_classes(app, monkeypatch, status, expected, attempts):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    calls = []

    def handle(http_request):
        calls.append(1)
        return httpx.Response(status, json={"error": "private request body"})

    with pytest.raises(ProcessingError, match=expected):
        draft_task(
            service,
            request,
            authorization=service.authorize("plan", request),
            transport=httpx.MockTransport(handle),
        )
    assert len(calls) == attempts


def test_missing_key_and_unapproved_planner_never_posts(app, monkeypatch):
    service, request = setup_request(app)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(ProcessingError, match="local_authorization_required"):
        draft_task(service, request, authorization="true")
    with pytest.raises(ProcessingError, match="missing_api_key"):
        draft_task(service, request, authorization=service.authorize("plan", request))


def test_planning_cost_cap_stops_before_http_and_records_failure(app, monkeypatch):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    request = deepcopy(request)
    request["planning_budget"]["max_cost"] = 0.001
    calls = []
    with pytest.raises(ProcessingError, match="cost_budget_exhausted"):
        draft_task(
            service,
            request,
            authorization=service.authorize("plan", request),
            transport=httpx.MockTransport(lambda r: calls.append(r)),
        )
    assert not calls
    manifests = list((service.workspace / "planning").glob("*/manifest.json"))
    assert len(manifests) == 1
    assert json.loads(manifests[0].read_text())["status"] == "FAILED"


@pytest.mark.parametrize(
    ("goal", "expected_lang", "label", "description"),
    [
        (
            "提取电催化CO2还原的法拉第效率与过电位",
            "zh",
            "法拉第效率",
            "目标产物的法拉第效率及测试电位条件",
        ),
        (
            "Extract Faradaic efficiency and overpotential for CO2 electroreduction",
            "en",
            "Faradaic efficiency",
            "Target product Faradaic efficiency and applied potential conditions",
        ),
    ],
)
def test_language_adaptive_planning_prompt_and_fields(
    app, monkeypatch, goal, expected_lang, label, description
):
    from aletheia_nexus.processing.contracts import digest
    from aletheia_nexus.research_planner import (
        build_planning_prompt,
        goal_language,
        planning_request,
    )

    service_app, pdf = app
    documents = service_app.prepare_documents([str(pdf)])["documents"]
    request = planning_request(service_app, goal, documents)
    assert goal_language(goal) == expected_lang
    expected_instructions = build_planning_prompt(goal)
    if expected_lang == "zh":
        assert "Chinese" in expected_instructions
    else:
        assert "English" in expected_instructions

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    sent_instructions = []

    def handle(http_request):
        payload = json.loads(http_request.content)
        sent_instructions.append(payload["instructions"])
        draft = draft_for(request)
        draft["fields"] = [
            {
                "id": "faradaic_efficiency",
                "label": label,
                "description": description,
                "type": "string_list",
                "unit": "%",
                "scope": "main_experiment",
            }
        ]
        return httpx.Response(200, json=envelope(draft))

    result = draft_task(
        service_app,
        request,
        authorization=service_app.authorize("plan", request),
        transport=httpx.MockTransport(handle),
    )
    assert sent_instructions == [expected_instructions]
    field = result["task"]["fields"][0]
    assert field["id"] == "faradaic_efficiency"
    assert field["label"] == label
    assert field["description"] == description
    manifest = json.loads(
        (Path(result["planning_directory"]) / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["prompt_sha256"] == digest(expected_instructions)


@pytest.mark.parametrize("missing_usage", [False, True])
def test_planning_initial_and_final_progress_snapshots_match_the_exact_run(
    app, monkeypatch, missing_usage
):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-planning-key")
    snapshots = []

    def progress(snapshot):
        durable = json.loads(
            Path(snapshot["manifest_file"]).read_text(encoding="utf-8")
        )
        assert snapshot["run_id"] == durable["run_id"]
        assert snapshot["calls"] == durable["calls"]
        assert snapshot["usage"] == durable["usage"]
        snapshots.append(snapshot)

    def request_handler(http_request):
        assert snapshots[0]["calls"] == []  # Published before the first HTTP.
        assert snapshots[-1]["calls"][0]["status"] == "started"
        data = envelope(draft_for(request))
        if missing_usage:
            data["usage"] = {}
        return httpx.Response(200, json=data)

    result = draft_task(
        service,
        request,
        authorization=service.authorize("plan", request),
        transport=httpx.MockTransport(request_handler),
        progress=progress,
    )
    assert snapshots[0]["status"] == "RUNNING" and snapshots[0]["calls"] == []
    assert snapshots[-1]["status"] == "COMPLETED"
    assert snapshots[-1]["task_file"] == result["task_file"]
    assert len({row["run_id"] for row in snapshots}) == 1
    assert snapshots[-1]["usage"]["estimated_cost"] == (None if missing_usage else 0.01)
    assert snapshots[-1]["usage"]["unknown_usage_calls"] == int(missing_usage)
    assert "test-planning-key" not in json.dumps(snapshots)


def test_planning_budget_failure_has_a_known_manifest_without_http(app, monkeypatch):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-planning-key")
    request["planning_budget"]["max_cost"] = 0.001
    snapshots = []
    with pytest.raises(ProcessingError, match="cost_budget_exhausted"):
        draft_task(
            service,
            request,
            authorization=service.authorize("plan", request),
            transport=httpx.MockTransport(lambda _: pytest.fail("No HTTP permitted")),
            progress=snapshots.append,
        )
    assert snapshots[0]["run_id"] == snapshots[-1]["run_id"]
    assert snapshots[-1]["status"] == "FAILED"
    assert snapshots[-1]["usage"]["http_attempts"] == 0
    assert snapshots[-1]["calls"] == []
    assert Path(snapshots[-1]["manifest_file"]).is_file()


def test_unknown_planning_billing_and_retry_are_observed_without_reissuing(
    app, monkeypatch
):
    service, request = setup_request(app)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-planning-key")
    snapshots, requests = [], []

    def timeout(http_request):
        requests.append(http_request)
        assert snapshots[-1]["status"] == "RUNNING"
        raise httpx.ReadTimeout("Synthetic timeout", request=http_request)

    with pytest.raises(ProcessingError, match="timeout"):
        draft_task(
            service,
            request,
            authorization=service.authorize("plan", request),
            transport=httpx.MockTransport(timeout),
            progress=snapshots.append,
        )
    assert len(requests) == request["planning_budget"]["max_calls"] == 2
    assert snapshots[-1]["status"] == "FAILED"
    assert snapshots[-1]["usage"]["estimated_cost"] is None
    assert snapshots[-1]["usage"]["unknown_usage_calls"] == 2
    assert snapshots[-1]["usage"]["reserved_cost"] > 0
    assert snapshots[0]["calls"] == []  # Later checkpoints cannot mutate old snapshots.
