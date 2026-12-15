"""Accounting contracts, independent of publisher names and transport success."""

import json
from types import SimpleNamespace

import pytest

from aletheia_nexus.workbench.supplement_inventory import (
    candidate_id,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)

DOI = "10.1000/inventory"


def file(name="s1.pdf", role="SUPPLEMENT", **extra):
    return {"url": "https://journal.example/" + name, "role": role, **extra}


def source(items, *, status="DISCOVERED", expected=None, **extra):
    sources = []
    result = {"items": items, "status": status, **extra}
    if expected is not None:
        result["manifests"] = [
            {
                "id": "official:v1",
                "scope": "OFFICIAL_RECORD_VERSION",
                "expected_count": expected,
                "listing_complete": True,
                "candidate_ids": [candidate_id(i) for i in items],
            }
        ]
    record_source(sources, "manifest", "official_manifest", result)
    return sources


def test_same_link_merges_provenance_but_roles_remain_distinct():
    si, review = file(), file(role="PEER_REVIEW")
    sources = source([si])
    record_source(
        sources,
        "article",
        "official_article",
        {"status": "DISCOVERED", "items": [si, review]},
    )
    inventory = reconcile_inventory(DOI, sources, [si, si, review])
    assert inventory["counts"]["discovered_candidates"] == 2
    assert inventory["entries"][0]["sources"] == ["manifest", "article"]
    assert inventory["entries"][1]["sources"] == ["article"]


def test_manifest_match_does_not_claim_whole_article_completeness_or_mutate_input():
    si = file()
    inventory = reconcile_inventory(DOI, source([si], expected=1), [si])
    deliveries = []
    record_delivery(deliveries, si, {"status": "SAVED", "sha256": "a" * 64})
    result = reconcile_delivery(inventory, deliveries)
    assert result["manifests"][0]["status"] == "MATCHED"
    assert result["delivery"]["all_selected_candidates_delivered"]
    assert result["article_completeness"] == "UNCONFIRMED"
    assert inventory["manifests"][0]["status"] == "INCOMPLETE"


@pytest.mark.parametrize(
    "status", ["FAILED", "INTERACTION_REQUIRED", "SKIPPED_TOO_LARGE", "SKIPPED"]
)
def test_each_undelivered_manifest_entry_retains_its_reason(status):
    si = file()
    inventory = reconcile_inventory(DOI, source([si], expected=1), [si])
    deliveries = []
    record_delivery(
        deliveries,
        si,
        {"status": status, "error": "fixture_reason", "limit_bytes": 104857600},
    )
    result = reconcile_delivery(inventory, deliveries)
    assert result["manifests"][0]["status"] == "INCOMPLETE"
    assert result["manifests"][0]["missing_candidate_ids"] == [candidate_id(si)]
    assert result["entries"][0]["delivery"]["error"] == "fixture_reason"
    assert result["counts"]["delivered_candidates"] == 0


def test_file_limit_and_excluded_role_are_distinct_from_failure_and_missing_discovery():
    items = [file(), file("s2.csv"), file("review.pdf", role="PEER_REVIEW")]
    inventory = reconcile_inventory(DOI, source(items, expected=3), items)
    result = reconcile_delivery(inventory, excluded_roles=("PEER_REVIEW",), max_files=1)
    assert [i["delivery"].get("reason") for i in result["entries"]] == [
        "NOT_ATTEMPTED",
        "FILE_LIMIT",
        "ROLE_EXCLUDED",
    ]
    assert result["counts"]["selected_candidates"] == 2
    assert result["manifests"][0]["status"] == "INCOMPLETE"


def test_same_content_from_two_urls_accounts_for_two_entries_and_one_file():
    items = [file(), file("alternate.pdf")]
    deliveries = []
    for item in items:
        record_delivery(deliveries, item, {"status": "REUSED", "sha256": "a" * 64})
    result = reconcile_delivery(
        reconcile_inventory(DOI, source(items, expected=2), items), deliveries
    )
    assert result["counts"]["delivered_candidates"] == 2
    assert result["counts"]["unique_delivered_files"] == 1
    assert result["manifests"][0]["status"] == "MATCHED"


def test_unhandled_official_file_produces_manifest_count_mismatch():
    si = file()
    sources = source(
        [si], expected=2, errors=[{"status": "PARTIAL", "error": "unsupported_file"}]
    )
    inventory = reconcile_inventory(DOI, sources, [si])
    assert inventory["manifests"][0]["status"] == "MISMATCH"
    assert inventory["discovery"]["status"] == "INCOMPLETE"


def test_recovered_attempt_supersedes_only_the_same_source_and_keeps_history():
    sources = []
    record_source(sources, "article", "official_article", {"status": "PAGE_FAILED"})
    record_source(sources, "repository", "official_repository", {"status": "FAILED"})
    record_source(
        sources,
        "article",
        "official_article",
        {"status": "NOT_FOUND"},
        transport="browser",
    )
    inventory = reconcile_inventory(DOI, sources, [])
    assert inventory["sources"][0]["status"] == "NOT_FOUND"
    assert len(inventory["sources"][0]["attempts"]) == 2
    assert inventory["discovery"]["issues"] == [
        {"source": "repository", "reason": "FAILED"}
    ]


def test_truncated_unknown_or_unchecked_listing_never_becomes_confirmed():
    sources = source([], status="NOT_FOUND", truncated=True)
    record_source(sources, "article", "official_article", {"status": "NOT_CHECKED"})
    result = reconcile_inventory(DOI, sources, [])
    assert result["article_completeness"] == "UNCONFIRMED"
    assert result["discovery"]["status"] == "INCOMPLETE"
    assert result["counts"]["discovered_candidates"] == 0
    assert reconcile_inventory(DOI, [], [])["discovery"]["status"] == "INCOMPLETE"


def test_signed_url_values_are_redacted_without_collapsing_distinct_requests():
    items = [file("s1.pdf?token=secret-one"), file("s1.pdf?token=secret-two")]
    sources = source(items)
    sources[0]["attempts"][0]["page"] = (
        "https://user:secret-pass@journal.example/article?session=secret-three"
    )
    # Boundary input from callers is also redacted, not only record_source output.
    result = reconcile_inventory(DOI, sources, items)
    serialized = json.dumps(result)
    assert all(
        secret not in serialized
        for secret in ["secret-one", "secret-two", "secret-pass", "secret-three"]
    )
    assert len({e["id"] for e in result["entries"]}) == 2


def test_conflicting_checksums_are_exposed_instead_of_silently_overwritten():
    one, two = file(expected_md5="a" * 32), file(expected_md5="b" * 32)
    result = reconcile_inventory(DOI, source([one, two]), [one, two])
    assert result["entries"][0]["conflicts"] == ["expected_md5"]
    assert result["discovery"]["status"] == "INCOMPLETE"


@pytest.mark.parametrize(
    "origin",
    [
        "https://www.nature.com",
        "https://onlinelibrary.wiley.com",
        "https://pubs.rsc.org",
        "https://www.sciencedirect.com",
        "https://pubs.acs.org",
        "https://independent-journal.example",
    ],
)
@pytest.mark.parametrize("structure", ["anchors", "structured", "directory"])
def test_cross_origin_structures_have_an_exact_fixture_inventory(origin, structure):
    """Controlled expected lists, not public-site recall or human gold labels."""
    from aletheia_nexus.workbench.supplements import discover_supplement_candidates

    page, directory = origin + "/article", origin + "/supplements/extra"
    head = f'<meta name="citation_doi" content="{DOI}">'
    files = '<a href="/s1.pdf">Supplementary Information</a><button data-url="/s2.csv">Supplementary Table</button>'
    if structure == "structured":
        body = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "ScholarlyArticle",
                    "identifier": DOI,
                    "associatedMedia": [
                        {"name": "Supplementary Information", "contentUrl": "/s1.pdf"},
                        {
                            "name": "Supplementary Table",
                            "encoding": {
                                "@type": "DataDownload",
                                "contentUrl": "/s2.csv",
                            },
                        },
                    ],
                }
            )
            + "</script>"
        )
    elif structure == "directory":
        body = '<a href="/supplements/extra">Supplementary Material</a>'
    else:
        body = files
    calls = []

    def fetch(url, **_):
        calls.append(url)
        return SimpleNamespace(
            text=head
            + (files if url == directory else body)
            + '<a href="/help.pdf">Help</a>',
            final_url=url,
            body_truncated=False,
            redirects=(),
        )

    result = discover_supplement_candidates(
        doi=DOI,
        page_urls=[page],
        page_fetch=fetch,
        source_record={"candidate": {"host_type": "publisher", "url": page}},
    )
    assert {(i["url"], i["role"]) for i in result["items"]} == {
        (origin + "/s1.pdf", "SUPPLEMENT"),
        (origin + "/s2.csv", "SUPPLEMENT"),
    }
    inventory = result["inventory"]
    assert inventory["counts"]["discovered_candidates"] == 2
    assert len(calls) == (2 if structure == "directory" else 1)
    assert all("article" in e["sources"] for e in inventory["entries"])
    if structure == "directory":
        assert all(len(e["sources"]) == 2 for e in inventory["entries"])


def test_no_executed_discovery_does_not_report_si_not_found():
    from aletheia_nexus.workbench.supplements import discover_supplement_candidates

    result = discover_supplement_candidates(doi=DOI, page_urls=[])
    assert result["errors"] == [
        {"status": "DISCOVERY_INCOMPLETE", "reason": "NO_SUCCESSFUL_CHECK"}
    ]


def test_manifest_success_still_checks_article_through_authorized_browser(monkeypatch):
    from aletheia_nexus.workbench import (
        supplement_figshare,
        supplement_repositories,
        supplements,
    )

    one = {**file(), "page": "https://www.nature.com/article", "extension": ".pdf"}
    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_: {"status": "DISCOVERED", "items": [one]},
    )
    calls = []

    def browser_page(url, **_):
        calls.append(url)
        return SimpleNamespace(
            final_url="https://www.nature.com/article",
            text=f'<meta name="citation_doi" content="{DOI}"><a href="/extra.csv">Supplementary Table</a>',
            body_truncated=False,
        )

    def unavailable(*_a, **_k):
        raise OSError("HTTP unavailable")

    result = supplements.discover_supplement_candidates(
        doi=DOI,
        title="Article",
        page_fetch=unavailable,
        browser=SimpleNamespace(page_fetch=browser_page),
    )
    assert len(calls) == 1 and len(result["items"]) == 2
    article = next(s for s in result["inventory"]["sources"] if s["id"] == "article")
    assert article["status"] == "DISCOVERED"
    assert article["attempts"][-1]["transport"] == "browser"


@pytest.mark.parametrize(
    "url", ["https://uncovered.example/s1.pdf", "https://www.nature.com/s1.exe"]
)
def test_explicit_unhandled_si_link_cannot_become_clean_absence(url):
    from aletheia_nexus.workbench.supplements import discover_supplement_candidates

    result = discover_supplement_candidates(
        doi=DOI,
        page_urls=["https://www.nature.com/article"],
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=f'<meta name="citation_doi" content="{DOI}"><a href="{url}">Supplementary Information</a>',
            final_url="https://www.nature.com/article",
            body_truncated=False,
        ),
    )
    assert not result["items"] and result["errors"]
    assert result["inventory"]["discovery"]["status"] == "INCOMPLETE"


def test_excluded_peer_review_reconciles_matched_and_matched_all_excluded():
    si = file("s1.pdf", role="SUPPLEMENT")
    review = file("review.pdf", role="PEER_REVIEW")
    inv_mixed = reconcile_inventory(DOI, source([si, review], expected=2), [si, review])
    deliveries = []
    record_delivery(
        deliveries,
        si,
        {
            "status": "SAVED",
            "sha256": "a" * 64,
            "parseable": False,
            "unparseable_reason": "encrypted_or_empty_pdf",
        },
    )
    reconciled_mixed = reconcile_delivery(
        inv_mixed, deliveries, excluded_roles=("PEER_REVIEW",)
    )
    assert reconciled_mixed["manifests"][0]["status"] == "MATCHED"
    assert reconciled_mixed["manifests"][0]["excluded_count"] == 1
    assert reconciled_mixed["delivery"]["all_selected_candidates_delivered"] is True
    assert (
        reconciled_mixed["entries"][0]["delivery"]["unparseable_reason"]
        == "encrypted_or_empty_pdf"
    )

    inv_all_excluded = reconcile_inventory(DOI, source([review], expected=1), [review])
    reconciled_excluded = reconcile_delivery(
        inv_all_excluded, (), excluded_roles=("PEER_REVIEW",)
    )
    assert reconciled_excluded["manifests"][0]["status"] == "MATCHED_ALL_EXCLUDED"
    assert reconciled_excluded["manifests"][0]["excluded_count"] == 1


def test_validate_inventory_payload_and_defensive_reconcile_rejects_malformed_types():
    from aletheia_nexus.services.supplement_evidence import validate_inventory_payload
    from aletheia_nexus.services.supplement_inventory import incomplete_discovery_errors

    si = file()
    inv = reconcile_inventory(DOI, source([si], expected=1), [si])
    deliveries = []
    record_delivery(deliveries, si, {"status": "SAVED", "sha256": "a" * 64})
    valid_payload = reconcile_delivery(inv, deliveries)

    ok_payload, errs = validate_inventory_payload(valid_payload, expected_doi=DOI)
    assert ok_payload is not None and errs == []

    # Backward-compatible minimal payload omitting optional fields
    minimal = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": DOI,
        "discovery": {"status": "CHECKED"},
        "delivery": {"status": "COMPLETED", "all_selected_candidates_delivered": True},
        "counts": {"unique_delivered_files": 1},
        "entries": [
            {
                "id": "sic_1",
                "role": "SUPPLEMENT",
                "delivery": {"status": "SAVED", "sha256": "a" * 64},
            }
        ],
    }
    ok_min, min_errs = validate_inventory_payload(minimal, expected_doi=DOI)
    assert ok_min is not None and min_errs == []

    # Malformed nested structures, bool-as-int, count mismatch, coverage mismatch
    mutations = [
        [],
        {**valid_payload, "schema": "wrong/v0"},
        {**valid_payload, "doi": "10.1000/other"},
        {**valid_payload, "discovery": ["CHECKED"]},
        {**valid_payload, "discovery": {"status": "CHECKED", "issues": ["bad"]}},
        {**valid_payload, "delivery": ["COMPLETED"]},
        {**valid_payload, "counts": ["bad"]},
        {
            **valid_payload,
            "counts": {**valid_payload["counts"], "unique_delivered_files": True},
        },
        {
            **valid_payload,
            "counts": {**valid_payload["counts"], "unique_delivered_files": 9},
        },
        {
            **valid_payload,
            "counts": {**valid_payload["counts"], "by_status": {"SAVED": False}},
        },
        {**valid_payload, "entries": 2},
        {
            **valid_payload,
            "entries": [{"id": "x", "role": "SUPPLEMENT", "delivery": "SAVED"}],
        },
        {
            **valid_payload,
            "delivery": {
                "status": "COMPLETED",
                "all_selected_candidates_delivered": False,
            },
        },
        {
            **valid_payload,
            "delivery": {
                "status": "PARTIAL",
                "all_selected_candidates_delivered": True,
            },
        },
    ]
    for bad in mutations:
        res, bad_errs = validate_inventory_payload(bad, expected_doi=DOI)
        assert res is None and bad_errs, f"Expected rejection for {bad!r}"

    # Defensive incomplete_discovery_errors & reconcile_delivery
    assert (
        incomplete_discovery_errors({"sources": "bad"})[0]["status"]
        == "DISCOVERY_INCOMPLETE"
    )
    assert (
        incomplete_discovery_errors({"sources": [{"id": "s1", "attempts": "bad"}]})[0][
            "status"
        ]
        == "DISCOVERY_INCOMPLETE"
    )
    with pytest.raises(ValueError):
        reconcile_delivery(["not-a-dict"])
    with pytest.raises(ValueError):
        reconcile_delivery({**valid_payload, "entries": 2})

    # Missing counts.unique_delivered_files rejected when entries non-empty or COMPLETED
    no_udf_with_entries = {**minimal, "counts": {"discovered_candidates": 1}}
    res_ne, errs_ne = validate_inventory_payload(no_udf_with_entries, expected_doi=DOI)
    assert res_ne is None and any(
        e["field"] == "counts.unique_delivered_files" for e in errs_ne
    )

    no_udf_completed = {
        **minimal,
        "counts": {"discovered_candidates": 0},
        "entries": [],
    }
    res_comp, errs_comp = validate_inventory_payload(no_udf_completed, expected_doi=DOI)
    assert res_comp is None and any(
        e["field"] == "counts.unique_delivered_files" for e in errs_comp
    )

    # Non-dict delivery in inventory entries does not raise AttributeError when matching history without url_sha
    reconciled_nondict = reconcile_delivery(
        {
            "doi": DOI,
            "sources": [],
            "manifests": [],
            "discovery": {"issues": []},
            "entries": [
                {"id": "e1", "role": "SUPPLEMENT", "delivery": "CORRUPT_STR"},
            ],
        },
        (),
        verified_historical_deliveries=[
            {
                "candidate_id": "other",
                "role": "SUPPLEMENT",
                "sha256": "b" * 64,
                "path": "/tmp/si.csv",
                "source_record": "/tmp/si.csv.attachment.json",
            }
        ],
    )
    assert isinstance(reconciled_nondict, dict)


def test_p1_01_discovery_completeness_helpers_and_unhandled_host_promotion():
    from aletheia_nexus.services.supplement_evidence import (
        discovery_allows_completion,
        finalize_si_outcome,
    )
    from aletheia_nexus.services.supplement_pages import expand_supplement_pages
    from aletheia_nexus.services.supplements import discover_attachments

    # 1. attachment_host_not_covered must be promoted into UNHANDLED_ATTACHMENT errors alongside valid SI links
    html = (
        f'<meta name="citation_doi" content="{DOI}">'
        '<a href="/files/valid_si.csv">Supplementary Data 1</a>'
        '<a href="https://cdn-other.example.net/raw/si_extra.zip">Supplementary Data 2</a>'
    )
    discovered = discover_attachments(
        html,
        "https://www.nature.com/articles/s41586-024-00001-1",
        doi=DOI,
    )
    assert len(discovered["items"]) == 1
    assert any(
        ex.get("reason") == "attachment_host_not_covered"
        for ex in discovered["excluded"]
    )
    expanded = expand_supplement_pages(
        discovered,
        fetch=lambda *_a, **_k: None,
        doi=DOI,
        title=None,
        timeout=5,
    )
    assert len(expanded["items"]) == 1
    assert any(
        err.get("status") == "UNHANDLED_ATTACHMENT"
        and err.get("reason") == "attachment_host_not_covered"
        for err in expanded["errors"]
    )

    # 2. reconcile_inventory propagates attempt_reason onto NOT_CHECKED and emits NO_SUCCESSFUL_CHECK
    sources_empty: list[dict] = []
    record_source(
        sources_empty,
        "article",
        "official_article",
        {
            "page_url": "https://example.org/a",
            "status": "NOT_CHECKED",
            "reason": "EXPLICIT_PAGE_SCOPE",
        },
        transport="http",
    )
    inv_explicit_empty = reconcile_inventory(DOI, sources_empty, [])
    assert inv_explicit_empty["discovery"]["status"] == "INCOMPLETE"
    issue_reasons = {i.get("reason") for i in inv_explicit_empty["discovery"]["issues"]}
    assert "NOT_CHECKED" in issue_reasons
    assert "NO_SUCCESSFUL_CHECK" in issue_reasons
    not_checked_issue = next(
        i
        for i in inv_explicit_empty["discovery"]["issues"]
        if i.get("reason") == "NOT_CHECKED"
    )
    assert not_checked_issue["attempt_reason"] == "EXPLICIT_PAGE_SCOPE"
    assert not discovery_allows_completion(
        inv_explicit_empty["discovery"], sources=inv_explicit_empty["sources"]
    )

    # 3. Valid EXPLICIT_PAGE_SCOPE with CLEAR article source allows completion
    sources_clear: list[dict] = []
    record_source(
        sources_clear,
        "article",
        "official_article",
        {"page_url": "https://example.org/a", "status": "NOT_FOUND"},
        transport="http",
    )
    record_source(
        sources_clear,
        "pmc",
        "official_repository",
        {
            "page_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC1/",
            "status": "NOT_CHECKED",
            "reason": "EXPLICIT_PAGE_SCOPE",
        },
        transport="api",
    )
    inv_explicit_clear = reconcile_inventory(DOI, sources_clear, [])
    assert discovery_allows_completion(
        inv_explicit_clear["discovery"], sources=inv_explicit_clear["sources"]
    )
    assert (
        finalize_si_outcome(
            [],
            [],
            discovery=inv_explicit_clear["discovery"],
            inventory=inv_explicit_clear,
            inventory_persisted=True,
        )
        == "SI_NOT_FOUND"
    )

    # 4. finalize_si_outcome never returns COMPLETED/SI_NOT_FOUND when discovery is incomplete or errors exist
    assert (
        finalize_si_outcome(
            [{"status": "SAVED", "role": "SUPPLEMENT"}],
            [],
            discovery=inv_explicit_empty["discovery"],
            inventory=inv_explicit_empty,
            inventory_persisted=True,
        )
        == "PARTIAL"
    )
    assert (
        finalize_si_outcome(
            [],
            [{"status": "PAGE_FAILED"}],
            discovery={"status": "INCOMPLETE", "issues": []},
            inventory=inv_explicit_empty,
            inventory_persisted=True,
        )
        == "FAILED"
    )
