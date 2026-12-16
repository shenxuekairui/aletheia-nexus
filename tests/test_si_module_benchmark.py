import hashlib
import json
from pathlib import Path

import pytest

from benchmarks.freeze_si_modules_benchmark import ReferenceLinks
from benchmarks.si_benchmark_metrics import (
    eligibility,
    match_references,
    matches,
    score_discovery,
    summarize,
)


def reference(identifier, url, md5=None, role="SUPPLEMENT"):
    return {"id": identifier, "urls": [url], "md5": md5, "role": role}


def test_duplicate_aliases_cannot_inflate_known_reference_recall():
    refs = [reference("a", "https://journal.test/s1.pdf")]
    candidates = [{"url": "https://journal.test/s1.pdf", "role": "SUPPLEMENT"}] * 3
    result = match_references(refs, candidates)
    assert result["matched_reference_ids"] == ["a"]
    assert len(result["extra_candidate_indices"]) == 2


def test_maximum_matching_handles_ambiguous_url_and_checksum_routes():
    refs = [
        reference("a", "https://journal.test/a", "a" * 32),
        reference("b", "https://journal.test/b", "b" * 32),
    ]
    candidates = [
        {
            "url": "https://journal.test/a",
            "role": "SUPPLEMENT",
            "expected_md5": "b" * 32,
        },
        {
            "url": "https://journal.test/alias",
            "role": "SUPPLEMENT",
            "expected_md5": "a" * 32,
        },
    ]
    assert match_references(refs, candidates)["missing_reference_ids"] == []


def test_matching_retains_role_boundaries_and_file_query_values():
    ref = reference("a", "https://journal.test/file?id=one&type=supplementary")
    assert not matches(ref, {"role": "PEER_REVIEW", "url": ref["urls"][0]})
    assert not matches(
        ref,
        {
            "role": "SUPPLEMENT",
            "url": "https://journal.test/file?id=two&type=supplementary",
        },
    )


def test_redacted_runtime_urls_can_be_rescored_using_original_url_hash():
    ref = reference("a", "https://journal.test/file?id=one")
    candidate = {
        "role": "SUPPLEMENT",
        "url": "https://journal.test/file?id=[redacted]",
        "url_sha256": hashlib.sha256(ref["urls"][0].encode()).hexdigest(),
    }
    assert matches(ref, candidate)


def test_public_query_slash_encoding_is_equivalent_even_after_runtime_redaction():
    ref = reference(
        "a", "https://journal.test/file?type=supplementary&id=10.1000%2Ftest.s001"
    )
    candidate = {
        "role": "SUPPLEMENT",
        "url_sha256": hashlib.sha256(
            b"https://journal.test/file?type=supplementary&id=10.1000/test.s001"
        ).hexdigest(),
    }
    assert matches(ref, candidate)
    candidate["url_sha256"] = hashlib.sha256(
        b"https://journal.test/file?type=supplementary&id=10.1000/other.s001"
    ).hexdigest()
    assert not matches(ref, candidate)


def test_unknown_live_extras_are_not_declared_false_positives():
    case = {
        "reference": {
            "files": [reference("a", "https://journal.test/a")],
            "scope": "OFFICIAL_PAGE",
            "status": "KNOWN_POSITIVE",
        }
    }
    score = score_discovery(
        case, [{"role": "SUPPLEMENT", "url": "https://journal.test/extra"}]
    )
    assert score["precision"] is None and score["false_positives"] is None
    assert score["extra_unadjudicated"] == 1 and score["known_reference_recall"] == 0


def test_unrun_cases_remain_in_overall_workflow_denominator():
    result = summarize(
        [{"mode": "workflow", "status": "COMPLETED", "active_seconds": 1}], 20
    )
    assert result["workflow_completion_over_planned"] == 0.05
    assert result["unrecorded_workflows"] == 19


def test_empty_unknown_reference_is_null_instead_of_perfect_recall():
    case = {"reference": {"files": [], "scope": "UNKNOWN", "status": "UNRESOLVED"}}
    assert score_discovery(case, [])["known_reference_recall"] is None


def test_discovery_inputs_do_not_expose_reference_file_urls(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "benchmarks"))
    from benchmark_si_modules import discovery_inputs

    case = {
        "doi": "10.1000/test",
        "title": "Public title",
        "article_url": "https://journal.test/article",
        "reference": {
            "files": [
                reference(
                    "secret_oracle_file", "https://journal.test/secret_oracle_file"
                )
            ]
        },
    }
    assert "secret_oracle_file" not in str(discovery_inputs(case))
    assert set(discovery_inputs(case)) == {"doi", "title", "source_record"}


def test_independent_reference_parser_normalizes_doi_metadata_namespaces():
    parser = ReferenceLinks()
    parser.feed(
        '<meta name="citation_doi" content="10.1038/example"><meta name="dc.identifier" content="doi:10.1038/example">'
    )
    assert parser.dois == {"10.1038/example"}


def test_size_policy_distinguishes_unknown_excluded_and_cap_boundary():
    maximum = 100 * 1024**2
    assert (
        eligibility({"role": "SUPPLEMENT", "size_bytes": maximum}, maximum)
        == "ELIGIBLE"
    )
    assert (
        eligibility({"role": "SUPPLEMENT", "size_bytes": maximum + 1}, maximum)
        == "TOO_LARGE"
    )
    assert (
        eligibility({"role": "SUPPLEMENT", "size_bytes": None}, maximum)
        == "UNKNOWN_SIZE"
    )
    assert (
        eligibility({"role": "PEER_REVIEW", "size_bytes": None}, maximum)
        == "ROLE_EXCLUDED"
    )


def test_frozen_inventory_is_complete_and_untampered(monkeypatch):
    root = Path(__file__).parents[1]
    monkeypatch.syspath_prepend(str(root / "benchmarks"))
    from finalize_si_benchmark_references import validate
    from si_benchmark_metrics import digest

    folder = root / "benchmarks/si_modules_20261202"
    manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
    validate(manifest)
    assert (
        digest(folder / "manifest.json")
        == json.loads((folder / "freeze.json").read_text("utf-8"))["manifest_sha256"]
    )
    manifest["cases"][0]["reference"]["status"] = "UNRESOLVED"
    with pytest.raises(ValueError, match="Missing independently confirmed SI"):
        validate(manifest)


def test_public_reference_writer_retains_download_selectors(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "benchmarks"))
    from capture_si_benchmark_references import save_reference

    url = "https://journals.plos.org/plosone/article/file?type=supplementary&id=10.1371/journal.pone.test.s001"
    path = tmp_path / "reference.json"
    save_reference(path, {"urls": [url]})
    assert json.loads(path.read_text("utf-8"))["urls"] == [url]


def test_timing_aggregates_keep_modes_and_waits_separate():
    result = summarize(
        [
            {
                "mode": "workflow",
                "status": "FAILED",
                "wall_seconds": 100,
                "human_wait_seconds": 90,
                "active_seconds": 10,
            },
            {
                "mode": "warm",
                "status": "COMPLETED",
                "wall_seconds": 3,
                "human_wait_seconds": 0,
                "active_seconds": 3,
            },
        ],
        20,
    )
    assert result["by_mode"]["workflow"]["active_seconds"] == 10
    assert result["by_mode"]["warm"]["active_seconds"] == 3


def test_recovery_counts_latest_case_but_retains_failed_attempt_time():
    result = summarize(
        [
            {
                "case": "one",
                "mode": "workflow",
                "status": "FAILED",
                "active_seconds": 10,
            },
            {
                "case": "one",
                "mode": "workflow",
                "status": "COMPLETED",
                "active_seconds": 3,
            },
        ],
        20,
    )
    assert result["workflow_completed"] == 1
    assert result["workflow_cases_recorded"] == 1
    assert result["by_mode"]["workflow"]["active_seconds"] == 13
    assert result["by_mode"]["workflow"]["rows"] == 2
