"""v0.7 corpus qualification, frozen metrics and release checks."""

import json
import os
import sys
from pathlib import Path

import pytest

from benchmarks import evaluate_v07_parser as evaluator
from benchmarks import qualify_v07_private_corpus as qualifier
from benchmarks import verify_v07_rc as verifier
from benchmarks import verify_v072_t0 as evaluation


@pytest.mark.parametrize("case", ["empty", "missing-sidecar", "changed-hash"])
def test_incomplete_corpus_cannot_pass_qualification(tmp_path, case):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    args = [
        str(inputs),
        str(tmp_path / "parsed"),
        "--report",
        str(tmp_path / "report.json"),
    ]
    if case == "missing-sidecar":
        (inputs / "article.pdf").write_bytes(b"%PDF-placeholder")
    elif case == "changed-hash":
        fixture = (
            Path(__file__).resolve().parents[2]
            / "benchmarks/v07_fixtures/native_article.pdf"
        )
        cohort = tmp_path / "cohort.json"
        cohort.write_text(
            json.dumps(
                {
                    "records": [
                        {
                            "pdf": str(fixture),
                            "sidecar": str(fixture.with_suffix(".acquisition.json")),
                            "pdf_sha256": "0" * 64,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        args += ["--cohort", str(cohort)]
    assert qualifier.main(args) == 1
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["passed"] is False
    assert len(report["records"]) == report["input_count"]
    if case != "empty":
        assert report["status_counts"] == {"RUNNER_ERROR": 1}


def _report(*, deletions=0, insertions=0, substitutions=0):
    return {
        "metrics": {
            "doi_hash_gate": {"correct": 1, "total": 1},
            "anchored_block_coverage": {"correct": 1, "total": 1},
            "character_accuracy": {
                "expected_characters": 10,
                "actual_characters": 10,
                "deletions": deletions,
                "insertions": insertions,
                "substitutions": substitutions,
                "information_loss_rate": 0.0,
                "character_error_rate": 0.0,
            },
            "duplicate_text_rate": {
                "duplicate_characters": 1,
                "parsed_characters": 100,
                "ratio": 0.01,
            },
            "table_figure_link_omissions": 0,
            "table_figure_false_associations": 0,
        },
        "records": [{"status_correct": True, "warnings_correct": True}],
    }


def test_evaluator_accepts_non_count_diagnostic_metrics(monkeypatch, capsys):
    monkeypatch.setattr(evaluator, "evaluate_manifest", lambda path: _report())

    assert evaluator.main([]) == 0
    assert '"character_accuracy"' in capsys.readouterr().out


def test_evaluator_rejects_character_errors_when_gold_text_exists(monkeypatch, capsys):
    monkeypatch.setattr(
        evaluator,
        "evaluate_manifest",
        lambda path: _report(deletions=1),
    )

    assert evaluator.main([]) == 1
    capsys.readouterr()


@pytest.mark.parametrize(
    "text,value,present",
    [
        ("188.4", 88.4, False),
        ("-1.4", 1.4, False),
        ("1.4e-3", 1.4, False),
        ("1.4e-3", 0.0014, True),
        ("80.90%", 80.9, True),
        ("80–85%", 85, True),
        ("− 1.4 V", -1.4, True),
    ],
)
def test_numeric_presence_is_signed_numeric_equality(text, value, present):
    assert evaluation.numeric_presence(text, value) is present


def test_release_checks_import_current_checkout_over_another_install(tmp_path):
    shadow = tmp_path / "aletheia_nexus"
    shadow.mkdir()
    (shadow / "__init__.py").write_text(
        "raise RuntimeError('wrong checkout')", encoding="utf-8"
    )
    environment = {**os.environ, "PYTHONPATH": str(tmp_path)}
    code = (
        "from pathlib import Path; import aletheia_nexus; "
        "assert Path(aletheia_nexus.__file__).resolve() == "
        f"Path({str(verifier.ROOT / 'src/aletheia_nexus/__init__.py')!r}).resolve()"
    )
    result = verifier._run(
        "source-import", [sys.executable, "-c", code], env=environment
    )
    assert result["passed"]
    assert environment["PYTHONPATH"] == str(tmp_path)


def test_requested_browser_failure_fails_release_report(monkeypatch, tmp_path):
    def run(name, command, *, env=None):
        if name == "real-browser-smoke":
            assert env["AN_RUN_BROWSER_SMOKE"] == "1"
            assert "tests/acquire/access/test_cnki_browser_integration.py" in command
        return {"name": name, "passed": name != "real-browser-smoke"}

    monkeypatch.setattr(verifier, "_run", run)
    report = tmp_path / "report.json"
    assert verifier.main(["--browser-smoke", "--report", str(report)]) == 1
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert not payload["passed"]
    assert payload["checks"][-1]["name"] == "real-browser-smoke"


def test_visible_default_browser_is_an_explicit_release_check(monkeypatch):
    captured = []

    def run(name, command, *, env=None):
        if name == "normal-browser-smoke":
            assert env["AN_RUN_VISIBLE_BROWSER_SMOKE"] == "1"
            assert "tests/acquire/access/test_normal_browser_integration.py" in command
            captured.append(name)
        return {"name": name, "passed": True}

    monkeypatch.setattr(verifier, "_run", run)
    assert verifier.main(["--visible-browser-smoke"]) == 0
    assert captured == ["normal-browser-smoke"]
