import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pypdf import PdfWriter

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.models import PaperMetadata
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService

DOI = "10.1000/independent"
TITLE = "Independent SI study"
PAGE = "https://www.nature.com/articles/independent"


def pdf_bytes(width=100):
    out = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    writer.write(out)
    return out.getvalue()


def metadata(doi=DOI, title=TITLE):
    return PaperMetadata(
        doi,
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
        PAGE,
    )


@pytest.fixture
def setup(tmp_path):
    library = LibraryService(tmp_path / "library")
    service = StandaloneSupplementService(library)
    calls = []
    state = {
        "html": f'<meta name="citation_doi" content="{DOI}"><a href="/si.pdf">Supplementary Information</a><a href="/table.csv">Supplementary Table</a>',
        "bodies": {
            "/si.pdf": pdf_bytes(),
            "/table.csv": b"column,value\na,1\n",
            "/review.pdf": pdf_bytes(140),
        },
    }

    def fetch(url, *, output_dir, **_):
        calls.append(url)
        path = Path(output_dir) / (uuid4().hex + ".part")
        body = state["bodies"]["/" + url.split("/")[-1].split("?")[0]]
        if isinstance(body, Exception):
            raise body
        path.write_bytes(body)
        return SimpleNamespace(
            local_path=path,
            final_url=url,
            sha256=sha256_file(path),
            content_type="application/octet-stream",
        )

    options = {
        "metadata_lookup": lambda _: metadata(),
        "pmc_lookup": lambda *_: None,
        "page_fetch": lambda *_a, **_k: SimpleNamespace(
            text=state["html"], final_url=PAGE, body_truncated=False, redirects=()
        ),
        "file_fetch": fetch,
    }
    return library, service, options, state, calls


def main_paper(library, *, doi=DOI, title=TITLE):
    path = library.root / ("main-" + uuid4().hex[:6] + ".pdf")
    path.write_bytes(pdf_bytes(220))
    register_local_pdf(path, output_dir=library.root, doi=doi, title=title)
    library.scan()
    return path


def test_no_main_download_or_fabricated_parser_identity_and_durable_reuse(setup):
    library, service, options, _, calls = setup
    first = service.acquire(DOI, **options)
    assert first["status"] == "COMPLETED" and first["si_count"] == 2
    assert first["main_status"] == "NOT_REQUESTED"
    assert library.scan()["items"] == []
    assert not list(library.root.rglob("*.acquisition.json"))
    for item in first["items"]:
        receipt = json.loads(Path(item["source_record"]).read_text("utf-8"))
        assert (
            receipt["association_status"] == "DOI_ONLY" and receipt["main_pdf"] is None
        )
        assert "parent" not in receipt and not item["parseable"]
        if Path(item["path"]).suffix == ".pdf":
            with pytest.raises((ValueError, FileNotFoundError)):
                validate_parser_input(item["path"])
    assert service.list()["pending"] == 2
    second = service.acquire(DOI, **options)
    assert [item["status"] for item in second["items"]] == ["REUSED", "REUSED"]
    assert len(calls) == 2


def test_later_binding_preserves_originals_and_becomes_reusable_pdf_si(setup):
    library, service, options, _, calls = setup
    first = service.acquire(DOI, **options)
    originals = {
        path: sha256_file(Path(path))
        for item in first["items"]
        for path in [item["path"], item["source_record"]]
    }
    main = main_paper(library)
    main_before = sha256_file(main), sha256_file(acquisition_sidecar_path(main))
    bound = service.bind(main)
    assert bound["status"] == "COMPLETED" and len(bound["items"]) == 2
    assert len(library.scan()["items"]) == 1 and service.list()["pending"] == 0
    assert originals == {path: sha256_file(Path(path)) for path in originals}
    assert main_before == (
        sha256_file(main),
        sha256_file(acquisition_sidecar_path(main)),
    )
    for item in bound["items"]:
        record = json.loads(Path(item["source"]).read_text("utf-8"))
        assert record["association_status"] == "MAIN_LINKED"
        assert record["parent"]["doi"] == DOI and record["standalone_origin"]["id"]
        if Path(item["path"]).suffix == ".pdf":
            source = validate_parser_input(library.path(item["path"]))
            assert (
                source.document_role == "SUPPLEMENT"
                and source.identity_basis != "acquisition_verified"
            )
    again = service.bind(main)
    assert all(item["import_status"] == "ALREADY_PRESENT" for item in again["items"])
    result = supplements.acquire_supplements(
        main,
        library=library,
        page_urls=[PAGE],
        page_fetch=options["page_fetch"],
        file_fetch=options["file_fetch"],
    )
    assert result["status"] == "COMPLETED" and all(
        item["status"] == "REUSED" for item in result["items"]
    )
    assert len(calls) == 2 and service.list()["pending"] == 0


@pytest.mark.parametrize("wrong", ["doi", "title"])
def test_wrong_parent_rejected_before_any_binding(setup, wrong):
    library, service, options, _, _ = setup
    first = service.acquire(DOI, **options)
    main = main_paper(
        library,
        doi="10.1000/other" if wrong == "doi" else DOI,
        title="Another study" if wrong == "title" else TITLE,
    )
    before = sha256_file(main)
    with pytest.raises(ValueError, match="does not match"):
        service.bind(main, [first["items"][0]["id"]])
    assert service.list()["pending"] == 2 and sha256_file(main) == before


def test_known_standalone_pdf_cannot_be_promoted_to_main(setup, tmp_path):
    library, service, options, _, _ = setup
    result = service.acquire(DOI, **options)
    path = next(
        item["path"] for item in result["items"] if item["path"].endswith(".pdf")
    )
    with pytest.raises(ValueError, match="SI"):
        library.import_pdf(path, title=TITLE, doi=DOI)
    with pytest.raises(ValueError, match="SI"):
        register_local_pdf(path, output_dir=tmp_path / "another", title=TITLE, doi=DOI)
    assert not list(library.root.rglob("*.acquisition.json"))


def test_one_failed_file_keeps_completed_other_file_and_receipt(setup):
    _, service, options, state, _ = setup
    state["bodies"]["/table.csv"] = OSError("network fixture")
    result = service.acquire(DOI, **options)
    assert result["status"] == "PARTIAL"
    assert [item["status"] for item in result["items"]] == ["SAVED", "FAILED"]
    assert service.list()["pending"] == 1


def test_file_limit_is_partial_and_unhandled_files_are_not_called(setup):
    _, service, options, _, calls = setup
    result = service.acquire(DOI, max_files=1, **options)
    assert result["status"] == "PARTIAL" and result["truncated"] and len(calls) == 1
    assert result["inventory"]["counts"]["by_status"] == {
        "SAVED": 1,
        "NOT_ATTEMPTED": 1,
    }
    assert result["inventory"]["entries"][1]["delivery"]["reason"] == "FILE_LIMIT"


def test_inventory_tracks_aliases_when_content_reuse_collapses_saved_rows(setup):
    _, service, options, state, _ = setup
    state["html"] = (
        f'<meta name="citation_doi" content="{DOI}"><a href="/si.pdf">Supplementary Information</a><a href="/alias.pdf">Supporting Information</a>'
    )
    state["bodies"]["/alias.pdf"] = state["bodies"]["/si.pdf"]
    first = service.acquire(DOI, **options)
    assert len(first["items"]) == 1
    assert first["inventory"]["counts"]["delivered_candidates"] == 2
    assert first["inventory"]["counts"]["unique_delivered_files"] == 1
    assert [e["delivery"]["status"] for e in first["inventory"]["entries"]] == [
        "SAVED",
        "REUSED",
    ]
    second = service.acquire(DOI, **options)
    assert second["inventory"]["counts"]["by_status"] == {"REUSED": 2}


@pytest.mark.parametrize("route", ["native", "pmc"])
def test_repository_failure_is_not_erased_by_clean_empty_article(
    setup, monkeypatch, route
):
    from aletheia_nexus.workbench import supplement_figshare, supplement_repositories

    _, service, options, state, _ = setup
    state["html"] = f'<meta name="citation_doi" content="{DOI}">'

    def failed(*_a, **_k):
        return {
            "status": "FAILED",
            "items": [],
            "errors": [{"status": "FAILED", "error": "fixture_failure"}],
        }

    monkeypatch.setattr(
        supplement_figshare if route == "native" else supplement_repositories,
        "discover_publisher_attachments"
        if route == "native"
        else "discover_pmc_attachments",
        failed,
    )
    result = service.acquire(DOI, **options)
    assert result["status"] == "FAILED"
    assert result["inventory"]["discovery"]["status"] == "INCOMPLETE"
    assert any(e["status"] == "DISCOVERY_INCOMPLETE" for e in result["errors"])


def test_bound_and_independent_inventory_share_candidate_identity_and_outcomes(setup):
    library, service, options, _, _ = setup
    independent = service.acquire(DOI, **options)
    main = main_paper(library)
    before = sha256_file(main)
    bound = supplements.acquire_supplements(
        main,
        library=library,
        page_fetch=options["page_fetch"],
        file_fetch=options["file_fetch"],
    )
    assert sha256_file(main) == before
    assert bound["status"] == "COMPLETED"
    for result in [independent, bound]:
        assert result["inventory"]["counts"]["by_status"] == {"SAVED": 2}
        assert result["inventory"]["article_completeness"] == "UNCONFIRMED"
    assert [e["id"] for e in independent["inventory"]["entries"]] == [
        e["id"] for e in bound["inventory"]["entries"]
    ]
    reused = supplements.acquire_supplements(
        main,
        library=library,
        page_fetch=options["page_fetch"],
        file_fetch=options["file_fetch"],
    )
    assert reused["inventory"]["counts"]["by_status"] == {"REUSED": 2}


def test_peer_review_is_separate_and_opt_in(setup):
    _, service, options, state, calls = setup
    state["html"] = (
        f'<meta name="citation_doi" content="{DOI}"><a href="/review.pdf">Peer review history</a>'
    )
    assert service.acquire(DOI, **options)["status"] == "SI_NOT_FOUND"
    assert not calls
    result = service.acquire(DOI, include_peer_review=True, **options)
    assert result["status"] == "COMPLETED" and result["si_count"] == 0
    assert result["items"][0]["role"] == "PEER_REVIEW"


@pytest.mark.parametrize(
    "case,expected",
    [
        ("no_links", "SI_NOT_FOUND"),
        ("network", "FAILED"),
        ("challenge", "INTERACTION_REQUIRED"),
    ],
)
def test_checked_absence_is_distinct_from_access_and_technical_failure(
    setup, case, expected
):
    _, service, options, state, calls = setup
    state["html"] = f'<meta name="citation_doi" content="{DOI}"><h1>{TITLE}</h1>'
    if case == "network":

        def failed(*_a, **_k):
            raise OSError("local fixture unavailable")

        options["page_fetch"] = failed
    elif case == "challenge":
        state["html"] += "<h1>CAPTCHA: verify you are human</h1>"
    result = service.acquire_many([DOI], **options)
    assert result["status"] == result["items"][0]["status"] == expected
    assert not calls and not service.list()["items"]


def test_bound_main_clean_si_absence_has_the_same_dedicated_status(setup):
    library, _, options, state, calls = setup
    main = main_paper(library)
    before = sha256_file(main)
    state["html"] = f'<meta name="citation_doi" content="{DOI}"><h1>{TITLE}</h1>'
    result = supplements.acquire_supplements(
        main, page_fetch=options["page_fetch"], file_fetch=options["file_fetch"]
    )
    assert result["status"] == "SI_NOT_FOUND" and not result["errors"]
    assert not calls and sha256_file(main) == before


@pytest.mark.parametrize("change", ["doi", "title"])
def test_metadata_conflict_never_downloads(setup, change):
    _, service, options, _, calls = setup
    options["metadata_lookup"] = lambda _: metadata(
        "10.1000/other" if change == "doi" else DOI,
        "Another paper" if change == "title" else TITLE,
    )
    with pytest.raises(ValueError):
        service.acquire(DOI, title=TITLE, **options)
    assert not calls


def test_file_tampering_is_reported_and_never_overwritten(setup):
    _, service, options, _, _ = setup
    first = service.acquire(DOI, **options)
    path = Path(first["items"][0]["path"])
    path.write_bytes(b"changed evidence")
    assert service.list()["warnings"]
    second = service.acquire(DOI, **options)
    assert second["status"] == "PARTIAL" and second["items"][0]["status"] == "FAILED"
    assert path.read_bytes() == b"changed evidence"


def test_receipt_traversal_is_rejected(setup):
    _, service, options, _, _ = setup
    first = service.acquire(DOI, **options)
    item = first["items"][0]
    path = Path(item["source_record"])
    data = json.loads(path.read_text("utf-8"))
    data["file_name"] = "../outside.pdf"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        service.get(item["id"])


def test_relocated_library_keeps_standalone_receipts_and_can_bind(setup, tmp_path):
    import shutil

    library, service, options, _, _ = setup
    service.acquire(DOI, **options)
    target = tmp_path / "new-drive-library"
    shutil.copytree(library.root, target)
    moved = LibraryService(target)
    service = StandaloneSupplementService(moved)
    assert service.list()["pending"] == 2
    assert service.bind(main_paper(moved))["status"] == "COMPLETED"


def test_batch_skips_bad_doi_before_network_and_cancellation_keeps_prior_data(setup):
    _, service, options, _, calls = setup
    with pytest.raises(ValueError):
        service.acquire_many([{"title": TITLE}], **options)
    assert not calls
    result = service.acquire_many([{"doi": DOI}], **options)
    assert result["status"] == "COMPLETED" and result["main_status"] == "NOT_REQUESTED"


@pytest.mark.parametrize(
    "limits",
    [
        {"max_files": 0},
        {"max_files": True},
        {"max_files": 101},
        {"max_bytes": 0},
        {"timeout": 0},
        {"timeout": float("nan")},
    ],
)
def test_invalid_limits_are_rejected_before_remote_metadata(setup, limits):
    _, service, options, _, calls = setup
    options["metadata_lookup"] = lambda _: pytest.fail(
        "invalid limits must not query metadata"
    )
    with pytest.raises(ValueError):
        service.acquire(DOI, **options, **limits)
    assert not calls


def test_cli_acquire_list_and_attach_use_shared_service_and_saved_paths(
    setup, tmp_path, monkeypatch, capsys
):
    from aletheia_nexus import si_cli
    from aletheia_nexus.cli import entrypoint
    from aletheia_nexus.storage_paths import PathPreferences, StoragePaths

    library, service, options, _, _ = setup
    service.acquire(DOI, **options)
    preferences = PathPreferences(tmp_path / "prefs")
    preferences.save(StoragePaths(library.root, library.state_dir, tmp_path / "work"))
    monkeypatch.setattr(si_cli, "PathPreferences", lambda: preferences)
    assert entrypoint(["si", "list", "--pending-only"]) == 0
    assert json.loads(capsys.readouterr().out)["pending"] == 2
    main = main_paper(library)
    assert entrypoint(["si", "attach", "--main-pdf", str(main)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "COMPLETED"
    assert entrypoint(["si", "list", "--pending-only"]) == 0
    assert json.loads(capsys.readouterr().out)["pending"] == 0
    assert entrypoint(["si", "acquire", DOI, DOI, "--title", TITLE]) == 2
    assert "--title" in capsys.readouterr().err


@pytest.fixture
def browser_setup(setup, monkeypatch):
    from aletheia_nexus.workbench import standalone_supplements, supplements_browser

    library, service, options, state, calls = setup
    events = []
    native_fetch = options.pop("file_fetch")
    options["page_fetch"] = lambda *_a, **_k: (_ for _ in ()).throw(OSError())

    class Browser:
        diagnostics = []

        def __init__(self, session, **_):
            self.session = session
            self.diagnostics = []
            self.closed = False
            state["browser"] = self

        def page_fetch(self, *_a, **_k):
            events.append("browser_page")
            if state.get("challenge"):
                self.diagnostics.append(
                    {"needs_manual_check": True, "page": PAGE, "challenge": "CAPTCHA"}
                )
                raise supplements_browser.SupplementBrowserError(
                    "attachment_interaction_required"
                )
            return SimpleNamespace(
                text=state["html"],
                final_url=PAGE,
                body_truncated=False,
                transport="browser_existing_DOM",
            )

        def file_fetch(self, url, **kwargs):
            events.append("browser_file")
            if state.get("file_challenge"):
                self.diagnostics.append(
                    {
                        "needs_manual_check": True,
                        "url": url,
                        "challenge": "AUTHENTICATION",
                    }
                )
                raise supplements_browser.SupplementBrowserError(
                    "attachment_interaction_required"
                )
            result = native_fetch(url, **kwargs)
            if state.get("wrong_host"):
                result.final_url = "https://unrelated.example/wrong.pdf"
            return result

        def close(self):
            self.closed = True
            events.append("closed")

    def blocked(*_a, **_k):
        events.append("http_file")
        raise OSError("public HTTP blocked")

    monkeypatch.setattr(supplements_browser, "SupplementBrowserTransport", Browser)
    monkeypatch.setattr(standalone_supplements, "_retrieve_official_file", blocked)
    options["browser_session"] = SimpleNamespace(pump_events=lambda *_: None)
    return library, service, options, state, calls, events


def test_independent_browser_discovery_delivery_and_durable_reuse(browser_setup):
    library, service, options, state, calls, events = browser_setup
    first = service.acquire(DOI, **options)
    assert first["status"] == "COMPLETED" and first["si_count"] == 2
    assert state["browser"].closed
    assert events.count("http_file") == events.count("browser_file") == 2
    for item in first["items"]:
        receipt = json.loads(Path(item["source_record"]).read_text("utf-8"))
        assert receipt["transport"] == "browser_session"
        assert receipt["association_status"] == "DOI_ONLY" and not item["parseable"]
    assert not library.scan()["items"]
    assert service.acquire(DOI, **options)["status"] == "COMPLETED"
    assert len(calls) == 2  # Browser discovery does not redownload existing files.


@pytest.mark.parametrize("stage", ["page", "file"])
def test_manual_continue_rechecks_in_same_task_without_requerying_metadata(
    browser_setup, stage
):
    _, service, options, state, _, _ = browser_setup
    key = "challenge" if stage == "page" else "file_challenge"
    state[key] = True
    metadata_calls, waits = [], []
    options["metadata_lookup"] = lambda _: metadata_calls.append(DOI) or metadata()

    def wait(details, *, timeout, pump):
        waits.append(details)
        assert details["paper"] == {"doi": DOI}
        assert details["source"] and timeout is None and callable(pump)
        assert details["auto_monitoring"] is False
        state[key] = False
        return "continue"

    options.update(
        context=SimpleNamespace(wait_interaction=wait, checkpoint=lambda **_: None),
        interaction_timeout=0,
    )
    result = service.acquire(DOI, **options)
    assert result["status"] == "COMPLETED" and result["si_count"] == 2
    assert len(waits) == len(metadata_calls) == 1
    assert waits[0]["stage"] == (
        "si_article_page" if stage == "page" else "si_attachment_file"
    )
    assert state["browser"].closed


@pytest.mark.parametrize("stage", ["page", "file"])
def test_manual_skip_stops_current_paper_and_keeps_interaction_status(
    browser_setup, stage
):
    _, service, options, state, calls, _ = browser_setup
    state["challenge" if stage == "page" else "file_challenge"] = True
    options.update(
        context=SimpleNamespace(
            wait_interaction=lambda *_, **__: "skip", checkpoint=lambda **_: None
        ),
        interaction_timeout=5,
    )
    result = service.acquire(DOI, **options)
    assert result["status"] == "INTERACTION_REQUIRED"
    assert result["interaction_skipped"] and not calls
    assert state["browser"].closed


@pytest.mark.parametrize("stage", ["page", "file"])
def test_cancel_during_independent_si_wait_propagates_and_cleans_up(
    browser_setup, stage
):
    from aletheia_nexus.workbench.jobs import TaskCancelled

    library, service, options, state, _, _ = browser_setup
    state["challenge" if stage == "page" else "file_challenge"] = True

    def cancelled(*_, **__):
        raise TaskCancelled("cancelled_during_interaction")

    options.update(
        context=SimpleNamespace(
            wait_interaction=cancelled, checkpoint=lambda **_: None
        ),
        interaction_timeout=5,
    )
    with pytest.raises(TaskCancelled):
        service.acquire(DOI, **options)
    assert state["browser"].closed and not service.list()["items"]
    assert not list(library.root.rglob("*.part"))


def test_browser_redirect_still_requires_official_parent_relationship(browser_setup):
    library, service, options, state, _, _ = browser_setup
    state["wrong_host"] = True
    result = service.acquire(DOI, **options)
    assert result["status"] == "FAILED" and not service.list()["items"]
    assert not list(library.root.rglob("*.part"))
    assert state["browser"].closed


def test_interaction_required_survives_batch_and_does_not_wait_without_opt_in(
    browser_setup,
):
    _, service, options, state, _, _ = browser_setup
    state["challenge"] = True
    result = service.acquire_many([DOI], **options)
    assert result["status"] == result["items"][0]["status"] == "INTERACTION_REQUIRED"
    assert not result["items"][0]["interaction_skipped"]


def test_cached_files_obey_new_smaller_byte_limit(setup):
    _, service, options, _, calls = setup
    service.acquire(DOI, **options)
    result = service.acquire(DOI, **options, max_bytes=1)
    assert result["status"] == "SKIPPED_TOO_LARGE" and result["si_count"] == 0
    assert len(calls) == 2 and len(service.list()["items"]) == 2


def test_batch_reuse_validates_only_requested_doi_once_without_global_library_sweep(
    setup, monkeypatch
):
    import hashlib

    _, service, options, state, calls = setup
    service.acquire(DOI, **options)
    original_html = state["html"]
    other = "10.1000/unrelated-cached-paper"
    state["html"] = original_html.replace(DOI, other)
    service.acquire(
        other, **{**options, "metadata_lookup": lambda _: metadata(doi=other)}
    )
    state["html"] = original_html
    original_entry = service._entry
    checked = []

    def check(record):
        checked.append(record)
        assert record.parent.name == hashlib.sha256(DOI.encode()).hexdigest()[:16]
        return original_entry(record)

    monkeypatch.setattr(service, "_entry", check)
    monkeypatch.setattr(
        service,
        "list",
        lambda: pytest.fail("acquisition must not rehash the whole library"),
    )
    monkeypatch.setattr(
        service, "get", lambda *_: pytest.fail("reuse already has a verified receipt")
    )
    result = service.acquire(DOI, **options)
    assert result["status"] == "COMPLETED" and len(checked) == 2
    assert all(item["status"] == "REUSED" for item in result["items"])
    assert len(calls) == 4


def test_binding_does_not_turn_an_identical_main_pdf_into_si(setup):
    library, service, options, _, _ = setup
    saved = service.acquire(DOI, **options)["items"]
    si = next(item for item in saved if item["filename"].endswith(".pdf"))
    source = library.root / "same-main.pdf"
    source.write_bytes(Path(si["path"]).read_bytes())
    main = register_local_pdf(source, output_dir=library.root, doi=DOI, title=TITLE)
    library.scan()
    with pytest.raises(ValueError, match="duplicates_main_article"):
        service.bind(main, [si["id"]])
    assert Path(si["path"]).is_file()


def test_oversized_http_response_is_a_policy_skip_without_browser_retry(
    setup, monkeypatch
):
    from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionTooLargeError
    from aletheia_nexus.workbench import standalone_supplements

    _, service, options, _, _ = setup
    options.pop("file_fetch")
    calls = []

    def too_large(url, **_):
        calls.append(url)
        raise AcquisitionTooLargeError("response exceeds cap")

    monkeypatch.setattr(standalone_supplements, "_retrieve_official_file", too_large)
    browser = SimpleNamespace(
        file_fetch=lambda *_a, **_k: pytest.fail("size policy must not retry in Edge")
    )
    result = service._acquire(DOI, browser=browser, **options)
    assert result["status"] == "SKIPPED_TOO_LARGE" and len(calls) == 2
    assert all(i["status"] == "SKIPPED_TOO_LARGE" for i in result["items"])
    assert not service.list()["items"]


def test_same_si_from_two_official_links_has_one_physical_entry(setup):
    _, service, options, state, calls = setup
    state["bodies"]["/table.csv"] = state["bodies"]["/si.pdf"]
    result = service.acquire(DOI, **options)
    assert result["status"] == "COMPLETED" and result["si_count"] == 1
    assert len(service.list()["items"]) == 1 and len(calls) == 2
    assert any(
        row["status"] == "DUPLICATE_ATTACHMENT_CONTENT" for row in result["diagnostics"]
    )


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True, "5"])
def test_invalid_wait_limit_is_rejected_before_network(setup, value):
    _, service, options, _, calls = setup
    options["metadata_lookup"] = lambda *_: pytest.fail("must not access network")
    with pytest.raises(ValueError):
        service.acquire(DOI, interaction_timeout=value, **options)
    assert not calls


def test_cli_browser_option_selects_only_requested_session(
    tmp_path, monkeypatch, capsys
):
    from aletheia_nexus import si_cli

    calls = []

    def acquire(self, requests, **options):
        calls.append((requests, options))
        return {"status": "INTERACTION_REQUIRED", "items": []}

    monkeypatch.setattr(StandaloneSupplementService, "acquire_many", acquire)
    assert (
        si_cli.main(
            [
                "acquire",
                DOI,
                "--library",
                str(tmp_path / "lib"),
                "--browser",
                "--browser-profile",
                "selected-profile",
                "--browser-channel",
                "msedge",
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["status"] == "INTERACTION_REQUIRED"
    config = calls[0][1]["browser_config"]
    assert config.profile_name == "selected-profile" and config.channel == "msedge"
    assert not config.headless and not config.cdp_endpoint


def test_legacy_reference_only_zip_is_neither_listed_nor_reused(setup, monkeypatch):
    from aletheia_nexus.workbench import supplement_formats

    library, service, options, state, _ = setup
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "material.suppl",
            '<p>Supplementary material is available at <a href="https://repository.example">the repository</a></p>',
        )
    state["html"] = (
        f'<meta name="citation_doi" content="{DOI}"><a href="/si.zip">Supplementary information</a>'
    )
    state["bodies"]["/si.zip"] = stream.getvalue()
    reject = supplement_formats.reject_reference_only_archive
    monkeypatch.setattr(
        supplement_formats, "reject_reference_only_archive", lambda *_: None
    )
    old = service.acquire(DOI, **options)
    assert old["status"] == "COMPLETED"
    original_path = Path(old["items"][0]["path"])
    monkeypatch.setattr(supplement_formats, "reject_reference_only_archive", reject)
    with pytest.raises(
        ValueError, match="attachment_archive_contains_only_external_references"
    ):
        service.get(old["items"][0]["id"])
    assert service.list()["items"] == []
    result = service.acquire(DOI, **options)
    assert result["status"] == "PARTIAL"
    assert result["items"][0]["status"] == "REFERENCE_ONLY"
    assert all(i["status"] not in {"SAVED", "REUSED"} for i in result["items"])
    assert original_path.exists()  # Preserve historical bytes and receipts.


def test_standalone_inventory_persistence_bind_missing_hints_and_chemical_title_normalization(
    setup,
):
    import hashlib

    library, service, options, state, _ = setup
    state["html"] = (
        f'<meta name="citation_doi" content="{DOI}">'
        '<a href="/si.pdf">Supplementary Information</a>'
        '<a href="/table.csv">Supplementary Table</a>'
        '<a href="/review.pdf">Peer review history</a>'
    )
    state["bodies"]["/table.csv"] = OSError("network error")
    first = service.acquire(DOI, **options)
    assert first["status"] == "PARTIAL"
    doi_hash = hashlib.sha256(DOI.encode()).hexdigest()[:16]
    inv_path = (
        library.root
        / "SI"
        / "independent"
        / doi_hash
        / "json"
        / f"{doi_hash}.si-inventory.json"
    )
    assert first["inventory_path"] == str(inv_path)
    assert inv_path.is_file()
    inv_json = json.loads(inv_path.read_text("utf-8"))
    assert inv_json["schema"] == "aletheia-nexus/supplement-inventory/v1"
    # list() and _verified_doi_cache() must ignore json/*.si-inventory.json without warnings.
    assert not service.list()["warnings"]
    assert not service._verified_doi_cache(DOI)[1]

    # Bind onto a main article whose title uses Unicode subscripts and collapsed spaces.
    main = main_paper(library, doi=DOI, title="CO₂   reduction on Cu₂O⁰")
    service.validate_parent(
        {
            "doi": DOI,
            "title": "CO<sub>2</sub> reduction on Cu&lt;sub&gt;2&lt;/sub&gt;O0",
            "sha256": "f" * 64,
        },
        validate_parser_input(main),
    )
    main_exact = main_paper(library, doi=DOI, title=TITLE)
    bound = service.bind(main_exact)
    assert bound["status"] == "COMPLETED"
    assert bound["si_inventory_path"] == str(inv_path)
    assert len(bound["missing_candidate_ids"]) == 2
    assert {m["status"] for m in bound["missing_items"]} == {"FAILED", "EXCLUDED"}


def _standalone_bmff_box(box_type: bytes, payload: bytes) -> bytes:
    import struct

    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _standalone_valid_mp4() -> bytes:
    return (
        _standalone_bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
        + _standalone_bmff_box(b"moov", b"\x00" * 16)
        + _standalone_bmff_box(b"mdat", b"\x00" * 16)
    )


def _standalone_valid_rar5() -> bytes:
    import struct
    import zlib

    def vint(value: int) -> bytes:
        out = bytearray()
        while True:
            c = value & 0x7F
            value >>= 7
            if value:
                out.append(c | 0x80)
            else:
                out.append(c)
                return bytes(out)

    def block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = vint(head_type) + vint(flags) + payload
        crc_region = vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    return b"Rar!\x1a\x07\x01\x00" + block(1, 0, b"\x00") + block(5, 0)


def _write_legacy_standalone_receipt(
    library,
    *,
    doi: str,
    url: str,
    filename: str,
    body: bytes,
    role: str = "SUPPLEMENT",
) -> tuple[str, Path, Path]:
    import hashlib

    from aletheia_nexus.workbench.standalone_supplements import ROOT, SCHEMA, _id

    doi_dir = library.path(ROOT / hashlib.sha256(doi.encode()).hexdigest()[:16])
    doi_dir.mkdir(parents=True, exist_ok=True)
    source_hash = hashlib.sha256(url.encode()).hexdigest()
    digest = hashlib.sha256(body).hexdigest()
    identifier = _id(doi, role, source_hash, digest)
    file_path = doi_dir / filename
    file_path.write_bytes(body)
    receipt_path = doi_dir / f"{identifier}.standalone.json"
    receipt = {
        "schema": SCHEMA,
        "id": identifier,
        "doi": doi,
        "title": TITLE,
        "association_status": "DOI_ONLY",
        "main_pdf": None,
        "role": role,
        "sha256": digest,
        "file_name": filename,
        "source_url_sha256": source_hash,
        "validation": {"parseable": False, "parser_ready": False},
    }
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return identifier, file_path, receipt_path


def test_legacy_invalid_non_zip_and_corrupt_zip_rejected_across_standalone_methods(
    setup,
):
    library, service, options, state, calls = setup
    mp4_url = "https://www.nature.com/movie.mp4"
    rar_url = "https://www.nature.com/archive.rar"
    zip_url = "https://www.nature.com/bundle.zip"
    exe_url = "https://www.nature.com/tool.exe"

    bad_records = [
        _write_legacy_standalone_receipt(
            library, doi=DOI, url=mp4_url, filename="legacy.mp4", body=b"FAKE_MP4"
        ),
        _write_legacy_standalone_receipt(
            library,
            doi=DOI,
            url=rar_url,
            filename="legacy.rar",
            body=b"Rar!\x1a\x07\x01\x00",
        ),
        _write_legacy_standalone_receipt(
            library, doi=DOI, url=zip_url, filename="legacy.zip", body=b"not a zip"
        ),
        _write_legacy_standalone_receipt(
            library, doi=DOI, url=exe_url, filename="legacy.exe", body=b"MZstub"
        ),
    ]
    snapshots = {
        p: p.read_bytes() for _, fpath, rpath in bad_records for p in (fpath, rpath)
    }

    for identifier, _, _ in bad_records:
        with pytest.raises((ValueError, zipfile.BadZipFile)):
            service.get(identifier)

    listed = service.list()
    assert listed["items"] == []
    assert len(listed["warnings"]) == 4

    cached, warnings = service._verified_doi_cache(DOI)
    assert cached == []
    assert len(warnings) == 4

    main = main_paper(library)
    for identifier, _, _ in bad_records:
        with pytest.raises((ValueError, zipfile.BadZipFile)):
            service.bind(main, [identifier])
    bound = service.bind(main)
    assert bound["status"] == "FAILED"
    assert bound["items"] == []
    assert len(bound["warnings"]) == 4

    state["html"] = (
        f'<meta name="citation_doi" content="{DOI}">'
        '<a href="/movie.mp4">Supplementary Movie 1</a>'
        '<a href="/archive.rar">Supplementary File 2</a>'
        '<a href="/bundle.zip">Supplementary Data 3</a>'
    )
    state["bodies"]["/movie.mp4"] = b"STILL_FAKE_MP4"
    state["bodies"]["/archive.rar"] = b"Rar!\x1a\x07\x01\x00"
    state["bodies"]["/bundle.zip"] = b"still not a zip"
    still_bad = service.acquire(DOI, **options)
    assert still_bad["status"] == "FAILED"
    assert [i["status"] for i in still_bad["items"]] == ["FAILED", "FAILED", "FAILED"]
    assert len(calls) == 3
    assert {p: p.read_bytes() for p in snapshots} == snapshots

    # When upstream recovers with valid payloads, new receipts/files are written cleanly.
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as archive:
        archive.writestr("data.csv", "a,b\n1,2\n")
    state["bodies"]["/movie.mp4"] = _standalone_valid_mp4()
    state["bodies"]["/archive.rar"] = _standalone_valid_rar5()
    state["bodies"]["/bundle.zip"] = zip_buf.getvalue()
    recovered = service.acquire(DOI, **options)
    assert recovered["status"] == "COMPLETED"
    assert [i["status"] for i in recovered["items"]] == ["SAVED", "SAVED", "SAVED"]
    assert all(i["parseable"] is False for i in recovered["items"])
    assert any(
        i.get("integrity_depth") == "header_verified_only" for i in recovered["items"]
    )
    assert {p: p.read_bytes() for p in snapshots} == snapshots


def test_valid_legacy_standalone_attachments_reuse_with_fresh_integrity_and_doi_only_parseable(
    setup,
):
    library, service, options, state, calls = setup
    enc_buf = io.BytesIO()
    enc_w = PdfWriter()
    enc_w.add_blank_page(width=100, height=100)
    enc_w.encrypt("secret")
    enc_w.write(enc_buf)

    mp4_id, mp4_path, mp4_rec = _write_legacy_standalone_receipt(
        library,
        doi=DOI,
        url="https://www.nature.com/movie.mp4",
        filename="valid.mp4",
        body=_standalone_valid_mp4(),
    )
    rar_id, rar_path, rar_rec = _write_legacy_standalone_receipt(
        library,
        doi=DOI,
        url="https://www.nature.com/archive.rar",
        filename="valid.rar",
        body=_standalone_valid_rar5(),
    )
    pdf_id, pdf_path, pdf_rec = _write_legacy_standalone_receipt(
        library,
        doi=DOI,
        url="https://www.nature.com/si.pdf",
        filename="valid.pdf",
        body=pdf_bytes(),
    )
    enc_id, enc_path, enc_rec = _write_legacy_standalone_receipt(
        library,
        doi=DOI,
        url="https://www.nature.com/locked.pdf",
        filename="locked.pdf",
        body=enc_buf.getvalue(),
    )
    before = {
        p: p.read_bytes()
        for p in (
            mp4_path,
            mp4_rec,
            rar_path,
            rar_rec,
            pdf_path,
            pdf_rec,
            enc_path,
            enc_rec,
        )
    }

    assert service.get(rar_id)["integrity_depth"] == "header_verified_only"
    assert service.get(enc_id)["unparseable_reason"] == "encrypted_or_empty_pdf"
    listed = service.list()
    assert {item["id"] for item in listed["items"]} == {mp4_id, rar_id, pdf_id, enc_id}
    assert all(item["parseable"] is False for item in listed["items"])

    state["html"] = (
        f'<meta name="citation_doi" content="{DOI}">'
        '<a href="/movie.mp4">Supplementary Movie 1</a>'
        '<a href="/archive.rar">Supplementary File 2</a>'
        '<a href="/si.pdf">Supplementary Information 3</a>'
        '<a href="/locked.pdf">Supplementary Information 4</a>'
    )
    reused = service.acquire(DOI, **options)
    assert reused["status"] == "COMPLETED"
    assert [item["status"] for item in reused["items"]] == ["REUSED"] * 4
    assert all(item["parseable"] is False for item in reused["items"])
    assert any(
        item["id"] == rar_id and item.get("integrity_depth") == "header_verified_only"
        for item in reused["items"]
    )
    assert any(
        item["id"] == enc_id
        and item.get("unparseable_reason") == "encrypted_or_empty_pdf"
        for item in reused["items"]
    )
    assert calls == []
    assert {p: p.read_bytes() for p in before} == before
