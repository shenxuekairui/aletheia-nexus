import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from an_testkit.media import mp4_bytes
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
    assert second["status"] == "NEEDS_REVIEW"
    assert second["needs_review"] is True
    assert any(
        i.get("status") == "NEEDS_REVIEW" and i.get("reason") == "FILE_CONFLICT"
        for i in second["items"]
    )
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
    from aletheia_nexus.services.supplement_evidence import (
        verify_standalone_supplements,
    )

    original = service.acquire(DOI, **options)
    target = tmp_path / "new-drive-library"
    shutil.copytree(library.root, target)
    moved = LibraryService(target, relocations={str(library.root): str(target)})
    inventory = target / Path(original["inventory_path"]).relative_to(library.root)
    frozen = inventory.read_bytes()
    for old_available in (True, False):
        if not old_available:
            library.root.rename(tmp_path / "old-drive-offline")
        outcome = verify_standalone_supplements(
            DOI, library=moved, supplements_data=original
        )
        assert outcome["category"] == "COMPLETE", outcome["reason"]
        assert not outcome["needs_network"] and outcome["verified_local_count"] == 2
        assert inventory.read_bytes() == frozen
    receipt = target / Path(original["items"][0]["source_record"]).relative_to(
        library.root
    )
    saved = receipt.read_bytes()
    forged = json.loads(saved)
    forged["source_url_sha256"] = "0" * 64
    receipt.write_text(json.dumps(forged), encoding="utf-8")
    assert (
        verify_standalone_supplements(DOI, library=moved)["category"] == "NEEDS_REVIEW"
    )
    receipt.write_bytes(saved)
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
    return mp4_bytes()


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


# ---------------------------------------------------------------------------
# R3 / R4 / R5: Standalone SI historical preservation, persistence failure & 6 crash windows
# ---------------------------------------------------------------------------


def test_r3_standalone_inventory_preserves_verified_history_across_cancel_outage_and_limits(
    setup, monkeypatch
):
    import hashlib

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplement_interaction import SIWaitStopped
    from aletheia_nexus.workbench.jobs import TaskCancelled

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    library, service, options, state, calls = setup
    doi_hash = hashlib.sha256(DOI.encode()).hexdigest()[:16]
    inv_path = (
        library.root
        / "SI"
        / "independent"
        / doi_hash
        / "json"
        / f"{doi_hash}.si-inventory.json"
    )
    state["bodies"]["/a.csv"] = b"k,v\na,1\n"
    state["bodies"]["/b.csv"] = b"k,v\nb,2\n"
    state["bodies"]["/c.csv"] = b"k,v\nc,3\n"
    base_fetch = options["file_fetch"]

    def run_step(*, names="abc", stop=None, limit=5):
        fetched = []

        def page_fetch(*_a, **_k):
            if stop == "discovery":
                raise SIWaitStopped(TaskCancelled("standalone_discovery_cancel"))
            if stop == "offline":
                raise TimeoutError("standalone_outage")
            links = "".join(
                f'<a href="/{ch}.csv">Supplementary Data {i + 1}</a>'
                for i, ch in enumerate(names)
            )
            return SimpleNamespace(
                text=f'<meta name="citation_doi" content="{DOI}">{links}',
                final_url=PAGE,
                body_truncated=False,
                redirects=(),
            )

        def file_fetch(url, *, output_dir, **_k):
            leaf = url.rsplit("/", 1)[-1]
            fetched.append(leaf)
            if len(fetched) == stop:
                raise SIWaitStopped(TaskCancelled("standalone_file_cancel"))
            return base_fetch(url, output_dir=output_dir)

        step_opts = {
            **options,
            "page_fetch": page_fetch,
            "file_fetch": file_fetch,
            "max_files": limit,
        }
        try:
            res = service.acquire(DOI, **step_opts)
            status = res["status"]
        except TaskCancelled:
            status = "TaskCancelled"
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        return status, fetched, inv

    assert run_step(stop=2)[0] == "TaskCancelled"
    st2, _f2, inv2 = run_step(stop="discovery")
    assert st2 == "TaskCancelled"
    assert inv2["counts"]["unique_delivered_files"] == 1
    assert inv2["delivery"]["status"] == "PARTIAL"
    assert inv2["delivery"]["stop_reason"] == "CANCELLED"

    st3, f3, inv3 = run_step()
    assert st3 == "COMPLETED"
    assert f3 == ["b.csv", "c.csv"]
    assert inv3["counts"]["unique_delivered_files"] == 3

    st4, _f4, inv4 = run_step(stop="offline")
    assert st4 == "FAILED"
    assert inv4["counts"]["unique_delivered_files"] == 3
    assert inv4["delivery"]["status"] == "PARTIAL"
    assert inv4["delivery"]["stop_reason"] is not None

    st5, f5, _inv5 = run_step()
    assert st5 == "COMPLETED" and f5 == []

    st6, _f6, inv6 = run_step(stop="discovery")
    assert st6 == "TaskCancelled"
    assert inv6["counts"]["unique_delivered_files"] == 3
    assert inv6["delivery"]["status"] == "PARTIAL"

    st7, _f7, inv7 = run_step(names="")
    assert st7 != "COMPLETED"
    assert inv7["counts"]["unique_delivered_files"] == 3

    st8, f8, inv8 = run_step(names="cba", limit=1)
    assert f8 == []
    assert inv8["counts"]["unique_delivered_files"] == 3


def test_r4_standalone_persistence_incomplete_and_acquire_many_cancel_write_fail(
    tmp_path, monkeypatch
):
    from dataclasses import asdict

    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplement_interaction import SIWaitStopped
    from aletheia_nexus.workbench.jobs import TaskCancelled

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        svc = StandaloneSupplementService(ctx.library)
        html = f'<meta name="citation_doi" content="{DOI}"><a href="/a.csv">Supplementary Data 1</a><a href="/b.csv">Supplementary Data 2</a>'
        dl_calls = []

        def page_fetch(*_a, **_k):
            return SimpleNamespace(
                text=html, final_url=PAGE, body_truncated=False, redirects=()
            )

        def file_fetch(url, *, output_dir, **_k):
            leaf = url.rsplit("/", 1)[-1]
            dl_calls.append(leaf)
            p = Path(output_dir) / f".{leaf}.{uuid4().hex[:5]}.part"
            p.write_text(f"k,v\n{leaf[0]},1\n", encoding="utf-8")
            return SimpleNamespace(
                local_path=p,
                final_url=url,
                sha256=sha256_file(p),
                content_type="text/csv",
            )

        orig_atomic = st_mod.atomic_json

        def deny_inv(path, *args, **kwargs):
            if str(path).endswith(".si-inventory.json"):
                raise PermissionError("standalone write denied")
            return orig_atomic(path, *args, **kwargs)

        monkeypatch.setattr(st_mod, "atomic_json", deny_inv)
        res_fail = svc.acquire(
            DOI,
            metadata_lookup=lambda _: metadata(),
            pmc_lookup=lambda *_: None,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
        )
        assert res_fail["status"] == "PERSISTENCE_INCOMPLETE"
        assert res_fail["inventory_path"] is None
        assert res_fail["inventory_persisted"] is False
        assert res_fail["inventory"]["delivery"]["persisted"] is False

        # Batch rollup in acquire_many must downgrade PERSISTENCE_INCOMPLETE to PARTIAL
        batch_res = svc.acquire_many(
            [DOI],
            metadata_lookup=lambda _: metadata(),
            pmc_lookup=lambda *_: None,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
        )
        assert batch_res["status"] == "PARTIAL"

        # Restore permission -> recovers COMPLETED with 0 re-downloads
        monkeypatch.setattr(st_mod, "atomic_json", orig_atomic)
        dl_calls.clear()
        res_ok = svc.acquire(
            DOI,
            metadata_lookup=lambda _: metadata(),
            pmc_lookup=lambda *_: None,
            page_fetch=page_fetch,
            file_fetch=file_fetch,
        )
        assert res_ok["status"] == "COMPLETED"
        assert res_ok["inventory_persisted"] is True
        assert dl_calls == []

        # Combined TaskCancelled + inventory write denial inside TaskManager must not read stale Run 1 inventory
        doi_cancel = "10.1000/r4-standalone-cancel-write"
        html_cancel = f'<meta name="citation_doi" content="{doi_cancel}"><a href="/a.csv">Supplementary Data 1</a><a href="/b.csv">Supplementary Data 2</a>'

        def cancel_page_fetch(*_a, **_k):
            return SimpleNamespace(
                text=html_cancel, final_url=PAGE, body_truncated=False, redirects=()
            )

        # Run 1 writes a stale inventory with a.csv saved
        def r1_fetch(url, *, output_dir, **_k):
            if url.endswith("a.csv"):
                return file_fetch(url, output_dir=output_dir)
            raise SIWaitStopped(TaskCancelled("r1_stop"))

        with pytest.raises(TaskCancelled):
            svc.acquire(
                doi_cancel,
                metadata_lookup=lambda d: metadata(doi=d),
                pmc_lookup=lambda *_: None,
                page_fetch=cancel_page_fetch,
                file_fetch=r1_fetch,
            )

        # Run 2: deny inventory write AND cancel on b.csv -> must NOT fall back to Run 1 stale inventory
        monkeypatch.setattr(st_mod, "atomic_json", deny_inv)
        req = PaperRequest(doi=doi_cancel, title=TITLE)

        def cancel_fetch(url, *, output_dir, **_k):
            raise SIWaitStopped(TaskCancelled("standalone_cancel_write_denied"))

        job = ctx.jobs.submit(
            "si_acquisition",
            "Standalone cancel + write failure",
            [asdict(req)],
            lambda task: svc.acquire_many(
                [req],
                context=task,
                metadata_lookup=lambda d: metadata(doi=d),
                pmc_lookup=lambda *_: None,
                page_fetch=cancel_page_fetch,
                file_fetch=cancel_fetch,
            ),
        )
        receipt = wait_job(ctx.jobs, job["id"])
        assert receipt["status"] == "CANCELLED"
        rec = receipt["records"][0]
        assert rec["inventory_persisted"] is False
        assert rec["inventory_path"] is None
        assert rec["inventory"]["delivery"]["persisted"] is False
        assert any(
            d.get("status") == "SI_INVENTORY_WRITE_FAILED"
            for d in (rec.get("diagnostics") or [])
        )


_R5_STANDALONE_RUNNER = r"""
import hashlib, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.models import PaperMetadata
from aletheia_nexus.services import standalone_supplements as st_mod
from aletheia_nexus.services import supplement_figshare, supplement_repositories
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService

supplement_repositories.discover_pmc_attachments = lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []}
supplement_figshare.discover_publisher_attachments = lambda **_k: {"status": "NOT_FOUND", "items": [], "errors": [], "diagnostics": []}

base = Path(sys.argv[1])
case = sys.argv[2]
step = sys.argv[3]
doi = "10.1000/r5-standalone-crash"
lib = LibraryService(base)
svc = StandaloneSupplementService(lib)
events = []

def keep(stage):
    (base / f"result-{step}.json").write_text(json.dumps({"stage": stage, "events": events}), encoding="utf-8")

def crash_if(target_case, *, when_step="first"):
    if step == when_step and case == target_case:
        keep(target_case)
        os._exit(73)

def page_fetch(*_a, **_k):
    html = (
        f'<meta name="citation_doi" content="{doi}">'
        '<a href="/files/a.csv">Supplementary Data 1</a>'
        '<a href="/files/b.csv">Supplementary Data 2</a>'
    )
    return SimpleNamespace(text=html, final_url="https://www.nature.com/articles/r5s", redirects=(), body_truncated=False)

def file_fetch(url, output_dir, **_k):
    leaf = url.rsplit("/", 1)[-1]
    events.append(leaf)
    part = Path(output_dir) / f".{leaf}.{uuid4().hex[:6]}.part"
    part.write_text(f"label,n\n{leaf[0]},1\n", encoding="utf-8")
    if leaf == "a.csv":
        crash_if("during_temp")
    if leaf == "b.csv":
        crash_if("second_file")
        if case == "crash_in_recovery":
            crash_if("crash_in_recovery", when_step="retry")
    return SimpleNamespace(local_path=part, sha256=sha256_file(part), final_url=url, content_type="text/csv")

orig_publish = LibraryService._publish_import
orig_atomic = st_mod.atomic_json
orig_write_journal = st_mod._write_journal_json

def wrapped_publish(self, pairs):
    if len(pairs) == 2 and str(pairs[1][1]).endswith(".standalone.json"):
        # Publish data target only first so pre_receipt leaves target without receipt
        out = orig_publish(self, [pairs[0]])
        crash_if("pre_receipt")
        out2 = orig_publish(self, [pairs[1]])
        crash_if("post_receipt")
        return out + out2
    return orig_publish(self, pairs)

def wrapped_atomic(path, data, *a, **k):
    if str(path).endswith(".si-inventory.json"):
        unique = (data.get("counts") or {}).get("unique_delivered_files")
        if unique == 1:
            crash_if("pre_progress")
        if unique == 2:
            crash_if("during_inventory")
    return orig_atomic(path, data, *a, **k)

meta = lambda _d: PaperMetadata(doi, "R5 Standalone", (), None, (), None, None, None, "journal-article", None, None, None, "https://www.nature.com/articles/r5s")

with (
    patch.object(LibraryService, "_publish_import", wrapped_publish),
    patch.object(st_mod, "atomic_json", wrapped_atomic),
):
    out = svc.acquire(doi, metadata_lookup=meta, pmc_lookup=lambda *_: None, page_fetch=page_fetch, file_fetch=file_fetch)
keep(out["status"])
"""


@pytest.mark.parametrize(
    "window",
    [
        "during_temp",
        "pre_receipt",
        "post_receipt",
        "pre_progress",
        "second_file",
        "during_inventory",
        "crash_in_recovery",
    ],
)
def test_r5_standalone_all_six_crash_windows_converge_without_duplicates(
    tmp_path, window
):
    import hashlib
    import os
    import subprocess
    import sys

    runner = tmp_path / "r5_standalone_runner.py"
    runner.write_text(_R5_STANDALONE_RUNNER, encoding="utf-8")
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    doi = "10.1000/r5-standalone-crash"
    doi_hash = hashlib.sha256(doi.encode()).hexdigest()[:16]

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)

    first_case = "pre_receipt" if window == "crash_in_recovery" else window
    proc1 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), first_case, "first"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc1.returncode == 73, proc1.stderr

    indep_dir = lib_dir / "SI" / "independent" / doi_hash
    if window == "during_temp":
        assert not list(indep_dir.glob("*.part"))
        assert list((indep_dir / "json" / ".staging").rglob("*.part"))

    if window == "crash_in_recovery":
        proc_mid = subprocess.run(
            [sys.executable, str(runner), str(lib_dir), "crash_in_recovery", "retry"],
            env=env,
            timeout=30,
            capture_output=True,
            text=True,
        )
        assert proc_mid.returncode == 73, proc_mid.stderr

    proc2 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), "done", "retry"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert (
        json.loads((lib_dir / "result-retry.json").read_text(encoding="utf-8"))["stage"]
        == "COMPLETED"
    )

    proc3 = subprocess.run(
        [sys.executable, str(runner), str(lib_dir), "done", "repeat"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc3.returncode == 0, proc3.stderr
    info3 = json.loads((lib_dir / "result-repeat.json").read_text(encoding="utf-8"))
    assert info3["stage"] == "COMPLETED"
    assert info3["events"] == []

    csv_files = sorted(indep_dir.glob("*.csv"))
    unique_shas = {sha256_file(p) for p in csv_files}
    receipts = sorted(indep_dir.glob("*.standalone.json"))
    inv = json.loads(
        (indep_dir / "json" / f"{doi_hash}.si-inventory.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(csv_files) == 2
    assert len(unique_shas) == 2
    assert len(receipts) == 2
    assert inv["counts"]["unique_delivered_files"] == 2
    assert not list(indep_dir.rglob("*.part"))
    commits_dir = indep_dir / "json" / ".commits"
    assert not list(commits_dir.glob("*.commit.json")) if commits_dir.exists() else True


def test_r4_standalone_acquire_many_zero_files_write_failure_stays_failed(
    tmp_path, monkeypatch
):
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.services import supplement_figshare, supplement_repositories

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    orig_atomic = st_mod.atomic_json

    def deny_inv(path, *args, **kwargs):
        if str(path).endswith(".si-inventory.json"):
            raise PermissionError("standalone zero-file write denied")
        return orig_atomic(path, *args, **kwargs)

    monkeypatch.setattr(st_mod, "atomic_json", deny_inv)

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    html = f'<meta name="citation_doi" content="{DOI}"><a href="/only.csv">Supplementary Data 1</a>'

    def page_fetch(*_a, **_k):
        return SimpleNamespace(
            text=html, final_url=PAGE, body_truncated=False, redirects=()
        )

    def failing_file_fetch(*_a, **_k):
        raise TimeoutError("download_failed")

    batch = svc.acquire_many(
        [DOI],
        metadata_lookup=lambda _: metadata(),
        pmc_lookup=lambda *_: None,
        page_fetch=page_fetch,
        file_fetch=failing_file_fetch,
    )
    assert len(batch["items"]) == 1
    item = batch["items"][0]
    assert item["status"] == "FAILED"
    assert item["inventory_persisted"] is False
    assert batch["status"] == "FAILED"
    assert batch["persistence_incomplete"] is False


def test_r4_standalone_si_wait_stopped_cancel_with_write_failure_attaches_persistence_error(
    tmp_path, monkeypatch
):
    from dataclasses import asdict

    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services import standalone_supplements as st_mod
    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplement_interaction import SIWaitStopped
    from aletheia_nexus.workbench.jobs import TaskCancelled

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    orig_atomic = st_mod.atomic_json

    def deny_inv(path, *args, **kwargs):
        if str(path).endswith(".si-inventory.json"):
            raise PermissionError("denied during SIWaitStopped")
        return orig_atomic(path, *args, **kwargs)

    monkeypatch.setattr(st_mod, "atomic_json", deny_inv)

    html = f'<meta name="citation_doi" content="{DOI}"><a href="/a.csv">Supplementary Data 1</a>'

    def page_fetch(*_a, **_k):
        return SimpleNamespace(
            text=html, final_url=PAGE, body_truncated=False, redirects=()
        )

    def stop_file_fetch(*_a, **_k):
        raise SIWaitStopped(AcquisitionCancelledError("user_cancelled_per_file_loop"))

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        svc = StandaloneSupplementService(ctx.library)

        with pytest.raises(TaskCancelled) as exc_info:
            svc.acquire(
                DOI,
                metadata_lookup=lambda _: metadata(),
                pmc_lookup=lambda *_: None,
                page_fetch=page_fetch,
                file_fetch=stop_file_fetch,
            )
        assert exc_info.value.inventory_persisted is False
        assert (
            exc_info.value.si_persistence_error["status"] == "SI_INVENTORY_WRITE_FAILED"
        )

        req = PaperRequest(doi=DOI, title=TITLE)
        job = ctx.jobs.submit(
            "si_acquisition",
            "Standalone SIWaitStopped(AcquisitionCancelledError) + write failure",
            [asdict(req)],
            lambda task: svc.acquire_many(
                [req],
                context=task,
                metadata_lookup=lambda _: metadata(),
                pmc_lookup=lambda *_: None,
                page_fetch=page_fetch,
                file_fetch=stop_file_fetch,
            ),
        )
        receipt = wait_job(ctx.jobs, job["id"])
        assert receipt["status"] == "CANCELLED"
        rec = receipt["records"][0]
        assert rec["inventory_persisted"] is False
        assert rec["inventory_path"] is None
        assert rec["inventory_error"]["status"] == "SI_INVENTORY_WRITE_FAILED"
        assert any(
            d.get("status") == "SI_INVENTORY_WRITE_FAILED"
            for d in (rec.get("diagnostics") or [])
        )


def test_m2_standalone_recover_incomplete_commits_and_conflict_preserved(tmp_path):
    import hashlib

    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.standalone_supplements import (
        _COMMIT_SCHEMA,
        ROOT,
        SCHEMA,
        _id,
    )

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    doi_hash = hashlib.sha256(DOI.encode("utf-8")).hexdigest()[:16]
    si_dir = lib.path(ROOT) / doi_hash
    records_dir = si_dir / "json"
    commits_dir = records_dir / ".commits"
    commits_dir.mkdir(parents=True, exist_ok=True)

    # 1. Incomplete commit with missing .standalone.json receipt -> atomically repaired & temps cleaned
    f_ok = si_dir / "SI-01.csv"
    f_ok.write_text("k,v\nrepaired,1\n", encoding="utf-8")
    ok_sha = sha256_file(f_ok)
    url_sha_ok = hashlib.sha256(b"https://example.org/si-01.csv").hexdigest()
    id_ok = _id(DOI, "SUPPLEMENT", url_sha_ok, ok_sha)
    ok_receipt = si_dir / f"{id_ok}.standalone.json"
    ok_payload = {
        "schema": SCHEMA,
        "association_status": "DOI_ONLY",
        "id": id_ok,
        "doi": DOI,
        "title": None,
        "file_name": f_ok.name,
        "label": "Supplementary Data 1",
        "role": "SUPPLEMENT",
        "sha256": ok_sha,
        "source_url_sha256": url_sha_ok,
    }
    part_ok = records_dir / ".staging" / "run1" / ".SI-01.csv.part"
    part_ok.parent.mkdir(parents=True, exist_ok=True)
    part_ok.write_text("stale-part", encoding="utf-8")
    temps_file = records_dir / ".si-temps.json"
    temps_file.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/supplement-temps/v1",
                "entries": {
                    "run1": {
                        "staging_dir": str(part_ok.parent),
                        "temp_paths": [str(part_ok)],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    commit_ok = commits_dir / "c1.commit.json"
    commit_ok.write_text(
        json.dumps(
            {
                "schema": _COMMIT_SCHEMA,
                "commit_id": "c1",
                "stage": "PREPARED",
                "doi": DOI,
                "id": id_ok,
                "target_path": str(f_ok),
                "receipt_path": str(ok_receipt),
                "temp_path": str(part_ok),
                "sha256": ok_sha,
                "role": "SUPPLEMENT",
                "source_url_sha256": url_sha_ok,
                "receipt": ok_payload,
            }
        ),
        encoding="utf-8",
    )

    # 2. Existing valid .standalone.json receipt conflicting with .commit.json -> preserved with CONFLICT_PRESERVED
    f_conf = si_dir / "SI-02.csv"
    f_conf.write_text("k,v\nconflict,2\n", encoding="utf-8")
    conf_sha = sha256_file(f_conf)
    url_sha_conf = hashlib.sha256(b"https://example.org/si-02.csv").hexdigest()
    id_conf = _id(DOI, "SUPPLEMENT", url_sha_conf, conf_sha)
    conf_receipt = si_dir / f"{id_conf}.standalone.json"
    orig_receipt_payload = {
        "schema": SCHEMA,
        "association_status": "DOI_ONLY",
        "id": _id(DOI, "PEER_REVIEW", url_sha_conf, conf_sha),
        "doi": DOI,
        "title": None,
        "file_name": f_conf.name,
        "label": "Original Receipt",
        "role": "PEER_REVIEW",
        "sha256": conf_sha,
        "source_url_sha256": url_sha_conf,
    }
    conf_receipt.write_text(json.dumps(orig_receipt_payload), encoding="utf-8")
    commit_conf = commits_dir / "c2.commit.json"
    commit_conf.write_text(
        json.dumps(
            {
                "schema": _COMMIT_SCHEMA,
                "commit_id": "c2",
                "stage": "PREPARED",
                "doi": DOI,
                "id": id_conf,
                "target_path": str(f_conf),
                "receipt_path": str(conf_receipt),
                "temp_path": str(part_ok),
                "sha256": conf_sha,
                "role": "SUPPLEMENT",
                "source_url_sha256": url_sha_conf,
                "receipt": {
                    **orig_receipt_payload,
                    "id": id_conf,
                    "role": "SUPPLEMENT",
                    "label": "Should Not Overwrite",
                },
            }
        ),
        encoding="utf-8",
    )

    diags: list[dict] = []
    svc._recover_incomplete_commits(DOI, doi_hash, si_dir, records_dir, diags)
    assert ok_receipt.is_file()
    assert json.loads(ok_receipt.read_text(encoding="utf-8"))["sha256"] == ok_sha
    assert not commit_ok.exists()
    assert not part_ok.exists()

    # Conflicting receipt must NOT be overwritten; commit marked CONFLICT_PRESERVED
    assert json.loads(conf_receipt.read_text(encoding="utf-8")) == orig_receipt_payload
    assert (
        json.loads(commit_conf.read_text(encoding="utf-8"))["stage"]
        == "CONFLICT_PRESERVED"
    )
    assert any(
        d.get("status") == "UNPROVEN_COMMIT_ARTIFACT"
        and d.get("reason") in {"RECEIPT_MISMATCH", "conflicting_receipt_preserved"}
        for d in diags
    )


def test_m2_standalone_acquire_title_equals_doi_and_preflight_needs_review_stop(
    tmp_path,
):
    import hashlib

    from aletheia_nexus.services.library import LibraryService
    from aletheia_nexus.services.standalone_supplements import ROOT, SCHEMA

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)

    # 1. title == DOI is normalized safely without title-conflict rejection
    res = svc.acquire(
        DOI,
        title=DOI,
        metadata_lookup=lambda _: metadata(),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=f'<meta name="citation_doi" content="{DOI}"><div>No SI</div>',
            final_url=PAGE,
            body_truncated=False,
            redirects=(),
        ),
        file_fetch=lambda *_a, **_k: pytest.fail("no files expected"),
    )
    assert res["status"] == "SI_NOT_FOUND"

    # 2. Pre-flight NEEDS_REVIEW stops before any network lookup (tampered receipt DOI mismatch)
    doi_nr = "10.1000/standalone-nr-preflight"
    doi_hash = hashlib.sha256(doi_nr.encode("utf-8")).hexdigest()[:16]
    si_dir = lib.path(ROOT) / doi_hash
    si_dir.mkdir(parents=True, exist_ok=True)
    f_nr = si_dir / "SI-01.csv"
    f_nr.write_text("a,b\n1,2\n", encoding="utf-8")
    (si_dir / "si_bad.standalone.json").write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "association_status": "DOI_ONLY",
                "id": "si_bad",
                "doi": "10.1000/different-doi",
                "file_name": f_nr.name,
                "role": "SUPPLEMENT",
                "sha256": "0" * 64,
                "source_url_sha256": "1" * 64,
            }
        ),
        encoding="utf-8",
    )

    nr_res = svc.acquire(
        doi_nr,
        metadata_lookup=lambda *_a, **_k: pytest.fail(
            "must not lookup metadata on NEEDS_REVIEW"
        ),
        pmc_lookup=lambda *_a, **_k: pytest.fail("must not lookup pmc on NEEDS_REVIEW"),
        page_fetch=lambda *_a, **_k: pytest.fail("must not fetch page on NEEDS_REVIEW"),
        file_fetch=lambda *_a, **_k: pytest.fail(
            "must not download file on NEEDS_REVIEW"
        ),
    )
    assert nr_res["status"] == "NEEDS_REVIEW"
    assert nr_res["needs_review"] is True


def test_m2_standalone_recover_many_local_rebuild_partial_network_and_mixed_batch(
    tmp_path, monkeypatch
):
    import hashlib
    from dataclasses import replace

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.standalone_supplements import ROOT, SCHEMA, _id

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)

    def _seed_standalone(doi_val: str, name: str, text: str, url: str):
        dh = hashlib.sha256(doi_val.encode("utf-8")).hexdigest()[:16]
        sdir = lib.path(ROOT) / dh
        sdir.mkdir(parents=True, exist_ok=True)
        fpath = sdir / name
        fpath.write_text(text, encoding="utf-8")
        fsha = sha256_file(fpath)
        usha = hashlib.sha256(url.encode("utf-8")).hexdigest()
        rid = _id(doi_val, "SUPPLEMENT", usha, fsha)
        rpath = sdir / f"{rid}.standalone.json"
        rpath.write_text(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "association_status": "DOI_ONLY",
                    "id": rid,
                    "doi": doi_val,
                    "title": None,
                    "file_name": name,
                    "label": "Supplementary Data 1",
                    "role": "SUPPLEMENT",
                    "sha256": fsha,
                    "source_url_sha256": usha,
                }
            ),
            encoding="utf-8",
        )
        return dh, sdir, fpath, fsha, rpath

    # DOI 1: PERSISTENCE_INCOMPLETE with complete prior_inventory -> zero-network local rebuild
    doi_rebuild = "10.1000/recover-local-rebuild"
    dh1, dir1, f1, f1_sha, r1 = _seed_standalone(
        doi_rebuild, "SI-01.csv", "a,b\n1,2\n", "https://example.org/r1.csv"
    )
    prior1 = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": doi_rebuild,
        "discovery": {"status": "CHECKED", "sources": ["publisher_html"]},
        "delivery": {
            "status": "COMPLETED",
            "persisted": False,
            "all_selected_candidates_delivered": True,
        },
        "counts": {
            "selected_candidates": 1,
            "delivered_candidates": 1,
            "unique_delivered_files": 1,
        },
        "entries": [
            {
                "id": "cand-1",
                "role": "SUPPLEMENT",
                "label": "Supplementary Data 1",
                "delivery": {
                    "status": "SAVED",
                    "path": str(f1),
                    "sha256": f1_sha,
                    "source_record": str(r1),
                },
            }
        ],
    }

    rebuilt_batch = svc.recover_many(
        [{"doi": doi_rebuild, "title": doi_rebuild}],
        prior_inventories={doi_rebuild: prior1},
        page_fetch=lambda *_a, **_k: pytest.fail(
            "offline rebuild must not hit network"
        ),
        file_fetch=lambda *_a, **_k: pytest.fail(
            "offline rebuild must not hit network"
        ),
    )
    assert rebuilt_batch["status"] == "COMPLETED"
    assert rebuilt_batch["main_status"] == "NOT_REQUESTED"
    assert rebuilt_batch["association_status"] == "DOI_ONLY"
    assert rebuilt_batch["reused_count"] == 1
    assert rebuilt_batch["saved_count"] == 0
    assert rebuilt_batch["inventory_rebuilt"] is True
    assert rebuilt_batch["needs_network"] is False
    assert rebuilt_batch["items"][0]["inventory_rebuilt"] is True
    assert (dir1 / "json" / f"{dh1}.si-inventory.json").is_file()

    # DOI 2: Incomplete local evidence + local_repair_only=True AND network-failure fallback -> PARTIAL + needs_network=True
    doi_part = "10.1000/recover-partial-local"
    _seed_standalone(doi_part, "SI-01.csv", "a,b\n3,4\n", "https://example.org/r2.csv")

    local_only_res = svc.recover_many(
        [doi_part],
        local_repair_only=True,
        page_fetch=lambda *_a, **_k: pytest.fail(
            "local_repair_only must not hit network"
        ),
    )
    assert local_only_res["status"] == "PARTIAL"
    assert local_only_res["inventory_rebuilt"] is True
    assert local_only_res["reused_count"] == 1
    assert local_only_res["needs_network"] is True

    net_fail_res = svc.recover_many(
        [doi_part],
        local_repair_only=False,
        metadata_lookup=lambda _: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    assert net_fail_res["status"] == "PARTIAL"
    assert net_fail_res["reused_count"] == 1
    assert net_fail_res["needs_network"] is True

    # DOI 3: Normal network recovery reuses existing f3 and downloads missing second candidate
    doi_net = "10.1000/recover-net-reuse"
    downloaded_urls: list[str] = []

    def net_file_fetch(url, output_dir, **_k):
        downloaded_urls.append(url)
        part = Path(output_dir) / f".{Path(url).name}.part"
        if url.endswith("first.csv"):
            part.write_bytes(b"k,v\nfirst,1\n")
        else:
            part.write_bytes(b"k,v\nsecond,2\n")
        return SimpleNamespace(
            local_path=part,
            sha256=sha256_file(part),
            final_url=url,
            content_type="text/csv",
        )

    # First acquire only first.csv cleanly, then remove inventory to force recovery + second.csv
    html_one = (
        f'<meta name="citation_doi" content="{doi_net}">'
        '<a href="/files/first.csv">Supplementary Data 1</a>'
    )
    first_acq = svc.acquire(
        doi_net,
        metadata_lookup=lambda d: replace(
            metadata(), doi=d, title="Net Reuse", url=PAGE
        ),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html_one, final_url=PAGE, body_truncated=False, redirects=()
        ),
        file_fetch=net_file_fetch,
    )
    assert first_acq["status"] == "COMPLETED"
    Path(first_acq["inventory_path"]).unlink()
    downloaded_urls.clear()

    html_two = (
        f'<meta name="citation_doi" content="{doi_net}">'
        '<a href="/files/first.csv">Supplementary Data 1</a>'
        '<a href="/files/second.csv">Supplementary Data 2</a>'
    )

    # DOI 4: Conflicting standalone receipt -> NEEDS_REVIEW in mixed batch
    doi_nr = "10.1000/recover-mixed-nr"
    dh_nr = hashlib.sha256(doi_nr.encode("utf-8")).hexdigest()[:16]
    dir_nr = lib.path(ROOT) / dh_nr
    dir_nr.mkdir(parents=True, exist_ok=True)
    (dir_nr / "SI-01.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (dir_nr / "si_conflict.standalone.json").write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "association_status": "DOI_ONLY",
                "id": "si_conflict",
                "doi": "10.1000/other-mixed-nr",
                "file_name": "SI-01.csv",
                "role": "SUPPLEMENT",
                "sha256": "0" * 64,
                "source_url_sha256": "1" * 64,
            }
        ),
        encoding="utf-8",
    )

    mixed = svc.recover_many(
        [doi_net, doi_nr],
        metadata_lookup=lambda d: replace(
            metadata(), doi=d, title="Net Reuse", url=PAGE
        ),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html_two, final_url=PAGE, body_truncated=False, redirects=()
        ),
        file_fetch=net_file_fetch,
    )
    by_doi_mix = {it["doi"]: it for it in mixed["items"]}
    assert by_doi_mix[doi_net]["status"] == "COMPLETED"
    assert by_doi_mix[doi_net]["reused_count"] >= 1
    assert by_doi_mix[doi_net]["saved_count"] >= 1
    assert any("second.csv" in u for u in downloaded_urls)
    assert not any("first.csv" in u for u in downloaded_urls)
    assert by_doi_mix[doi_nr]["status"] == "NEEDS_REVIEW"
    assert mixed["status"] == "PARTIAL"
    assert mixed["needs_review"] is True
    assert mixed["main_status"] == "NOT_REQUESTED"
    assert mixed["association_status"] == "DOI_ONLY"


def test_m2_standalone_unproven_commit_stops_and_include_peer_review_not_completed(
    tmp_path, monkeypatch
):
    import hashlib

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.standalone_supplements import (
        _COMMIT_SCHEMA,
        ROOT,
        SCHEMA,
        _id,
    )

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)

    # 1. Malformed .commit.json (missing/non-str doi) triggers UNPROVEN_COMMIT_ARTIFACT and stops both _acquire and recover_many
    doi_bad = "10.1000/unproven-commit-stop"
    dh_bad = hashlib.sha256(doi_bad.encode("utf-8")).hexdigest()[:16]
    commits_dir = lib.path(ROOT) / dh_bad / "json" / ".commits"
    commits_dir.mkdir(parents=True, exist_ok=True)
    (commits_dir / "broken.commit.json").write_text(
        json.dumps({"schema": _COMMIT_SCHEMA, "commit_id": "broken", "doi": 12345}),
        encoding="utf-8",
    )
    acq_res = svc.acquire(
        doi_bad,
        metadata_lookup=lambda *_a, **_k: pytest.fail(
            "must stop on UNPROVEN_COMMIT_ARTIFACT"
        ),
        page_fetch=lambda *_a, **_k: pytest.fail(
            "must stop on UNPROVEN_COMMIT_ARTIFACT"
        ),
    )
    assert acq_res["status"] == "NEEDS_REVIEW"
    assert acq_res["needs_review"] is True
    assert acq_res["evidence_issue"] == "UNPROVEN_COMMIT_ARTIFACT"

    rec_res = svc.recover_many(
        [doi_bad],
        local_repair_only=False,
        metadata_lookup=lambda *_a, **_k: pytest.fail(
            "must stop on UNPROVEN_COMMIT_ARTIFACT"
        ),
    )
    assert rec_res["items"][0]["status"] == "NEEDS_REVIEW"
    assert rec_res["items"][0]["evidence_issue"] == "UNPROVEN_COMMIT_ARTIFACT"
    assert rec_res["needs_review"] is True

    # 2. include_peer_review=True with undelivered PEER_REVIEW entry must NOT misreport COMPLETED
    doi_pr = "10.1000/recover-peer-review-pending"
    dh_pr = hashlib.sha256(doi_pr.encode("utf-8")).hexdigest()[:16]
    dir_pr = lib.path(ROOT) / dh_pr
    dir_pr.mkdir(parents=True, exist_ok=True)
    f_pr = dir_pr / "SI-01.csv"
    f_pr.write_text("k,v\nsupp,1\n", encoding="utf-8")
    sha_pr = sha256_file(f_pr)
    usha_pr = hashlib.sha256(b"https://example.org/supp.csv").hexdigest()
    rid_pr = _id(doi_pr, "SUPPLEMENT", usha_pr, sha_pr)
    rec_pr = dir_pr / f"{rid_pr}.standalone.json"
    rec_pr.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "association_status": "DOI_ONLY",
                "id": rid_pr,
                "doi": doi_pr,
                "title": None,
                "file_name": f_pr.name,
                "role": "SUPPLEMENT",
                "sha256": sha_pr,
                "source_url_sha256": usha_pr,
            }
        ),
        encoding="utf-8",
    )
    prior_pr = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": doi_pr,
        "discovery": {"status": "CHECKED", "sources": ["publisher_html"]},
        "delivery": {
            "status": "COMPLETED",
            "persisted": False,
            "all_selected_candidates_delivered": True,
        },
        "counts": {
            "selected_candidates": 1,
            "delivered_candidates": 1,
            "unique_delivered_files": 1,
        },
        "entries": [
            {
                "id": "cand-supp",
                "role": "SUPPLEMENT",
                "label": "SI 1",
                "delivery": {
                    "status": "SAVED",
                    "path": str(f_pr),
                    "sha256": sha_pr,
                    "source_record": str(rec_pr),
                },
            },
            {
                "id": "cand-pr",
                "role": "PEER_REVIEW",
                "label": "Peer Review",
                "delivery": {"status": "EXCLUDED", "reason": "PEER_REVIEW_EXCLUDED"},
            },
        ],
    }
    pr_local = svc.recover_many(
        [doi_pr],
        prior_inventories={doi_pr: prior_pr},
        include_peer_review=True,
        local_repair_only=True,
    )
    assert pr_local["items"][0]["status"] == "PARTIAL"
    assert pr_local["items"][0]["needs_network"] is True
    assert pr_local["status"] == "PARTIAL"


def test_m2_standalone_recover_many_cancel_records_cancelled_inventory(
    tmp_path, monkeypatch
):
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionCancelledError
    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplement_interaction import SIWaitStopped

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )
    html = f'<meta name="citation_doi" content="{DOI}"><a href="/a.csv">Supplementary Data 1</a>'

    def page_fetch(*_a, **_k):
        return SimpleNamespace(
            text=html, final_url=PAGE, body_truncated=False, redirects=()
        )

    def stop_file_fetch(*_a, **_k):
        raise SIWaitStopped(AcquisitionCancelledError("user_cancelled_recover"))

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        svc = StandaloneSupplementService(ctx.library)
        req = PaperRequest(doi=DOI, title=TITLE)
        job = ctx.jobs.submit(
            "si_acquisition",
            "recover_many cancellation records inventory",
            [{"doi": req.doi, "title": req.title}],
            lambda task: svc.recover_many(
                [req],
                context=task,
                metadata_lookup=lambda _: metadata(),
                pmc_lookup=lambda *_: None,
                page_fetch=page_fetch,
                file_fetch=stop_file_fetch,
            ),
        )
        receipt = wait_job(ctx.jobs, job["id"])
        assert receipt["status"] == "CANCELLED"
        rec = receipt["records"][0]
        assert rec["status"] == "CANCELLED"
        assert rec["main_status"] == "NOT_REQUESTED"
        assert rec["association_status"] == "DOI_ONLY"
        assert rec["inventory_persisted"] is True
        assert isinstance(rec.get("inventory"), dict)
        assert rec["inventory"]["delivery"]["stop_reason"] == "CANCELLED"


def test_m2_standalone_atomic_part_cleanup_and_multiprocess_inventory_concurrency(
    tmp_path,
):
    import hashlib
    import subprocess
    import sys

    from aletheia_nexus.services.library import LibraryService
    from aletheia_nexus.services.standalone_supplements import ROOT

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    doi_mp = "10.1000/mp-atomic-part"
    dh_mp = hashlib.sha256(doi_mp.encode("utf-8")).hexdigest()[:16]
    sdir = lib.path(ROOT) / dh_mp
    records_dir = sdir / "json"
    records_dir.mkdir(parents=True, exist_ok=True)

    # 1. Stale atomic .part artifacts from crashed process are cleaned up without failing recovery
    stale_inv_part = (
        records_dir / f"{dh_mp}.si-inventory.json.abcdef0123456789abcdef0123456789.part"
    )
    stale_inv_part.write_text(
        '{"schema": "aletheia-nexus/supplement-inventory/v1", ', encoding="utf-8"
    )
    stale_rec_part = (
        sdir
        / "si_0123456789abcdef01234567.standalone.json.abcdef0123456789abcdef0123456789.part"
    )
    stale_rec_part.write_text(
        '{"schema": "aletheia-nexus/standalone-attachment-source/v1", ',
        encoding="utf-8",
    )
    diags: list[dict] = []
    svc._recover_incomplete_commits(doi_mp, dh_mp, sdir, records_dir, diags)
    assert not stale_inv_part.exists()
    assert not stale_rec_part.exists()

    # 2. Subprocess holding _journal_lock while writing active .si-inventory.json.<hex>.part:
    # concurrent _recover_incomplete_commits in parent process must wait for lock and NOT unlink active .part
    started_flag = tmp_path / "sub_started.flag"
    release_flag = tmp_path / "sub_release.flag"
    active_part = (
        records_dir / f"{dh_mp}.si-inventory.json.0123456789abcdef0123456789abcdef.part"
    )
    inv_target = records_dir / f"{dh_mp}.si-inventory.json"
    sub_code = (
        "import json, os, time\n"
        "from pathlib import Path\n"
        "from aletheia_nexus.services.supplements import _journal_lock\n"
        f"records_dir = Path({str(records_dir)!r})\n"
        f"part = Path({str(active_part)!r})\n"
        f"target = Path({str(inv_target)!r})\n"
        f"started = Path({str(started_flag)!r})\n"
        f"release = Path({str(release_flag)!r})\n"
        "with _journal_lock(records_dir, create=True):\n"
        "    part.write_text('{\"schema\":\"aletheia-nexus/supplement-inventory/v1\"}', encoding='utf-8')\n"
        "    started.write_text('1', encoding='utf-8')\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
        "    part.unlink(missing_ok=True)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", sub_code])
    try:
        import time

        deadline = time.monotonic() + 10.0
        while not started_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started_flag.exists()
        assert active_part.exists()

        # Release child shortly after parent starts recovery wait so parent acquires lock after child publishes/finishes
        import threading

        threading.Timer(
            0.15, lambda: release_flag.write_text("go", encoding="utf-8")
        ).start()
        diags_mp: list[dict] = []
        svc._recover_incomplete_commits(doi_mp, dh_mp, sdir, records_dir, diags_mp)
    finally:
        release_flag.write_text("go", encoding="utf-8")
        proc.wait(timeout=10)
    assert proc.returncode == 0
    assert not active_part.exists()


def test_r4_standalone_retry_discovery_preserves_prior_errors_and_no_explicit_scope_spoof(
    tmp_path, monkeypatch
):
    from aletheia_nexus.services import supplement_figshare, supplement_repositories

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_version_attachments",
        lambda *_a, **_k: {
            "status": "FAILED",
            "items": [],
            "errors": [{"status": "PMC_FAILED", "source": "pmc"}],
            "diagnostics": [],
        },
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    from aletheia_nexus.workbench import supplements_browser

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    state = {"challenge": True}

    class FakeBrowser:
        def __init__(self, session, **_):
            self.session = session
            self.diagnostics = []
            self.closed = False

        def page_fetch(self, *_a, **_k):
            if state["challenge"]:
                raise supplements_browser.SupplementBrowserError(
                    "attachment_interaction_required"
                )
            return SimpleNamespace(
                text=f'<meta name="citation_doi" content="{DOI}"><h1>{TITLE}</h1>',
                final_url=PAGE,
                body_truncated=False,
                transport="browser_existing_DOM",
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr(supplements_browser, "SupplementBrowserTransport", FakeBrowser)
    res = svc.acquire(
        DOI,
        metadata_lookup=lambda _: metadata(),
        pmc_lookup=lambda *_: "PMC123456.1",
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text="<h1>CAPTCHA</h1>", final_url=PAGE, body_truncated=False, redirects=()
        ),
        file_fetch=lambda *_a, **_k: pytest.fail("no downloads expected"),
        browser_session=SimpleNamespace(
            pump_events=lambda *_: None, _ensure_started=lambda: None
        ),
        context=SimpleNamespace(
            wait_interaction=lambda *_a, **_k: (
                state.__setitem__("challenge", False),
                "continue",
            )[1],
            checkpoint=lambda **_: None,
        ),
        interaction_timeout=0,
    )
    assert res["status"] not in {"COMPLETED", "SI_NOT_FOUND"}
    assert any(err.get("status") == "PMC_FAILED" for err in res["errors"])
    sources = {s["id"]: s for s in res["inventory"]["sources"]}
    assert sources["pmc"]["status"] == "FAILED"
    for att in sources["pmc"].get("attempts", []):
        assert att.get("reason") != "EXPLICIT_PAGE_SCOPE"


def test_r4_standalone_option1_conflict_convergence_restored_missing_and_temp_registry(
    tmp_path, monkeypatch
):
    from aletheia_nexus.services import (
        supplement_evidence,
        supplement_figshare,
        supplement_repositories,
    )
    from aletheia_nexus.services import (
        supplements as sup_svc,
    )
    from aletheia_nexus.services.standalone_supplements import ROOT

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    doi_opt1 = "10.1000/r4-opt1"
    page_opt1 = "https://www.nature.com/articles/r4-opt1"
    html_opt1 = (
        f'<meta name="citation_doi" content="{doi_opt1}">'
        '<a href="/a.csv">Supplementary Table A</a>'
        '<a href="/b.csv">Supplementary Table B</a>'
    )
    fail_b = {"fail": True}
    fetch_calls: list[str] = []

    def file_fetch(url, *, output_dir, **_):
        fetch_calls.append(url)
        if fail_b["fail"] and url.endswith("/b.csv"):
            raise OSError("temporary b.csv failure")
        part = Path(output_dir) / (uuid4().hex + ".part")
        part.write_bytes(b"col\nA\n" if url.endswith("/a.csv") else b"col\nB\n")
        return SimpleNamespace(
            local_path=part,
            final_url=url,
            sha256=sha256_file(part),
            content_type="text/csv",
        )

    opts = {
        "metadata_lookup": lambda _: metadata(doi_opt1, "Opt1 Study"),
        "pmc_lookup": lambda *_: None,
        "page_fetch": lambda *_a, **_k: SimpleNamespace(
            text=html_opt1, final_url=page_opt1, body_truncated=False, redirects=()
        ),
        "file_fetch": file_fetch,
    }
    run1 = svc.acquire(doi_opt1, **opts)
    assert run1["status"] == "PARTIAL"
    assert run1.get("task_status") != "COMPLETED"
    assert run1["saved_count"] == 1 and run1["reused_count"] == 0
    a_path = Path(next(i["path"] for i in run1["items"] if i.get("status") == "SAVED"))
    a_path.write_bytes(b"user_keep_me\n")

    fail_b["fail"] = False
    fetch_calls.clear()
    run2 = svc.acquire(doi_opt1, **opts)
    assert run2["status"] == "PARTIAL"
    assert run2["main_status"] == "NOT_REQUESTED"
    assert run2.get("task_status") != "COMPLETED"
    assert run2["saved_count"] == 1 and run2["reused_count"] == 0
    assert run2["conflict_count"] == 1 and run2["needs_review"] is True
    assert a_path.read_bytes() == b"user_keep_me\n"
    assert fetch_calls == ["https://www.nature.com/b.csv"]
    assert any(
        it.get("status") == "NEEDS_REVIEW" and it.get("reason") == "FILE_CONFLICT"
        for it in run2["items"]
    )
    assert any(
        it.get("status") == "SAVED" and it.get("path", "").endswith(".csv")
        for it in run2["items"]
    )

    fetch_calls.clear()
    run3 = svc.acquire(doi_opt1, **opts)
    assert run3["status"] == "NEEDS_REVIEW" and run3["needs_review"] is True
    assert fetch_calls == []
    assert a_path.read_bytes() == b"user_keep_me\n"
    ev = supplement_evidence.verify_standalone_supplements(doi_opt1, library=lib)
    assert ev["category"] == "NEEDS_REVIEW" and ev["can_retry"] is False

    # Subcase B: MISSING_FILE restored from network -> SAVED (not REUSED), temp registry + schema-first
    doi_miss = "10.1000/r4-restore"
    page_miss = "https://www.nature.com/articles/r4-restore"
    reg_calls: list[tuple[object, object]] = []
    orig_write_atomic = sup_svc._write_verified_atomic_json

    def spy_write_atomic(path, payload, **kw):
        reg_calls.append((kw.get("records_dir"), kw.get("run_token")))
        return orig_write_atomic(path, payload, **kw)

    monkeypatch.setattr(sup_svc, "_write_verified_atomic_json", spy_write_atomic)
    from aletheia_nexus.services import standalone_supplements as ss_mod

    monkeypatch.setattr(ss_mod, "_write_verified_atomic_json", spy_write_atomic)
    opts_miss = {
        "metadata_lookup": lambda _: PaperMetadata(
            doi_miss,
            "Restore Study",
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
            page_miss,
        ),
        "pmc_lookup": lambda *_: None,
        "page_fetch": lambda *_a, **_k: SimpleNamespace(
            text=f'<meta name="citation_doi" content="{doi_miss}"><a href="/c.csv">Supplementary Table C</a>',
            final_url=page_miss,
            body_truncated=False,
            redirects=(),
        ),
        "file_fetch": file_fetch,
    }
    r_init = svc.acquire(doi_miss, **opts_miss)
    assert r_init["status"] == "COMPLETED"
    c_path = Path(r_init["items"][0]["path"])
    c_rec = Path(r_init["items"][0]["source_record"])
    c_inv = Path(r_init["inventory_path"])
    assert list(json.loads(c_rec.read_text("utf-8")).keys())[0] == "schema"
    assert list(json.loads(c_inv.read_text("utf-8")).keys())[0] == "schema"
    assert any(rdir is not None and tok is not None for rdir, tok in reg_calls)

    c_path.unlink()
    r_restored = svc.acquire(doi_miss, **opts_miss)
    assert r_restored["status"] == "COMPLETED"
    assert r_restored["saved_count"] == 1 and r_restored["reused_count"] == 0
    assert r_restored["items"][0]["status"] == "SAVED"
    assert r_restored["items"][0].get("restored_from_network") is True
    assert not (lib.path(ROOT) / "nonexistent").exists()


@pytest.mark.parametrize(
    "tamper_kind", ["inflight_missing", "inflight_sha", "inflight_receipt"]
)
def test_r4_standalone_presettlement_live_gate_catches_inflight_tamper(
    tmp_path, monkeypatch, tamper_kind
):
    from aletheia_nexus.services import supplement_figshare, supplement_repositories

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    doi_t = f"10.1000/r4-{tamper_kind}"
    page_t = PAGE
    html_t = (
        f'<meta name="citation_doi" content="{doi_t}">'
        '<a href="/first.csv">Supplementary Table 1</a><a href="/second.csv">Supplementary Table 2</a>'
    )
    doi_dir = lib.path("SI/independent")

    def file_fetch(url, *, output_dir, **_):
        if url.endswith("/second.csv"):
            csvs = sorted(doi_dir.rglob("*.csv"))
            recs = sorted(doi_dir.rglob("*.standalone.json"))
            assert csvs and recs
            if tamper_kind == "inflight_missing":
                csvs[0].unlink()
            elif tamper_kind == "inflight_sha":
                csvs[0].write_bytes(b"tampered_inflight\n")
            elif tamper_kind == "inflight_receipt":
                recs[0].write_text("{corrupt", encoding="utf-8")
        part = Path(output_dir) / (uuid4().hex + ".part")
        part.write_bytes(b"k,v\n1,2\n" if url.endswith("/first.csv") else b"k,v\n3,4\n")
        return SimpleNamespace(
            local_path=part,
            final_url=url,
            sha256=sha256_file(part),
            content_type="text/csv",
        )

    res = svc.acquire(
        doi_t,
        metadata_lookup=lambda _: PaperMetadata(
            doi_t,
            f"Gate {tamper_kind}",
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
            page_t,
        ),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=html_t, final_url=page_t, body_truncated=False, redirects=()
        ),
        file_fetch=file_fetch,
    )
    assert res["status"] != "COMPLETED"
    if tamper_kind in {"inflight_sha", "inflight_receipt"}:
        assert res["needs_review"] is True


def test_r4_gate2_unmatched_disk_defect_and_recover_conflict_count(
    tmp_path, monkeypatch
):
    import hashlib

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.standalone_supplements import ROOT, SCHEMA, _id

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    # Finding 1: unmatched .standalone.json defect on disk created during run must block COMPLETED
    lib = LibraryService(tmp_path / "library")
    svc = StandaloneSupplementService(lib)
    doi_1 = "10.1000/r4-unmatched-defect"
    page_1 = PAGE
    dh_1 = hashlib.sha256(doi_1.encode("utf-8")).hexdigest()[:16]
    si_dir_1 = lib.path(ROOT) / dh_1

    def file_fetch_1(url, *, output_dir, **_):
        part = Path(output_dir) / (uuid4().hex + ".part")
        part.write_bytes(b"k,v\n1,2\n")
        # Plant an unmatched sibling receipt whose file is missing/conflicting on disk
        bogus_file = si_dir_1 / "unmatched_ghost.csv"
        si_dir_1.mkdir(parents=True, exist_ok=True)
        bogus_file.write_bytes(b"modified_user_data\n")
        bogus_sha = "f" * 64
        bogus_usha = hashlib.sha256(b"https://www.nature.com/ghost.csv").hexdigest()
        bogus_id = _id(doi_1, "SUPPLEMENT", bogus_usha, bogus_sha)
        (si_dir_1 / f"{bogus_id}.standalone.json").write_text(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "association_status": "DOI_ONLY",
                    "main_pdf": None,
                    "id": bogus_id,
                    "doi": doi_1,
                    "title": "Unmatched Defect",
                    "role": "SUPPLEMENT",
                    "file_name": "unmatched_ghost.csv",
                    "sha256": bogus_sha,
                    "source_url_sha256": bogus_usha,
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(
            local_path=part,
            final_url=url,
            sha256=sha256_file(part),
            content_type="text/csv",
        )

    res_1 = svc.acquire(
        doi_1,
        metadata_lookup=lambda _: PaperMetadata(
            doi_1,
            "Unmatched Defect",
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
            page_1,
        ),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: SimpleNamespace(
            text=f'<meta name="citation_doi" content="{doi_1}"><a href="/ok.csv">Supplementary Table 1</a>',
            final_url=page_1,
            body_truncated=False,
            redirects=(),
        ),
        file_fetch=file_fetch_1,
    )
    assert res_1["status"] != "COMPLETED"
    assert res_1["needs_review"] is True

    # Finding 2: recover_many surfaces conflict_count & needs_review across NEEDS_REVIEW, local_repair_only, and failed-network
    doi_2 = "10.1000/r4-recover-conflict"
    dh_2 = hashlib.sha256(doi_2.encode("utf-8")).hexdigest()[:16]
    si_dir_2 = lib.path(ROOT) / dh_2
    rdir_2 = si_dir_2 / "json"
    rdir_2.mkdir(parents=True, exist_ok=True)
    f_ok = si_dir_2 / "ok.csv"
    f_ok.write_bytes(b"ok\n1\n")
    sha_ok = sha256_file(f_ok)
    usha_ok = hashlib.sha256(b"https://www.nature.com/ok2.csv").hexdigest()
    rid_ok = _id(doi_2, "SUPPLEMENT", usha_ok, sha_ok)
    rec_ok = si_dir_2 / f"{rid_ok}.standalone.json"
    rec_ok.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "association_status": "DOI_ONLY",
                "main_pdf": None,
                "id": rid_ok,
                "doi": doi_2,
                "title": "Recover Conflict",
                "role": "SUPPLEMENT",
                "file_name": "ok.csv",
                "sha256": sha_ok,
                "source_url_sha256": usha_ok,
            }
        ),
        encoding="utf-8",
    )
    f_conf = si_dir_2 / "conf.csv"
    f_conf.write_bytes(b"orig\n")
    sha_conf_orig = sha256_file(f_conf)
    usha_conf = hashlib.sha256(b"https://www.nature.com/conf.csv").hexdigest()
    rid_conf = _id(doi_2, "SUPPLEMENT", usha_conf, sha_conf_orig)
    rec_conf = si_dir_2 / f"{rid_conf}.standalone.json"
    rec_conf.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "association_status": "DOI_ONLY",
                "main_pdf": None,
                "id": rid_conf,
                "doi": doi_2,
                "title": "Recover Conflict",
                "role": "SUPPLEMENT",
                "file_name": "conf.csv",
                "sha256": sha_conf_orig,
                "source_url_sha256": usha_conf,
            }
        ),
        encoding="utf-8",
    )
    f_conf.write_bytes(b"user_tampered_conflict\n")
    inv_2 = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": doi_2,
        "discovery": {"status": "CHECKED", "issues": []},
        "delivery": {"status": "COMPLETED", "all_selected_candidates_delivered": True},
        "counts": {"discovered_candidates": 2, "unique_delivered_files": 2},
        "sources": [{"id": "article", "status": "DISCOVERED"}],
        "entries": [
            {
                "id": "e1",
                "role": "SUPPLEMENT",
                "source_url_sha256": usha_ok,
                "delivery": {
                    "status": "SAVED",
                    "path": str(f_ok),
                    "sha256": sha_ok,
                    "source_record": str(rec_ok),
                },
            },
            {
                "id": "e2",
                "role": "SUPPLEMENT",
                "source_url_sha256": usha_conf,
                "delivery": {
                    "status": "SAVED",
                    "path": str(f_conf),
                    "sha256": sha_conf_orig,
                    "source_record": str(rec_conf),
                },
            },
        ],
    }
    (rdir_2 / f"{dh_2}.si-inventory.json").write_text(
        json.dumps(inv_2), encoding="utf-8"
    )

    rec_nr = svc.recover_many([doi_2], local_repair_only=True)
    assert rec_nr["status"] == "NEEDS_REVIEW"
    assert rec_nr["needs_review"] is True
    assert rec_nr["conflict_count"] == 1
    assert rec_nr["items"][0]["conflict_count"] == 1

    # With a third pending entry in prior_inventory + local_repair_only=True -> PARTIAL with conflict_count=1
    inv_pending = {
        **inv_2,
        "delivery": {"status": "PARTIAL", "all_selected_candidates_delivered": False},
        "counts": {"discovered_candidates": 3, "unique_delivered_files": 2},
        "entries": [
            *inv_2["entries"],
            {
                "id": "e3",
                "role": "SUPPLEMENT",
                "source_url_sha256": hashlib.sha256(
                    b"https://www.nature.com/pending.csv"
                ).hexdigest(),
                "delivery": {"status": "FAILED"},
            },
        ],
    }
    (rdir_2 / f"{dh_2}.si-inventory.json").unlink()
    rec_local = svc.recover_many(
        [doi_2], prior_inventories={doi_2: inv_pending}, local_repair_only=True
    )
    assert rec_local["conflict_count"] == 1
    assert rec_local["needs_review"] is True
    assert rec_local["items"][0]["conflict_count"] == 1
    assert rec_local["items"][0]["needs_review"] is True

    # Failed-network fallback with local_repair_only=False also keeps conflict_count=1 & needs_review=True
    rec_net_fail = svc.recover_many(
        [doi_2],
        prior_inventories={doi_2: inv_pending},
        local_repair_only=False,
        metadata_lookup=lambda _: PaperMetadata(
            doi_2,
            "Recover Conflict",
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
        ),
        pmc_lookup=lambda *_: None,
        page_fetch=lambda *_a, **_k: (_ for _ in ()).throw(OSError("network down")),
        file_fetch=lambda *_a, **_k: pytest.fail("no download"),
    )
    assert rec_net_fail["conflict_count"] == 1
    assert rec_net_fail["needs_review"] is True
    assert rec_net_fail["items"][0]["conflict_count"] == 1
    assert rec_net_fail["items"][0]["needs_review"] is True
