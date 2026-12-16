"""Official repository SI must remain bound to one verified parent/version."""

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from aletheia_nexus.workbench import supplement_repositories as module

DOI = "10.1126/sciadv.aeb1911"
TITLE = "Oxalic acid conversion via oxygen vacancy-mediated catalysis"
PREFIX = "PMC12922741.1"
BUCKET = "https://pmc-oa-opendata.s3.amazonaws.com"


def test_bound_main_browser_repository_fallback_keeps_verified_source_contract(
    monkeypatch,
):
    from aletheia_nexus.workbench import supplements

    sidecar = {"retrieval": {"final_url": f"{BUCKET}/{PREFIX}/{PREFIX}.pdf"}}
    calls = []
    monkeypatch.setattr(
        module,
        "discover_pmc_attachments",
        lambda *a, **k: {"status": "FAILED", "errors": []},
    )
    monkeypatch.setattr(
        module,
        "discover_pmc_version_attachments",
        lambda **k: (
            calls.append(k) or {"status": "COMPLETED", "items": [], "errors": []}
        ),
    )
    browser = SimpleNamespace(
        page_fetch=lambda *a, **k: (_ for _ in ()).throw(ValueError("unavailable"))
    )
    supplements.discover_supplement_candidates(
        doi=DOI,
        title=TITLE,
        source_record=sidecar,
        browser=browser,
        page_fetch=lambda *a, **k: (_ for _ in ()).throw(OSError()),
    )
    assert calls[0]["source_record"] is sidecar and calls[0]["prefix"] == PREFIX
    assert callable(calls[0]["evidence_fetch"])


def jats(links=None, extra_ids="", title=TITLE, tail="", attributes=""):
    links = ["si.pdf"] if links is None else links
    supplements = "".join(
        f'<supplementary-material {attributes}><caption><p>Supplementary information</p></caption><media xlink:href="{link}"/></supplementary-material>'
        for link in links
    )
    return (
        f'<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta><article-id pub-id-type="doi">{DOI}</article-id><article-id pub-id-type="pmcid">PMC12922741</article-id><article-id pub-id-type="pmcid-ver">{PREFIX}</article-id>{extra_ids}<title-group><article-title>{title}</article-title></title-group></article-meta></front><back>{supplements}{tail}</back></article>'
    ).encode()


@pytest.fixture
def official(monkeypatch):
    source = {
        "status": "VERIFIED",
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
        "target": {"doi": DOI, "expected_title": TITLE},
        "retrieval": {"final_url": f"{BUCKET}/{PREFIX}/{PREFIX}.pdf?md5=redacted"},
    }
    state = {"xml": jats(), "metadata": {}, "calls": []}

    def metadata():
        return {
            "doi": DOI,
            "pmcid": "PMC12922741",
            "version": 1,
            "title": TITLE,
            "is_pmc_openaccess": True,
            "is_retracted": False,
            "license_code": "CC BY-NC",
            "xml_url": f"s3://pmc-oa-opendata/{PREFIX}/{PREFIX}.xml?md5="
            + hashlib.md5(state["xml"]).hexdigest(),
            "media_urls": [
                f"s3://pmc-oa-opendata/{PREFIX}/si.pdf?md5=" + "a" * 32,
                f"s3://pmc-oa-opendata/{PREFIX}/figure1.jpg?md5=" + "b" * 32,
            ],
            **state["metadata"],
        }

    def retrieve(url, *, output_dir, **kwargs):
        state["calls"].append((url, kwargs))
        if url == f"{BUCKET}/metadata/{PREFIX}.json":
            data = json.dumps(metadata()).encode()
        elif url.startswith(f"{BUCKET}/{PREFIX}/{PREFIX}.xml?"):
            data = state["xml"]
        else:
            pytest.fail("Discovery must not fetch unlisted URLs or any SI file")
        path = module.Path(output_dir) / f"request-{len(state['calls'])}.part"
        path.write_bytes(data)
        return SimpleNamespace(local_path=path, final_url=url)

    monkeypatch.setattr(module, "retrieve_to_temp", retrieve)
    return source, state


def discover(source):
    return module.discover_pmc_attachments(source, doi=DOI, title=TITLE)


def test_independent_pmc_metadata_does_not_claim_a_main_pdf(official):
    source, state = official
    before = deepcopy(source)
    result = module.discover_pmc_version_attachments(
        prefix=PREFIX, doi=DOI, title=TITLE
    )
    assert result["status"] == "DISCOVERED"
    assert result["provenance"]["main_pdf_verified"] is False
    assert len(state["calls"]) == 2
    assert all(not url.split("?", 1)[0].endswith(".pdf") for url, _ in state["calls"])
    assert source == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("doi", "10.1000/other"),
        ("version", 2),
        ("is_retracted", True),
        ("is_pmc_openaccess", False),
    ],
)
def test_independent_pmc_keeps_metadata_identity_and_access_gates(
    official, field, value
):
    _, state = official
    state["metadata"][field] = value
    result = module.discover_pmc_version_attachments(
        prefix=PREFIX, doi=DOI, title=TITLE
    )
    assert result["status"] == "FAILED" and not result["items"]
    assert len(state["calls"]) == 1


def test_explicit_jats_media_mapping_excludes_ordinary_figures_without_downloading_files(
    official,
):
    source, state = official
    before = deepcopy(source)
    result = discover(source)
    assert result["status"] == "DISCOVERED" and not result["errors"]
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["url"] == f"{BUCKET}/{PREFIX}/si.pdf?md5=" + "a" * 32
    assert item["role"] == "SUPPLEMENT" and item["extension"] == ".pdf"
    assert item["expected_md5"] == "a" * 32
    assert item["evidence"]["doi"] == DOI
    assert item["page"] == f"{BUCKET}/metadata/{PREFIX}.json"
    assert len(state["calls"]) == 2
    assert source == before
    assert all(call[1]["max_redirects"] == 2 for call in state["calls"])


@pytest.mark.parametrize(
    "url",
    [
        "https://www.science.org/doi/10.1126/sciadv.aeb1911",
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC12922741/",
        "https://pmc-oa-opendata.s3.amazonaws.com.evil.test/PMC12922741.1/PMC12922741.1.pdf",
        "https://example.org/PMC12922741.1/PMC12922741.1.pdf",
        f"{BUCKET}/{PREFIX}/different.pdf",
        f"{BUCKET}/PMC12922741.2/{PREFIX}.pdf",
    ],
)
def test_non_exact_official_verified_main_origin_makes_zero_requests(official, url):
    source, state = official
    source["retrieval"]["final_url"] = url
    # A stale candidate must not override the actual non-PMC final origin.
    source["candidate"] = {"url": f"{BUCKET}/{PREFIX}/{PREFIX}.pdf"}
    assert discover(source)["status"] == "NOT_SUPPORTED"
    assert state["calls"] == []


@pytest.mark.parametrize(
    "field,value", [("status", "REGISTERED"), ("status", "UNVERIFIED")]
)
def test_unverified_main_never_enables_repository_lookups(official, field, value):
    source, state = official
    source[field] = value
    assert discover(source)["status"] == "FAILED"
    assert not state["calls"]


@pytest.mark.parametrize("changed", ["role", "identity", "doi"])
def test_wrong_main_role_identity_or_doi_is_refused_before_network(official, changed):
    source, state = official
    if changed == "role":
        source["identity_validation"]["document_role"] = "SUPPLEMENT"
    elif changed == "identity":
        source["identity_validation"]["status"] = "DECLARED"
    else:
        source["target"]["doi"] = "10.1000/other"
    assert discover(source)["status"] == "FAILED"
    assert state["calls"] == []


@pytest.mark.parametrize(
    "override",
    [
        {"doi": "10.1000/other"},
        {"doi": [DOI, "10.1000/other"]},
        {"pmcid": "PMC999"},
        {"version": 2},
        {"version": True},
        {"is_pmc_openaccess": False},
        {"is_retracted": True},
        {"title": "A different paper"},
    ],
)
def test_metadata_parent_identity_and_permission_mismatch_is_not_absence(
    official, override
):
    source, state = official
    state["metadata"].update(override)
    result = discover(source)
    assert result["status"] == "FAILED" and result["items"] == []
    assert result["errors"]
    assert len(state["calls"]) == 1


@pytest.mark.parametrize(
    "extra,title",
    [
        ('<article-id pub-id-type="doi">10.1000/other</article-id>', TITLE),
        ('<article-id pub-id-type="pmcid-ver">PMC12922741.2</article-id>', TITLE),
        ("", "A different paper"),
    ],
)
def test_ambiguous_or_wrong_jats_parent_is_rejected(official, extra, title):
    source, state = official
    state["xml"] = jats(extra_ids=extra, title=title)
    result = discover(source)
    assert result["status"] == "FAILED" and not result["items"]


def test_reference_doi_is_not_confused_with_parent_identity(official):
    source, state = official
    state["xml"] = jats(
        tail='<ref-list><ref><pub-id pub-id-type="doi">10.1000/other</pub-id><supplementary-material xlink:href="reference.pdf"/></ref></ref-list>'
    )
    assert discover(source)["status"] == "DISCOVERED"


@pytest.mark.parametrize(
    "xml_url",
    [
        "https://evil.test/article.xml",
        f"s3://other-bucket/{PREFIX}/{PREFIX}.xml?md5=" + "a" * 32,
        "s3://pmc-oa-opendata/PMC999.1/PMC999.1.xml?md5=" + "a" * 32,
        f"s3://pmc-oa-opendata/{PREFIX}/{PREFIX}.xml?md5=bad",
        f"s3://pmc-oa-opendata/{PREFIX}/{PREFIX}.xml?md5=" + "a" * 32,
    ],
)
def test_cross_origin_wrong_version_missing_or_tampered_xml_checksum_fails(
    official, xml_url
):
    source, state = official
    state["metadata"]["xml_url"] = xml_url
    assert discover(source)["status"] == "FAILED"


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.test/si.pdf",
        "../si.pdf",
        "folder/si.pdf",
        "%2e%2e%2fsi.pdf",
        "si.pdf?download=1",
    ],
)
def test_jats_external_or_unbound_links_are_not_requested(official, href):
    source, state = official
    state["xml"] = jats([href])
    result = discover(source)
    assert result["status"] == "FAILED"
    assert not result["items"] and len(state["calls"]) == 2


@pytest.mark.parametrize(
    "media",
    [
        [],
        ["https://evil.test/si.pdf"],
        [f"s3://other-bucket/{PREFIX}/si.pdf?md5=" + "a" * 32],
    ],
)
def test_missing_or_cross_domain_media_mapping_is_explicit_failure(official, media):
    source, state = official
    state["metadata"]["media_urls"] = media
    result = discover(source)
    assert result["status"] == "FAILED" and result["errors"]


def test_ambiguous_same_filename_media_is_not_first_match(official):
    source, state = official
    state["metadata"]["media_urls"] = [
        f"s3://pmc-oa-opendata/{PREFIX}/si.pdf?md5=" + checksum * 32
        for checksum in ("a", "b")
    ]
    assert discover(source)["status"] == "FAILED"


def test_multiple_files_and_roles_remain_distinct_and_duplicates_are_not_repeated(
    official,
):
    source, state = official
    state["xml"] = jats(
        [
            "si.pdf",
            "si.pdf",
            "reporting_summary.pdf",
            "source_data.xlsx",
            "peer_review.pdf",
        ]
    )
    state["metadata"]["media_urls"] = [
        f"s3://pmc-oa-opendata/{PREFIX}/{name}?md5=" + "a" * 32
        for name in (
            "si.pdf",
            "reporting_summary.pdf",
            "source_data.xlsx",
            "peer_review.pdf",
        )
    ]
    result = discover(source)
    assert result["status"] == "DISCOVERED"
    assert [row["role"] for row in result["items"]] == [
        "SUPPLEMENT",
        "REPORTING_SUMMARY",
        "SOURCE_DATA",
        "PEER_REVIEW",
    ]
    assert len(result["items"]) == 4


def test_one_broken_attachment_does_not_erase_other_discovered_links(official):
    source, state = official
    state["xml"] = jats(["si.pdf", "missing.pdf"])
    result = discover(source)
    assert result["status"] == "DISCOVERED" and result["partial"]
    assert len(result["items"]) == 1 and len(result["errors"]) == 1


def test_valid_article_without_explicit_supplement_reports_not_found(official):
    source, state = official
    state["xml"] = jats([])
    result = discover(source)
    assert result["status"] == "NOT_FOUND" and not result["errors"]


def test_network_or_challenge_failure_does_not_become_clean_absence(
    official, monkeypatch
):
    source, _ = official
    monkeypatch.setattr(
        module,
        "retrieve_to_temp",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("公开页面暂时不可用")
        ),
    )
    result = discover(source)
    assert result["status"] == "FAILED" and result["errors"]


def test_xml_entities_are_not_expanded(official):
    source, state = official
    state["xml"] = b'<!DOCTYPE article [<!ENTITY x "not allowed">]>' + jats()
    result = discover(source)
    assert result["status"] == "FAILED" and not result["items"]


def test_jats_structural_supplement_role_does_not_require_a_filename_guess(official):
    source, state = official
    state["xml"] = jats(["aeb1911_sm.pdf"]).replace(
        b"Supplementary information", b"Figs. S1 to S42 Table S1 References"
    )
    state["metadata"]["media_urls"] = [
        f"s3://pmc-oa-opendata/{PREFIX}/aeb1911_sm.pdf?md5=" + "a" * 32
    ]
    result = discover(source)
    assert result["status"] == "DISCOVERED"
    assert result["items"][0]["role"] == "SUPPLEMENT"


def test_malformed_xml_is_a_recorded_failure(official):
    source, state = official
    state["xml"] = b"<article><broken>"
    result = discover(source)
    assert result["status"] == "FAILED" and result["errors"]


def test_source_title_cannot_be_overridden_by_the_callers_other_title(official):
    source, state = official
    source["target"]["expected_title"] = "Another original source title"
    assert discover(source)["status"] == "FAILED"
    assert not state["calls"]


@pytest.mark.parametrize(
    "marked,plain",
    [
        ("Hyperpolarized <sup>13</sup>C cardiac MRI", "Hyperpolarized 13C cardiac MRI"),
        ("Binding in <i>Corynebacterium</i>", "Binding in Corynebacterium"),
        ("ABCD<sup>2</sup> score", "ABCD2 score"),
        ("Modulation by Zn<sup>2+</sup>", "Modulation by Zn2+"),
        ("<em>Apseudopsis</em> species", "Apseudopsis species"),
        ("Alpha &amp; beta", "Alpha & beta"),
        ("H<sub>2</sub>O response", "H₂O response"),
    ],
)
def test_markup_title_is_compared_as_text_without_rewriting_source(
    official, marked, plain
):
    source, state = official
    source["target"]["expected_title"] = marked
    state["metadata"]["title"] = plain
    state["xml"] = jats(title=marked)
    before = deepcopy(source)
    result = module.discover_pmc_attachments(source, doi=DOI, title=plain)
    assert result["status"] == "DISCOVERED" and not result["errors"]
    assert result["provenance"]["parent_checks"]["title"]
    assert source == before


@pytest.mark.parametrize(
    "field,value,failed",
    [
        ("title", "Different result", "title"),
        ("doi", "10.1000/other", "doi"),
        ("pmcid", "PMC999", "pmcid"),
        ("version", 2, "version"),
        ("is_pmc_openaccess", False, "open_access"),
        ("is_retracted", True, "not_retracted"),
    ],
)
def test_metadata_failure_reports_the_actual_failed_condition(
    official, field, value, failed
):
    source, state = official
    state["metadata"][field] = value
    result = discover(source)
    assert result["status"] == "FAILED" and result["errors"][0]["checks_failed"] == [
        failed
    ]
    assert len(state["calls"]) == 1


@pytest.mark.parametrize(
    "kind", ["empty_local", "caption_no_link", "only_placeholder", "other_context"]
)
def test_empty_placeholder_requires_an_explicit_resolved_sibling_in_same_context(
    official, kind
):
    source, state = official
    placeholder = '<supplementary-material content-type="local-data" id="placeholder"/>'
    if kind == "caption_no_link":
        placeholder = '<supplementary-material content-type="local-data"><caption>Unknown additional file</caption></supplementary-material>'
    if kind == "other_context":
        placeholder = "<sec><title>Another group</title>" + placeholder + "</sec>"
    state["xml"] = jats([] if kind == "only_placeholder" else ["si.pdf"]).replace(
        b"<back>", b"<back>" + placeholder.encode()
    )
    result = discover(source)
    assert bool(result["errors"]) == (kind != "empty_local")
    if kind == "empty_local":
        assert len(result["items"]) == 1
        assert result["diagnostics"][0]["status"] == "EMPTY_SUPPLEMENT_PLACEHOLDER"
    if kind == "only_placeholder":
        assert result["status"] == "FAILED" and not result["items"]


@pytest.mark.parametrize(
    "final",
    [
        "https://other.example/metadata.json",
        f"{BUCKET}/metadata/another.json",
        f"http://pmc-oa-opendata.s3.amazonaws.com/metadata/{PREFIX}.json",
    ],
)
def test_repository_evidence_may_not_redirect_to_another_object_or_origin(
    official, monkeypatch, final
):
    source, _ = official
    retrieve = module.retrieve_to_temp

    def redirected(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        result.final_url = final
        return result

    monkeypatch.setattr(module, "retrieve_to_temp", redirected)
    assert discover(source)["status"] == "FAILED"


@pytest.mark.parametrize(
    "value",
    [
        {"retrieval": []},
        {"retrieval": {"final_url": "https://[bad"}},
        {"candidate": []},
    ],
)
def test_malformed_source_origins_do_not_make_network_requests(official, value):
    _, state = official
    assert discover(value)["status"] == "NOT_SUPPORTED"
    assert not state["calls"]


def test_pmc_repository_discovery_forwards_allow_fake_ip_default_false_and_true(
    official, monkeypatch
):
    from aletheia_nexus.workbench import supplements

    source, state = official

    # Default is False for both metadata JSON and JATS XML retrieval.
    res_default = module.discover_pmc_attachments(source, doi=DOI, title=TITLE)
    assert res_default["status"] == "DISCOVERED"
    assert [kw.get("allow_fake_ip") for _, kw in state["calls"]] == [False, False]

    state["calls"].clear()
    res_true = module.discover_pmc_attachments(
        source, doi=DOI, title=TITLE, allow_fake_ip=True
    )
    assert res_true["status"] == "DISCOVERED"
    assert [kw.get("allow_fake_ip") for _, kw in state["calls"]] == [True, True]

    state["calls"].clear()
    res_version_true = module.discover_pmc_version_attachments(
        prefix=PREFIX, doi=DOI, title=TITLE, allow_fake_ip=True
    )
    assert res_version_true["status"] == "DISCOVERED"
    assert [kw.get("allow_fake_ip") for _, kw in state["calls"]] == [True, True]

    # Verify supplements.discover_supplement_candidates forwards allow_fake_ip
    # to both discover_pmc_attachments and discover_pmc_version_attachments.
    recorded: list[tuple[str, bool | None]] = []

    monkeypatch.setattr(
        module,
        "discover_pmc_attachments",
        lambda *a, **kw: (
            recorded.append(("pmc_attachments", kw.get("allow_fake_ip")))
            or {"status": "FAILED", "items": [], "errors": []}
        ),
    )
    monkeypatch.setattr(
        module,
        "discover_pmc_version_attachments",
        lambda **kw: (
            recorded.append(("pmc_version", kw.get("allow_fake_ip")))
            or {"status": "NOT_FOUND", "items": [], "errors": []}
        ),
    )
    browser = SimpleNamespace(
        page_fetch=lambda *a, **k: (_ for _ in ()).throw(ValueError("unavailable"))
    )

    supplements.discover_supplement_candidates(
        doi=DOI,
        title=TITLE,
        source_record=source,
        browser=browser,
        page_fetch=lambda *a, **k: (_ for _ in ()).throw(OSError()),
    )
    supplements.discover_supplement_candidates(
        doi=DOI,
        title=TITLE,
        source_record=source,
        browser=browser,
        page_fetch=lambda *a, **k: (_ for _ in ()).throw(OSError()),
        allow_fake_ip=True,
    )
    supplements.discover_supplement_candidates(
        doi=DOI,
        title=TITLE,
        pmc_version_prefix=PREFIX,
        browser=browser,
        page_fetch=lambda *a, **k: (_ for _ in ()).throw(OSError()),
        allow_fake_ip=True,
    )
    assert recorded == [
        ("pmc_attachments", False),
        ("pmc_version", False),
        ("pmc_attachments", True),
        ("pmc_version", True),
        ("pmc_version", True),
    ]


def test_pmc_repository_discovery_default_allow_fake_ip_preserves_four_arg_read_patch(
    official, monkeypatch
):
    source, _ = official
    metadata_bytes = json.dumps(
        {
            "doi": DOI,
            "pmcid": "PMC12922741",
            "version": 1,
            "title": TITLE,
            "is_pmc_openaccess": True,
            "is_retracted": False,
            "xml_url": f"s3://pmc-oa-opendata/{PREFIX}/{PREFIX}.xml?md5="
            + hashlib.md5(jats()).hexdigest(),
            "media_urls": [
                f"s3://pmc-oa-opendata/{PREFIX}/si.pdf?md5=" + "a" * 32,
            ],
        }
    ).encode()
    xml_bytes = jats()
    seen_urls: list[str] = []

    def four_arg_read(url, directory, maximum, timeout):
        seen_urls.append(url)
        data = metadata_bytes if url.endswith(".json") else xml_bytes
        return data, {
            "url": url,
            "final_url": url,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
        }

    monkeypatch.setattr(module, "_read", four_arg_read)
    res = module.discover_pmc_attachments(source, doi=DOI, title=TITLE)
    assert res["status"] == "DISCOVERED"
    assert len(seen_urls) == 2


LIMIT_DOI, LIMIT_PREFIX, LIMIT_TITLE = (
    "10.1000/repository",
    "PMC12345.1",
    "Fixture parent",
)


@pytest.fixture
def repository(monkeypatch):
    state = {
        "nodes": "",
        "media": [
            f"s3://pmc-oa-opendata/{LIMIT_PREFIX}/si{i:04}.pdf?md5=" + "a" * 32
            for i in range(2000)
        ],
        "reads": [],
        "url_reads": 0,
    }
    original_split = module.urlsplit

    def split(value):
        state["url_reads"] += 1
        return original_split(value)

    def read(url, *_):
        state["reads"].append(url)
        xml = (
            f'<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>'
            f'<article-id pub-id-type="doi">{LIMIT_DOI}</article-id>'
            f'<article-id pub-id-type="pmcid">PMC12345</article-id>'
            f'<article-id pub-id-type="pmcid-ver">{LIMIT_PREFIX}</article-id>'
            f"<title-group><article-title>{LIMIT_TITLE}</article-title></title-group>"
            f"</article-meta></front><back>{state['nodes']}</back></article>"
        ).encode()
        if url == f"{BUCKET}/metadata/{LIMIT_PREFIX}.json":
            payload = json.dumps(
                {
                    "doi": LIMIT_DOI,
                    "pmcid": "PMC12345",
                    "version": 1,
                    "title": LIMIT_TITLE,
                    "is_pmc_openaccess": True,
                    "is_retracted": False,
                    "xml_url": f"s3://pmc-oa-opendata/{LIMIT_PREFIX}/{LIMIT_PREFIX}.xml?md5="
                    + hashlib.md5(xml).hexdigest(),
                    "media_urls": state["media"],
                }
            ).encode()
        else:
            assert url.startswith(f"{BUCKET}/{LIMIT_PREFIX}/{LIMIT_PREFIX}.xml?md5=")
            payload = xml
        return payload, {"url": url, "sha256": hashlib.sha256(payload).hexdigest()}

    monkeypatch.setattr(module, "_read", read)
    monkeypatch.setattr(module, "urlsplit", split)
    source = {
        "status": "VERIFIED",
        "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
        "target": {"doi": LIMIT_DOI, "expected_title": LIMIT_TITLE},
        "retrieval": {"final_url": f"{BUCKET}/{LIMIT_PREFIX}/{LIMIT_PREFIX}.pdf"},
    }
    return source, state


def nodes(links):
    return "".join(
        f'<supplementary-material><media xlink:href="{name}"/></supplementary-material>'
        for name in links
    )


def test_many_unselected_media_files_are_indexed_once(repository):
    source, state = repository
    state["nodes"] = nodes([f"si{i:04}.pdf" for i in range(64)])
    result = module.discover_pmc_attachments(source, doi=LIMIT_DOI, title=LIMIT_TITLE)
    assert result["status"] == "DISCOVERED" and len(result["items"]) == 64
    assert not result["errors"] and not result["truncated"]
    assert state["url_reads"] < 3 * len(state["media"])
    assert len(state["reads"]) == 2  # Metadata + JATS, no SI request.
    assert all(item["expected_md5"] == "a" * 32 for item in result["items"])


def test_file_cap_stops_instead_of_scanning_all_remaining_links(repository):
    source, state = repository
    state["nodes"] = nodes([f"si{i:04}.pdf" for i in range(256)])
    result = module.discover_pmc_attachments(source, doi=LIMIT_DOI, title=LIMIT_TITLE)
    assert result["status"] == "PARTIAL" and result["partial"] and result["truncated"]
    assert len(result["items"]) == 64 and len(result["errors"]) == 1
    assert result["scanned_candidates"] == 65
    assert state["url_reads"] < 3 * len(state["media"])


def test_missing_file_candidates_have_a_bound_even_when_no_file_is_found(repository):
    source, state = repository
    state["nodes"] = (
        "<supplementary-material>"
        + "".join(f'<media xlink:href="missing{i:04}.pdf"/>' for i in range(300))
        + "</supplementary-material>"
    )
    result = module.discover_pmc_attachments(source, doi=LIMIT_DOI, title=LIMIT_TITLE)
    assert result["status"] == "PARTIAL" and result["truncated"]
    assert not result["items"] and result["scanned_candidates"] == 256
    assert len(result["errors"]) == 257 and len(state["reads"]) == 2
    assert state["url_reads"] < 3 * len(state["media"])


def test_empty_supplement_nodes_cannot_produce_unbounded_diagnostics(repository):
    source, state = repository
    state["nodes"] = "<supplementary-material/>" * 300
    result = module.discover_pmc_attachments(source, doi=LIMIT_DOI, title=LIMIT_TITLE)
    assert result["status"] == "PARTIAL" and result["truncated"]
    assert result["scanned_nodes"] == 256 and len(result["errors"]) == 257


def test_index_keeps_wrong_origin_conflict_for_strict_object_authorization(repository):
    source, state = repository
    state["nodes"] = nodes(["si0000.pdf"])
    state["media"][-1] = (
        "s3://foreign-bucket/another-version/si0000.pdf?md5=" + "b" * 32
    )
    result = module.discover_pmc_attachments(source, doi=LIMIT_DOI, title=LIMIT_TITLE)
    assert result["status"] == "FAILED" and not result["items"]
    assert "官方存档" in result["errors"][0]["error"]
