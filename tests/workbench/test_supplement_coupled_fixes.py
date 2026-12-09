import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from aletheia_nexus.workbench.supplement_aliases import enrich_official_aliases
from aletheia_nexus.workbench.supplement_inventory import (
    candidate_id,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)
from aletheia_nexus.workbench.supplements import (
    _known_attachment,
    _source_page_candidates,
    supplement_outcome,
)


def test_main_pdf_endpoint_recovers_landing_page_without_blank_navigation():
    for origin in [
        "https://www.mdpi.com/1/2/3",
        "https://other-publisher.example/article/123",
    ]:
        result = _source_page_candidates(
            {
                "access": {"source_page_url": "about:blank"},
                "candidate": {
                    "url": origin + "/pdf?version=123",
                    "host_type": "publisher",
                    "url_type": "pdf",
                },
            },
            "10.1000/entry",
        )
        assert result == [origin, "https://doi.org/10.1000/entry"]


def test_reference_only_extra_entry_is_visible_but_not_a_missing_material():
    material = {"url": "https://publisher.example/s1.csv", "role": "SUPPLEMENT"}
    pointer = {"url": "https://publisher.example/pointer.zip", "role": "SUPPLEMENT"}
    sources = []
    record_source(
        sources,
        "article",
        "official_article",
        {"status": "DISCOVERED", "items": [material, pointer]},
    )
    items = [
        {"status": "SAVED", "sha256": "a" * 64},
        {
            "status": "REFERENCE_ONLY",
            "error": "attachment_archive_contains_only_external_references",
        },
    ]
    deliveries = []
    for candidate, item in zip([material, pointer], items):
        record_delivery(deliveries, candidate, item)
    inventory = reconcile_delivery(
        reconcile_inventory("10.1000/example", sources, [material, pointer]), deliveries
    )
    assert supplement_outcome(items, []) == "COMPLETED"
    assert inventory["counts"]["non_material_candidates"] == 1
    assert inventory["counts"]["selected_candidates"] == 1
    assert inventory["counts"]["unique_delivered_files"] == 1
    assert inventory["delivery"]["all_selected_candidates_delivered"]
    assert supplement_outcome([items[1]], []) == "PARTIAL"
    assert inventory["article_completeness"] == "UNCONFIRMED"


def test_exact_manifest_alias_reuses_file_without_accessing_other_entry(tmp_path):
    body = b"a,b\n1,2\n"
    md5 = hashlib.md5(body).hexdigest()
    official = {
        "url": "https://official-repository.example/files/file.csv",
        "role": "SUPPLEMENT",
        "extension": ".csv",
        "expected_md5": md5,
        "expected_size": len(body),
        "evidence": {"filename": "file.csv"},
    }
    alias = {
        "url": "https://publisher.example/download?file=file.csv",
        "role": "SUPPLEMENT",
        "extension": ".csv",
    }
    enriched = enrich_official_aliases([official, alias])
    assert enriched[1]["expected_md5"] == md5
    assert enriched[1]["alias_evidence"]["manifest_candidate_ids"] == [
        candidate_id(official)
    ]
    directory = tmp_path / "SI"
    (directory / "json").mkdir(parents=True)
    saved = directory / "retained.csv"
    saved.write_bytes(body)
    main = SimpleNamespace(
        pdf_sha256="a" * 64, sidecar_sha256="b" * 64, article_id="doi:10.1000/example"
    )
    receipt = {
        "schema": "aletheia-nexus/attachment-source/v1",
        "role": "SUPPLEMENT",
        "sha256": hashlib.sha256(body).hexdigest(),
        "parent": {
            "pdf_sha256": main.pdf_sha256,
            "sidecar_sha256": main.sidecar_sha256,
            "article_id": main.article_id,
        },
        "source_url_sha256": hashlib.sha256(official["url"].encode()).hexdigest(),
    }
    # Use the actual schema rather than weakening the production gate.
    from aletheia_nexus.workbench.supplements import _SCHEMA

    receipt["schema"] = _SCHEMA
    (directory / "json" / (saved.name + ".attachment.json")).write_text(
        json.dumps(receipt), "utf-8"
    )
    reused = _known_attachment(main, directory, enriched[1])
    assert reused["status"] == "REUSED" and Path(reused["path"]).read_bytes() == body
    wrong = {**enriched[1], "expected_md5": "0" * 32}
    assert _known_attachment(main, directory, wrong) is None


def test_ambiguous_filename_never_propagates_checksum():
    base = {
        "url": "https://publisher.example/file.pdf",
        "role": "SUPPLEMENT",
        "extension": ".pdf",
    }
    alias = {**base, "url": "https://publisher.example/download?file=file.pdf"}
    result = enrich_official_aliases(
        [{**base, "expected_md5": "a" * 32}, {**base, "expected_md5": "b" * 32}, alias]
    )
    assert "expected_md5" not in result[-1]


def test_empty_first_browser_article_is_rechecked_before_si_absence():
    from aletheia_nexus.workbench.supplements import discover_supplement_candidates

    doi = "10.1000/recheck"
    landing = "https://www.nature.com/articles/fixture"
    requests = []
    head = f'<meta name="citation_doi" content="{doi}">'

    def browser_page(url, **_):
        requests.append(url)
        return SimpleNamespace(
            final_url=landing,
            text=head
            + (
                '<a href="/files/fixture.csv">Supplementary data</a>'
                if len(requests) > 1
                else "<p>Article still loading</p>"
            ),
            body_truncated=False,
        )

    def unavailable(*_, **__):
        raise OSError("HTTP route unavailable in this fixture")

    result = discover_supplement_candidates(
        doi=doi,
        page_urls=[landing, "https://doi.org/" + doi],
        page_fetch=unavailable,
        browser=SimpleNamespace(page_fetch=browser_page),
    )
    assert requests == [landing, "https://doi.org/" + doi]
    assert len(result["items"]) == 1 and not result["errors"]
    article_source = next(
        s for s in result["inventory"]["sources"] if s["id"] == "article"
    )
    assert article_source["attempts"][-2]["status"] == "NOT_FOUND"
    assert any(d["status"] == "EMPTY_ARTICLE_RECHECK" for d in result["diagnostics"])


def test_supplement_markup_preserves_outer_scope_across_mismatched_tags():
    from aletheia_nexus.workbench.supplement_markup import SupplementMarkup
    from aletheia_nexus.workbench.supplements import attachment_role

    html = """
    <div><span><div class="supplementary"></span>
      <a href="/si-1.pdf"><span>Download</span> <b>Item 1</b></a>
    </div>
    <section class="supplementary-material"><p>Intro text
      <a href="/si-2.csv">Data 2</div><p>Unrelated body text</p>
    </section>
    <div><nav><span></div><a href="/nav-ignored.pdf">Supplementary Material</a></nav>
    """
    parser = SupplementMarkup(attachment_role)
    parser.feed(html)
    candidates = parser.candidates()
    assert [(link.url, role, " ".join(link.text.split())) for link, role in candidates] == [
        ("/si-1.pdf", "SUPPLEMENT", "Download Item 1"),
        ("/si-2.csv", "SUPPLEMENT", "Data 2"),
    ]
