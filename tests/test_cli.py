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
    monkeypatch.setattr(cli, "fixed_installed_browser", lambda: None)
    monkeypatch.setattr(cli, "fixed_portable_browser", lambda: None)
    assert cli.entrypoint(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "Browser extra: not installed" in output
    assert "python -m playwright install chromium" in output

    monkeypatch.setattr(cli, "fixed_installed_browser", lambda: ("edge", "msedge.exe"))
    assert cli.entrypoint(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "python -m pip install" in output
    assert "python -m playwright install chromium" not in output
    assert "aletheia-nexus browser-install" not in output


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


def test_browser_install_cli_passes_proxy_mirror_and_sha256(monkeypatch, capsys):
    from aletheia_nexus.acquire.access.browser_engine import installer

    captured = []
    digest_hex = "a" * 64
    monkeypatch.setattr(
        installer,
        "main",
        lambda **kw: captured.append(kw) or 0,
    )
    rc = cli.entrypoint(
        [
            "browser-install",
            "--proxy",
            "http://127.0.0.1:7890",
            "--mirror-base-url",
            "https://mirror.example.edu/cft",
            "--sha256",
            digest_hex,
        ]
    )
    assert rc == 0
    assert captured == [
        {
            "proxy": "http://127.0.0.1:7890",
            "mirror_base_url": "https://mirror.example.edu/cft",
            "expected_sha256": digest_hex,
        }
    ]
    # Failure from installer returns exit code 2 with English stderr message
    monkeypatch.setattr(
        installer,
        "main",
        lambda **kw: (_ for _ in ()).throw(ValueError("bad mirror")),
    )
    assert (
        cli.entrypoint(["browser-install", "--mirror-base-url", "http://bad.example"])
        == 2
    )
    err = capsys.readouterr().err
    assert "Browser provisioning failed: ValueError" in err
    assert "bad mirror" not in err
    for reason, hint in (
        ("Browser binary Authenticode signature is missing", "publisher"),
        ("Refusing non-public network address:", "DNS and proxy"),
    ):

        def fail_install(message=reason):
            raise ValueError(message + " https://private.example/?token=SECRET")

        monkeypatch.setattr(installer, "main", fail_install)
        assert cli.entrypoint(["browser-install"]) == 2
        message = capsys.readouterr().err
        assert hint in message and "installed" in message
        assert "private.example" not in message and "SECRET" not in message

    captured.clear()
    monkeypatch.setattr(
        installer,
        "main",
        lambda **kw: captured.append(kw) or 0,
    )
    assert (
        cli.entrypoint(
            [
                "browser-install",
                "--proxy",
                "http://127.0.0.1:7890",
                "--allow-fake-ip",
            ]
        )
        == 0
    )
    assert captured == [
        {
            "proxy": "http://127.0.0.1:7890",
            "mirror_base_url": None,
            "expected_sha256": None,
            "allow_fake_ip": True,
        }
    ]
    with pytest.raises(SystemExit) as exc_info:
        cli.entrypoint(["browser-install", "--help"])
    assert exc_info.value.code == 0
    help_out = capsys.readouterr().out
    assert "--allow-fake-ip" in help_out
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in help_out)


@pytest.mark.parametrize(
    "cdp,flags",
    [
        (False, []),
        (False, ["--cnki"]),
        (False, ["--no-cnki"]),
        (False, ["--no-cnki-context-request"]),
        (False, ["--cnki-context-request"]),
        (False, ["--browser-launch-mode", "normal"]),
        (False, ["--browser-launch-mode", "managed"]),
        (False, ["--cnki-paper-interval", "8.5"]),
        (False, ["--cnki-paper-interval", "0"]),
        (False, ["--browser-use-system-proxy"]),
        (False, ["--direct-connection"]),
        (False, ["--browser-direct-connection"]),
        (True, []),
        (True, ["--browser-use-system-proxy"]),
        (True, ["--direct-connection"]),
    ],
)
def test_installed_cli_title_only_request_honors_noninteractive_and_exit_status(
    monkeypatch, tmp_path, cdp, flags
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


def test_public_only_batch_with_incremental_report_and_exit_codes(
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

    path = tmp_path / "dois.txt"
    path.write_text("10.1000/one\n10.1000/two\n", encoding="utf-8")
    out = tmp_path / "pub_batch"
    report_path = tmp_path / "public-report.json"

    # Validation guards for --public-only in batch/single modes.
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [str(path), "--public-only", "--source", "cnki", "--output-dir", str(out)]
        )
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                str(path),
                "--public-only",
                "--local-pdf",
                "10.1000/one=a.pdf",
                "--output-dir",
                str(out),
            ]
        )
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        cli.main(["--title", "Only title", "--public-only", "--output-dir", str(out)])
    assert exc.value.code == 2

    monkeypatch.setattr(
        cli,
        "_start_cdp_browser",
        lambda *a, **k: pytest.fail("--public-only must never start a CDP browser"),
    )

    seen_options = []

    def fake_maximized(doi, **kw):
        seen_options.append((doi, kw.get("public_only"), kw.get("auto_official_api")))
        return MaximizedAcquisitionResult(
            doi=doi,
            status=MaximizedAcquisitionStatus.EXHAUSTED,
            base_result=MultiRouteAcquisitionResult(
                doi=doi,
                status=FullTextAcquisitionStatus.EXHAUSTED,
                discovery=DiscoveryResult(doi=doi, candidates=(), providers=()),
            ),
            message="Public routes exhausted.",
        )

    monkeypatch.setattr(batch_module, "acquire_full_text_maximized", fake_maximized)
    assert (
        cli.main(
            [
                str(path),
                "--public-only",
                "--output-dir",
                str(out),
                "--report",
                str(report_path),
                "--non-interactive",
            ]
        )
        == 0
    )
    assert seen_options == [
        ("10.1000/one", True, False),
        ("10.1000/two", True, False),
    ]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert [row["doi"] for row in report["items"]] == ["10.1000/one", "10.1000/two"]
    assert all(row["status"] == "EXHAUSTED" for row in report["items"])

    assert (
        cli.main(
            [
                str(path),
                "--public-only",
                "--output-dir",
                str(out),
                "--report",
                str(report_path),
                "--fail-on-unverified",
                "--non-interactive",
            ]
        )
        == 4
    )

    # Incremental report flush survives mid-batch abort with zero leftover .part files.
    crash_report = tmp_path / "public-crash-report.json"

    def fake_batch(values, *, progress_callback, **kwargs):
        assert kwargs.get("public_only") is True
        assert kwargs.get("auto_official_api") is False
        progress_callback(
            BatchAcquisitionItem(
                input_value="10.1000/one",
                doi="10.1000/one",
                status=BatchItemStatus.VERIFIED,
            ),
            1,
            2,
        )
        raise KeyboardInterrupt("simulated mid-batch abort")

    monkeypatch.setattr(cli, "acquire_full_text_batch_maximized", fake_batch)
    with pytest.raises(KeyboardInterrupt):
        cli.main(
            [
                str(path),
                "--public-only",
                "--output-dir",
                str(out),
                "--report",
                str(crash_report),
                "--non-interactive",
            ]
        )
    partial = json.loads(crash_report.read_text(encoding="utf-8"))
    assert [row["doi"] for row in partial["items"]] == ["10.1000/one"]
    assert not list(tmp_path.glob("public-crash-report.json.*.part"))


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

    from aletheia_nexus.core import diagnostics
    from aletheia_nexus.core.diagnostics import export_diagnostic_bundle

    orig_find_spec = diagnostics.importlib.util.find_spec
    monkeypatch.setattr(
        diagnostics.importlib.util,
        "find_spec",
        lambda name: None if name == "playwright" else orig_find_spec(name),
    )
    monkeypatch.setattr(diagnostics, "fixed_installed_browser", lambda: None)
    monkeypatch.setattr(diagnostics, "fixed_portable_browser", lambda: None)
    monkeypatch.setattr(diagnostics.shutil, "which", lambda _name: None)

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


@pytest.mark.parametrize("public_only", [False, True])
def test_acquire_include_si_wires_supplements_and_isolates_si_failure(
    monkeypatch, tmp_path, public_only
):
    from aletheia_nexus.acquire.access import (
        BatchAcquisitionItem,
        BatchAcquisitionResult,
        BatchItemStatus,
    )

    pdf_ok = tmp_path / "ok.pdf"
    pdf_fail = tmp_path / "fail.pdf"
    pdf_ok.write_bytes(b"%PDF-1.4\nok\n")
    pdf_fail.write_bytes(b"%PDF-1.4\nfail\n")

    def fake_batch(values, **kwargs):
        assert kwargs.get("public_only", False) is public_only
        return BatchAcquisitionResult(
            items=(
                BatchAcquisitionItem(
                    input_value="10.1000/ok",
                    doi="10.1000/ok",
                    status=BatchItemStatus.VERIFIED,
                    verified_path=pdf_ok,
                    request_key="10.1000/ok",
                ),
                BatchAcquisitionItem(
                    input_value="10.1000/fail-si",
                    doi="10.1000/fail-si",
                    status=BatchItemStatus.VERIFIED,
                    verified_path=pdf_fail,
                    request_key="10.1000/fail-si",
                ),
            ),
            checkpoint_path=None,
            halted_for_interaction=False,
            elapsed_seconds=0.1,
        )

    si_calls = []

    def fake_si(main_pdf, **kwargs):
        si_calls.append((main_pdf, kwargs))
        if main_pdf == pdf_fail:
            raise OSError("simulated SI download error")
        return {
            "status": "COMPLETED",
            "si_count": 1,
            "items": [
                {
                    "status": "SAVED",
                    "role": "SUPPLEMENT",
                    "path": str(tmp_path / "SI" / "si.pdf"),
                    "sha256": "abc",
                }
            ],
        }

    monkeypatch.setattr(cli, "acquire_full_text_batch_maximized", fake_batch)
    monkeypatch.setattr(cli, "acquire_supplements", fake_si)
    dois = tmp_path / "dois.txt"
    dois.write_text("10.1000/ok\n10.1000/fail-si\n", encoding="utf-8")
    report_path = tmp_path / "si-report.json"

    exit_code = cli.entrypoint(
        [
            "acquire",
            str(dois),
            "--output-dir",
            str(tmp_path / "out"),
            "--report",
            str(report_path),
            "--include-si",
            "--fail-on-unverified",
            "--non-interactive",
            *(["--public-only"] if public_only else []),
        ]
    )
    assert exit_code == 0
    assert [c[0] for c in si_calls] == [pdf_ok, pdf_fail]
    if public_only:
        assert all(c[1]["browser_session"] is None for c in si_calls)
    else:
        assert all(c[1]["browser_session"] is not None for c in si_calls)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["items"][0]["supplements"]["status"] == "COMPLETED"
    assert report["items"][0]["supplements"]["si_count"] == 1
    assert report["items"][1]["status"] == "VERIFIED"
    assert report["items"][1]["supplements"]["status"] == "FAILED"


@pytest.mark.parametrize("with_browser_flag", [False, True])
def test_si_cli_acquire_forwards_cdp_url_and_rejects_blank(
    tmp_path, monkeypatch, capsys, with_browser_flag
):
    from aletheia_nexus.services.standalone_supplements import (
        StandaloneSupplementService,
    )

    calls = []

    def fake_acquire_many(self, requests, **options):
        calls.append((requests, options))
        return {"status": "COMPLETED", "items": []}

    monkeypatch.setattr(StandaloneSupplementService, "acquire_many", fake_acquire_many)
    argv = [
        "si",
        "acquire",
        "10.1000/cdp-si",
        "--library",
        str(tmp_path / "lib"),
        "--cdp-url",
        "http://127.0.0.1:9222",
        *(["--browser"] if with_browser_flag else []),
    ]
    assert cli.entrypoint(argv) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "COMPLETED"
    config = calls[0][1]["browser_config"]
    assert config is not None
    assert config.cdp_endpoint == "http://127.0.0.1:9222"

    assert (
        cli.entrypoint(
            [
                "si",
                "acquire",
                "10.1000/cdp-si",
                "--library",
                str(tmp_path / "lib"),
                "--cdp-url",
                "   ",
            ]
        )
        == 2
    )
    assert "--cdp-url" in capsys.readouterr().err


def test_all_cli_entrypoints_have_zero_cjk_in_help_and_errors(capsys, tmp_path):
    import re

    from aletheia_nexus import (
        DISPLAY_NAME,
        browser_awake_cli,
        processing_cli,
        research_ask,
        si_cli,
        ui_cli,
    )

    cjk_re = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")

    def assert_no_cjk(text: str, label: str) -> None:
        cleaned = text.replace(DISPLAY_NAME, "Aletheia Nexus")
        assert not cjk_re.search(cleaned), f"Unexpected CJK in {label}: {cleaned!r}"

    help_cases = [
        ("cli", cli.entrypoint, ["--help"]),
        ("cli acquire", cli.entrypoint, ["acquire", "--help"]),
        ("cli doctor", cli.entrypoint, ["doctor", "--help"]),
        ("si", si_cli.main, ["--help"]),
        ("si acquire", si_cli.main, ["acquire", "--help"]),
        ("si list", si_cli.main, ["list", "--help"]),
        ("si attach", si_cli.main, ["attach", "--help"]),
        ("research", processing_cli.main, ["--help"]),
        ("research run", processing_cli.main, ["run", "--help"]),
        ("research export", processing_cli.main, ["export", "--help"]),
        ("research revise", processing_cli.main, ["revise", "--help"]),
        ("research ask", research_ask.main, ["ask", "--help"]),
        ("research authorize", research_ask.main, ["authorize", "--help"]),
        ("browser-awake", browser_awake_cli.main, ["--help"]),
        ("ui", ui_cli.main, ["--help"]),
    ]
    for label, fn, argv in help_cases:
        capsys.readouterr()
        try:
            fn(argv)
        except SystemExit as exc:
            assert exc.code == 0, (label, exc.code)
        captured = capsys.readouterr()
        assert_no_cjk(captured.out + "\n" + captured.err, f"{label} --help")

    # Also verify representative error outputs across CLI modules contain zero CJK.
    assert (
        si_cli.main(
            [
                "acquire",
                "10.1000/a",
                "10.1000/b",
                "--title",
                "T",
                "--library",
                str(tmp_path),
            ]
        )
        == 2
    )
    assert_no_cjk(capsys.readouterr().err, "si_cli error")

    with pytest.raises(SystemExit):
        research_ask.main(["ask", "--non-interactive"])
    assert_no_cjk(capsys.readouterr().err, "research_ask error")

    assert (
        browser_awake_cli.main(
            ["--profile", "missing-awake-profile", "--profile-root", str(tmp_path)]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert_no_cjk(captured.out + "\n" + captured.err, "browser_awake_cli error")


def test_cli_version_matches_pyproject_090(capsys):
    import tomllib

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    expected = pyproject["project"]["version"]
    assert expected == "0.9.0"
    assert cli.entrypoint(["--version"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == f"aletheia-nexus {expected}"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://api.github.com/repos/shenxuekairui/aletheia-nexus/releases/latest",
        "https://localhost/releases/latest",
        "https://127.0.0.1/releases/latest",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1/releases/latest",
        "https://evil.example/repos/x/releases/latest",
        "https://user:pass@api.github.com/repos/x/releases/latest",
        "https://api.github.com/repos/x#frag",
    ],
)
def test_release_check_rejects_unsafe_urls(bad_url):
    from aletheia_nexus.core.release_check import validate_release_url

    with pytest.raises(ValueError):
        validate_release_url(bad_url, resolve_dns=False)


def test_release_check_offline_mock_and_non_blocking_thread():
    import threading

    import httpx

    from aletheia_nexus.core.release_check import (
        check_latest_release,
        is_newer_version,
        start_non_blocking_release_check,
    )

    assert is_newer_version("0.9.0", "v0.9.1") is True
    assert is_newer_version("0.9.0", "v0.9.0") is False
    assert is_newer_version("0.9.0", "v1.0.0-rc1") is False

    seen_headers: list[dict[str, str]] = []

    def update_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "tag_name": "v0.9.1",
                "html_url": "https://github.com/shenxuekairui/aletheia-nexus/releases/tag/v0.9.1",
                "draft": False,
                "prerelease": False,
            },
        )

    res = check_latest_release(
        current_version="0.9.0",
        transport=httpx.MockTransport(update_handler),
        resolve_dns=False,
    )
    assert res["status"] == "update_available"
    assert res["update_available"] is True
    assert res["latest_version"] == "0.9.1"
    assert res["release_url"].startswith("https://github.com/")
    assert "authorization" not in {k.lower() for k in seen_headers[0]}

    # Redirect to private/untrusted host must fail safe without raising
    redirect_res = check_latest_release(
        current_version="0.9.0",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                302, headers={"location": "http://127.0.0.1/internal"}
            )
        ),
        resolve_dns=False,
    )
    assert redirect_res["status"] == "error"
    assert redirect_res["update_available"] is False

    # Oversized payload & network errors must fail safe
    oversized_res = check_latest_release(
        current_version="0.9.0",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"{" + b" " * (600 * 1024) + b"}")
        ),
        resolve_dns=False,
    )
    assert oversized_res["status"] == "error"
    assert oversized_res["update_available"] is False

    done = threading.Event()
    captured: list[dict] = []

    def on_done(payload: dict) -> None:
        captured.append(payload)
        done.set()

    thread = start_non_blocking_release_check(
        on_done,
        current_version="0.9.0",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"tag_name": "v0.9.0"})
        ),
    )
    assert done.wait(timeout=5.0)
    thread.join(timeout=5.0)
    assert captured[0]["status"] == "up_to_date"
    assert captured[0]["update_available"] is False
