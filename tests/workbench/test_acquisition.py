from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.acquire.access.batch import BatchAcquisitionItem, BatchItemStatus
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench import acquisition
from aletheia_nexus.workbench.acquisition import AcquisitionService


def work(doi, title="Selective electrocatalytic reduction", year=2026, author="Smith"):
    return {
        "DOI": doi,
        "title": [title],
        "author": [{"family": author}],
        "published": {"date-parts": [[year]]},
        "container-title": ["Research Journal"],
    }


def search(*works):
    return lambda *args, **kwargs: {"message": {"items": list(works)}}


def test_preview_inputs_preserves_citations_and_deduplicates(tmp_path):
    service = AcquisitionService(tmp_path)
    preview = service.preview_inputs(
        "10.1000/abc\nhttps://doi.org/10.1000/abc\n碳酸电还原\nSelective reduction of carboxylic acids"
    )
    assert preview["count"] == 3
    assert preview["items"][1]["duplicate"] is True
    assert preview["items"][2]["request"]["title"] == "碳酸电还原"
    papers = tmp_path / "papers.csv"
    papers.write_text(
        "doi,title,year,authors,tags\n10.1000/abc,Test title,2026,Jane Smith;Ray Doe,review;electro\n",
        encoding="utf-8-sig",
    )
    row = service.preview_inputs(papers)["items"][0]["request"]
    assert row["year"] == 2026 and row["authors"] == ("Jane Smith", "Ray Doe")
    assert row["tags"] == ("review", "electro")


def test_title_resolution_requires_unique_identity_and_checks_constraints(tmp_path):
    service = AcquisitionService(tmp_path)
    request = {
        "title": "Selective electrocatalytic reduction",
        "authors": ["Smith"],
        "year": 2026,
    }
    assert (
        service.resolve_title(request, fetch=search(work("10.1000/a")))["status"]
        == "RESOLVED"
    )
    result = service.resolve_title(
        request, fetch=search(work("10.1000/a"), work("10.1000/b"))
    )
    assert result["status"] == "AMBIGUOUS" and result["request"] is None
    result = service.resolve_title(request, fetch=search(work("10.1000/a", year=2024)))
    assert result["status"] == "AMBIGUOUS"
    assert result["candidates"][0]["conflicts"] == ["year"]
    assert service.resolve_title(request, fetch=search())["status"] == "NOT_FOUND"
    # Similarity alone never manufactures or automatically chooses a DOI.
    assert (
        service.resolve_title(
            request,
            fetch=search(
                work("10.1000/a", title="Selective electrocatalytic reduction of acids")
            ),
        )["request"]
        is None
    )
    assert (
        service.resolve_title(
            "碳酸电还原",
            fetch=lambda *a, **kw: pytest.fail("CNKI must not search Crossref"),
        )["status"]
        == "CNKI_TITLE"
    )


def test_run_maps_complete_parameters_and_honors_item_boundaries(tmp_path, monkeypatch):
    service = AcquisitionService(tmp_path)
    calls, events = [], []

    def batch(papers, **kwargs):
        calls.append((papers, kwargs))
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0], papers[0].doi, BatchItemStatus.EXHAUSTED
                )
            ]
        )

    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)

    class Context:
        def checkpoint(self):
            events.append("boundary")

        def should_skip(self, key):
            return key.endswith("never")

        def progress(self, *args, **kwargs):
            events.append(kwargs.get("stage"))

        def record(self, *args, **kwargs):
            events.append("record")

    result = service.run(
        ["10.1000/a", "10.1000/b"],
        {
            "include_si": False,
            "max_item_attempts": 2,
            "retry_backoff": 3,
            "timeout": 17,
            "max_route_attempts": 7,
            "browser_enabled": True,
            "public_only": False,
            "browser": {"cnki_paper_interval": 13},
        },
        Context(),
    )
    assert result["status"] == "FAILED" and len(calls) == 2
    assert calls[0][1]["timeout"] == 17
    assert calls[0][1]["max_route_attempts"] == 7
    assert calls[0][1]["max_item_attempts"] == 2
    assert calls[0][1]["retry_backoff"] == 3
    assert calls[0][1]["browser_session"] is calls[1][1]["browser_session"]
    assert calls[0][1]["browser_session"].config.cnki_paper_interval == 13
    assert events.count("boundary") == 4
    assert Path(result["checkpoint"]).is_relative_to(service.state_dir)


def test_run_rejects_unresolved_titles_and_unsafe_checkpoint(tmp_path, monkeypatch):
    service = AcquisitionService(tmp_path)
    monkeypatch.setattr(
        acquisition,
        "acquire_full_text_batch_maximized",
        lambda *a, **k: pytest.fail("must validate before network"),
    )
    with pytest.raises(ValueError, match="resolve and confirm"):
        service.run(["An unresolved English title"])
    with pytest.raises(ValueError, match="checkpoint"):
        service.run(["10.1000/a"], checkpoint_path=tmp_path.parent / "bad.json")
    with pytest.raises(ValueError, match="unsupported acquisition options"):
        service.run(["10.1000/a"], {"api_key": "secret"})
    with pytest.raises(ValueError, match="explicitly enabling"):
        service.run(["10.1000/a"], {"public_only": False})


def test_checkpoint_resume_still_validates_source_not_only_recorded_hash(
    tmp_path, monkeypatch
):
    pdf = tmp_path / "wrong.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with pdf.open("wb") as handle:
        writer.write(handle)
    registered = register_local_pdf(
        pdf, output_dir=tmp_path, title="User declared", doi="10.1000/a"
    )
    original = sha256_file(registered)

    def batch(papers, **kwargs):
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0],
                    "10.1000/a",
                    BatchItemStatus.VERIFIED,
                    verified_path=registered,
                    resumed=True,
                )
            ]
        )

    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)
    with pytest.raises(ValueError, match="unverified main"):
        AcquisitionService(tmp_path).run(["10.1000/a"], {"include_si": False})
    assert sha256_file(registered) == original


def test_workbench_acquisition_surfaces_not_found_and_access_restricted_403(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.models import (
        MaximizedAcquisitionResult,
        MaximizedAcquisitionStatus,
    )
    from aletheia_nexus.acquire.discovery.models import DiscoveryResult
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        FullTextAcquisitionStatus,
        MultiRouteAcquisitionResult,
    )

    service = AcquisitionService(tmp_path)

    def batch(papers, **kwargs):
        doi = papers[0].doi
        if doi == "10.1000/missing":
            res = MaximizedAcquisitionResult(
                doi=doi,
                status=MaximizedAcquisitionStatus.NOT_FOUND,
                base_result=MultiRouteAcquisitionResult(
                    doi=doi,
                    status=FullTextAcquisitionStatus.NOT_FOUND,
                    discovery=DiscoveryResult(doi=doi, candidates=(), providers=()),
                ),
                message="All checked routes returned HTTP 404 (not found).",
            )
            return SimpleNamespace(
                items=[
                    BatchAcquisitionItem(
                        papers[0], doi, BatchItemStatus.NOT_FOUND, result=res
                    )
                ]
            )
        res = MaximizedAcquisitionResult(
            doi=doi,
            status=MaximizedAcquisitionStatus.ACCESS_DENIED,
            base_result=MultiRouteAcquisitionResult(
                doi=doi,
                status=FullTextAcquisitionStatus.ACCESS_BLOCKED,
                discovery=DiscoveryResult(doi=doi, candidates=(), providers=()),
            ),
            message="ACCESS_RESTRICTED_403: HTTP 403 access restriction.",
        )
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0], doi, BatchItemStatus.ACCESS_DENIED, result=res
                )
            ]
        )

    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)
    result = service.run(
        ["10.1000/missing", "10.1000/blocked"],
        {"include_si": False, "public_only": True},
    )
    assert result["status"] == "FAILED"
    assert result["items"][0]["status"] == "NOT_FOUND"
    assert result["items"][0]["reason_code"] == "NOT_FOUND"
    assert "404" in result["items"][0]["reason"]
    assert result["items"][1]["status"] == "ACCESS_DENIED"
    assert result["items"][1]["reason_code"] == "ACCESS_RESTRICTED_403"


def test_same_domain_deferred_gate_is_revisited_once_at_end_of_batch(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.pdf import write_pdf
    from an_testkit.workbench import wait_job

    from aletheia_nexus.acquire.access.models import (
        BrowserAccessAttempt,
        BrowserAttemptStatus,
        MaximizedAcquisitionResult,
        MaximizedAcquisitionStatus,
    )
    from aletheia_nexus.acquire.discovery.models import (
        DiscoveryResult,
        FullTextCandidate,
    )
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        FullTextAcquisitionStatus,
        MultiRouteAcquisitionResult,
    )
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.workbench.jobs import TaskManager

    lib = tmp_path / "library"
    lib.mkdir()
    ws = tmp_path / "workspace"
    service = AcquisitionService(lib)

    def make_verified_pdf(doi: str, filename: str) -> Path:
        pdf_path = lib / filename
        write_pdf(pdf_path, [[(50, 720, 12, f"Verified {doi}")]], title=f"Title {doi}")
        sidecar = acquisition_sidecar_path(pdf_path)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": doi, "expected_title": f"Title {doi}"},
                    "candidate": {"url": f"https://pubs.acs.org/doi/pdf/{doi}"},
                    "retrieval": {"sha256": sha256_file(pdf_path)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        return pdf_path

    pdf_one = make_verified_pdf("10.1021/first", "first.pdf")
    pdf_two = make_verified_pdf("10.1021/second", "second.pdf")
    calls = []

    class DummySession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, *_):
            return None

    def batch(papers, **kwargs):
        doi = papers[0].doi
        calls.append(doi)
        if doi == "10.1021/first":
            # First call hits ACS SSO gate; second (revisit) call succeeds!
            if calls.count(doi) == 1:
                cand = FullTextCandidate(
                    doi=doi,
                    url=f"https://pubs.acs.org/doi/{doi}",
                    provenance=(),
                )
                res = MaximizedAcquisitionResult(
                    doi=doi,
                    status=MaximizedAcquisitionStatus.INTERACTION_REQUIRED,
                    base_result=MultiRouteAcquisitionResult(
                        doi=doi,
                        status=FullTextAcquisitionStatus.EXHAUSTED,
                        discovery=DiscoveryResult(
                            doi=doi, candidates=(cand,), providers=()
                        ),
                    ),
                    browser_attempts=(
                        BrowserAccessAttempt(
                            source_candidate=cand,
                            final_url=cand.url,
                            status=BrowserAttemptStatus.INTERACTION_REQUIRED,
                        ),
                    ),
                )
                return SimpleNamespace(
                    items=[
                        BatchAcquisitionItem(
                            papers[0],
                            doi,
                            BatchItemStatus.INTERACTION_REQUIRED,
                            result=res,
                        )
                    ]
                )
            return SimpleNamespace(
                items=[
                    BatchAcquisitionItem(
                        papers[0],
                        doi,
                        BatchItemStatus.VERIFIED,
                        verified_path=pdf_one,
                    )
                ]
            )
        if doi == "10.1021/second":
            return SimpleNamespace(
                items=[
                    BatchAcquisitionItem(
                        papers[0],
                        doi,
                        BatchItemStatus.VERIFIED,
                        verified_path=pdf_two,
                    )
                ]
            )
        # Third paper on a different domain (nature.com) must NOT be revisited,
        # and even if revisited would stay bounded to at most once.
        cand = FullTextCandidate(
            doi=doi,
            url=f"https://www.nature.com/articles/{doi}",
            provenance=(),
        )
        res = MaximizedAcquisitionResult(
            doi=doi,
            status=MaximizedAcquisitionStatus.INTERACTION_REQUIRED,
            base_result=MultiRouteAcquisitionResult(
                doi=doi,
                status=FullTextAcquisitionStatus.EXHAUSTED,
                discovery=DiscoveryResult(doi=doi, candidates=(cand,), providers=()),
            ),
            browser_attempts=(
                BrowserAccessAttempt(
                    source_candidate=cand,
                    final_url=cand.url,
                    status=BrowserAttemptStatus.INTERACTION_REQUIRED,
                ),
            ),
        )
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0],
                    doi,
                    BatchItemStatus.INTERACTION_REQUIRED,
                    result=res,
                )
            ]
        )

    monkeypatch.setattr(acquisition, "BrowserSession", DummySession)
    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)

    manager = TaskManager(ws, max_workers=1)
    try:
        opts = {
            "public_only": False,
            "browser_enabled": True,
            "include_si": False,
            "interaction_policy": "wait",
            "auto_resume_interaction": True,
            "interaction_timeout": 0.1,
        }
        job = manager.submit(
            "acquisition",
            "Same domain revisit",
            ["10.1021/first", "10.1021/second", "10.1038/third"],
            lambda ctx: service.run(
                ["10.1021/first", "10.1021/second", "10.1038/third"], opts, ctx
            ),
            parameters={"options": opts},
        )
        receipt = wait_job(manager, job["id"], timeout=10.0)
        assert receipt["status"] == "PARTIAL"
        assert calls == [
            "10.1021/first",
            "10.1021/second",
            "10.1038/third",
            "10.1021/first",
        ]
        assert receipt["result"]["items"][0]["status"] == "VERIFIED"
        assert receipt["result"]["items"][1]["status"] == "VERIFIED"
        assert receipt["result"]["items"][2]["status"] == "INTERACTION_REQUIRED"
    finally:
        manager.close(wait=True)

    # Also verify single revisit bound when revisit still fails on same domain.
    calls.clear()

    def still_gated(papers, **kwargs):
        doi = papers[0].doi
        calls.append(doi)
        if doi == "10.1021/second":
            return SimpleNamespace(
                items=[
                    BatchAcquisitionItem(
                        papers[0],
                        doi,
                        BatchItemStatus.VERIFIED,
                        verified_path=pdf_two,
                    )
                ]
            )
        cand = FullTextCandidate(
            doi=doi, url=f"https://pubs.acs.org/doi/{doi}", provenance=()
        )
        res = MaximizedAcquisitionResult(
            doi=doi,
            status=MaximizedAcquisitionStatus.INTERACTION_REQUIRED,
            base_result=MultiRouteAcquisitionResult(
                doi=doi,
                status=FullTextAcquisitionStatus.EXHAUSTED,
                discovery=DiscoveryResult(doi=doi, candidates=(cand,), providers=()),
            ),
            browser_attempts=(
                BrowserAccessAttempt(
                    source_candidate=cand,
                    final_url=cand.url,
                    status=BrowserAttemptStatus.INTERACTION_REQUIRED,
                ),
            ),
        )
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0],
                    doi,
                    BatchItemStatus.INTERACTION_REQUIRED,
                    result=res,
                )
            ]
        )

    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", still_gated)
    manager2 = TaskManager(tmp_path / "ws2", max_workers=1)
    try:
        opts2 = {
            "public_only": False,
            "browser_enabled": True,
            "include_si": False,
            "interaction_policy": "wait",
            "auto_resume_interaction": True,
            "interaction_timeout": 0.1,
        }
        job2 = manager2.submit(
            "acquisition",
            "Same domain revisit bounded",
            ["10.1021/first", "10.1021/second"],
            lambda ctx: service.run(["10.1021/first", "10.1021/second"], opts2, ctx),
            parameters={"options": opts2},
        )
        res_loop_free = wait_job(manager2, job2["id"], timeout=10.0)
        assert calls == ["10.1021/first", "10.1021/second", "10.1021/first"]
        assert res_loop_free["result"]["items"][0]["status"] == "INTERACTION_REQUIRED"
    finally:
        manager2.close(wait=True)


def test_run_forwards_allow_fake_ip_to_acquire_supplements_and_emits_browser_session(
    tmp_path, monkeypatch
):
    from an_testkit.pdf import write_pdf

    from aletheia_nexus.acquire.access.models import (
        ChallengeKind,
        ChallengeReport,
    )
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.workbench import supplements as sup_mod

    lib = tmp_path / "library"
    lib.mkdir()
    pdf_path = lib / "verified.pdf"
    write_pdf(
        pdf_path, [[(50, 720, 12, "Verified 10.1000/fakeip")]], title="Fake IP Paper"
    )
    sidecar = acquisition_sidecar_path(pdf_path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        __import__("json").dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {"doi": "10.1000/fakeip", "expected_title": "Fake IP Paper"},
                "candidate": {"url": "https://www.nature.com/articles/fakeip"},
                "retrieval": {"sha256": sha256_file(pdf_path)},
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
            }
        ),
        encoding="utf-8",
    )

    supplements_kwargs = []
    interactions = []

    def fake_acquire_supplements(*args, **kwargs):
        supplements_kwargs.append(kwargs)
        return {"status": "SI_NOT_FOUND", "items": [], "errors": [], "diagnostics": []}

    class FakeSession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, *_):
            return None

    def batch(papers, *, browser_session, **kwargs):
        browser_session.config.interaction_callback(
            ChallengeReport(ChallengeKind.CAPTCHA),
            "https://publisher.example/check?token=secret",
        )
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0],
                    papers[0].doi,
                    BatchItemStatus.VERIFIED,
                    verified_path=pdf_path,
                )
            ]
        )

    class RecordingContext:
        def checkpoint(self, *, pump=None):
            pass

        def should_skip(self, key):
            return False

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

        def begin_interaction(self, details):
            interactions.append(details)

        def wait_interaction(self, details, **kwargs):
            interactions.append(details)
            return "continue"

    monkeypatch.setattr(acquisition, "BrowserSession", FakeSession)
    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)
    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_acquire_supplements)

    service = AcquisitionService(lib)
    res = service.run(
        ["10.1000/fakeip"],
        {
            "public_only": False,
            "browser_enabled": True,
            "allow_fake_ip": True,
            "include_si": True,
            "browser": {"profile_name": "audit-prof", "launch_mode": "normal"},
        },
        RecordingContext(),
    )
    assert res["status"] == "COMPLETED"
    assert supplements_kwargs and supplements_kwargs[0]["allow_fake_ip"] is True
    assert interactions and interactions[0]["browser_session"] == "normal:audit-prof"


def test_run_passes_pump_events_to_all_checkpoints_bulk_interval_and_on_item(
    tmp_path, monkeypatch
):
    checkpoint_pumps = []
    pump_calls = []
    on_item_pumps = []

    class FakeSession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, seconds=0.25):
            pump_calls.append(seconds)

    def batch(papers, **kwargs):
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    papers[0], papers[0].doi, BatchItemStatus.EXHAUSTED
                )
            ]
        )

    class PumpCheckingContext:
        def checkpoint(self, *, pump=None):
            checkpoint_pumps.append(pump)

        def should_skip(self, key):
            return False

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

    monkeypatch.setattr(acquisition, "BrowserSession", FakeSession)
    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)

    def on_item(row, *, context=None):
        assert context is not None
        context.checkpoint()
        on_item_pumps.append(True)
        return row

    res = AcquisitionService(tmp_path).run(
        ["10.1000/one", "10.1000/two"],
        {"include_si": False, "bulk_interval": 0.05},
        PumpCheckingContext(),
        on_item=on_item,
    )
    assert res["status"] == "FAILED"
    # Pre-paper, bulk_interval, post-paper (x2) + 2 on_item checkpoints all received pump_events
    assert len(checkpoint_pumps) >= 6
    assert all(p is not None and p.__name__ == "pump_events" for p in checkpoint_pumps)
    assert on_item_pumps == [True, True]
    assert pump_calls and all(0 < s <= 0.2 for s in pump_calls)


def test_m2_deferred_gates_end_of_batch_revisit_audit_and_skip_guard(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.workbench import acquisition_sidecar_path, write_pdf

    from aletheia_nexus.services.library import sha256_file

    class FakeSession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, seconds=0.25):
            pass

    call_counts: dict[str, int] = {}

    def _browser_res(url: str, status: str, error: str | None = None):
        return SimpleNamespace(
            browser_attempts=[
                SimpleNamespace(
                    final_url=url,
                    status=status,
                    error=error,
                    message=error,
                    attempts=1,
                    elapsed_seconds=0.1,
                    source_candidate=None,
                    challenge_history=(),
                    bibliographic_conflicts=(),
                    file_attempts=(),
                )
            ],
            base_result=None,
            verified_result=None,
        )

    def _ensure_pdf(out_dir: Path, paper) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{paper.doi.replace('/', '_')}.pdf"
        target = out_dir / fname
        if not target.exists():
            write_pdf(target, "Verified full text content for revisit")
            digest = sha256_file(target)
            sc = acquisition_sidecar_path(target)
            sc.parent.mkdir(parents=True, exist_ok=True)
            sc.write_text(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/acquisition-record/v1",
                        "status": "VERIFIED",
                        "target": {
                            "title": paper.title or paper.doi,
                            "doi": paper.doi,
                            "article_id": f"doi:{paper.doi}",
                        },
                        "retrieval": {
                            "sha256": digest,
                            "final_url": "https://pub.example.org/verified.pdf",
                        },
                        "pdf_validation": {"valid_pdf": True, "page_count": 1},
                        "identity_validation": {
                            "status": "MATCH",
                            "document_role": "ARTICLE",
                        },
                    }
                ),
                encoding="utf-8",
            )
        return target

    def fake_batch(papers, **kwargs):
        paper = papers[0]
        out_dir = Path(kwargs["output_dir"])
        call_counts[paper.doi] = call_counts.get(paper.doi, 0) + 1
        attempt = call_counts[paper.doi]
        if paper.doi == "10.1000/gate-cleared":
            if attempt == 1:
                return SimpleNamespace(
                    items=[
                        BatchAcquisitionItem(
                            paper,
                            paper.doi,
                            BatchItemStatus.AUTH_REQUIRED,
                            result=_browser_res(
                                "https://pub.example.org/paper1",
                                "AUTH_REQUIRED",
                                "login_required",
                            ),
                            error="login_required",
                        )
                    ]
                )
            valid_pdf = _ensure_pdf(out_dir, paper)
            return SimpleNamespace(
                items=[
                    BatchAcquisitionItem(
                        paper,
                        paper.doi,
                        BatchItemStatus.VERIFIED,
                        verified_path=valid_pdf,
                        result=_browser_res(
                            "https://pub.example.org/paper1",
                            "VERIFIED",
                        ),
                    )
                ]
            )
        if paper.doi == "10.1000/gate-still-blocked":
            return SimpleNamespace(
                items=[
                    BatchAcquisitionItem(
                        paper,
                        paper.doi,
                        BatchItemStatus.INTERACTION_REQUIRED,
                        result=_browser_res(
                            "https://pub.example.org/paper2",
                            "INTERACTION_REQUIRED",
                            "challenge_active",
                        ),
                        error="challenge_active",
                    )
                ]
            )
        valid_pdf = _ensure_pdf(out_dir, paper)
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    paper,
                    paper.doi,
                    BatchItemStatus.VERIFIED,
                    verified_path=valid_pdf,
                    result=_browser_res(
                        "https://pub.example.org/unlock",
                        "VERIFIED",
                    ),
                )
            ]
        )

    class AuditContext:
        def __init__(self, skipped: set[str] | None = None):
            self.skipped = skipped or set()
            self.recorded = []

        def checkpoint(self, *, pump=None):
            pass

        def should_skip(self, key):
            return key in self.skipped

        def progress(self, *args, **kwargs):
            pass

        def record(self, key, status, **kwargs):
            self.recorded.append((key, status, kwargs))

        def begin_interaction(self, details):
            pass

        def wait_interaction(self, details, **kwargs):
            return "continue"

        def finish_interaction(self, *args, **kwargs):
            pass

    monkeypatch.setattr(acquisition, "BrowserSession", FakeSession)
    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", fake_batch)

    service = AcquisitionService(tmp_path / "run1")
    ctx = AuditContext()
    res = service.run(
        [
            "10.1000/gate-cleared",
            "10.1000/gate-still-blocked",
            "10.1000/gate-unlock",
        ],
        {
            "public_only": False,
            "browser_enabled": True,
            "include_si": False,
            "interaction_policy": "wait",
            "bulk_interval": 0,
        },
        ctx,
    )
    by_doi = {it["request"]["doi"]: it for it in res["items"]}
    # First gated item cleared after domain unlock -> exactly 1 revisit, sanitized audit payload
    assert call_counts["10.1000/gate-cleared"] == 2
    assert by_doi["10.1000/gate-cleared"]["status"] == "VERIFIED"
    dr1 = by_doi["10.1000/gate-cleared"]["deferred_revisit"]
    assert dr1 == {
        "triggered": True,
        "trigger": "same_domain_cleared",
        "attempt_count": 1,
        "initial_status": "AUTH_REQUIRED",
        "final_status": "VERIFIED",
        "domains": ["pub.example.org"],
    }
    # Second gated item still blocked -> still records 1 revisit & sanitized final_status
    assert call_counts["10.1000/gate-still-blocked"] == 2
    dr2 = by_doi["10.1000/gate-still-blocked"]["deferred_revisit"]
    assert dr2["triggered"] is True
    assert dr2["attempt_count"] == 1
    assert dr2["initial_status"] == "INTERACTION_REQUIRED"
    assert dr2["final_status"] == "INTERACTION_REQUIRED"
    assert len(res["deferred_revisits"]) == 2
    for audit in res["deferred_revisits"]:
        assert set(audit.keys()) == {
            "request_key",
            "triggered",
            "trigger",
            "attempt_count",
            "initial_status",
            "final_status",
            "domains",
        }

    # Explicit interaction_policy="skip" never queues or triggers deferred revisit
    call_counts.clear()
    service_skip = AcquisitionService(tmp_path / "run2")
    res_skip = service_skip.run(
        ["10.1000/gate-cleared", "10.1000/gate-unlock"],
        {
            "public_only": False,
            "browser_enabled": True,
            "include_si": False,
            "interaction_policy": "skip",
            "bulk_interval": 0,
        },
        AuditContext(),
    )
    assert call_counts["10.1000/gate-cleared"] == 1
    assert res_skip["deferred_revisits"] == []
    assert "deferred_revisit" not in res_skip["items"][0]


def test_r4_batch_end_live_reverification_catches_earlier_paper_degradation(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.pdf import pdf_bytes

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.batch import MaximizedAcquisitionStatus
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench.acquisition import AcquisitionService

    # Subcase A: earlier main PDF tampered during paper 2
    lib_a = LibraryService(tmp_path / "lib_a", reference_roots=[tmp_path / "ws_a"])
    svc_a = AcquisitionService(lib_a.root, tmp_path / "ws_a", library=lib_a)
    p1_pdf_holder: list[Path] = []

    def fake_acq_a(value, *, output_dir, **_):
        req = value
        dest = Path(output_dir) / (req.folder or "")
        dest.mkdir(parents=True, exist_ok=True)
        slug = req.doi.rsplit("/", 1)[1]
        if req.doi.endswith("p2") and p1_pdf_holder:
            p1_pdf_holder[0].write_bytes(b"corrupted_later_in_batch")
        pdf = dest / f"{slug}.pdf"
        pdf.write_bytes(pdf_bytes(title=slug))
        sc = acquisition_sidecar_path(pdf)
        sc.parent.mkdir(parents=True, exist_ok=True)
        sc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": req.doi, "expected_title": slug},
                    "retrieval": {"sha256": sha256_file(pdf)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        if req.doi.endswith("p1"):
            p1_pdf_holder.append(pdf)
        return SimpleNamespace(
            status=MaximizedAcquisitionStatus.VERIFIED,
            doi=req.doi,
            verified_path=pdf,
            verified_result=None,
            message="verified",
            base_result=None,
            elsevier_attempt=None,
            browser_attempts=(),
        )

    monkeypatch.setattr(batch, "_acquire_item", fake_acq_a)
    res_a = svc_a.run(
        [
            {"doi": "10.1000/batch-p1", "folder": "A"},
            {"doi": "10.1000/batch-p2", "folder": "A"},
        ],
        {
            "public_only": True,
            "browser_enabled": False,
            "include_si": False,
            "bulk_interval": 0,
        },
        None,
    )
    by_doi_a = {it["request"]["doi"]: it for it in res_a["items"]}
    assert res_a["status"] != "COMPLETED"
    assert res_a["needs_review"] is True
    assert by_doi_a["10.1000/batch-p1"]["status"] == "NEEDS_REVIEW"
    assert by_doi_a["10.1000/batch-p1"]["main_status"] == "NEEDS_REVIEW"
    assert by_doi_a["10.1000/batch-p2"]["status"] == "VERIFIED"

    # Subcase B: earlier SI attachment tampered during paper 2's acquire_supplements
    lib_b = LibraryService(tmp_path / "lib_b", reference_roots=[tmp_path / "ws_b"])
    svc_b = AcquisitionService(lib_b.root, tmp_path / "ws_b", library=lib_b)
    p1_si_holder: list[Path] = []

    def fake_acq_b(value, *, output_dir, **_):
        req = value
        dest = Path(output_dir) / (req.folder or "")
        dest.mkdir(parents=True, exist_ok=True)
        slug = req.doi.rsplit("/", 1)[1]
        pdf = dest / f"{slug}.pdf"
        pdf.write_bytes(pdf_bytes(title=slug))
        sc = acquisition_sidecar_path(pdf)
        sc.parent.mkdir(parents=True, exist_ok=True)
        sc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": req.doi, "expected_title": slug},
                    "retrieval": {"sha256": sha256_file(pdf)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(
            status=MaximizedAcquisitionStatus.VERIFIED,
            doi=req.doi,
            verified_path=pdf,
            verified_result=None,
            message="verified",
            base_result=None,
            elsevier_attempt=None,
            browser_attempts=(),
        )

    def fake_si_b(main_pdf_path, *, library=None, **_):
        mp = Path(main_pdf_path)
        if mp.stem.endswith("si2") and p1_si_holder:
            p1_si_holder[0].write_bytes(b"tampered_si_1")
        src_obj = validate_parser_input(mp)
        si_dir = mp.parent / "SI"
        si_json = si_dir / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{mp.stem}__SI-01.csv"
        si_file.write_text("k,v\n1,2\n", encoding="utf-8")
        si_sha = sha256_file(si_file)
        rc = _receipt_path(si_file)
        rc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "sha256": si_sha,
                    "parent": {
                        "doi": src_obj.doi,
                        "pdf_sha256": src_obj.pdf_sha256,
                        "article_id": src_obj.article_id,
                        "sidecar_sha256": src_obj.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        if library is not None:
            library.register_attachment(
                mp, si_file, role="SUPPLEMENT", source_record=rc
            )
        inv_p = si_json / f"{mp.stem}.si-inventory.json"
        inv_obj = {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": src_obj.doi,
            "parent_sha256": src_obj.pdf_sha256,
            "discovery": {"status": "CHECKED", "issues": []},
            "delivery": {
                "status": "COMPLETED",
                "all_selected_candidates_delivered": True,
            },
            "counts": {"discovered_candidates": 1, "unique_delivered_files": 1},
            "sources": [{"id": "article", "status": "DISCOVERED"}],
            "entries": [
                {
                    "id": "e1",
                    "role": "SUPPLEMENT",
                    "delivery": {
                        "status": "SAVED",
                        "path": str(si_file),
                        "sha256": si_sha,
                        "source_record": str(rc),
                    },
                }
            ],
        }
        inv_p.write_text(json.dumps(inv_obj), encoding="utf-8")
        if mp.stem.endswith("si1"):
            p1_si_holder.append(si_file)
        return {
            "status": "COMPLETED",
            "items": [
                {
                    "status": "SAVED",
                    "role": "SUPPLEMENT",
                    "path": str(si_file),
                    "sha256": si_sha,
                    "source_record": str(rc),
                }
            ],
            "inventory_path": str(inv_p),
            "inventory_persisted": True,
            "inventory": inv_obj,
            "errors": [],
            "truncated": False,
        }

    monkeypatch.setattr(batch, "_acquire_item", fake_acq_b)
    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_si_b)
    res_b = svc_b.run(
        [
            {"doi": "10.1000/batch-si1", "folder": "B"},
            {"doi": "10.1000/batch-si2", "folder": "B"},
        ],
        {
            "public_only": True,
            "browser_enabled": False,
            "include_si": True,
            "bulk_interval": 0,
        },
        None,
    )
    by_doi_b = {it["request"]["doi"]: it for it in res_b["items"]}
    assert res_b["status"] != "COMPLETED"
    assert res_b["needs_review"] is True
    assert by_doi_b["10.1000/batch-si1"]["status"] == "VERIFIED"
    assert by_doi_b["10.1000/batch-si1"]["si_status"] != "COMPLETED"
    assert by_doi_b["10.1000/batch-si1"]["needs_review"] is True


def test_r4_challenger1_batch_end_verifies_partial_si_receipt_degradation(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.pdf import pdf_bytes

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.batch import MaximizedAcquisitionStatus
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.services.library import LibraryService, sha256_file
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench.acquisition import AcquisitionService

    lib = LibraryService(tmp_path / "lib", reference_roots=[tmp_path / "ws"])
    svc = AcquisitionService(lib.root, tmp_path / "ws", library=lib)
    p1_rc_holder: list[Path] = []

    def fake_acq(value, *, output_dir, **_):
        req = value
        dest = Path(output_dir) / (req.folder or "")
        dest.mkdir(parents=True, exist_ok=True)
        slug = req.doi.rsplit("/", 1)[1]
        pdf = dest / f"{slug}.pdf"
        pdf.write_bytes(pdf_bytes(title=slug))
        sc = acquisition_sidecar_path(pdf)
        sc.parent.mkdir(parents=True, exist_ok=True)
        sc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": req.doi, "expected_title": slug},
                    "retrieval": {"sha256": sha256_file(pdf)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(
            status=MaximizedAcquisitionStatus.VERIFIED,
            doi=req.doi,
            verified_path=pdf,
            verified_result=None,
            message="verified",
            base_result=None,
            elsevier_attempt=None,
            browser_attempts=(),
        )

    def fake_si(main_pdf_path, *, library=None, **_):
        mp = Path(main_pdf_path)
        if mp.stem.endswith("part2") and p1_rc_holder:
            # Degrade Paper 1's .attachment.json receipt while Paper 2 runs
            p1_rc_holder[0].unlink()
        src_obj = validate_parser_input(mp)
        si_dir = mp.parent / "SI"
        si_json = si_dir / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{mp.stem}__SI-01.csv"
        si_file.write_text("k,v\n1,2\n", encoding="utf-8")
        si_sha = sha256_file(si_file)
        rc = _receipt_path(si_file)
        rc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "sha256": si_sha,
                    "parent": {
                        "doi": src_obj.doi,
                        "pdf_sha256": src_obj.pdf_sha256,
                        "article_id": src_obj.article_id,
                        "sidecar_sha256": src_obj.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        if library is not None:
            library.register_attachment(
                mp, si_file, role="SUPPLEMENT", source_record=rc
            )
        inv_p = si_json / f"{mp.stem}.si-inventory.json"
        if mp.stem.endswith("part1"):
            p1_rc_holder.append(rc)
            inv_obj = {
                "schema": "aletheia-nexus/supplement-inventory/v1",
                "doi": src_obj.doi,
                "parent_sha256": src_obj.pdf_sha256,
                "discovery": {"status": "CHECKED", "issues": []},
                "delivery": {
                    "status": "PARTIAL",
                    "all_selected_candidates_delivered": False,
                },
                "counts": {"discovered_candidates": 2, "unique_delivered_files": 1},
                "sources": [{"id": "article", "status": "DISCOVERED"}],
                "entries": [
                    {
                        "id": "e1",
                        "role": "SUPPLEMENT",
                        "delivery": {
                            "status": "SAVED",
                            "path": str(si_file),
                            "sha256": si_sha,
                            "source_record": str(rc),
                        },
                    },
                    {
                        "id": "e2",
                        "role": "SUPPLEMENT",
                        "delivery": {"status": "FAILED"},
                    },
                ],
            }
            inv_p.write_text(json.dumps(inv_obj), encoding="utf-8")
            return {
                "status": "PARTIAL",
                "items": [
                    {
                        "status": "SAVED",
                        "role": "SUPPLEMENT",
                        "path": str(si_file),
                        "sha256": si_sha,
                        "source_record": str(rc),
                    },
                    {
                        "status": "FAILED",
                        "role": "SUPPLEMENT",
                        "error": "NETWORK_ERROR",
                    },
                ],
                "inventory_path": str(inv_p),
                "inventory_persisted": True,
                "inventory": inv_obj,
                "errors": [{"status": "FAILED"}],
                "truncated": False,
            }
        inv_obj = {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": src_obj.doi,
            "parent_sha256": src_obj.pdf_sha256,
            "discovery": {"status": "CHECKED", "issues": []},
            "delivery": {
                "status": "COMPLETED",
                "all_selected_candidates_delivered": True,
            },
            "counts": {"discovered_candidates": 1, "unique_delivered_files": 1},
            "sources": [{"id": "article", "status": "DISCOVERED"}],
            "entries": [
                {
                    "id": "e1",
                    "role": "SUPPLEMENT",
                    "delivery": {
                        "status": "SAVED",
                        "path": str(si_file),
                        "sha256": si_sha,
                        "source_record": str(rc),
                    },
                }
            ],
        }
        inv_p.write_text(json.dumps(inv_obj), encoding="utf-8")
        return {
            "status": "COMPLETED",
            "items": [
                {
                    "status": "SAVED",
                    "role": "SUPPLEMENT",
                    "path": str(si_file),
                    "sha256": si_sha,
                    "source_record": str(rc),
                }
            ],
            "inventory_path": str(inv_p),
            "inventory_persisted": True,
            "inventory": inv_obj,
            "errors": [],
            "truncated": False,
        }

    monkeypatch.setattr(batch, "_acquire_item", fake_acq)
    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_si)
    res = svc.run(
        [
            {"doi": "10.1000/c1-part1", "folder": "C1"},
            {"doi": "10.1000/c1-part2", "folder": "C1"},
        ],
        {
            "public_only": True,
            "browser_enabled": False,
            "include_si": True,
            "bulk_interval": 0,
        },
        None,
    )
    by_doi = {it["request"]["doi"]: it for it in res["items"]}
    assert res["needs_review"] is True
    assert by_doi["10.1000/c1-part1"]["status"] == "NEEDS_REVIEW"
    assert by_doi["10.1000/c1-part1"]["si_status"] == "NEEDS_REVIEW"
    assert by_doi["10.1000/c1-part1"]["needs_review"] is True
    assert (
        by_doi["10.1000/c1-part1"]["supplements"]["items"][0]["status"]
        == "NEEDS_REVIEW"
    )
