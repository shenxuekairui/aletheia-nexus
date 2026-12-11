"""Installed CLI contract and first-run public-only path."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aletheia_nexus import cli
from aletheia_nexus.acquire.access.audit import audit_verified_pdf
from aletheia_nexus.acquire.fulltext import FullTextAcquisitionStatus


@pytest.fixture(params=["json", "legacy"])
def acquired_article(tmp_path, monkeypatch, request):
    from aletheia_nexus.acquire.access import service
    from aletheia_nexus.acquire.access.browser import BrowserSession

    def forbid_network(*args, **kwargs):
        raise AssertionError("Local import/resume must not acquire from network")

    monkeypatch.setattr(service, "acquire_full_text", forbid_network)
    monkeypatch.setattr(BrowserSession, "_ensure_started", forbid_network)
    source = (
        Path(__file__).resolve().parents[1]
        / "benchmarks/v07_fixtures/native_article.pdf"
    )
    original = source.read_bytes()
    doi = "10.5555/an.v07.native"
    output = tmp_path / "articles"
    command = [
        "acquire",
        doi,
        "--local-pdf",
        f"{doi}={source}",
        "--output-dir",
        str(output),
        "--non-interactive",
    ]
    assert cli.entrypoint(command) == 0
    report_path = output / "json" / "batch-report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    pdf = next(output.glob("*.pdf"))
    sidecar = output / "json" / pdf.with_suffix(".acquisition.json").name
    assert sidecar.is_file()
    assert not list(output.glob("*.json"))
    assert report["items"][0]["status"] == "VERIFIED"
    assert source.read_bytes() == original == pdf.read_bytes()
    if request.param == "legacy":
        # Simulate an existing flat download, including its old checkpoint.
        sidecar = sidecar.replace(output / sidecar.name)
        checkpoint = output / "json" / "batch-checkpoint.json"
        checkpoint.replace(output / checkpoint.name)
    assert cli.entrypoint(command) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["items"][0]["resumed"]
    assert audit_verified_pdf(pdf, doi=doi)["status"] == "PASSED"
    assert cli.entrypoint(["parse", str(pdf), "--doi", doi, "--fail-on-partial"]) == 0
    return pdf, sidecar, pdf.with_suffix(".parsed.json")


def test_cli_acquire_resume_parse_search_and_export(acquired_article, capsys):
    pdf, sidecar, parsed = acquired_article
    before = {
        path: hashlib.sha256(path.read_bytes()).hexdigest() for path in acquired_article
    }
    assert cli.entrypoint(["search", str(parsed), "Methods", "--verify-sources"]) == 0
    assert "page 1" in capsys.readouterr().out
    for format_name, suffix in (
        ("markdown", ".ai.md"),
        ("jsonl", ".ai.jsonl"),
        ("chunks", ".chunks.json"),
    ):
        output = parsed.with_suffix(suffix)
        args = ["export", str(parsed), "--format", format_name, "--output", str(output)]
        assert cli.entrypoint(args) == 0
        exported = output.read_bytes()
        assert exported
        assert cli.entrypoint(args) == 7
        assert cli.entrypoint([*args, "--overwrite"]) == 0
        assert output.read_bytes() == exported
    assert before == {
        path: hashlib.sha256(path.read_bytes()).hexdigest() for path in acquired_article
    }


@pytest.mark.parametrize("target_index", [0, 1, 2])
def test_cli_export_cannot_overwrite_input_or_known_sources(
    acquired_article, target_index
):
    originals = {path: path.read_bytes() for path in acquired_article}
    assert (
        cli.entrypoint(
            [
                "export",
                str(acquired_article[2]),
                "--format",
                "markdown",
                "--output",
                str(acquired_article[target_index]),
                "--overwrite",
            ]
        )
        == 7
    )
    assert originals == {path: path.read_bytes() for path in acquired_article}


def test_entrypoint_help_and_doctor(capsys):
    assert cli.entrypoint(["--help"]) == 0
    help_text = capsys.readouterr().out
    assert "溯光" in help_text and "Aletheia Nexus" in help_text
    assert "aletheia-nexus acquire" in help_text
    assert cli.entrypoint(["doctor"]) == 0
    assert "Python:" in capsys.readouterr().out
    assert cli.entrypoint(["doctor", "--help"]) == 0


def test_doctor_explains_optional_browser_setup(monkeypatch, capsys):
    monkeypatch.setattr(cli.util, "find_spec", lambda name: None)
    assert cli.entrypoint(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "Browser extra: not installed" in output
    assert "python -m playwright install chromium" in output


def test_entrypoint_dispatches_acquire(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "main", lambda argv: seen.append(argv) or 7)
    assert cli.entrypoint(["acquire", "10.1000/example"]) == 7
    assert seen == [["10.1000/example"]]


def test_installed_browser_provisioner_dispatch_without_source_checkout(monkeypatch):
    from aletheia_nexus.acquire.access.browser_engine import installer

    calls = []
    monkeypatch.setattr(installer, "main", lambda: calls.append(True) or 0)
    assert cli.entrypoint(["browser-install"]) == 0
    assert calls == [True]


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--cnki"],
        ["--no-cnki"],
        ["--no-cnki-context-request"],
        ["--cnki-context-request"],
        ["--browser-launch-mode", "normal"],
        ["--browser-launch-mode", "managed"],
        ["--cnki-paper-interval", "8.5"],
        ["--cnki-paper-interval", "0"],
        ["--browser-use-system-proxy"],
        ["--direct-connection"],
        ["--browser-direct-connection"],
    ],
)
@pytest.mark.parametrize("cdp", [False, True])
def test_installed_cli_title_only_request_honors_noninteractive_and_exit_status(
    monkeypatch, tmp_path, flags, cdp
):
    from aletheia_nexus.acquire.access import (
        BatchAcquisitionItem,
        BatchAcquisitionResult,
        BatchItemStatus,
        PaperRequest,
    )

    def acquire(values, **kwargs):
        assert values == [PaperRequest(title="明确的中文题名", authors=("张三",))]
        config = kwargs["browser_config"]
        assert config.resolved_use_system_proxy is not any(
            flag in flags
            for flag in ("--direct-connection", "--browser-direct-connection")
        )
        assert config.launch_mode == (
            flags[flags.index("--browser-launch-mode") + 1]
            if "--browser-launch-mode" in flags
            else "auto"
        )
        assert config.interactive is False and config.wait_for_interaction is False
        assert config.interaction_callback is None
        assert config.cnki_enabled == ("--no-cnki" not in flags)
        assert config.cnki_context_request == ("--cnki-context-request" in flags)
        assert config.cnki_paper_interval == (
            float(flags[flags.index("--cnki-paper-interval") + 1])
            if "--cnki-paper-interval" in flags
            else 5.0
        )
        assert kwargs["stop_on_interaction"] is False
        return BatchAcquisitionResult(
            items=(
                BatchAcquisitionItem(
                    input_value=values[0],
                    doi=None,
                    status=BatchItemStatus.EXHAUSTED,
                    request_key=values[0].key,
                ),
            ),
            checkpoint_path=None,
            halted_for_interaction=False,
            elapsed_seconds=0,
        )

    launches = []
    monkeypatch.setattr(cli, "_cdp_ready", lambda endpoint: False)
    monkeypatch.setattr(cli, "_start_cdp_browser", lambda *a, **kw: launches.append(kw))
    monkeypatch.setattr(cli, "acquire_full_text_batch_maximized", acquire)
    assert (
        cli.entrypoint(
            [
                "acquire",
                "--title",
                "明确的中文题名",
                "--author",
                "张三",
                "--non-interactive",
                "--fail-on-unverified",
                "--output-dir",
                str(tmp_path),
                *flags,
                *(["--cdp-endpoint", "http://127.0.0.1:9222"] if cdp else []),
            ]
        )
        == 4
    )
    assert len(launches) == int(cdp)
    if cdp:
        assert launches[0]["use_system_proxy"] is not any(
            flag in flags
            for flag in ("--direct-connection", "--browser-direct-connection")
        )
    report = json.loads(
        (tmp_path / "json" / "batch-report.json").read_text(encoding="utf-8")
    )
    assert report["items"][0]["doi"] is None
    assert report["items"][0]["input"]["authors"] == ["张三"]


def test_entrypoint_dispatches_parse(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "parse_main", lambda argv: seen.append(argv) or 8)
    assert cli.entrypoint(["parse", "paper.pdf", "--doi", "10.1000/example"]) == 8
    assert seen == [["paper.pdf", "--doi", "10.1000/example"]]


def test_entrypoint_dispatches_search(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "search_main", lambda argv: seen.append(argv) or 9)
    assert cli.entrypoint(["search", "paper.parsed.json", "method"]) == 9
    assert seen == [["paper.parsed.json", "method"]]


def test_entrypoint_dispatches_export(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "export_main", lambda argv: seen.append(argv) or 10)
    assert (
        cli.entrypoint(
            [
                "export",
                "paper.parsed.json",
                "--format",
                "chunks",
                "--output",
                "paper.chunks.json",
            ]
        )
        == 10
    )
    assert seen == [
        [
            "paper.parsed.json",
            "--format",
            "chunks",
            "--output",
            "paper.chunks.json",
        ]
    ]


def test_parse_cli_reports_typed_gate_error(monkeypatch, capsys):
    from aletheia_nexus.content import ParserInputError, ParserInputErrorCode

    def fail(*args, **kwargs):
        raise ParserInputError(ParserInputErrorCode.PDF_HASH_MISMATCH, "changed")

    monkeypatch.setattr(cli, "parse_document", fail)
    assert cli.parse_main(["paper.pdf", "--doi", "10.1000/example"]) == 5
    assert "PDF_HASH_MISMATCH" in capsys.readouterr().err


def test_search_cli_prints_page_anchor(monkeypatch, capsys):
    hit = SimpleNamespace(
        page=2,
        section_heading="Methods",
        score=2.5,
        bbox=(0.1, 0.2, 0.3, 0.4),
        text="Measured at 25 C.",
    )
    artifact = SimpleNamespace(
        search=lambda *args, **kwargs: [hit],
        verify_local_sources=lambda: {"pdf": True, "acquisition_sidecar": True},
    )
    monkeypatch.setattr(cli, "load_parsed_document", lambda path: artifact)
    assert cli.search_main(["paper.parsed.json", "measured"]) == 0
    output = capsys.readouterr().out
    assert "page 2 [Methods]" in output
    assert "Measured at 25 C." in output


def test_public_only_accepts_direct_doi_without_browser(monkeypatch, tmp_path, capsys):
    def acquire(doi, **options):
        assert doi == "10.1000/example"
        assert options["output_dir"] == tmp_path
        return SimpleNamespace(
            status=FullTextAcquisitionStatus.EXHAUSTED,
            verified_result=None,
            message="No verified main article.",
        )

    monkeypatch.setattr(cli, "acquire_full_text", acquire)
    assert (
        cli.main(["10.1000/example", "--public-only", "--output-dir", str(tmp_path)])
        == 0
    )
    assert "EXHAUSTED" in capsys.readouterr().out
    assert (
        cli.main(
            [
                "10.1000/example",
                "--public-only",
                "--output-dir",
                str(tmp_path),
                "--fail-on-unverified",
            ]
        )
        == 4
    )


def test_public_only_rejects_multiple_dois(tmp_path):
    path = tmp_path / "dois.txt"
    path.write_text("10.1000/one\n10.1000/two\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.main([str(path), "--public-only"])
    assert exc.value.code == 2


@pytest.mark.parametrize("use_system_proxy", [None, False, True])
def test_dedicated_cdp_browser_proxy_mode(monkeypatch, tmp_path, use_system_proxy):
    launched = []
    monkeypatch.setattr(cli, "_find_browser", lambda: Path("C:/Edge/msedge.exe"))
    monkeypatch.setattr(
        cli.subprocess,
        "Popen",
        lambda args, **kwargs: launched.append(args),
    )
    monkeypatch.setattr(cli, "_cdp_ready", lambda endpoint: True)

    options = {} if use_system_proxy is None else {"use_system_proxy": use_system_proxy}
    cli._start_cdp_browser(
        "http://127.0.0.1:9222",
        tmp_path / "profile",
        **options,
    )

    assert len(launched) == 1
    assert "--remote-debugging-address=127.0.0.1" in launched[0]
    assert ("--no-proxy-server" in launched[0]) is (use_system_proxy is False)


@pytest.mark.parametrize(
    "direct", ["--direct-connection", "--browser-direct-connection"]
)
def test_cli_rejects_conflicting_network_modes(direct, monkeypatch):
    monkeypatch.setattr(
        cli, "_start_cdp_browser", lambda *a, **kw: pytest.fail("must not launch")
    )
    with pytest.raises(SystemExit) as error:
        cli.main(["10.1000/conflict", direct, "--browser-use-system-proxy"])
    assert error.value.code == 2


def test_doctor_json_emits_structured_snapshot(monkeypatch, capsys):
    monkeypatch.setattr(cli.util, "find_spec", lambda name: None)
    monkeypatch.setattr(
        cli.shutil,
        "which",
        lambda name: "/usr/bin/pdftoppm" if name == "pdftoppm" else None,
    )
    monkeypatch.setattr(cli, "fixed_installed_browser", lambda: None)
    monkeypatch.setattr(cli, "fixed_portable_browser", lambda: None)

    assert cli.entrypoint(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["browser_extra_installed"] is False
    assert payload["playwright_chromium_present"] is False
    assert payload["fixed_runtime_available"] is False
    assert payload["poppler_ready"] is True
    assert payload["tesseract_ready"] is False
    assert isinstance(payload["recommendations"], list) and payload["recommendations"]


def test_doctor_export_diagnostics_zero_secret_or_pdf_leaks(
    monkeypatch, tmp_path, capsys
):
    import zipfile

    from an_testkit.pdf import write_pdf

    from aletheia_nexus.core.diagnostics import DIAGNOSTIC_BUNDLE_SCHEMA
    from aletheia_nexus.core.logging_utils import WorkspaceEventLogger
    from aletheia_nexus.storage_paths import PathPreferences, StoragePaths

    ws = tmp_path / "ws"
    lib = tmp_path / "lib"
    ws.mkdir()
    lib.mkdir()
    write_pdf(ws / "paper.pdf", [[(50, 720, 12, "Confidential PDF")]], title="Secret")
    (ws / "paper.acquisition.json").write_text('{"secret":"nope"}', encoding="utf-8")
    (ws / "Cookies").write_text("SID=cookie-file-leak", encoding="utf-8")
    (ws / "settings.json").write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/workbench-settings/v1",
                "defaults": {
                    "cache_key": "keep-cache-key",
                    "Authorization": "Bearer settings-auth-leak",
                    "note": "Cookie: settings-cookie-leak",
                },
                "presets": {},
            }
        ),
        encoding="utf-8",
    )
    tasks_dir = ws / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "t1.json").write_text(
        json.dumps(
            {
                "id": "t1",
                "status": "FAILED",
                "updated_at": "2026-12-01T00:00:00Z",
                "original_batch_key": "orig-bk-1",
                "effective_batch_key": "eff-bk-1",
                "paper_key": "paper-k-1",
                "request_key": "req-k-1",
                "batch_key": "batch-k-1",
                "key_hint": "doi",
                "Authorization": "Bearer task-auth-leak",
                "Cookie": "sid=task-cookie-leak",
                "api_key": "task-api-leak",
                "X-AN-Preview-Token": "task-preview-leak",
                "X-Amz-Signature": "task-amz-leak",
                "token": "task-token-leak",
                "sig": "task-sig-leak",
                "key": "task-exact-key-leak",
                "error": {
                    "message": "https://user:pw@ex.org/a?X-Amz-Signature=url-sig-leak&token=url-tok-leak %PDF-1.7\nraw"
                },
            }
        ),
        encoding="utf-8",
    )
    (tasks_dir / "t2.json").write_text(
        json.dumps(
            {"id": "t2", "status": "COMPLETED", "updated_at": "2026-12-02T00:00:00Z"}
        ),
        encoding="utf-8",
    )
    logger = WorkspaceEventLogger(ws)
    logger.log_event(
        "job_failed",
        details={
            "url": "https://u:p@ex.org/doc?api_key=log-api-leak&sig=log-sig-leak",
            "raw": b"%PDF-1.5\nstream",
        },
    )

    monkeypatch.setattr(
        PathPreferences,
        "resolve",
        lambda self: StoragePaths(lib, lib / ".an-workbench", ws),
    )
    monkeypatch.setattr(cli.util, "find_spec", lambda name: None)
    monkeypatch.setattr(cli, "fixed_installed_browser", lambda: None)
    monkeypatch.setattr(cli, "fixed_portable_browser", lambda: None)

    out_zip = tmp_path / "bundle" / "diagnostics.zip"
    assert (
        cli.entrypoint(["doctor", "--json", "--export-diagnostics", str(out_zip)]) == 0
    )
    cli_json = json.loads(capsys.readouterr().out)
    assert Path(cli_json["diagnostic_bundle"]) == out_zip.resolve()
    assert out_zip.is_file()

    with zipfile.ZipFile(out_zip, "r") as archive:
        names = set(archive.namelist())
        assert {
            "manifest.json",
            "doctor.json",
            "settings.json",
            "failed-tasks.json",
            "logs/an-events.jsonl",
        }.issubset(names)
        assert not any(
            n.endswith((".pdf", ".acquisition.json", ".parsed.json", "Cookies"))
            for n in names
        )
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        assert manifest["schema"] == DIAGNOSTIC_BUNDLE_SCHEMA
        failed_tasks = json.loads(archive.read("failed-tasks.json").decode("utf-8"))
        assert [t["id"] for t in failed_tasks] == ["t1"]
        assert failed_tasks[0]["original_batch_key"] == "orig-bk-1"
        assert failed_tasks[0]["effective_batch_key"] == "eff-bk-1"
        assert failed_tasks[0]["paper_key"] == "paper-k-1"
        assert failed_tasks[0]["request_key"] == "req-k-1"
        assert failed_tasks[0]["batch_key"] == "batch-k-1"
        assert failed_tasks[0]["key_hint"] == "doi"

        all_text = "\n".join(archive.read(n).decode("utf-8") for n in names)
        for leak in (
            "cookie-file-leak",
            "settings-auth-leak",
            "settings-cookie-leak",
            "task-auth-leak",
            "task-cookie-leak",
            "task-api-leak",
            "task-preview-leak",
            "task-amz-leak",
            "task-token-leak",
            "task-sig-leak",
            "task-exact-key-leak",
            "url-sig-leak",
            "url-tok-leak",
            "log-api-leak",
            "log-sig-leak",
            "user:pw",
            "u:p@",
            "%PDF-",
            "Confidential PDF",
        ):
            assert leak not in all_text


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_export_diagnostic_bundle_missing_workspace_and_link_guards(
    monkeypatch, tmp_path, kind
):
    import zipfile

    from aletheia_nexus.core.diagnostics import export_diagnostic_bundle

    # Tolerates missing optional workspace/files cleanly.
    empty_out = tmp_path / "empty.zip"
    export_diagnostic_bundle(empty_out, workspace=tmp_path / "missing_ws")
    with zipfile.ZipFile(empty_out, "r") as archive:
        assert json.loads(archive.read("failed-tasks.json").decode("utf-8")) == []

    # Safely skips symlinked/junctioned workspace inputs without leaking contents.
    ws = tmp_path / "ws"
    (ws / "tasks").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"status":"FAILED","secret":"outside-leak"}', encoding="utf-8")
    linked_task = ws / "tasks" / "linked.json"
    linked_task.write_text(
        '{"status":"FAILED","secret":"linked-leak"}', encoding="utf-8"
    )
    attribute = "is_symlink" if kind == "symlink" else "is_junction"
    original = getattr(Path, attribute, lambda _p: False)
    monkeypatch.setattr(
        Path,
        attribute,
        lambda path: path == linked_task or original(path),
        raising=False,
    )
    safe_out = tmp_path / "safe.zip"
    export_diagnostic_bundle(safe_out, workspace=ws)
    with zipfile.ZipFile(safe_out, "r") as archive:
        assert json.loads(archive.read("failed-tasks.json").decode("utf-8")) == []

    # Rejects symlink/junction on output_path.
    bad_out = tmp_path / "bad_out.zip"
    monkeypatch.setattr(
        Path,
        attribute,
        lambda path: path == bad_out.resolve() or path == bad_out or original(path),
        raising=False,
    )
    with pytest.raises(ValueError, match="symbolic links or junctions"):
        export_diagnostic_bundle(bad_out, workspace=ws)


def test_workspace_event_logger_10mib_default_rotation(tmp_path):
    from aletheia_nexus.core.logging_utils import WorkspaceEventLogger

    logger = WorkspaceEventLogger(tmp_path)
    assert logger.max_bytes == 10 * 1024 * 1024
    chunks = ["x" * 3500 for _ in range(130)]
    for idx in range(26):
        logger.log_event("bulk", details={"i": idx, "chunks": chunks})
    assert logger.log_path.is_file()
    assert (tmp_path / "logs" / "an-events.jsonl.1").is_file()
    assert logger.log_path.stat().st_size <= 10 * 1024 * 1024


# ---------------------------------------------------------------------------
# WO-06: CDP probe proxy bypass & --allow-fake-ip wiring
# ---------------------------------------------------------------------------


def test_cdp_ready_bypasses_system_proxy_and_refuses_redirects(monkeypatch):
    seen_handlers = []

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeOpener:
        def open(self, url, timeout=None):
            assert url == "http://127.0.0.1:9222/json/version"
            assert timeout == 1
            return FakeResponse()

    def fake_build_opener(*handlers):
        seen_handlers.extend(handlers)
        return FakeOpener()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setattr(cli, "build_opener", fake_build_opener)

    assert cli._cdp_ready("http://127.0.0.1:9222/") is True
    assert any(
        isinstance(h, cli.ProxyHandler) and h.proxies == {} for h in seen_handlers
    )
    redirect_handlers = [h for h in seen_handlers if isinstance(h, cli._NoRedirect)]
    assert len(redirect_handlers) == 1
    assert (
        redirect_handlers[0].redirect_request(None, None, 302, "", {}, "http://other")
        is None
    )


@pytest.mark.parametrize("flag", [[], ["--allow-fake-ip"]])
def test_cli_allow_fake_ip_wires_public_only_and_batch(monkeypatch, tmp_path, flag):
    public_calls = []

    def fake_public(doi, **kwargs):
        public_calls.append(kwargs.get("allow_fake_ip"))
        return SimpleNamespace(
            status=FullTextAcquisitionStatus.EXHAUSTED,
            verified_result=None,
            message="done",
        )

    monkeypatch.setattr(cli, "acquire_full_text", fake_public)
    assert (
        cli.main(
            [
                "10.1000/fakeip-public",
                "--public-only",
                "--output-dir",
                str(tmp_path / "pub"),
                *flag,
            ]
        )
        == 0
    )
    assert public_calls == [bool(flag)]

    from aletheia_nexus.acquire.access import (
        BatchAcquisitionItem,
        BatchAcquisitionResult,
        BatchItemStatus,
    )

    batch_calls = []

    def fake_batch(values, **kwargs):
        batch_calls.append(
            (kwargs["browser_config"].allow_fake_ip, kwargs.get("allow_fake_ip"))
        )
        return BatchAcquisitionResult(
            items=(
                BatchAcquisitionItem(
                    input_value=values[0],
                    doi="10.1000/fakeip-batch",
                    status=BatchItemStatus.EXHAUSTED,
                ),
            ),
            checkpoint_path=None,
            halted_for_interaction=False,
            elapsed_seconds=0,
        )

    monkeypatch.setattr(cli, "acquire_full_text_batch_maximized", fake_batch)
    assert (
        cli.main(
            [
                "10.1000/fakeip-batch",
                "--non-interactive",
                "--output-dir",
                str(tmp_path / "batch"),
                *flag,
            ]
        )
        == 0
    )
    assert batch_calls == [(bool(flag), bool(flag))]


# --- WO-07: --no-resume checkpoint preservation & incremental atomic --report ---


def test_cli_no_resume_preserves_existing_checkpoint_and_incremental_report_survives_abort(
    monkeypatch, tmp_path
):
    from aletheia_nexus.acquire.access import (
        BatchAcquisitionItem,
        BatchItemStatus,
        MaximizedAcquisitionResult,
        MaximizedAcquisitionStatus,
    )
    from aletheia_nexus.acquire.access import batch as batch_module
    from aletheia_nexus.acquire.discovery.models import DiscoveryResult
    from aletheia_nexus.acquire.fulltext.orchestration.models import (
        MultiRouteAcquisitionResult,
    )

    out = tmp_path / "out"
    out.mkdir()
    pdf_a = out / "existing.pdf"
    pdf_a.write_bytes(b"%PDF-1.4\nexisting\n")
    digest_a = hashlib.sha256(pdf_a.read_bytes()).hexdigest()
    sidecar_a = out / "json" / "existing.acquisition.json"
    sidecar_a.parent.mkdir(parents=True, exist_ok=True)
    sidecar_a.write_text('{"doi":"10.1000/a"}', encoding="utf-8")
    sidecar_digest_a = hashlib.sha256(sidecar_a.read_bytes()).hexdigest()

    checkpoint = out / "json" / "batch-checkpoint.json"
    checkpoint.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                "records": {
                    "10.1000/a": {
                        "doi": "10.1000/a",
                        "status": "VERIFIED",
                        "verified_path": str(pdf_a),
                        "sha256": digest_a,
                        "sidecar_sha256": sidecar_digest_a,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    dois_file = tmp_path / "dois.txt"
    dois_file.write_text("10.1000/b\n", encoding="utf-8")
    report_path = tmp_path / "custom-report.json"

    monkeypatch.setattr(
        batch_module,
        "acquire_full_text_maximized",
        lambda doi, **kw: MaximizedAcquisitionResult(
            doi=doi,
            status=MaximizedAcquisitionStatus.NOT_FOUND,
            base_result=MultiRouteAcquisitionResult(
                doi=doi,
                status=FullTextAcquisitionStatus.NOT_FOUND,
                discovery=DiscoveryResult(doi=doi, candidates=(), providers=()),
            ),
            message="All checked routes returned HTTP 404 (not found).",
        ),
    )

    exit_code = cli.entrypoint(
        [
            "acquire",
            str(dois_file),
            "--output-dir",
            str(out),
            "--checkpoint",
            str(checkpoint),
            "--report",
            str(report_path),
            "--no-resume",
            "--non-interactive",
        ]
    )
    assert exit_code == 0
    saved_cp = json.loads(checkpoint.read_text(encoding="utf-8"))["records"]
    assert saved_cp["10.1000/a"]["sha256"] == digest_a
    assert saved_cp["10.1000/b"]["status"] == "NOT_FOUND"
    assert (
        json.loads(report_path.read_text(encoding="utf-8"))["items"][0]["status"]
        == "NOT_FOUND"
    )

    # Incremental report flush: aborting after item 1 leaves a valid JSON report
    # on disk containing item 1 and zero leftover .part files.
    crash_report = tmp_path / "crash-report.json"

    def fake_batch(values, *, progress_callback, **kwargs):
        progress_callback(
            BatchAcquisitionItem(
                input_value="10.1000/first",
                doi="10.1000/first",
                status=BatchItemStatus.VERIFIED,
                verified_path=pdf_a,
            ),
            1,
            2,
        )
        raise KeyboardInterrupt("simulated mid-batch abort")

    monkeypatch.setattr(cli, "acquire_full_text_batch_maximized", fake_batch)
    with pytest.raises(KeyboardInterrupt):
        cli.entrypoint(
            [
                "acquire",
                str(dois_file),
                "--output-dir",
                str(out),
                "--report",
                str(crash_report),
                "--non-interactive",
            ]
        )
    assert crash_report.is_file()
    partial = json.loads(crash_report.read_text(encoding="utf-8"))
    assert partial["schema"] == "aletheia-nexus/access-batch-report/v1"
    assert [row["doi"] for row in partial["items"]] == ["10.1000/first"]
    assert partial["items"][0]["status"] == "VERIFIED"
    assert not list(tmp_path.glob("crash-report.json.*.part"))
