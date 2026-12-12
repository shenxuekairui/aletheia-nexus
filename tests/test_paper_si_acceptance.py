import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "benchmarks"))
    import benchmark_paper_si_acceptance

    return benchmark_paper_si_acceptance


def test_doi_only_firewall_does_not_seed_main_or_si_with_reference_answers(harness):
    case = {
        "doi": "10.1000/new",
        "title": "Oracle title",
        "reference": {"files": [{"urls": ["https://publisher.example/oracle.pdf"]}]},
    }
    assert harness.acquisition_inputs(case) == [{"doi": "10.1000/new"}]


def test_failed_main_does_not_become_evidence_of_si_absence(harness):
    result = harness.grade_main_si(
        {"doi": "10.1000/new"}, {"status": "ACCESS_DENIED", "si_status": "SI_NOT_FOUND"}
    )
    assert result["si_status"] == "NOT_RUN_MAIN_NOT_VERIFIED"
    assert result["si_delivery_score"] is None
    assert result["acceptance_status"] == "MAIN_NOT_VERIFIED"


def test_real_entry_options_validate_before_acceptance_starts(harness):
    from aletheia_nexus.workbench.acquisition import _options

    value = harness.options(
        SimpleNamespace(cdp_endpoint="http://127.0.0.1:9999"),
        {"timeout_seconds": 30, "max_bytes": 104857600, "max_files": 20},
    )
    checked = _options(value)
    assert (
        checked["browser"]["max_bytes"] == 104857600
        and not checked["auto_official_api"]
    )


@pytest.mark.parametrize("wrong_parent", [False, True])
def test_receipt_must_bind_to_the_exact_main_pdf_doi_and_sidecar(
    harness, tmp_path, wrong_parent
):
    path = tmp_path / "data.csv"
    path.write_bytes(b"column,value\na,1\n")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    main = SimpleNamespace(
        pdf_sha256="a" * 64,
        sidecar_sha256="b" * 64,
        article_id="doi:10.1000/new",
        doi="10.1000/new",
    )
    receipt = {
        "sha256": sha,
        "parent": {
            "pdf_sha256": "c" * 64 if wrong_parent else main.pdf_sha256,
            "sidecar_sha256": main.sidecar_sha256,
            "article_id": main.article_id,
            "doi": main.doi,
        },
        "source_url": "https://publisher.example/data.csv",
        "source_url_sha256": "d" * 64,
    }
    source = tmp_path / "source.json"
    source.write_text(json.dumps(receipt), "utf-8")
    item = {
        "status": "SAVED",
        "path": str(path),
        "source_record": str(source),
        "sha256": sha,
        "role": "SUPPLEMENT",
    }
    if wrong_parent:
        with pytest.raises(
            ValueError, match="acceptance_attachment_parent_or_hash_mismatch"
        ):
            harness.verify_bound_items([item], main)
    else:
        assert len(harness.verify_bound_items([item], main)) == 1


def test_pending_and_failed_cases_remain_in_twenty_case_denominator(harness):
    result = harness.summary(
        [
            {
                "mode": "cold",
                "case": "one",
                "main_status": "VERIFIED",
                "acceptance_status": "SI_REFERENCE_INCOMPLETE",
                "si_status": "FAILED",
            }
        ],
        20,
    )
    assert result["planned_cases"] == 20 and result["unrecorded_cold"] == 19
    assert result["main_verified"] == 1 and result["listed_reference_joint_pass"] == 0


def test_independent_reference_enumerator_excludes_elsevier_graphical_abstract(harness):
    from capture_si_benchmark_references import inspect

    doi = "10.1016/j.fixture.42"
    base = "https://ars.els-cdn.com/content/image/1-s2.0-S0012345678"
    page = SimpleNamespace(
        url="https://www.sciencedirect.com/science/article/pii/S0012345678",
        content=lambda: f'<meta name="citation_doi" content="{doi}">',
        evaluate=lambda _: [
            {
                "href": base + "-ga1.jpg",
                "label": "Download full-size image",
                "context": "Graphical abstract",
            },
            {
                "href": base + "-mmc1.pdf",
                "label": "Download PDF",
                "context": "Appendix. Supplementary data",
            },
        ],
    )
    files, _ = inspect(page, {"doi": doi})
    assert [f["urls"][0] for f in files] == [base + "-mmc1.pdf"]


def test_independent_plos_reference_records_text_type_and_exact_parent(harness):
    from capture_si_benchmark_references import inspect

    doi = "10.1371/journal.pone.fixture"
    url = (
        "https://journals.plos.org/plosone/article/file?type=supplementary&id="
        + doi
        + ".s001"
    )
    page = SimpleNamespace(
        url="https://journals.plos.org/plosone/article?id=" + doi,
        content=lambda: f'<meta name="citation_doi" content="{doi}">',
        evaluate=lambda _: [
            {"href": url, "label": "S1 File", "context": "Data (TXT)"},
            {
                "href": url.replace("fixture", "other"),
                "label": "S2 File",
                "context": "Data (TXT)",
            },
        ],
    )
    files, _ = inspect(page, {"doi": doi})
    assert len(files) == 1 and files[0]["extension"] == ".txt"


@pytest.mark.parametrize("defect", ["none", "md5", "size", "parent", "bytes"])
def test_final_audit_does_not_let_a_matching_url_override_official_checksums(
    harness, tmp_path, defect
):
    from report_paper_si_acceptance import verify_item

    path = tmp_path / "data.csv"
    path.write_bytes(b"a,b\n1,2\n")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    md5 = hashlib.md5(path.read_bytes()).hexdigest()
    url = "https://publisher.example/data.csv"
    receipt = {
        "sha256": sha,
        "role": "SUPPLEMENT",
        "doi": "10.1000/other" if defect == "parent" else "10.1000/new",
        "association_status": "DOI_ONLY",
    }
    source = tmp_path / "source.json"
    source.write_text(json.dumps(receipt), "utf-8")
    item = {
        "role": "SUPPLEMENT",
        "path": str(path),
        "source_record": str(source),
        "sha256": sha,
        "source_record_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "url": url,
    }
    case = {
        "doi": "10.1000/new",
        "reference": {
            "files": [
                {
                    "id": "one",
                    "role": "SUPPLEMENT",
                    "urls": [url],
                    "md5": "0" * 32 if defect == "md5" else md5,
                    "size_bytes": 999 if defect == "size" else path.stat().st_size,
                }
            ]
        },
    }
    if defect == "bytes":
        path.write_bytes(b"a,b\n1,3\n")
    if defect == "none":
        assert verify_item(item, case)["verified_md5"] == md5
    else:
        with pytest.raises(ValueError):
            verify_item(item, case)


def test_packaging_same_bytes_keeps_distinct_parent_receipts(harness):
    from report_paper_si_acceptance import merge_payload

    union = {}
    first = {
        "role": "ARTICLE",
        "sha256": "a" * 64,
        "source_record": "cold.json",
        "source_record_sha256": "b" * 64,
    }
    second = {**first, "source_record": "warm.json", "source_record_sha256": "c" * 64}
    merge_payload(union, first, "cold")
    merge_payload(union, second, "warm")
    merge_payload(union, second, "warm")
    assert len(union) == 1
    assert len(next(iter(union.values()))["source_records"]) == 2
