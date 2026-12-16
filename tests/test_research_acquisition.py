"""Public acquisition uses real batch/checkpoints and source gates, mocked network only."""

import json
from pathlib import Path

import pytest
from an_testkit.research import make_app
from an_testkit.research import public_network as public_network

from aletheia_nexus.acquire.access import service
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.research_app import read_json

pytestmark = pytest.mark.mcp


def request():
    return {"papers": [{"doi": "10.5555/first"}, {"doi": "10.5555/second"}]}


def test_si_only_requires_its_own_grant_and_never_calls_main_engine(
    tmp_path, monkeypatch
):
    from aletheia_nexus.workbench.standalone_supplements import (
        StandaloneSupplementService,
    )

    calls = []

    def si(self, papers, *, context, **policy):
        calls.append((papers, policy, self.library.root))
        assert policy["max_files"] == 20 and policy["max_bytes"] == 100 * 1024**2
        return {
            "status": "COMPLETED",
            "items": [],
            "main_status": "NOT_REQUESTED",
            "model_calls": 0,
        }

    monkeypatch.setattr(StandaloneSupplementService, "acquire_many", si)
    app = make_app(tmp_path, network=True)
    payload = {**request(), "si_only": True}
    try:
        preview = app.acquire_documents(payload)
        assert preview["status"] == "AUTHORIZATION_REQUIRED" and not calls
        assert "Independent public SI acquisition" in preview["plan"]
        token = app.authorize("acquire", request())
        with pytest.raises(ProcessingError, match="expired_or_changed"):
            app.acquire_documents(payload, authorization=token, background=False)
        token = app.authorize("acquire", payload)
        result = app.acquire_documents(payload, authorization=token, background=False)
        assert (
            result["status"] == "COMPLETED" and result["main_status"] == "NOT_REQUESTED"
        )
        assert len(calls) == 1 and calls[0][2].is_relative_to(app.workspace)
        with pytest.raises(ProcessingError):
            app.acquire_documents(payload, authorization=token, background=False)
        assert not list(app.workspace.rglob("*.acquisition.json"))
    finally:
        app.close()


def test_si_mode_cannot_resume_main_checkpoint_or_accept_non_boolean(tmp_path):
    app = make_app(tmp_path, network=True)
    try:
        with pytest.raises(ValueError, match="boolean"):
            app.acquire_documents({**request(), "si_only": "true"})
        with pytest.raises(ValueError, match="checkpoints"):
            app.acquire_documents(
                {**request(), "si_only": True, "resume_job_id": "a" * 32}
            )
    finally:
        app.close()


def test_independent_network_switch_preview_and_scope_bound_one_use(
    tmp_path, public_network
):
    calls, _ = public_network
    app = make_app(tmp_path, remote=True)
    try:
        with pytest.raises(ProcessingError, match="network_disabled"):
            app.acquire_documents(request())
        app.network = True
        preview = app.acquire_documents(request())
        assert (
            preview["status"] == "AUTHORIZATION_REQUIRED"
            and not preview["network_access"]
        )
        saved = read_json(Path(preview["authorization_request"]))
        assert saved["scope"] == "acquire" and calls == []
        with pytest.raises(ProcessingError, match="local_authorization_required"):
            app.acquire_documents(
                request(), authorization="confirmed=true", background=False
            )
        token = app.authorize("acquire", request())
        with pytest.raises(ProcessingError, match="expired_or_changed"):
            app.acquire_documents(
                {"papers": [{"doi": "10.5555/other"}]},
                authorization=token,
                background=False,
            )
        job = app.acquire_documents(request(), authorization=token, background=False)
        assert job["status"] == "PARTIAL" and job["kind"] == "acquisition"
        assert job["model_calls"] == 0 and len(job["items"]) == 2
        assert (
            job["items"][0]["identity_verified"]
            and job["items"][1]["public_status"] == "EXHAUSTED"
        )
        assert app.get_run_status(job["job_id"])["items"] == job["items"]
        with pytest.raises(ProcessingError, match="missing_or_used"):
            app.acquire_documents(request(), authorization=token, background=False)
    finally:
        app.close()


def test_resume_copies_only_verified_bytes_and_retries_failed_item(
    tmp_path, public_network
):
    calls, state = public_network
    app = make_app(tmp_path, network=True)
    try:
        first = app.acquire_documents(
            request(),
            authorization=app.authorize("acquire", request()),
            background=False,
        )
        old_paths = [
            Path(first["checkpoint"]),
            Path(first["items"][0]["pdf"]),
            Path(first["items"][0]["sidecar"]),
        ]
        old_hashes = {p: sha256_file(p) for p in old_paths}
        state["second_available"] = True
        resume = {**request(), "resume_job_id": first["job_id"]}
        recovered = app.acquire_documents(
            resume, authorization=app.authorize("acquire", resume), background=False
        )
        assert recovered["status"] == "COMPLETED"
        assert recovered["job_id"] != first["job_id"]
        assert recovered["items"][0]["resumed"] and not recovered["items"][1]["resumed"]
        assert calls == ["10.5555/first", "10.5555/second", "10.5555/second"]
        assert all(sha256_file(p) == checksum for p, checksum in old_hashes.items())
        assert Path(recovered["items"][0]["pdf"]) != old_paths[1]
        assert (
            sha256_file(Path(recovered["items"][0]["pdf"])) == old_hashes[old_paths[1]]
        )
        prepared = app.prepare_documents([row["pdf"] for row in recovered["items"]])
        assert len(prepared["documents"]) == 2 and not prepared["failures"]
    finally:
        app.close()


def test_resume_checkpoint_change_and_out_of_job_paths_are_rejected(
    tmp_path, public_network
):
    app = make_app(tmp_path, network=True)
    try:
        first = app.acquire_documents(
            request(),
            authorization=app.authorize("acquire", request()),
            background=False,
        )
        resume = {**request(), "resume_job_id": first["job_id"]}
        token = app.authorize("acquire", resume)
        path = Path(first["checkpoint"])
        data = read_json(path)
        data["changed_after_approval"] = True
        path.write_text(json.dumps(data), "utf-8")
        with pytest.raises(ProcessingError, match="expired_or_changed"):
            app.acquire_documents(resume, authorization=token, background=False)
        entry = next(r for r in data["records"].values() if r["status"] == "VERIFIED")
        entry["verified_path"] = str(app.roots[0] / "unselected.pdf")
        path.write_text(json.dumps(data), "utf-8")
        with pytest.raises(ProcessingError, match="checkpoint_path_outside_job"):
            app.acquire_documents(resume)
        with pytest.raises(ProcessingError, match="resume_scope_changed"):
            app.acquire_documents(
                {"papers": [{"doi": "10.5555/first"}], "resume_job_id": first["job_id"]}
            )
    finally:
        app.close()


def test_public_only_rejects_title_only_and_cnki_before_any_access(
    tmp_path, public_network
):
    from aletheia_nexus.core.paper_request import PaperRequest

    calls, _ = public_network
    with pytest.raises(ValueError, match="requires a DOI"):
        service.acquire_full_text_maximized(
            PaperRequest(title="A title"), output_dir=tmp_path, public_only=True
        )
    with pytest.raises(ValueError, match="CNKI"):
        service.acquire_full_text_maximized(
            "10.5555/first",
            output_dir=tmp_path,
            public_only=True,
            source_preference="cnki",
        )
    assert calls == []


def test_interruption_before_checkpoint_restarts_only_approved_scope(
    tmp_path, public_network
):
    calls, state = public_network
    app = make_app(tmp_path, network=True)
    try:
        first = app.acquire_documents(
            request(),
            authorization=app.authorize("acquire", request()),
            background=False,
        )
        Path(first["checkpoint"]).unlink()
        resume = {**request(), "resume_job_id": first["job_id"]}
        preview = app.acquire_documents(resume)
        assert "No checkpoint file was left" in preview["plan"]
        state["second_available"] = True
        recovered = app.acquire_documents(
            resume, authorization=app.authorize("acquire", resume), background=False
        )
        assert recovered["status"] == "COMPLETED"
        assert not any(item["resumed"] for item in recovered["items"])
        assert calls == ["10.5555/first", "10.5555/second"] * 2
    finally:
        app.close()


def test_si_only_writes_to_main_library_pool_and_binds_without_nicegui(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from an_testkit.pdf import write_pdf

    from aletheia_nexus import research_acquisition
    from aletheia_nexus.content.local import register_local_pdf
    from aletheia_nexus.services.library import LibraryService
    from aletheia_nexus.services.standalone_supplements import (
        StandaloneSupplementService,
    )

    lib_root = tmp_path / "main-library"
    lib = LibraryService(lib_root)
    doi = "10.5555/pool-si"
    title = "Library Pool SI Article"
    main_pdf = lib_root / "main-pool.pdf"
    write_pdf(
        main_pdf,
        [[(50, 730, 14, title), (50, 680, 12, doi)]],
        title=title,
    )
    register_local_pdf(main_pdf, output_dir=lib_root, doi=doi, title=title)
    lib.scan()

    app = make_app(tmp_path, network=True)
    app.library = lib
    try:
        payload = {"papers": [{"doi": doi}], "si_only": True}
        preview = app.acquire_documents(payload)
        assert str(lib_root / "SI" / "independent") in preview["plan"]

        def fake_acquire_many(self, requests, *, context, **policy):
            assert self.library.root == lib_root
            si_dir = self.library.root / "SI" / "independent"
            si_dir.mkdir(parents=True, exist_ok=True)
            return {
                "status": "COMPLETED",
                "items": [{"doi": doi, "status": "SAVED"}],
                "main_status": "NOT_REQUESTED",
                "model_calls": 0,
            }

        monkeypatch.setattr(
            StandaloneSupplementService, "acquire_many", fake_acquire_many
        )
        token = app.authorize("acquire", payload)
        result = app.acquire_documents(payload, authorization=token, background=False)
        assert result["status"] == "COMPLETED"
        assert (lib_root / "SI" / "independent").is_dir()

        bind_calls = []
        monkeypatch.setattr(
            StandaloneSupplementService,
            "bind",
            lambda self, pdf, ids=None: (
                bind_calls.append((self.library.root, Path(pdf), ids))
                or {"status": "COMPLETED", "items": []}
            ),
        )
        bound = research_acquisition.bind_standalone_supplements(
            SimpleNamespace(library=lib, path=lambda p: Path(p)),
            main_pdf,
            ["si_123"],
        )
        assert bound["status"] == "COMPLETED"
        assert bind_calls == [(lib_root, main_pdf, ["si_123"])]
    finally:
        app.close()
