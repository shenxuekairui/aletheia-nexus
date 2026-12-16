"""DOI input contracts and PDF-specific typography recovery."""

import json
from pathlib import Path

import pytest

from aletheia_nexus.core.identifiers import doi as doi_module
from aletheia_nexus.core.identifiers.doi import extract_pdf_dois, normalize_doi

SPEC_FILE = Path(__file__).parents[2] / "data" / "doi_v0_2_spec_cases.json"

with SPEC_FILE.open(encoding="utf-8") as file:
    CASES = json.load(file)


EXCEPTION_TYPES = {
    "ValueError": ValueError,
    "TypeError": TypeError,
}


def _run_case(function_name, case):
    function = getattr(doi_module, function_name, None)

    assert callable(function), f"{function_name}() is not implemented"

    options = case.get("options", {})
    expected_exception = case.get("expected_exception")

    if expected_exception:
        exception_type = EXCEPTION_TYPES[expected_exception]

        with pytest.raises(exception_type):
            function(case["input"], **options)

        return

    result = function(case["input"], **options)

    assert result == case["expected"]


@pytest.mark.parametrize(
    "case",
    CASES["normalize_doi"],
    ids=lambda case: case["id"],
)
def test_normalize_doi_spec(case):
    _run_case("normalize_doi", case)


@pytest.mark.parametrize(
    "case",
    CASES["normalize_dois"],
    ids=lambda case: case["id"],
)
def test_normalize_dois_spec(case):
    _run_case("normalize_dois", case)


@pytest.mark.parametrize(
    "case",
    CASES["extract_dois"],
    ids=lambda case: case["id"],
)
def test_extract_dois_spec(case):
    _run_case("extract_dois", case)


@pytest.mark.parametrize(
    "case",
    CASES["looks_like_doi"],
    ids=lambda case: case["id"],
)
def test_looks_like_doi_spec(case):
    _run_case("looks_like_doi", case)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            "doi\n:\n10\n.\n16846\n/j.issn.\n1004\n-\n3101\n.\n2025\n.\n03\n.\n003\nST",
            "10.16846/j.issn.1004-3101.2025.03.003",
        ),
        (
            "DOI: 10.19343/j.cnki.11 –1302/c.2025.07.009",
            "10.19343/j.cnki.11-1302/c.2025.07.009",
        ),
        (
            "10. 16112 / j. cnki. 53 － 1160 / c. 2025. 05. 211",
            "10.16112/j.cnki.53-1160/c.2025.05.211",
        ),
        (
            "ＤＯＩ：１０． １３４６２ ／ ｊ． ｃｎｋｉ． ｍｍｔａｍｔ． ２０２５． １０． ００２",
            "10.13462/j.cnki.mmtamt.2025.10.002",
        ),
        (
            "ＤＯＩ：１０． １６１５２ ／ ｊ． ｃｎｋｉ． ｘｄｘｂｚｒ． ２０２５-０３-００２",
            "10.16152/j.cnki.xdxbzr.2025-03-002",
        ),
        (
            "DOI: 10. 13637 / j. issn. 1009-6094. 2025. 0192",
            "10.13637/j.issn.1009-6094.2025.0192",
        ),
    ],
)
def test_cnki_real_pdf_typography(raw, expected):
    assert extract_pdf_dois(raw) == [expected]


def test_sentence_terminal_period_does_not_join_next_word():
    assert extract_pdf_dois("DOI: 10.1000/target.\nAbstract text") == ["10.1000/target"]
    assert extract_pdf_dois("10.1000/target.\n10.2000/other") == [
        "10.1000/target",
        "10.2000/other",
    ]


def test_pdf_doi_fullwidth_and_punctuation_spacing():
    assert extract_pdf_dois("DOI: １０．１３８２２ / j．cnki．hxsj．2023．0002") == [
        "10.13822/j.cnki.hxsj.2023.0002"
    ]
    assert extract_pdf_dois("DOI: 10.13822 / j . cnki . hxsj . 2023 . 0002 作者") == [
        "10.13822/j.cnki.hxsj.2023.0002"
    ]


def test_pdf_doi_does_not_join_arbitrary_words_or_relax_user_input():
    assert extract_pdf_dois("10.1000/target other words") == ["10.1000/target"]
    assert extract_pdf_dois("10.1000/target\n10.1000/other") == [
        "10.1000/target",
        "10.1000/other",
    ]
    with pytest.raises(ValueError):
        normalize_doi("10．13822 / j．cnki．hxsj．2023．0002")
