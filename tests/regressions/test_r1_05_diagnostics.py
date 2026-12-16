"""Regression tests for Item 05: Sanitized diagnostic ZIP allowlist & path normalization."""

from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from zipfile import ZipFile

from an_testkit.r1_fixtures import build_r1_paper_pair
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus import cli
from aletheia_nexus.core.diagnostics import (
    DIAGNOSTIC_BUNDLE_SCHEMA,
    collect_doctor_snapshot,
    export_diagnostic_bundle,
)
from aletheia_nexus.core.logging_utils import (
    WorkspaceEventLogger,
    normalize_local_paths,
    sanitize_diagnostic_value,
)
from aletheia_nexus.workbench.jobs import TaskManager
from aletheia_nexus.workbench.web.presenters.research_presenter import ResearchPresenter
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter

_ALLOWED_ZIP_MEMBERS = frozenset(
    {
        "manifest.json",
        "doctor.json",
        "settings.json",
        "failed-tasks.json",
        "logs/an-events.jsonl",
    }
)


def _sha256_tree(paths: list[Path]) -> dict[str, str]:
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(paths)
        if p.is_file()
    }


def test_r1_05_normalize_local_paths_and_escaped_json_without_url_corruption(
    tmp_path: Path,
) -> None:
    """Path normalization strips workspaces, homes, temps, usernames, drives, and escaped JSON."""
    ws = tmp_path / "ws_root"
    lib = tmp_path / "lib_root"
    state = lib / ".an-workbench"
    ws.mkdir()
    state.mkdir(parents=True)

    escaped_inner = json.dumps(
        {
            "objective": "SECRET_OBJECTIVE_MARKER",
            "raw_value": "SECRET_CELL_VALUE",
            "path": str(lib / "secret_paper.pdf"),
            "api_key": "sk-secret-key-999",
        }
    )
    payload = (
        f'Trace File "{ws / "tasks" / "t1.json"}" '
        f"lib={lib / 'paper_alpha.pdf'} "
        f"state={state / 'index.json'} "
        f"win_user=C:\\Users\\alice_researcher\\Desktop\\raw_notes.csv "
        f"posix_user=/home/bob_chem/data/si_table.xlsx "
        f"other_drive=D:\\ConfidentialLab\\project\\data.tsv "
        f"doi=10.5555/an.r1.paper.a "
        f"url=https://example.org/journals/paper?token=URL_TOK_LEAK "
        f"escaped={json.dumps(escaped_inner)}"
    )

    sanitized = sanitize_diagnostic_value(
        payload,
        max_str_len=None,
        workspace=ws,
        library=lib,
        library_state_dir=state,
    )
    assert "<WORKSPACE>" in sanitized
    assert "<LIBRARY>" in sanitized
    assert "<LIBRARY_STATE>" in sanitized
    assert "<HOME>" in sanitized
    assert "<LOCAL_PATH>" in sanitized
    assert "10.5555/an.r1.paper.a" in sanitized
    assert "https://example.org/journals/paper" in sanitized

    for leaked in (
        str(ws),
        str(lib),
        "alice_researcher",
        "bob_chem",
        "ConfidentialLab",
        "SECRET_OBJECTIVE_MARKER",
        "SECRET_CELL_VALUE",
        "secret_paper.pdf",
        "paper_alpha.pdf",
        "raw_notes.csv",
        "si_table.xlsx",
        "data.tsv",
        "sk-secret-key-999",
        "URL_TOK_LEAK",
    ):
        assert leaked not in sanitized

    # Direct normalize_local_paths preserves normal URLs while stripping file:// URLs
    assert (
        normalize_local_paths("https://publisher.example/home/article")
        == "https://publisher.example/home/article"
    )
    assert normalize_local_paths("file:///C:/Users/alice/paper.pdf") == "<LOCAL_PATH>"


def test_r1_05_diagnostic_bundle_strict_allowlist_and_disk_immutability(
    tmp_path: Path, monkeypatch
) -> None:
    """Exported ZIP uses strict allowlist across all task states, legacy formats, and settings."""
    marker = secrets.token_hex(6).upper()
    monkeypatch.setenv("AN_DIAG_SECRET_KEY", f"ENV_SECRET_{marker}")
    monkeypatch.setattr(
        "aletheia_nexus.core.diagnostics.importlib.util.find_spec",
        lambda name: (
            None
            if name == "playwright"
            else __import__("importlib").util.find_spec(name)
        ),
    )
    monkeypatch.setattr(cli.util, "find_spec", lambda name: None)

    ws_custom = tmp_path / "custom_ws"
    with workbench_app_context(tmp_path / "app", workspace_dir=ws_custom) as app_ctx:
        ctx = app_ctx.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            run_token=f"TOK_{marker}",
            include_excluded=True,
            include_paper_b=False,
            include_unbound=False,
        )
        paper_a = fx["paper_a"]["row"]
        ctx.research.parse([paper_a["id"]], include_si=False)

        # Configure settings with paths, custom folder, presets, and extra unknown keys
        ctx.settings.set(
            "acquisition",
            {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
                "browser": {
                    "executable_path": str(tmp_path / "custom_edge" / "msedge.exe"),
                    "headless": False,
                },
            },
        )
        ctx.settings.set(
            "workflow",
            {
                "auto_parse": True,
                "template": "{year}-{journal}-{title_zh}",
                "folder": f"SECRET_FOLDER_{marker}",
            },
        )
        ctx.settings.save_preset(
            "research",
            f"PRESET_NAME_{marker}",
            {
                "objective": f"PRESET_OBJ_{marker}",
                "query": f"PRESET_QUERY_{marker}",
            },
        )

        rp = ResearchPresenter(ctx, app_ctx.drafts)
        goal = fx["paper_a"]["objective"]
        task = rp.build_local_plan(
            goal, [paper_a["id"]], include_si=True, mode="parsed"
        )

        # 1. FAILED task with nested escaped JSON, traceback path, signed URL, and credentials
        escaped_exc_payload = json.dumps(
            {
                "objective": f"EXC_OBJ_{marker}",
                "query": f"EXC_QUERY_{marker}",
                "rules": f"EXC_RULES_{marker}",
                "notes": f"EXC_NOTES_{marker}",
                "title_zh": f"EXC_TITLE_ZH_{marker}",
                "raw_value": f"EXC_RAW_VAL_{marker}",
                "text": f"EXC_TEXT_{marker}",
                "quote": f"EXC_QUOTE_{marker}",
                "unvalidated_candidate": f"EXC_CAND_{marker}",
                "raw_input": f"EXC_RAWIN_{marker}",
                "path": str(fx["paper_a"]["attachments"]["xlsx"]["path"]),
                "api_key": f"EXC_APIKEY_{marker}",
                "nested": json.dumps(
                    {
                        "cookies": [{"name": "sid", "value": f"EXC_COOKIE_{marker}"}],
                        "filename": f"EXC_FNAME_{marker}.xlsx",
                    }
                ),
            }
        )
        tb_msg = (
            f"Traceback (most recent call last):\n"
            f'  File "C:\\Users\\secret_user_{marker}\\work\\runner.py", line 12\n'
            f"ValueError: https://u_{marker}:p_{marker}@cdn.example/dl?X-Amz-Signature=SIG_{marker} "
            f"payload={json.dumps(escaped_exc_payload)}"
        )
        ctx.research.execute = lambda *args, **kwargs: (_ for _ in ()).throw(
            ValueError(tb_msg)
        )
        failed_job = rp.submit_execute(
            task, content_consent=True, extra_pages_consent=True
        )
        failed_receipt = wait_job(ctx.jobs, failed_job["id"])
        assert failed_receipt["status"] == "FAILED"

        # 2. COMPLETED, PARTIAL, CANCELLED, and legacy tasks written to workspace/tasks/
        tasks_dir = Path(ctx.workspace) / "tasks"
        extra_tasks = {
            "completed_task": {
                "schema": "aletheia-nexus/workbench-task/v1",
                "id": "completed_task",
                "kind": "research",
                "status": "COMPLETED",
                "objective": f"COMP_OBJ_{marker}",
                "items": [{"notes": f"COMP_NOTE_{marker}"}],
                "records": [{"raw_value": f"COMP_VAL_{marker}"}],
                "claims": [{"quote": f"COMP_QUOTE_{marker}"}],
                "issues": [{"text": f"COMP_ISSUE_{marker}"}],
                "requests": [{"query": f"COMP_QUERY_{marker}"}],
            },
            "partial_task": {
                "schema": "aletheia-nexus/workbench-task/v1",
                "id": "partial_task",
                "kind": "research",
                "status": "PARTIAL",
                "created_at": "2026-12-13T00:00:00+00:00",
                "updated_at": "2026-12-13T00:00:05+00:00",
                "label": f"PARTIAL_LABEL_{marker}",
                "objective": f"PARTIAL_OBJ_{marker}",
                "query": f"PARTIAL_QUERY_{marker}",
                "rules": f"PARTIAL_RULES_{marker}",
                "notes": f"PARTIAL_NOTES_{marker}",
                "title": f"PARTIAL_TITLE_{marker}",
                "title_original": f"PARTIAL_TITLE_ORIG_{marker}",
                "raw_value": f"PARTIAL_RAWVAL_{marker}",
                "text": f"PARTIAL_TEXT_{marker}",
                "quote": f"PARTIAL_QUOTE_{marker}",
                "unvalidated_candidates": [f"PARTIAL_CAND_{marker}"],
                "raw_input": f"PARTIAL_RAWIN_{marker}",
                "unknown_extra_field": f"PARTIAL_UNKNOWN_{marker}",
                "items": [
                    {
                        "pdf_path": str(paper_a["pdf_path"]),
                        "notes": f"PARTIAL_ITEM_NOTE_{marker}",
                    }
                ],
                "records": [{"status": "FAILED", "raw_value": f"PARTIAL_REC_{marker}"}],
                "claims": [{"quote": f"PARTIAL_CLAIM_{marker}"}],
                "issues": [{"text": f"PARTIAL_ISSUE_{marker}"}],
                "requests": [{"query": f"PARTIAL_REQ_{marker}"}],
                "parameters": {
                    "mode": "parsed",
                    "objective": f"PARTIAL_PARAM_OBJ_{marker}",
                    "unknown_param": f"PARTIAL_PARAM_UNK_{marker}",
                },
                "result": {
                    "status": "PARTIAL",
                    "items": [{"text": f"PARTIAL_RES_ITEM_{marker}"}],
                    "records": [{"raw_value": f"PARTIAL_RES_REC_{marker}"}],
                    "claims": [{"quote": f"PARTIAL_RES_CLAIM_{marker}"}],
                },
            },
            "cancelled_task": {
                "schema": "aletheia-nexus/workbench-task/v1",
                "id": "cancelled_task",
                "kind": "research",
                "status": "CANCELLED",
                "objective": f"CANCEL_OBJ_{marker}",
                "notes": f"CANCEL_NOTES_{marker}",
            },
            "legacy_failed_task": {
                "id": "legacy_failed_task",
                "kind": "import",
                "records": [
                    {
                        "status": "FAILED",
                        "error": f"[WinError 2] C:\\lost\\{marker}.pdf",
                    },
                    {"status": "FAILED", "error_code": "IMPORT_PDF_ENCRYPTED"},
                    {"status": "FAILED", "error_code": f"PRIVATE_{marker}"},
                ],
                "status": "FAILED",
                "updated_at": "2025-05-01T00:00:00Z",
                "error_code": "legacy_io_error",
                "errno": 2,
                "http_status": 502,
                "error": f"Legacy open failed for C:\\LegacyData\\{marker}\\legacy_paper.pdf",
                "objective": f"LEGACY_OBJ_{marker}",
                "raw_input": f"LEGACY_RAWIN_{marker}",
                "title_custom": f"LEGACY_TITLE_{marker}",
                "extra_legacy_blob": {"nested_secret": f"LEGACY_EXTRA_{marker}"},
            },
        }
        for name, body in extra_tasks.items():
            (tasks_dir / f"{name}.json").write_text(
                json.dumps(body, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        # Log event containing extra sensitive details to verify log allowlist projection
        event_logger = WorkspaceEventLogger(ctx.workspace)
        event_logger.log_event(
            "research_stage",
            stage=f"Reading {paper_a['pdf_path']}",
            error_code="parse_failed",
            details={
                "kind": "research",
                "phase": "extract",
                "objective": f"LOG_OBJ_{marker}",
                "notes": f"LOG_NOTES_{marker}",
                "raw_value": f"LOG_RAWVAL_{marker}",
                "filename": f"LOG_FILE_{marker}.csv",
                "url": f"https://u_{marker}:p_{marker}@api.example/v1?token=LOG_TOK_{marker}",
            },
        )

        # Snapshot on-disk files BEFORE exports
        disk_files = [
            Path(ctx.workspace) / "settings.json",
            Path(ctx.workspace) / "logs" / "an-events.jsonl",
            *sorted(tasks_dir.glob("*.json")),
        ]
        hashes_before = _sha256_tree(disk_files)

        # Export 1: UI Presenter + FileRegistry HTTP token check
        ui_export = SettingsPresenter(ctx, files=app_ctx.files).export_diagnostics(
            files=app_ctx.files
        )
        ui_zip = Path(ui_export["path"])
        assert ui_zip.is_file()
        assert ui_export["download_url"].startswith("/an-file/")
        assert ui_export["download_url"].endswith("?download=true")
        token = ui_export["url"].rsplit("/", 1)[-1]
        assert app_ctx.files.resolve(token) == ui_zip.resolve()

        # Export 2: CLI doctor --export-diagnostics
        cli_zip = tmp_path / "cli_diag.zip"
        rc = cli.entrypoint(
            [
                "doctor",
                "--json",
                "--workspace",
                str(ctx.workspace),
                "--export-diagnostics",
                str(cli_zip),
            ]
        )
        assert rc == 0
        assert cli_zip.is_file()

        # Verify on-disk receipts, settings, and logs remained byte-identical
        hashes_after = _sha256_tree(disk_files)
        assert hashes_after == hashes_before

        # Verify local recovery fields on disk are intact
        on_disk_failed = json.loads(
            (tasks_dir / f"{failed_job['id']}.json").read_text(encoding="utf-8")
        )
        assert on_disk_failed["items"]
        assert on_disk_failed["parameters"]["mode"] == "parsed"

        # Verify TaskManager.diagnostic_summary uses strict allowlist
        task_summary = ctx.jobs.diagnostic_summary(failed_job["id"])
        assert marker not in json.dumps(task_summary, ensure_ascii=False)

        forbidden_tokens = [
            marker,
            fx["run_token"],
            fx["paper_a"]["markers"]["csv"],
            fx["paper_a"]["markers"]["tsv"],
            fx["paper_a"]["markers"]["xlsx_b2"],
            fx["paper_a"]["markers"]["pdf_si"],
            fx["paper_a"]["markers"]["shared_csv"],
            "245.17",
            "389.50",
            goal,
            str(tmp_path),
            str(tmp_path).replace("\\", "\\\\"),
            str(ws_custom),
            str(ws_custom).replace("\\", "\\\\"),
            Path(paper_a["pdf_path"]).name,
            Path(fx["paper_a"]["attachments"]["csv"]["path"]).name,
            Path(fx["paper_a"]["attachments"]["tsv"]["path"]).name,
            Path(fx["paper_a"]["attachments"]["xlsx"]["path"]).name,
            Path(fx["paper_a"]["attachments"]["si_pdf"]["path"]).name,
            "legacy_paper.pdf",
            "ConfidentialLab",
            "LegacyData",
        ]

        for zip_path in (ui_zip, cli_zip):
            with ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                assert names <= _ALLOWED_ZIP_MEMBERS
                assert {
                    "manifest.json",
                    "doctor.json",
                    "settings.json",
                    "failed-tasks.json",
                    "logs/an-events.jsonl",
                } == names

                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                assert manifest["schema"] == DIAGNOSTIC_BUNDLE_SCHEMA
                assert manifest["failed_task_count"] == 3

                failed_tasks = json.loads(zf.read("failed-tasks.json").decode("utf-8"))
                failed_ids = {row["id"] for row in failed_tasks}
                assert failed_ids == {
                    failed_job["id"],
                    "partial_task",
                    "legacy_failed_task",
                }
                partial_entry = next(
                    row for row in failed_tasks if row["id"] == "partial_task"
                )
                assert partial_entry["item_count"] == 1
                assert partial_entry["record_count"] == 1
                assert partial_entry["duration_seconds"] == 5.0
                assert "items" not in partial_entry
                assert "records" not in partial_entry
                assert "objective" not in partial_entry
                assert "unknown_extra_field" not in partial_entry

                legacy_entry = next(
                    row for row in failed_tasks if row["id"] == "legacy_failed_task"
                )
                assert legacy_entry["import_error_counts"] == {
                    "IMPORT_FILE_MISSING": 1,
                    "IMPORT_PDF_ENCRYPTED": 1,
                }
                assert legacy_entry["error_code"] == "legacy_io_error"
                assert legacy_entry["errno"] == 2
                assert legacy_entry["http_status"] == 502

                settings_entry = json.loads(zf.read("settings.json").decode("utf-8"))
                assert settings_entry["defaults"]["library_root_configured"] is True
                assert (
                    settings_entry["defaults"]["acquisition"]["browser"][
                        "executable_path_configured"
                    ]
                    is True
                )
                assert (
                    settings_entry["defaults"]["workflow"]["folder_configured"] is True
                )
                assert settings_entry["preset_counts"] == {"research": 1}

                for member in names:
                    raw = zf.read(member).decode("utf-8", errors="replace")
                    for tok in forbidden_tokens:
                        assert tok not in raw, (
                            f"{zip_path.name}:{member} leaked {tok!r}"
                        )


def test_r1_05_doctor_snapshot_and_nicegui_isolation(tmp_path: Path) -> None:
    """collect_doctor_snapshot keeps CLI JSON contract; bundle anonymizes runtime path."""
    snap = collect_doctor_snapshot(
        find_spec=lambda _: None,
        which=lambda name: "/usr/bin/pdftoppm" if name == "pdftoppm" else None,
        fixed_installed=lambda: (
            "chrome",
            Path("C:/Users/alice/.aletheia-nexus/chrome.exe"),
        ),
        fixed_portable=lambda: None,
    )
    assert snap["fixed_runtime_available"] is True
    assert snap["poppler_ready"] is True
    assert snap["tesseract_ready"] is False
    assert snap["fixed_runtime_path"]

    # Exporting bundle anonymizes fixed_runtime_path
    out_zip = tmp_path / "doc_bundle.zip"
    export_diagnostic_bundle(
        out_zip,
        workspace=tmp_path / "missing_ws",
        find_spec=lambda _: None,
        which=lambda _: None,
        fixed_installed=lambda: (
            "chrome",
            Path("C:/Users/alice_secret/.aletheia-nexus/chrome.exe"),
        ),
        fixed_portable=lambda: None,
    )
    with ZipFile(out_zip, "r") as zf:
        doctor_json = json.loads(zf.read("doctor.json").decode("utf-8"))
        assert "alice_secret" not in json.dumps(doctor_json)
        assert doctor_json["fixed_runtime_path"].startswith("<HOME>")


def test_r1_05_task_manager_local_recovery_survives_diagnostic_export(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify TaskManager local recovery on disk stays intact across diagnostic export."""
    monkeypatch.setattr(
        "aletheia_nexus.core.diagnostics.importlib.util.find_spec",
        lambda _: None,
    )
    tm_ws = tmp_path / "tm_recovery"
    tm = TaskManager(tm_ws)
    try:
        j = tm.submit(
            "research",
            "local-label",
            [{"id": "p1", "notes": f"NOTE_{tmp_path.name}"}],
            lambda _ctx: {"status": "COMPLETED", "items": [{"text": "kept-locally"}]},
            parameters={"objective": "kept-locally", "mode": "local"},
        )
        rec = wait_job(tm, j["id"])
        assert rec["result"]["items"][0]["text"] == "kept-locally"
    finally:
        tm.close(wait=True)

    export_diagnostic_bundle(
        tmp_path / "tm_diag.zip",
        workspace=tm_ws,
        find_spec=lambda _: None,
        which=lambda _: None,
        fixed_installed=lambda: None,
        fixed_portable=lambda: None,
    )
    tm_reloaded = TaskManager(tm_ws)
    try:
        reloaded_rec = tm_reloaded.get(j["id"])
        assert reloaded_rec["parameters"]["objective"] == "kept-locally"
        assert reloaded_rec["result"]["items"][0]["text"] == "kept-locally"
        diag_view = tm_reloaded.diagnostic_summary(j["id"])
        assert "kept-locally" not in json.dumps(diag_view)
        assert diag_view["item_count"] == 1
    finally:
        tm_reloaded.close(wait=True)
