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


def _html_for_case(
    doi: str, links: list[tuple[str, str]], *, title: str = "Study of test materials"
) -> str:
    anchors = "".join(f'<a href="{href}">{label}</a>' for href, label in links)
    return (
        f'<html><head><meta name="citation_doi" content="{doi}">'
        f'<meta name="citation_title" content="{title}"></head>'
        f"<body>{anchors}</body></html>"
    )


@pytest.mark.parametrize(
    "scope", ["bound_acquisition", "bound_paper_ids", "standalone_si"]
)
@pytest.mark.parametrize("defect", ["unresolved_link", "host_not_covered"])
def test_e2e_discovery_incompleteness_blocks_false_completion_across_all_three_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str, defect: str
) -> None:
    """Incomplete discovery never settles as COMPLETED or SI_NOT_FOUND in any lifecycle scope."""
    from unittest.mock import patch

    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import (
        MaximizedAcquisitionResult,
        MaximizedAcquisitionStatus,
    )
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )

    doi = "10.1000/disc-matrix-1"
    extra_link = (
        ("https://external.invalid/unresolved.csv", "Supplementary Data 2")
        if defect == "unresolved_link"
        else ("https://untrusted.example.org/attachment.csv", "Supplementary Data 2")
    )
    html = _html_for_case(doi, [("/files/a.csv", "Supplementary Data 1"), extra_link])

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/disc-matrix-1",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        leaf = url.rsplit("/", 1)[-1]
        out = Path(output_dir) / f"dl_{leaf}.part"
        out.write_text(f"col,val\n{leaf},1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_bound_acquire = sup_mod.acquire_supplements
    real_standalone_acquire = st_mod.StandaloneSupplementService.acquire

    with workbench_app_context(tmp_path / f"{scope}_{defect}") as app_ctx:
        ctx = app_ctx.raw_context
        presenter = AcquirePresenter(app_ctx.lease)

        if scope == "bound_acquisition":
            paper = make_verified_paper(
                ctx.library, doi=doi, title="Discovery Matrix Paper"
            )

            def fake_main(req, *, output_dir, **_kw):
                return MaximizedAcquisitionResult(
                    request=req,
                    status=MaximizedAcquisitionStatus.VERIFIED,
                    verified_path=Path(paper["pdf_path"]),
                    sidecar_path=Path(paper["sidecar_path"]),
                    pdf_sha256=paper["pdf_sha256"],
                    sidecar_sha256=paper["sidecar_sha256"],
                )

            def controlled_bound(main_pdf, **kw):
                kw.pop("page_fetch", None)
                kw.pop("file_fetch", None)
                return real_bound_acquire(
                    main_pdf, page_fetch=fake_page, file_fetch=fake_file, **kw
                )

            monkeypatch.setattr(batch, "_acquire_item", fake_main)
            monkeypatch.setattr(sup_mod, "acquire_supplements", controlled_bound)
            prev = presenter.build_preview(doi)
            params = {
                **presenter.default_parameters(),
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "bulk_interval": 0,
            }
            wf = {**presenter.default_workflow(), "auto_parse": False}
            job = presenter.submit_paper_acquisition(
                prev["rows"], prev["request_map"], parameters=params, workflow=wf
            )
            final = wait_job(ctx.jobs, job["id"], timeout=30.0)
            assert final["status"] != "COMPLETED"
            inv_files = list(Path(ctx.library.root).rglob("*.si-inventory.json"))
            assert inv_files
            assert (
                json.loads(inv_files[0].read_text(encoding="utf-8"))["discovery"][
                    "status"
                ]
                == "INCOMPLETE"
            )
            reopen = presenter.retry_preview(final["id"])
            assert reopen["rows"][0]["category"] == "SI_INCOMPLETE"
            assert reopen["rows"][0]["can_retry"] is True

        elif scope == "bound_paper_ids":
            paper = make_verified_paper(
                ctx.library, doi=doi, title="Discovery Matrix Paper"
            )

            def controlled_bound(main_pdf, **kw):
                kw.pop("page_fetch", None)
                kw.pop("file_fetch", None)
                return real_bound_acquire(
                    main_pdf, page_fetch=fake_page, file_fetch=fake_file, **kw
                )

            monkeypatch.setattr(sup_mod, "acquire_supplements", controlled_bound)
            job = ctx.jobs.submit(
                "si_acquisition",
                "Bound paper_ids discovery incomplete",
                [paper["id"]],
                lambda task: reacquire_supplements_for_papers(
                    ctx,
                    [paper["id"]],
                    max_files=6,
                    timeout=15.0,
                    context=task,
                ),
                parameters={
                    "paper_ids": [paper["id"]],
                    "requests": [],
                    "library": str(ctx.library.root),
                },
            )
            final = wait_job(ctx.jobs, job["id"], timeout=30.0)
            assert final["status"] != "COMPLETED"
            reopen = presenter.retry_preview(final["id"])
            assert all(r.get("reason_code") != "si_invalid_doi" for r in reopen["rows"])
            assert reopen["rows"][0]["category"] == "SI_INCOMPLETE"
            assert reopen["rows"][0]["can_retry"] is True

        else:

            def fake_meta(d, title="Discovery Matrix Paper"):
                return PaperMetadata(
                    d,
                    title,
                    (),
                    None,
                    (),
                    None,
                    None,
                    None,
                    "journal-article",
                    None,
                    None,
                    None,
                    "https://www.nature.com/articles/disc-matrix-1",
                )

            def controlled_standalone(self, *a, **kw):
                return real_standalone_acquire(
                    self,
                    *a,
                    metadata_lookup=fake_meta,
                    pmc_lookup=lambda *_: None,
                    page_fetch=fake_page,
                    file_fetch=fake_file,
                    **kw,
                )

            with patch.object(
                st_mod.StandaloneSupplementService, "acquire", controlled_standalone
            ):
                job = presenter.submit_standalone_si(
                    json.dumps([{"doi": doi, "title": "Discovery Matrix Paper"}])
                )
                final = wait_job(ctx.jobs, job["id"], timeout=30.0)
                assert final["status"] != "COMPLETED"
                res_item = final["result"]["items"][0]
                assert res_item["status"] not in {"COMPLETED", "SI_NOT_FOUND"}
                reopen = presenter.retry_preview(final["id"])
                assert reopen["rows"][0]["category"] == "SI_INCOMPLETE"
                assert reopen["rows"][0]["can_retry"] is True


def test_e2e_standalone_retry_preserves_prior_errors_and_rejects_empty_page_urls_spoof(
    tmp_path: Path,
) -> None:
    """Standalone SI retry with page_urls=[] never drops prior discovery errors or spoofs EXPLICIT_PAGE_SCOPE."""
    from unittest.mock import patch

    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )

    doi = "10.1000/standalone-empty-pages"
    html = _html_for_case(
        doi,
        [
            ("/files/a.csv", "Supplementary Data 1"),
            ("https://external.invalid/unresolved.csv", "Supplementary Data 2"),
        ],
    )
    phase = 0

    def fake_meta(d, title="Empty Page Spoof"):
        return PaperMetadata(
            d,
            title,
            (),
            None,
            (),
            None,
            None,
            None,
            "journal-article",
            None,
            None,
            None,
            "https://www.nature.com/articles/empty-pages",
        )

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/empty-pages",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        out = Path(output_dir) / "dl_a.part"
        out.write_text("col,val\na,1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_acquire = st_mod.StandaloneSupplementService.acquire

    def controlled(self, *a, **kw):
        if phase == 1:
            kw["page_urls"] = []
        return real_acquire(
            self,
            *a,
            metadata_lookup=fake_meta,
            pmc_lookup=lambda *_: None,
            page_fetch=fake_page,
            file_fetch=fake_file,
            **kw,
        )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        presenter = AcquirePresenter(app_ctx.lease)
        with patch.object(st_mod.StandaloneSupplementService, "acquire", controlled):
            job = presenter.submit_standalone_si(
                json.dumps([{"doi": doi, "title": "Empty Page Spoof"}])
            )
            j1 = wait_job(ctx.jobs, job["id"], timeout=30.0)
            assert j1["status"] != "COMPLETED"
            pr = presenter.retry_preview(j1["id"])
            assert pr["rows"][0]["can_retry"] is True
            phase = 1
            child = presenter.submit_retry(
                pr,
                [pr["rows"][0]["id"]],
                parameters={"max_files": 5},
                workflow={},
                recovery_scope="si_only",
            )
            j2 = wait_job(ctx.jobs, child["id"], timeout=30.0)
            assert j2["status"] != "COMPLETED"
            assert j2["result"]["items"][0]["status"] not in {
                "COMPLETED",
                "SI_NOT_FOUND",
            }


def test_e2e_explicit_page_urls_with_clear_article_source_allows_completion(
    tmp_path: Path,
) -> None:
    """Bounded exception: explicit page_urls with CLEAR article source and full delivery completes."""
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services import supplements as sup_mod

    doi = "10.1000/bounded-explicit-scope"
    paper = make_verified_paper(tmp_path / "lib", doi=doi, title="Bounded Scope Study")
    article_url = "https://www.nature.com/articles/bounded-scope"
    html = _html_for_case(doi, [("/files/a.csv", "Supplementary Data 1")])

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html, final_url=article_url, redirects=(), body_truncated=False
        )

    def fake_file(url, output_dir, **kw):
        out = Path(output_dir) / "dl_a.part"
        out.write_text("col,val\na,1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    res = sup_mod.acquire_supplements(
        Path(paper["pdf_path"]),
        page_urls=[article_url],
        page_fetch=fake_page,
        file_fetch=fake_file,
    )
    assert res["status"] == "COMPLETED"
    inv = json.loads(Path(res["inventory_path"]).read_text(encoding="utf-8"))
    assert inv["delivery"]["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "scope", ["bound_acquisition", "bound_paper_ids", "standalone_si"]
)
@pytest.mark.parametrize("mutation", ["missing_file", "corrupt_sha", "missing_receipt"])
def test_e2e_inflight_evidence_mutation_downgrades_across_all_three_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str, mutation: str
) -> None:
    """Mutating reused file/hash/receipt during a later download blocks COMPLETED in all 3 scopes."""
    from unittest.mock import patch

    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import (
        MaximizedAcquisitionResult,
        MaximizedAcquisitionStatus,
    )
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )

    doi = "10.1000/inflight-matrix"
    html = _html_for_case(
        doi,
        [
            ("/files/a.csv", "Supplementary Data 1"),
            ("/files/b.csv", "Supplementary Data 2"),
        ],
    )
    phase = 0
    first_file: Path | None = None
    first_receipt: Path | None = None

    def mutate_first() -> None:
        assert first_file is not None and first_receipt is not None
        if mutation == "missing_file":
            first_file.unlink()
        elif mutation == "corrupt_sha":
            first_file.write_bytes(b"tampered,bytes\n99,99\n")
        else:
            first_receipt.unlink()

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/inflight-matrix",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        leaf = url.rsplit("/", 1)[-1]
        if phase == 1 and leaf == "b.csv":
            mutate_first()
        out = Path(output_dir) / f"dl_{leaf}.part"
        out.write_text(f"col,val\n{leaf},1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_bound_acquire = sup_mod.acquire_supplements
    real_standalone_acquire = st_mod.StandaloneSupplementService.acquire

    with workbench_app_context(tmp_path / f"{scope}_{mutation}") as app_ctx:
        ctx = app_ctx.raw_context
        presenter = AcquirePresenter(app_ctx.lease)

        if scope in {"bound_acquisition", "bound_paper_ids"}:
            paper = make_verified_paper(
                ctx.library, doi=doi, title="Inflight Matrix Paper"
            )
            main_pdf_sha_before = sha256_file(Path(paper["pdf_path"]))
            first = real_bound_acquire(
                Path(paper["pdf_path"]),
                library=ctx.library,
                max_files=1,
                page_fetch=fake_page,
                file_fetch=fake_file,
            )
            first_file = Path(first["items"][0]["path"])
            first_receipt = Path(first["items"][0]["source_record"])

            def controlled_bound(main_pdf, **kw):
                kw.pop("page_fetch", None)
                kw.pop("file_fetch", None)
                return real_bound_acquire(
                    main_pdf,
                    max_files=2,
                    page_fetch=fake_page,
                    file_fetch=fake_file,
                    **kw,
                )

            monkeypatch.setattr(sup_mod, "acquire_supplements", controlled_bound)
            phase = 1

            if scope == "bound_acquisition":

                def fake_main(req, *, output_dir, **_kw):
                    return MaximizedAcquisitionResult(
                        request=req,
                        status=MaximizedAcquisitionStatus.VERIFIED,
                        verified_path=Path(paper["pdf_path"]),
                        sidecar_path=Path(paper["sidecar_path"]),
                        pdf_sha256=paper["pdf_sha256"],
                        sidecar_sha256=paper["sidecar_sha256"],
                    )

                monkeypatch.setattr(batch, "_acquire_item", fake_main)
                prev = presenter.build_preview(doi)
                params = {
                    **presenter.default_parameters(),
                    "include_si": True,
                    "public_only": True,
                    "browser_enabled": False,
                    "bulk_interval": 0,
                    "max_si_files": 2,
                }
                job = presenter.submit_paper_acquisition(
                    prev["rows"],
                    prev["request_map"],
                    parameters=params,
                    workflow={**presenter.default_workflow(), "auto_parse": False},
                )
            else:
                job = ctx.jobs.submit(
                    "si_acquisition",
                    "Bound paper_ids inflight mutation",
                    [paper["id"]],
                    lambda task: reacquire_supplements_for_papers(
                        ctx, [paper["id"]], max_files=2, timeout=15.0, context=task
                    ),
                    parameters={
                        "paper_ids": [paper["id"]],
                        "requests": [],
                        "library": str(ctx.library.root),
                        "max_files": 2,
                    },
                )

            final = wait_job(ctx.jobs, job["id"], timeout=30.0)
            assert final["status"] != "COMPLETED"
            current_paper = ctx.library.get(paper["id"])
            assert current_paper is not None
            assert sha256_file(Path(current_paper["pdf_path"])) == main_pdf_sha_before
            reopen = presenter.retry_preview(final["id"])
            assert reopen["rows"][0]["category"] != "COMPLETE"
        else:

            def fake_meta(d, title="Inflight Standalone Paper"):
                return PaperMetadata(
                    d,
                    title,
                    (),
                    None,
                    (),
                    None,
                    None,
                    None,
                    "journal-article",
                    None,
                    None,
                    None,
                    "https://www.nature.com/articles/inflight-matrix",
                )

            def controlled_standalone(self, *a, **kw):
                return real_standalone_acquire(
                    self,
                    *a,
                    metadata_lookup=fake_meta,
                    pmc_lookup=lambda *_: None,
                    page_fetch=fake_page,
                    file_fetch=fake_file,
                    **kw,
                )

            with patch.object(
                st_mod.StandaloneSupplementService, "acquire", controlled_standalone
            ):
                j1 = wait_job(
                    ctx.jobs,
                    presenter.submit_standalone_si(
                        json.dumps(
                            [{"doi": doi, "title": "Inflight Standalone Paper"}]
                        ),
                        max_files=1,
                    )["id"],
                    timeout=30.0,
                )
                it0 = j1["result"]["items"][0]["items"][0]
                first_file = Path(it0["path"])
                first_receipt = Path(it0["source_record"])
                pr = presenter.retry_preview(j1["id"])
                phase = 1
                j2 = wait_job(
                    ctx.jobs,
                    presenter.submit_retry(
                        pr,
                        [pr["rows"][0]["id"]],
                        parameters={"max_files": 2},
                        workflow={},
                        recovery_scope="si_only",
                    )["id"],
                    timeout=30.0,
                )
                assert j2["status"] != "COMPLETED"
                assert j2["result"]["items"][0]["main_status"] == "NOT_REQUESTED"
                reopen = presenter.retry_preview(j2["id"])
                assert reopen["rows"][0]["category"] != "COMPLETE"


def test_e2e_standalone_file_conflict_converges_and_isolates_healthy_doi(
    tmp_path: Path,
) -> None:
    """Standalone FILE_CONFLICT preserves user bytes, delivers pending b.csv, isolates healthy DOI, and stops looping."""
    from unittest.mock import patch

    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )

    doi_bad = "10.1000/conflict-doi"
    doi_good = "10.1000/healthy-doi"
    fetched: list[str] = []

    def fake_meta(d, title=None):
        resolved_title = title or ("Bad" if d == doi_bad else "Good")
        return PaperMetadata(
            d,
            resolved_title,
            (),
            None,
            (),
            None,
            None,
            None,
            "journal-article",
            None,
            None,
            None,
            f"https://www.nature.com/articles/{d.rsplit('/', 1)[-1]}",
        )

    def fake_page(url, **kw):
        if "conflict-doi" in url:
            html = _html_for_case(
                doi_bad,
                [
                    ("/files/a.csv", "Supplementary Data 1"),
                    ("/files/b.csv", "Supplementary Data 2"),
                ],
            )
        else:
            html = _html_for_case(doi_good, [("/files/h.csv", "Supplementary Data 1")])
        return SimpleNamespace(
            text=html, final_url=url, redirects=(), body_truncated=False
        )

    def fake_file(url, output_dir, **kw):
        leaf = url.rsplit("/", 1)[-1]
        fetched.append(leaf)
        out = Path(output_dir) / f"dl_{leaf}.part"
        out.write_text(f"col,val\n{leaf},1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_acquire = st_mod.StandaloneSupplementService.acquire

    def controlled(self, *a, **kw):
        return real_acquire(
            self,
            *a,
            metadata_lookup=fake_meta,
            pmc_lookup=lambda *_: None,
            page_fetch=fake_page,
            file_fetch=fake_file,
            **kw,
        )

    with (
        workbench_app_context(tmp_path) as app_ctx,
        patch.object(st_mod.StandaloneSupplementService, "acquire", controlled),
    ):
        ctx = app_ctx.raw_context
        presenter = AcquirePresenter(app_ctx.lease)
        j1 = wait_job(
            ctx.jobs,
            presenter.submit_standalone_si(
                json.dumps(
                    [
                        {"doi": doi_bad, "title": "Bad"},
                        {"doi": doi_good, "title": "Good"},
                    ]
                ),
                max_files=1,
            )["id"],
            timeout=30.0,
        )
        bad_item = next(it for it in j1["result"]["items"] if it["doi"] == doi_bad)
        user_file = Path(bad_item["items"][0]["path"])
        user_bytes = b"user,modified\nkeep,me\n"
        user_file.write_bytes(user_bytes)

        fetched.clear()
        pr1 = presenter.retry_preview(j1["id"])
        row_bad = next(r for r in pr1["rows"] if r["doi"] == doi_bad)
        row_good = next(r for r in pr1["rows"] if r["doi"] == doi_good)
        assert row_good["category"] == "COMPLETE" and row_good["can_retry"] is False
        assert row_bad["can_retry"] is True

        j2 = wait_job(
            ctx.jobs,
            presenter.submit_retry(
                pr1,
                [row_bad["id"]],
                parameters={"max_files": 2},
                workflow={},
                recovery_scope="si_only",
            )["id"],
            timeout=30.0,
        )
        assert user_file.read_bytes() == user_bytes
        assert "a.csv" not in fetched
        assert "b.csv" in fetched
        assert j2["status"] in {"PARTIAL", "NEEDS_REVIEW"}
        assert j2["result"]["items"][0]["main_status"] == "NOT_REQUESTED"

        pr2 = presenter.retry_preview(j2["id"])
        assert pr2["rows"][0]["category"] == "NEEDS_REVIEW"
        assert pr2["rows"][0]["evidence_issue"] == "FILE_CONFLICT"
        assert pr2["rows"][0]["can_retry"] is False


def test_e2e_standalone_missing_file_network_restore_reports_saved_not_reused(
    tmp_path: Path,
) -> None:
    """Network-restored missing standalone SI file counts as SAVED, never REUSED."""
    from unittest.mock import patch

    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.core.models import PaperMetadata
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import TasksPresenter

    doi = "10.1000/missing-accounting"
    html = _html_for_case(
        doi,
        [
            ("/files/a.csv", "Supplementary Data 1"),
            ("/files/b.csv", "Supplementary Data 2"),
        ],
    )

    def fake_meta(d, title="Accounting Study"):
        return PaperMetadata(
            d,
            title,
            (),
            None,
            (),
            None,
            None,
            None,
            "journal-article",
            None,
            None,
            None,
            "https://www.nature.com/articles/missing-accounting",
        )

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html, final_url=url, redirects=(), body_truncated=False
        )

    def fake_file(url, output_dir, **kw):
        leaf = url.rsplit("/", 1)[-1]
        out = Path(output_dir) / f"dl_{leaf}.part"
        out.write_text(f"col,val\n{leaf},1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_acquire = st_mod.StandaloneSupplementService.acquire

    def controlled(self, *a, **kw):
        return real_acquire(
            self,
            *a,
            metadata_lookup=fake_meta,
            pmc_lookup=lambda *_: None,
            page_fetch=fake_page,
            file_fetch=fake_file,
            **kw,
        )

    with (
        workbench_app_context(tmp_path) as app_ctx,
        patch.object(st_mod.StandaloneSupplementService, "acquire", controlled),
    ):
        ctx = app_ctx.raw_context
        presenter = AcquirePresenter(app_ctx.lease)
        tasks_presenter = TasksPresenter(app_ctx.lease)

        j1 = wait_job(
            ctx.jobs,
            presenter.submit_standalone_si(
                json.dumps([{"doi": doi, "title": "Accounting Study"}]), max_files=1
            )["id"],
            timeout=30.0,
        )
        missing_path = Path(j1["result"]["items"][0]["items"][0]["path"])
        missing_path.unlink()

        pr = presenter.retry_preview(j1["id"])
        assert pr["rows"][0]["evidence_issue"] == "MISSING_FILE"
        assert pr["rows"][0]["can_retry"] is True
        j2 = wait_job(
            ctx.jobs,
            presenter.submit_retry(
                pr,
                [pr["rows"][0]["id"]],
                parameters={"max_files": 2},
                workflow={},
                recovery_scope="si_only",
            )["id"],
            timeout=30.0,
        )
        assert j2["status"] == "COMPLETED"
        details = tasks_presenter.job_details(j2)
        assert details["saved_count"] == 2
        assert details["reused_count"] == 0


def test_e2e_bound_corrupt_file_preserves_user_file_and_writes_numbered_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bound CORRUPT_FILE preserves user-modified SI-01 and publishes fresh numbered SI-02."""
    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )

    doi = "10.1000/bound-corrupt-slot"
    html = _html_for_case(doi, [("/files/a.csv", "Supplementary Data 1")])

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/bound-corrupt",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        out = Path(output_dir) / "dl_a.part"
        out.write_text("col,val\na,1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_acquire = sup_mod.acquire_supplements

    def controlled(main_pdf, **kw):
        kw.pop("page_fetch", None)
        kw.pop("file_fetch", None)
        return real_acquire(main_pdf, page_fetch=fake_page, file_fetch=fake_file, **kw)

    monkeypatch.setattr(sup_mod, "acquire_supplements", controlled)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(ctx.library, doi=doi, title="Bound Corrupt Slot")
        job1 = wait_job(
            ctx.jobs,
            ctx.jobs.submit(
                "si_acquisition",
                "Initial bound SI",
                [paper["id"]],
                lambda task: reacquire_supplements_for_papers(
                    ctx, [paper["id"]], context=task
                ),
                parameters={
                    "paper_ids": [paper["id"]],
                    "library": str(ctx.library.root),
                },
            )["id"],
            timeout=30.0,
        )
        assert job1["status"] == "COMPLETED"
        si_01 = Path(job1["result"]["items"][0]["items"][0]["path"])
        user_bytes = b"user,edited\ncustom,42\n"
        si_01.write_bytes(user_bytes)

        presenter = AcquirePresenter(app_ctx.lease)
        pr = presenter.retry_preview(job1["id"])
        assert pr["rows"][0]["category"] == "SI_INCOMPLETE"
        assert pr["rows"][0]["evidence_issue"] == "CORRUPT_FILE"
        assert pr["rows"][0]["can_retry"] is True

        job2 = wait_job(
            ctx.jobs,
            presenter.submit_retry(
                pr,
                [pr["rows"][0]["id"]],
                parameters={
                    **presenter.default_parameters(),
                    "include_si": True,
                    "public_only": True,
                    "browser_enabled": False,
                },
                workflow={**presenter.default_workflow(), "auto_parse": False},
                recovery_scope="si_only",
            )["id"],
            timeout=30.0,
        )
        assert job2["status"] == "COMPLETED"
        assert si_01.read_bytes() == user_bytes
        csv_files = sorted(si_01.parent.glob("*.csv"))
        assert len(csv_files) == 2


def test_e2e_utf8_truncated_parts_cleaned_and_foreign_parts_retained(
    tmp_path: Path,
) -> None:
    """Mid-UTF-8 AN .part is cleaned while foreign partial JSON & empty unregistered .part are retained."""
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services import supplements as sup_mod

    doi = "10.1000/utf8-and-foreign-parts"
    paper = make_verified_paper(tmp_path / "lib", doi=doi, title="UTF8 Cleanup Study")
    main_pdf = Path(paper["pdf_path"])
    si_json_dir = main_pdf.parent / "SI" / "json"
    si_json_dir.mkdir(parents=True, exist_ok=True)

    an_utf8_payload = json.dumps(
        {
            "schema": "aletheia-nexus/attachment-source/v1",
            "title": "Supplementary Data 1 中文实验数据",
            "sha256": "a" * 64,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    first_non_ascii = next(i for i, b in enumerate(an_utf8_payload) if b > 127)
    an_utf8_part = si_json_dir / f"an_utf8.attachment.json.{'1' * 32}.part"
    an_utf8_part.write_bytes(an_utf8_payload[: first_non_ascii + 1])

    foreign_bad = si_json_dir / f"change__notes_bad.attachment.json.{'2' * 32}.part"
    foreign_bad_bytes = b'{"schema":"external/editor","draft":"user notes'
    foreign_bad.write_bytes(foreign_bad_bytes)

    foreign_acq = si_json_dir / f"external_editor.acquisition.json.{'3' * 32}.part"
    foreign_acq_bytes = b'{"schema":"external/editor","draft":"user work'
    foreign_acq.write_bytes(foreign_acq_bytes)

    foreign_empty = si_json_dir / f"change__notes_empty.attachment.json.{'4' * 32}.part"
    foreign_empty.write_bytes(b"")

    html = _html_for_case(doi, [("/files/a.csv", "Supplementary Data 1 中文实验数据")])

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/utf8-parts",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        out = Path(output_dir) / "dl_a.part"
        out.write_text("col,val\na,1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    res1 = sup_mod.acquire_supplements(
        main_pdf, page_fetch=fake_page, file_fetch=fake_file
    )
    assert res1["status"] == "COMPLETED"
    assert not an_utf8_part.exists()
    assert foreign_bad.read_bytes() == foreign_bad_bytes
    assert foreign_acq.read_bytes() == foreign_acq_bytes
    assert foreign_empty.read_bytes() == b""
    diag_statuses = {
        d.get("status") for d in (res1.get("diagnostics") or []) if isinstance(d, dict)
    }
    assert diag_statuses & {"FOREIGN_PART_RETAINED", "UNKNOWN_TEMP_ARTIFACT"}

    res2 = sup_mod.acquire_supplements(
        main_pdf, page_fetch=fake_page, file_fetch=fake_file
    )
    assert res2["status"] == "COMPLETED"
    assert len(list((main_pdf.parent / "SI").glob("*.csv"))) == 1


def test_e2e_library_paper_ids_with_empty_requests_reopens_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-05: si_acquisition with paper_ids and requests=[] reopens & recovers without si_invalid_doi."""
    from an_testkit.library import make_verified_paper
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )
    from aletheia_nexus.workbench.web.presenters.tasks_presenter import TasksPresenter

    doi = "10.1000/paper-ids-empty-reqs"
    html = _html_for_case(
        doi,
        [
            ("/files/a.csv", "Supplementary Data 1"),
            ("/files/b.csv", "Supplementary Data 2"),
        ],
    )

    def fake_page(url, **kw):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/paper-ids",
            redirects=(),
            body_truncated=False,
        )

    def fake_file(url, output_dir, **kw):
        leaf = url.rsplit("/", 1)[-1]
        out = Path(output_dir) / f"dl_{leaf}.part"
        out.write_text(f"col,val\n{leaf},1\n", encoding="utf-8")
        return SimpleNamespace(
            local_path=out,
            sha256=sha256_file(out),
            final_url=url,
            content_type="text/csv",
        )

    real_acquire = sup_mod.acquire_supplements

    def controlled(main_pdf, **kw):
        kw.pop("page_fetch", None)
        kw.pop("file_fetch", None)
        return real_acquire(main_pdf, page_fetch=fake_page, file_fetch=fake_file, **kw)

    monkeypatch.setattr(sup_mod, "acquire_supplements", controlled)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library, doi=doi, title="Paper IDs Empty Requests"
        )
        main_sha_before = sha256_file(Path(paper["pdf_path"]))

        job1 = wait_job(
            ctx.jobs,
            ctx.jobs.submit(
                "si_acquisition",
                "Library paper_ids SI (requests=[])",
                [paper["id"]],
                lambda task: reacquire_supplements_for_papers(
                    ctx, [paper["id"]], max_files=1, timeout=15.0, context=task
                ),
                parameters={
                    "paper_ids": [paper["id"]],
                    "requests": [],
                    "library": str(ctx.library.root),
                    "max_files": 1,
                },
            )["id"],
            timeout=30.0,
        )
        assert job1["status"] == "PARTIAL"

        tasks_presenter = TasksPresenter(app_ctx.lease)
        presenter = AcquirePresenter(app_ctx.lease)
        details1 = tasks_presenter.job_details(ctx.jobs.get(job1["id"]))
        assert details1["controls"]["retry_acq"] is True

        preview = presenter.retry_preview(job1["id"])
        assert len(preview["rows"]) == 1
        row = preview["rows"][0]
        assert row.get("reason_code") != "si_invalid_doi"
        assert row.get("evidence_issue") != "INVALID_DOI"
        assert row["main_binding"]["binding_mode"] == "library_paper_id"
        assert row["category"] == "SI_INCOMPLETE"
        assert row["can_retry"] is True

        job2 = wait_job(
            ctx.jobs,
            presenter.submit_retry(
                preview,
                [row["id"]],
                parameters={
                    **presenter.default_parameters(),
                    "include_si": True,
                    "public_only": True,
                    "browser_enabled": False,
                    "max_si_files": 2,
                },
                workflow={**presenter.default_workflow(), "auto_parse": False},
                recovery_scope="si_only",
            )["id"],
            timeout=30.0,
        )
        assert job2["status"] == "COMPLETED"
        assert job2["resume_of"] == job1["id"]
        assert sha256_file(Path(paper["pdf_path"])) == main_sha_before
        assert len(list((Path(paper["pdf_path"]).parent / "SI").glob("*.csv"))) == 2
