"""Shared processing fixtures, task builders, and mock providers for tests."""

from __future__ import annotations

from copy import deepcopy

import pytest

from aletheia_nexus.content import parse_document
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.processing import source_first
from aletheia_nexus.processing.contracts import TASK_SCHEMA, response_schema
from aletheia_nexus.processing.review import (
    review_schema,
    review_targets,
    revision_schema,
)
from an_testkit.pdf import write_pdf


@pytest.fixture
def papers(tmp_path):
    paths = []
    for number in range(2):
        original = tmp_path / f"original{number}.pdf"
        write_pdf(
            original,
            [
                [
                    (50, 730, 15, f"Self-authored experiment {number}"),
                    (50, 680, 12, "Methods"),
                    (
                        50,
                        650,
                        12,
                        "The precursor ratio was 1:2. Synthesis lasted 6 h at 180 C.",
                    ),
                    (
                        50,
                        610,
                        12,
                        "The proposed mechanism is uncertain. A control experiment is needed.",
                    ),
                ],
                [
                    (50, 730, 15, "Testing and limitations"),
                    (
                        50,
                        670,
                        12,
                        "Testing was performed at 25 C under nitrogen for 2 h.",
                    ),
                    (
                        50,
                        630,
                        12,
                        "Yield was not measured. No heating rate was reported.",
                    ),
                ],
            ],
            title=f"Self-authored experiment {number}",
        )
        pdf = register_local_pdf(
            original, output_dir=tmp_path / "library", title=f"Example {number}"
        )
        parse_document(pdf)
        paths.append(pdf)
    return paths


def task_for(papers, kind="extract", mode="parsed"):
    return {
        "schema": TASK_SCHEMA,
        "id": "test",
        "type": kind,
        "objective": "Use only supplied material; organize method, evidence and conditions.",
        "documents": [
            {"id": f"paper{i}", "artifact": str(p.with_suffix(".parsed.json"))}
            for i, p in enumerate(papers)
        ],
        "fields": [
            {
                "id": "method",
                "type": "string",
                "description": "Exact method and conditions",
            }
        ],
        "mode": mode,
        "allow_remote": True,
        "synthesize": kind == "compare",
        "budget": {"max_supplement_rounds": 1, "max_calls": 10},
    }


def response_for(request):
    document = request["material"]["documents"][0]
    block = next(b for b in document["blocks"] if "Synthesis lasted" in b["text"])
    citation = {
        "source_id": document["id"],
        "block_id": block["id"],
        "page": block["page"],
        "quote": block["text"],
    }
    fields = {
        f["id"]: {
            "value": block["text"],
            "raw_value": block["text"],
            "unit": None,
            "status": "reported",
            "nature": "reported",
            "context": "Synthesis",
            "step_ids": ["s1"],
            "citations": [citation],
        }
        for f in request["fields"]
    }
    return {
        "records": [
            {
                "id": "r1",
                "subject": "sample",
                "stage": "synthesis",
                "fields": fields,
                "steps": [
                    {
                        "id": "s1",
                        "order": 1,
                        "description": block["text"],
                        "nature": "reported",
                        "citations": [citation],
                    }
                ],
            }
        ],
        "claims": [],
        "issues": [],
        "requests": [],
    }


class MockProvider:
    def __init__(self, function=response_for, version="1"):
        self.function = function
        self.requests = []
        self.version = version

    @property
    def identity(self):
        return {"provider": "mock", "version": self.version}

    def generate(self, request, schema, images, budget, max_output_tokens):
        self.requests.append(deepcopy(request))
        row = budget.reserve(None)
        row.update(status="completed", usage={"input_tokens": 10, "output_tokens": 10})
        return self.function(request)


def review_for(request):
    return {
        "checks": [
            {
                "target_id": target["target_id"],
                "verdict": "supported",
                "detail": "Checked supplied evidence; this is model advice only.",
                "citations": [],
            }
            for target in request["targets"]
        ],
        "issues": [],
        "requests": [],
    }


def inventory_for(request):
    document = request["material"]["documents"][0]
    block = next(b for b in document["blocks"] if "Synthesis lasted" in b["text"])
    return {
        "items": [
            {
                "observation": block["text"],
                "subject_stage": "sample synthesis",
                "evidence_type": "experimental",
                "page": block["page"],
                "quote": block["text"],
                "field_ids": [f["id"] for f in request["fields"]],
                "source_id": document["id"],
            }
        ]
    }


def source_task(papers):
    task = task_for(papers[:1])
    task["extraction_strategy"] = "source_first"
    task["budget"].update(max_repair_rounds=0, max_supplement_rounds=0)
    return task


def generate(request):
    if request["phase"] == source_first.INVENTORY_PHASE:
        return inventory_for(request)
    return response_for(request)


def revision_example():
    task = {
        "fields": [
            {"id": "method", "type": "string"},
            {"id": "duration", "type": "number"},
        ]
    }
    field = {
        "value": "Keep the full method, control and limitations.",
        "raw_value": None,
        "unit": None,
        "status": "reported",
        "nature": "reported",
        "context": "Preserve original sample/condition association.",
        "citations": [],
        "step_ids": ["s1"],
    }
    candidate = {
        "records": [
            {
                "id": "r1",
                "subject": "sample",
                "stage": "synthesis",
                "fields": {
                    "method": field,
                    "duration": {
                        **deepcopy(field),
                        "value": 6,
                        "raw_value": "6 h",
                        "unit": "h",
                    },
                },
                "steps": [
                    {
                        "id": "s1",
                        "order": 1,
                        "description": "Synthesize",
                        "nature": "reported",
                        "citations": [],
                    }
                ],
            }
        ],
        "claims": [
            {"text": text, "nature": "reported", "citations": []}
            for text in ("wrong", "keep", "correct last")
        ],
        "issues": [],
        "requests": [],
    }
    review = {
        "checks": [
            {
                "target_id": t["target_id"],
                "verdict": "supported",
                "detail": "Source checked",
                "citations": [],
            }
            for t in review_targets(candidate)
        ],
        "issues": [],
        "requests": [],
    }
    return task, candidate, review


def metadata_example(kind):
    task, candidate, review = revision_example()
    if kind == "review":
        targets = review_targets(candidate)
        noisy = deepcopy(review)
        for check, target in zip(noisy["checks"], targets):
            check.update(target)
        return {"targets": targets}, review_schema(), noisy, review
    if kind == "steps":
        for check in review["checks"]:
            if check["target_id"] == "record:0/steps":
                check["verdict"] = "revise"
        expected = {
            "replacements": {
                "record:0/steps": {
                    "steps": candidate["records"][0]["steps"],
                    "field_step_ids": {
                        fid: field["step_ids"]
                        for fid, field in candidate["records"][0]["fields"].items()
                    },
                }
            },
            "issues": [],
            "requests": [],
        }
        noisy = deepcopy(expected)
        noisy["replacements"]["record:0/steps"]["steps"][0]["citations_note"] = (
            "not_a_field"
        )
        return {}, revision_schema(task, candidate, review), noisy, expected
    noisy = deepcopy(candidate)
    noisy["claims"][0]["step_ids"] = []
    return {}, response_schema(task), noisy, candidate
