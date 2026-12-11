"""Shared research application, planner, acquisition, and revision helpers."""

from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

from aletheia_nexus.acquire.access import service
from aletheia_nexus.acquire.discovery.models import DiscoveryResult, FullTextCandidate
from aletheia_nexus.acquire.fulltext.models import AcquisitionResult, AcquisitionStatus
from aletheia_nexus.acquire.fulltext.orchestration.models import (
    FullTextAcquisitionStatus,
    MultiRouteAcquisitionResult,
)
from aletheia_nexus.processing.contracts import TASK_SCHEMA, validate_task
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.materials import build_package
from aletheia_nexus.processing.results import make_result
from aletheia_nexus.research_app import ResearchApplication
from aletheia_nexus.research_planner import planning_request
from an_testkit.pdf import FIXTURE_SCRIPT, write_pdf

FIXTURE = runpy.run_path(str(FIXTURE_SCRIPT))


@pytest.fixture
def app(tmp_path):
    papers = tmp_path / "论文"
    papers.mkdir()
    pdf = papers / "方法.PDF"
    write_pdf(
        pdf,
        [
            [
                (50, 730, 15, "Self-authored method"),
                (50, 650, 12, "A sample was measured at 25 C for 2 h."),
            ]
        ],
        title="Self-authored method",
    )
    service_app = ResearchApplication([papers], tmp_path / "results", remote=True)
    yield service_app, pdf
    service_app.close()


def task_for(documents, *, mode="local"):
    return {
        "schema": TASK_SCHEMA,
        "id": "test",
        "type": "extract",
        "objective": "用中文整理方法",
        "documents": documents,
        "fields": [
            {
                "id": "method",
                "label": "方法",
                "type": "string",
                "description": "对象、方法与适用条件",
            }
        ],
        "mode": mode,
        "allow_remote": mode != "local",
        "model": {
            "name": "deepseek-flash",
            "input_cost_per_million": 2,
            "output_cost_per_million": 8,
        },
        "budget": {
            "max_calls": 1,
            "max_cost": 1,
            "max_output_tokens": 1000,
            "max_repair_rounds": 0,
            "max_supplement_rounds": 0,
        },
    }


def draft_for(request):
    return {
        "schema": TASK_SCHEMA,
        "id": "intent",
        "type": "extract",
        "objective": request["goal"],
        "documents": [{"id": d["id"]} for d in request["documents"]],
        "fields": [
            {
                "id": "method",
                "label": "方法",
                "description": "主实验和对照分别整理",
                "type": "string_list",
                "unit": None,
                "scope": "本论文的主实验和对照",
            }
        ],
        "rules": ["不补写缺失条件"],
        "include_steps": False,
        "include_claims": True,
        "synthesize": False,
        "export_formats": ["markdown", "csv", "jsonl"],
    }


def setup_request(app_tuple):
    service_app, pdf = app_tuple
    documents = service_app.prepare_documents([str(pdf)])["documents"]
    return service_app, planning_request(
        service_app, "提取主实验和对照的方法，生成中文表格", documents
    )


def envelope(draft):
    return {
        "status": "completed",
        "usage": {"input_tokens": 1000, "output_tokens": 1000},
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(draft, ensure_ascii=False),
                    }
                ],
            }
        ],
    }


@pytest.fixture
def public_network(tmp_path, monkeypatch):
    calls = []
    state = {"second_available": False}

    def public(doi, *, output_dir, **kwargs):
        calls.append(doi)
        assert kwargs["max_route_attempts"] == kwargs["max_file_attempts"] == 4
        candidate = FullTextCandidate(
            doi=doi, url="https://example.org/article.pdf", provenance=()
        )
        discovery = DiscoveryResult(doi=doi, candidates=(candidate,), providers=())
        if doi.endswith("second") and not state["second_available"]:
            return MultiRouteAcquisitionResult(
                doi=doi, status=FullTextAcquisitionStatus.EXHAUSTED, discovery=discovery
            )
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        pdf = output_dir / (doi.rsplit("/", 1)[1] + ".pdf")
        FIXTURE["_write_pdf"](
            pdf,
            [
                [
                    (50, 730, 14, "Self-authored public acquisition test"),
                    (50, 680, 12, doi),
                ]
            ],
            title="Self-authored public acquisition test",
        )
        FIXTURE["_sidecar"](pdf, doi)
        verified = AcquisitionResult(
            candidate=candidate, status=AcquisitionStatus.VERIFIED, file_path=pdf
        )
        return MultiRouteAcquisitionResult(
            doi=doi,
            status=FullTextAcquisitionStatus.VERIFIED,
            discovery=discovery,
            verified_result=verified,
        )

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "public acquisition must not escalate to browser/official credentials"
        )

    monkeypatch.setattr(service, "acquire_full_text", public)
    monkeypatch.setattr(service, "applicable_browser_providers", forbidden)
    monkeypatch.setattr(service.ElsevierAccessConfig, "from_env", forbidden)
    yield calls, state


def make_app(tmp_path, **kwargs):
    papers = tmp_path / "papers"
    papers.mkdir(exist_ok=True)
    return ResearchApplication([papers], tmp_path / "results", **kwargs)


def save_fixture_result(service_app, pdf):
    documents = service_app.prepare_documents([str(pdf)])["documents"]
    task = validate_task(task_for(documents))
    package, _ = build_package(
        task, [service_app.check_document(documents[0], "parsed")]
    )
    document = package["documents"][0]
    block = next(b for b in document["blocks"] if "25 C" in b["text"])
    citations = [
        {
            "source_id": document["id"],
            "page": block["page"],
            "block_id": block["id"],
            "quote": block["text"],
        }
    ]
    field = {
        "value": "25 C测量",
        "raw_value": block["text"],
        "unit": None,
        "status": "reported",
        "nature": "reported",
        "context": "自编夹具",
        "step_ids": [],
        "citations": citations,
    }
    response = {
        "records": [
            {
                "id": "r1",
                "subject": "sample",
                "stage": "measurement",
                "fields": {"method": field},
                "steps": [],
            }
        ],
        "claims": [{"text": "25 C测量", "nature": "reported", "citations": citations}],
        "issues": [
            {
                "kind": "material_insufficient",
                "detail": "仅提供一页夹具",
                "source_id": document["id"],
                "page": 1,
            }
        ],
        "requests": [],
    }
    result = make_result(task, package, {"provider": "local-test-fixture"}, response)
    path = service_app.workspace / "parent.result.json"
    write_json(path, result)
    return path, result


def planning_history(workspace, name, status, task=None):
    directory = workspace / "planning" / name
    write_json(directory / "request.json", {"goal": "整理文献", "metadata": []})
    if task is not None:
        write_json(directory / "task.json", task)
    write_json(
        directory / "manifest.json",
        {
            "schema": "aletheia-nexus/research-run/v1",
            "phase": "task_planning",
            "run_id": name,
            "status": status,
            "request_fingerprint": name,
            "run_directory": "ignored-untrusted-locator",
            "items": [],
            "outputs": [],
            "usage": {"http_attempts": 1, "estimated_cost": 0.01},
            "error": "invalid_planning_output" if status == "FAILED" else None,
        },
    )
    return directory
