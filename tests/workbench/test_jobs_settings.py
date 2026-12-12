import errno
import json
import os
import time
from pathlib import Path
from threading import Event

import httpx
import pytest
from an_testkit.workbench import wait_job

from aletheia_nexus.core.logging_utils import (
    EVENT_LOG_SCHEMA,
    WorkspaceEventLogger,
    redact_sensitive,
    summarize_exception,
)
from aletheia_nexus.workbench.jobs import TaskManager
from aletheia_nexus.workbench.settings import SettingsStore, atomic_json


def wait_for(manager, job_id, states, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        receipt = manager.get(job_id)
        if receipt["status"] in states:
            return receipt
        time.sleep(0.01)
    raise AssertionError(manager.get(job_id))


def test_undelivered_independent_si_is_not_completed_and_uses_material_lock(tmp_path):
    manager = TaskManager(tmp_path)
    entered = Event()
    manager._materials.acquire()
    try:

        def worker(context):
            entered.set()
            context.record("10.1000/si", "INTERACTION_REQUIRED")
            return {"status": "INTERACTION_REQUIRED", "items": []}

        job = manager.submit("si_acquisition", "SI", ["10.1000/si"], worker)
        assert not entered.wait(0.1)
        manager._materials.release()
        assert entered.wait(2)
        receipt = wait_for(manager, job["id"], {"FAILED"})
        assert receipt["result"]["status"] == "INTERACTION_REQUIRED"
    finally:
        if manager._materials.locked():
            manager._materials.release()
        manager.close(wait=True)


def test_size_policy_skip_is_persisted_as_partial_with_dedicated_result(tmp_path):
    manager = TaskManager(tmp_path)
    try:

        def worker(context):
            context.record("10.1000/si", "SKIPPED_TOO_LARGE")
            return {
                "status": "SKIPPED_TOO_LARGE",
                "items": [
                    {
                        "status": "SKIPPED_TOO_LARGE",
                        "size_bytes": 193367083,
                        "limit_bytes": 104857600,
                    }
                ],
            }

        job = manager.submit("si_acquisition", "SI", ["10.1000/si"], worker)
        receipt = wait_for(manager, job["id"], {"PARTIAL", "FAILED", "COMPLETED"})
        assert receipt["status"] == "PARTIAL"
        assert receipt["result"]["status"] == "SKIPPED_TOO_LARGE"
        assert receipt["records"][0]["status"] == "SKIPPED_TOO_LARGE"
    finally:
        manager.close(wait=True)


def test_control_waits_for_real_safe_boundary_and_persists_results(tmp_path):
    manager = TaskManager(tmp_path)
    started, release = Event(), Event()

    def work(context):
        started.set()
        assert release.wait(3)
        context.record("one", "COMPLETED", path="first.pdf")
        context.checkpoint()
        context.record("two", "COMPLETED")
        return {"complete": 2}

    job = manager.submit("parse", "parse", ["one", "two"], work)
    assert started.wait(2)
    manager.control(job["id"], "pause")
    assert manager.get(job["id"])["status"] == "PAUSE_REQUESTED"
    release.set()
    receipt = wait_for(manager, job["id"], {"PAUSED"})
    assert len(receipt["records"]) == 1
    manager.control(job["id"], "resume")
    assert wait_for(manager, job["id"], {"COMPLETED"})["result"] == {"complete": 2}
    manager.close(wait=True)
    reopened = TaskManager(tmp_path)
    assert reopened.get(job["id"])["status"] == "COMPLETED"
    reopened.close(wait=True)


def test_interaction_skip_and_cancel_are_real_controls(tmp_path):
    manager = TaskManager(tmp_path)

    def work(context):
        decision = context.wait_interaction({"paper": "one", "source": "institution"})
        context.record("one", "SKIPPED" if decision == "skip" else "COMPLETED")

    job = manager.submit("acquire", "login", ["one"], work)
    wait_for(manager, job["id"], {"INTERACTION_REQUIRED"})
    manager.control(job["id"], "skip")
    assert (
        wait_for(manager, job["id"], {"PARTIAL"})["records"][0]["status"] == "SKIPPED"
    )
    job2 = manager.submit("acquire", "login", ["two"], work)
    wait_for(manager, job2["id"], {"INTERACTION_REQUIRED"})
    manager.control(job2["id"], "cancel")
    wait_for(manager, job2["id"], {"CANCELLED"})
    manager.close(wait=True)


def test_crashed_tasks_are_interrupted_without_automatic_reexecution(tmp_path):
    directory = tmp_path / "tasks"
    atomic_json(
        directory / "old.json",
        {
            "schema": "aletheia-nexus/workbench-task/v1",
            "id": "old",
            "kind": "translation",
            "status": "RUNNING",
            "events": [],
            "created_at": "2020",
        },
    )
    manager = TaskManager(tmp_path)
    assert manager.get("old")["status"] == "INTERRUPTED"
    assert manager.get("old")["billing_uncertain"]
    with pytest.raises(ValueError, match="finished task"):
        manager.control("old", "resume")
    with pytest.raises(RuntimeError, match="active task manager"):
        TaskManager(tmp_path)
    manager.close(wait=True)


def test_settings_presets_and_job_redaction(tmp_path, monkeypatch):
    store = SettingsStore(tmp_path)
    store.set("translation", {"enabled": False, "max_cost": 1})
    store.save_preset("acquisition", "机构", {"timeout": 30})
    assert SettingsStore(tmp_path).load_preset("acquisition", "机构") == {"timeout": 30}
    with pytest.raises(ValueError, match="API keys"):
        store.set("provider", {"api_key": "private"})
    monkeypatch.setenv("DEEPSEEK_API_KEY", "private-test-value")
    manager = TaskManager(tmp_path)
    job = manager.submit(
        "test",
        "test",
        [],
        lambda c: {
            "error": "prefix private-test-value",
            "api_key": "private-test-value",
        },
    )
    wait_for(manager, job["id"], {"COMPLETED"})
    manager.close(wait=True)
    text = (tmp_path / "tasks" / (job["id"] + ".json")).read_text()
    assert "private-test-value" not in text
    assert json.loads(text)["result"]["api_key"] == "[REDACTED]"


def test_cancel_wins_over_simultaneous_interaction_continue(tmp_path):
    manager = TaskManager(tmp_path)
    job = manager.submit(
        "acquisition",
        "interaction",
        ["one"],
        lambda c: c.wait_interaction({"paper": "one"}),
    )
    wait_for(manager, job["id"], {"INTERACTION_REQUIRED"})
    with manager._condition:
        manager.control(job["id"], "cancel")
        manager.control(job["id"], "continue")
    wait_for(manager, job["id"], {"CANCELLED"})
    manager.close(wait=True)


@pytest.mark.parametrize(
    "kind,result_status,expected,recovery",
    [
        ("rename", "ROLLED_BACK", "FAILED", False),
        ("rename", "ROLLBACK_REQUIRED", "FAILED", True),
        ("rollback", "ROLLED_BACK", "COMPLETED", False),
    ],
)
def test_file_operation_failure_cannot_appear_completed(
    tmp_path, kind, result_status, expected, recovery
):
    manager = TaskManager(tmp_path)
    job = manager.submit(kind, "organize", ["one"], lambda c: {"status": result_status})
    result = wait_for(manager, job["id"], {expected})
    assert result.get("needs_recovery", False) == recovery
    manager.close(wait=True)


@pytest.mark.parametrize(
    "kind,parameters",
    [
        ("import", {"title_translation": {"enabled": True}}),
        ("acquisition", {"postprocess": {"title_translation": {"enabled": True}}}),
        ("input_normalization", {}),
    ],
)
def test_interrupted_ingestion_keeps_translation_billing_uncertainty(
    tmp_path, kind, parameters
):
    atomic_json(
        tmp_path / "tasks" / "old.json",
        {
            "schema": "aletheia-nexus/workbench-task/v1",
            "id": "old",
            "kind": kind,
            "parameters": parameters,
            "status": "RUNNING",
            "events": [],
            "created_at": "2020",
        },
    )
    manager = TaskManager(tmp_path)
    assert manager.get("old")["billing_uncertain"]
    manager.close(wait=True)


def test_worker_returning_callable_fails_immediately_and_logs_event(tmp_path):
    manager = TaskManager(tmp_path)
    try:
        job = manager.submit(
            "acquisition",
            "double-lambda",
            ["10.1000/test"],
            lambda c: lambda: {"status": "COMPLETED"},
        )
        receipt = wait_job(manager, job["id"])
        assert receipt["status"] == "FAILED"
        assert receipt["error"]["code"] == "worker_returned_callable"
        assert receipt["error"]["type"] == "ValueError"
        assert receipt["error"]["cause_type"] == "ValueError"
        assert receipt["error"]["http_status"] is None
        assert receipt["error"]["errno"] is None
    finally:
        manager.close(wait=True)

    log_path = tmp_path / "logs" / "an-events.jsonl"
    assert log_path.is_file()
    entries = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["schema"] == EVENT_LOG_SCHEMA
    assert entry["event"] == "job_failed"
    assert entry["job_id"] == job["id"]
    assert entry["error_code"] == "worker_returned_callable"
    assert entry["root_cause"]["code"] == "worker_returned_callable"


def test_successful_task_does_not_create_logs_directory_lazily(tmp_path):
    manager = TaskManager(tmp_path)
    try:
        assert not (tmp_path / "logs").exists()
        job = manager.submit("parse", "ok", ["one"], lambda c: {"status": "COMPLETED"})
        receipt = wait_job(manager, job["id"])
        assert receipt["status"] == "COMPLETED"
        assert not (tmp_path / "logs").exists()
    finally:
        manager.close(wait=True)


def test_task_manager_preserves_redacted_httpx_and_winerror_root_causes(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AN_TEST_SECRET_TOKEN", "env-secret-value-12345")
    manager = TaskManager(tmp_path)
    try:

        def http_fail(_ctx):
            req = httpx.Request(
                "GET",
                "https://user:pass@publisher.example/pdf?X-Amz-Signature=sigsecret&token=toksecret&api_key=keysecret",
            )
            resp = httpx.Response(
                502,
                request=httpx.Request(
                    "GET",
                    "https://cdn.example/doc?sig=respsig&key=respkey",
                ),
            )
            raise httpx.HTTPStatusError(
                "Bad Gateway Authorization: Bearer bearersecret %PDF-1.7\nrawpdfbytes",
                request=req,
                response=resp,
            )

        def win_fail(_ctx):
            err = ConnectionResetError(104, "Connection reset env-secret-value-12345")
            err.winerror = 10054
            try:
                raise err
            except ConnectionResetError as cause:
                raise RuntimeError("outer wrapper") from cause

        http_job = manager.submit("acquire", "http-fail", ["10.1000/http"], http_fail)
        http_receipt = wait_job(manager, http_job["id"])
        assert http_receipt["status"] == "FAILED"
        http_err = http_receipt["error"]
        assert http_err["http_status"] == 502
        assert http_err["cause_type"] == "HTTPStatusError"
        assert "sigsecret" not in json.dumps(http_err)
        assert "toksecret" not in json.dumps(http_err)
        assert "keysecret" not in json.dumps(http_err)
        assert "bearersecret" not in json.dumps(http_err)
        assert "respsig" not in json.dumps(http_err)
        assert "respkey" not in json.dumps(http_err)
        assert "user:pass" not in json.dumps(http_err)
        assert "%PDF-" not in json.dumps(http_err)
        assert "publisher.example/pdf" in http_err["request_url"]
        assert "cdn.example/doc" in http_err["response_url"]

        win_job = manager.submit("acquire", "win-fail", ["10.1000/win"], win_fail)
        win_receipt = wait_job(manager, win_job["id"])
        assert win_receipt["status"] == "FAILED"
        win_err = win_receipt["error"]
        assert win_err["errno"] == 10054
        assert win_err["winerror"] == 10054
        assert win_err["cause_type"] == "ConnectionResetError"
        assert "env-secret-value-12345" not in json.dumps(win_err)
    finally:
        manager.close(wait=True)

    log_text = (tmp_path / "logs" / "an-events.jsonl").read_text(encoding="utf-8")
    for forbidden in (
        "sigsecret",
        "toksecret",
        "keysecret",
        "bearersecret",
        "respsig",
        "respkey",
        "user:pass",
        "%PDF-",
        "env-secret-value-12345",
    ):
        assert forbidden not in log_text


def test_redact_sensitive_preserves_benign_keys_and_redacts_before_truncation(
    monkeypatch,
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "super-env-secret-xyz")
    payload = {
        "original_batch_key": "batch-orig-1",
        "effective_batch_key": "batch-eff-1",
        "paper_key": "paper-1",
        "cache_key": "cache-1",
        "request_key": "req-1",
        "batch_key": "batch-1",
        "key_hint": "doi_title",
        "Authorization": "Bearer auth-secret-1",
        "Cookie": "sid=cookie-secret-1",
        "Set-Cookie": "sid=set-cookie-secret-1; HttpOnly",
        "api_key": "api-secret-1",
        "X-AN-Preview-Token": "preview-secret-1",
        "X-Amz-Signature": "amz-secret-1",
        "token": "tok-secret-1",
        "sig": "sig-secret-1",
        "key": "exact-key-secret-1",
        "raw_bytes": b"%PDF-1.7\nsecret-pdf-stream",
        "nested": [
            (
                "https://alice:pw@example.org/file?X-Amz-Signature=urlsig&token=urltok&sig=usig&key=ukey&api_key=uak",
                {
                    "text": (
                        "Header Authorization: Bearer inline-auth\n"
                        "Cookie: inline-cookie=abc\n"
                        "X-AN-Preview-Token: inline-preview\n"
                        "paper_key=keep-me token=inline-tok sig=inline-sig key=inline-key\n"
                        "env=super-env-secret-xyz\n"
                        "%PDF-1.4\nbinary"
                    )
                },
            )
        ],
        "tail_secret": ("a" * 4085) + " token=tailsecret999",
    }
    redacted = redact_sensitive(payload)
    assert redacted["original_batch_key"] == "batch-orig-1"
    assert redacted["effective_batch_key"] == "batch-eff-1"
    assert redacted["paper_key"] == "paper-1"
    assert redacted["cache_key"] == "cache-1"
    assert redacted["request_key"] == "req-1"
    assert redacted["batch_key"] == "batch-1"
    assert redacted["key_hint"] == "doi_title"
    for secret_key in (
        "Authorization",
        "Cookie",
        "Set-Cookie",
        "api_key",
        "X-AN-Preview-Token",
        "X-Amz-Signature",
        "token",
        "sig",
        "key",
    ):
        assert redacted[secret_key] == "[REDACTED]"
    assert redacted["raw_bytes"].startswith("<bytes len=")
    assert len(redacted["tail_secret"]) <= 4096
    assert "tailsecret999" not in redacted["tail_secret"]
    serialized = json.dumps(redacted)
    assert "paper_key=keep-me" in serialized
    for leaked in (
        "auth-secret-1",
        "cookie-secret-1",
        "set-cookie-secret-1",
        "api-secret-1",
        "preview-secret-1",
        "amz-secret-1",
        "tok-secret-1",
        "sig-secret-1",
        "exact-key-secret-1",
        "secret-pdf-stream",
        "%PDF-",
        "alice:pw",
        "urlsig",
        "urltok",
        "usig",
        "ukey",
        "uak",
        "inline-auth",
        "inline-cookie",
        "inline-preview",
        "inline-tok",
        "inline-sig",
        "inline-key",
        "super-env-secret-xyz",
    ):
        assert leaked not in serialized

    exc_summary = summarize_exception(
        ValueError(("x" * 1190) + " Authorization: Bearer longtailsecret")
    )
    assert len(exc_summary["message"]) <= 1200
    assert "longtailsecret" not in exc_summary["message"]


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_workspace_event_logger_rotation_and_link_guards(tmp_path, monkeypatch, kind):
    default_logger = WorkspaceEventLogger(tmp_path / "default_ws")
    assert default_logger.max_bytes == 10 * 1024 * 1024
    assert not (tmp_path / "default_ws" / "logs").exists()

    rot_ws = tmp_path / "rot_ws"
    logger = WorkspaceEventLogger(rot_ws, max_bytes=450, backup_count=2)
    for idx in range(6):
        logger.log_event("step", details={"index": idx, "payload": "z" * 180})
    assert logger.log_path.is_file()
    assert (rot_ws / "logs" / "an-events.jsonl.1").is_file()
    for line in logger.log_path.read_text(encoding="utf-8").splitlines():
        assert json.loads(line)["schema"] == EVENT_LOG_SCHEMA

    linked_ws = tmp_path / "linked_ws"
    (linked_ws / "logs").mkdir(parents=True)
    attribute = "is_symlink" if kind == "symlink" else "is_junction"
    original = getattr(Path, attribute, lambda _p: False)
    monkeypatch.setattr(
        Path,
        attribute,
        lambda path: path == (linked_ws / "logs") or original(path),
        raising=False,
    )
    bad_logger = WorkspaceEventLogger(linked_ws)
    with pytest.raises(ValueError, match="symbolic links or junctions"):
        bad_logger.log_event("blocked")


def test_redact_sensitive_scrubs_uppercase_url_schemes():
    redacted = redact_sensitive(
        "HTTPS://user_sec:pass_sec@example.com/dl?foo=SECRET_QUERY_VAL&X-Amz-Signature=SIG_123"
    )
    assert "user_sec" not in redacted
    assert "pass_sec" not in redacted
    assert "SECRET_QUERY_VAL" not in redacted
    assert "SIG_123" not in redacted
    assert "example.com/dl" in redacted


def test_redaction_strips_json_strings_pem_keys_and_cookie_containers_end_to_end(
    tmp_path,
):
    import zipfile
    from http.cookiejar import Cookie, CookieJar

    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
    )

    from aletheia_nexus.core.diagnostics import export_diagnostic_bundle

    api = "SYNTHETIC_API_KEY_REPRO_99"
    cookie_val = "SYNTHETIC_COOKIE_REPRO_99"
    pem = (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        .decode("utf-8")
    )
    private_line = pem.splitlines()[1]

    cookies = httpx.Cookies()
    cookies.set("session_token", "COOKIE_JAR_SECRET_123")
    assert redact_sensitive(cookies) == "[REDACTED_COOKIES]"
    jar = CookieJar()
    jar.set_cookie(
        Cookie(
            version=0,
            name="sid",
            value="JAR_SECRET_456",
            port=None,
            port_specified=False,
            domain="example.com",
            domain_specified=False,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    assert redact_sensitive(jar) == "[REDACTED_COOKIES]"

    ws = tmp_path / "ws"
    jobs = TaskManager(ws)
    try:

        def leaking_worker(_ctx):
            raise ValueError(
                json.dumps({"api_key": api, "Cookie": cookie_val, "step": "parse"})
                + "\n"
                + pem
            )

        job = jobs.submit("parse", "redaction-e2e", [], leaking_worker)
        receipt = wait_job(jobs, job["id"])
        assert receipt["status"] == "FAILED"
        receipt_text = json.dumps(receipt, ensure_ascii=False)
        for secret in (api, cookie_val, private_line):
            assert secret not in receipt_text
        assert "parse" in receipt_text

        archive = export_diagnostic_bundle(
            tmp_path / "diag.zip",
            workspace=ws,
            find_spec=lambda _: None,
            which=lambda _: None,
            fixed_installed=lambda: None,
            fixed_portable=lambda: None,
        )
        with zipfile.ZipFile(archive) as zf:
            bundle_text = "\n".join(
                zf.read(name).decode("utf-8", errors="replace")
                for name in zf.namelist()
            )
        for secret in (api, cookie_val, private_line):
            assert secret not in bundle_text
        assert "[REDACTED]" in bundle_text
    finally:
        jobs.close(wait=True)


def test_requestless_httpx_error_and_broken_summary_always_fail_job(
    tmp_path, monkeypatch
):
    from aletheia_nexus.workbench import jobs as jobs_mod

    err = httpx.ConnectError("synthetic error without request")
    summary = summarize_exception(err)
    assert summary["type"] == "ConnectError"
    assert summary["cause_type"] == "ConnectError"
    assert summary["http_status"] is None
    assert "synthetic error without request" in summary["message"]

    ws = tmp_path / "net_ws"
    jobs = TaskManager(ws)
    try:
        job = jobs.submit(
            "parse",
            "requestless-httpx",
            [],
            lambda _ctx: (_ for _ in ()).throw(
                httpx.ConnectError("synthetic error without request")
            ),
        )
        receipt = wait_job(jobs, job["id"])
        assert receipt["status"] == "FAILED"
        assert receipt["error"]["type"] == "ConnectError"
        assert receipt["error"]["cause_type"] == "ConnectError"
    finally:
        jobs.close(wait=True)

    ws2 = tmp_path / "fallback_ws"
    jobs2 = TaskManager(ws2)
    monkeypatch.setattr(
        jobs_mod,
        "summarize_exception",
        lambda _exc: (_ for _ in ()).throw(RuntimeError("summary failure")),
    )
    try:
        job2 = jobs2.submit(
            "parse",
            "summary-crash-fallback",
            [],
            lambda _ctx: (_ for _ in ()).throw(ValueError("original boom")),
        )
        receipt2 = wait_job(jobs2, job2["id"])
        assert receipt2["status"] == "FAILED"
        assert receipt2["error"]["type"] == "ValueError"
    finally:
        jobs2.close(wait=True)


def test_workspace_event_logger_bounds_single_oversized_event_within_max_bytes(
    tmp_path,
):
    fresh_ws = tmp_path / "fresh_oversized"
    default_logger = WorkspaceEventLogger(fresh_ws)
    rec = default_logger.log_event(
        "oversized",
        job_id="job-oversized-1",
        details={"chunks": ["x" * 4096] * 2600},
    )
    assert default_logger.log_path.stat().st_size <= default_logger.max_bytes
    assert rec.get("truncated") is True
    lines = default_logger.log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["schema"] == EVENT_LOG_SCHEMA
    assert parsed["event"] == "oversized"
    assert parsed["job_id"] == "job-oversized-1"
    assert parsed["truncated"] is True

    existing_ws = tmp_path / "existing_oversized"
    small_logger = WorkspaceEventLogger(existing_ws, max_bytes=512, backup_count=2)
    small_logger.log_event("small", details={"ok": True})
    small_logger.log_event("huge", details={"blob": "y" * 4096})
    assert small_logger.log_path.stat().st_size <= 512
    assert (existing_ws / "logs" / "an-events.jsonl.1").is_file()
    for line in small_logger.log_path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        assert row["schema"] == EVENT_LOG_SCHEMA
        assert row["event"] == "huge"
        assert row["truncated"] is True


def test_redaction_covers_cookie_arrays_nested_json_and_quoted_secrets_across_artifacts(
    tmp_path,
):
    import zipfile

    from aletheia_nexus.core.diagnostics import export_diagnostic_bundle

    cookie_val = "SYNTHETIC_COOKIE_ARR_93B7"
    apostrophe_key = "AUDIT_KEY_it's_synthetic_77"
    nested_cookie = "NESTED_ESCAPED_COOKIE_88"
    playwright_cookie = "PW_COOKIE_VALUE_55"

    # 1. Equivalent representations: direct dict, JSON string, nested JSON string,
    #    Python repr, unwrapped Playwright cookie dict, and apostrophe-bearing secret.
    direct = redact_sensitive({"cookies": [{"name": "session", "value": cookie_val}]})
    assert cookie_val not in json.dumps(direct)

    unwrapped = redact_sensitive(
        {
            "state": [
                {
                    "name": "cf_clearance",
                    "value": playwright_cookie,
                    "domain": ".example.org",
                    "httpOnly": True,
                }
            ]
        }
    )
    assert playwright_cookie not in json.dumps(unwrapped)

    json_str = redact_sensitive(json.dumps({"api_key": apostrophe_key}))
    assert apostrophe_key not in json_str
    assert "[REDACTED]" in json_str

    truncated_json = redact_sensitive(f'{{"api_key": "{apostrophe_key}", "tail": ')
    assert apostrophe_key not in truncated_json

    truncated_cookies = redact_sensitive(
        f'{{"cookies": [{{"name": "session", "value": "{cookie_val}"'
    )
    assert cookie_val not in truncated_cookies

    nested_str = redact_sensitive(
        json.dumps(
            {
                "outer": json.dumps(
                    {"cookies": [{"name": "sid", "value": nested_cookie}]}
                )
            }
        )
    )
    assert nested_cookie not in nested_str

    py_repr = redact_sensitive(
        repr({"cookies": [{"name": "session", "value": cookie_val}]})
    )
    assert cookie_val not in py_repr

    # 2. End-to-end TaskManager -> receipt + an-events.jsonl + diagnostics.zip
    ws = tmp_path / "cookie_ws"
    jobs = TaskManager(ws)
    try:
        payload = json.dumps(
            {
                "cookies": [{"name": "session", "value": cookie_val}],
                "api_key": apostrophe_key,
                "nested": json.dumps(
                    {"cookies": [{"name": "sid", "value": nested_cookie}]}
                ),
            }
        )
        job = jobs.submit(
            "parse",
            "cookie-array-e2e",
            [],
            lambda _ctx: (_ for _ in ()).throw(ValueError(payload)),
        )
        receipt = wait_job(jobs, job["id"])
        assert receipt["status"] == "FAILED"
        receipt_text = json.dumps(receipt, ensure_ascii=False)
        log_text = (ws / "logs" / "an-events.jsonl").read_text(encoding="utf-8")
        archive = export_diagnostic_bundle(
            tmp_path / "cookie_bundle.zip",
            workspace=ws,
            find_spec=lambda _: None,
            which=lambda _: None,
            fixed_installed=lambda: None,
            fixed_portable=lambda: None,
        )
        with zipfile.ZipFile(archive) as zf:
            bundle_text = "\n".join(
                zf.read(name).decode("utf-8", errors="replace")
                for name in zf.namelist()
            )
        for artifact in (receipt_text, log_text, bundle_text):
            for secret in (cookie_val, apostrophe_key, nested_cookie):
                assert secret not in artifact
    finally:
        jobs.close(wait=True)


def test_benign_scientific_titles_survive_while_real_basic_and_bearer_credentials_redact(
    tmp_path,
):
    import base64

    benign_titles = [
        "Basic principles of electrocatalysis",
        "basic principles of electrocatalysis",
        "BASIC properties of high-entropy alloys",
        "Basic kinetics of interfacial water splitting",
        "Basic properties of high-entropy alloys",
        "Bearer particles in electrochemical transport",
        "bearer particles in electrochemical transport",
    ]
    for title in benign_titles:
        assert redact_sensitive(title) == title

    # Real RFC 7617 Basic auth and Bearer tokens MUST redact across all scheme casings.
    basic_b64 = base64.b64encode(b"researcher:supersecret").decode("ascii")
    for scheme in ("Basic", "basic", "bAsIc", "BASIC"):
        out = redact_sensitive(f"{scheme} {basic_b64}")
        assert basic_b64 not in out
        assert f"{scheme} [REDACTED]" in out

    jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMSJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    prefixed_tok = "sk_live_synthetic1234567890"
    for scheme in ("Bearer", "bearer", "bEaReR", "BEARER"):
        assert jwt_tok not in redact_sensitive(f"{scheme} {jwt_tok}")
        assert prefixed_tok not in redact_sensitive(f"{scheme} {prefixed_tok}")
        assert f"{scheme} [REDACTED]" in redact_sensitive(f"{scheme} {prefixed_tok}")

    assert "Authorization: [REDACTED]" in redact_sensitive(
        "Authorization: basic shortval"
    )
    assert "Authorization: [REDACTED]" in redact_sensitive(
        "Authorization: bearer shortval"
    )

    # End-to-end failed job with lowercase standalone basic/bearer -> zero leak in receipt, log, ZIP.
    import zipfile

    from aletheia_nexus.core.diagnostics import export_diagnostic_bundle

    case_ws = tmp_path / "scheme_case_ws"
    case_jobs = TaskManager(case_ws)
    try:
        case_job = case_jobs.submit(
            "parse",
            "scheme-case-e2e",
            [],
            lambda _ctx: (_ for _ in ()).throw(
                ValueError(f"basic {basic_b64}\nbearer {prefixed_tok}")
            ),
        )
        case_receipt = wait_job(case_jobs, case_job["id"])
        assert case_receipt["status"] == "FAILED"
        case_archive = export_diagnostic_bundle(
            tmp_path / "case_bundle.zip",
            workspace=case_ws,
            find_spec=lambda _: None,
            which=lambda _: None,
            fixed_installed=lambda: None,
            fixed_portable=lambda: None,
        )
        with zipfile.ZipFile(case_archive) as zf:
            case_bundle = "\n".join(
                zf.read(n).decode("utf-8", errors="replace") for n in zf.namelist()
            )
        case_log = (case_ws / "logs" / "an-events.jsonl").read_text(encoding="utf-8")
        for artifact in (json.dumps(case_receipt), case_log, case_bundle):
            assert basic_b64 not in artifact
            assert prefixed_tok not in artifact
    finally:
        case_jobs.close(wait=True)

    # Full TaskManager roundtrip: memory, disk JSON, and reload in a new TaskManager.
    benign = "Basic principles of electrocatalysis"
    ws = tmp_path / "benign_ws"
    jobs = TaskManager(ws)
    try:
        job = jobs.submit(
            "parse",
            benign,
            [],
            lambda _ctx: {"title": benign, "quote": "Bearer particles in solution"},
            parameters={"expected_title": benign},
        )
        receipt = wait_job(jobs, job["id"])
        assert receipt["status"] == "COMPLETED"
        assert receipt["label"] == benign
        assert receipt["parameters"]["expected_title"] == benign
        assert receipt["result"]["title"] == benign
        assert receipt["result"]["quote"] == "Bearer particles in solution"

        saved = json.loads((ws / "tasks" / f"{job['id']}.json").read_text("utf-8"))
        assert saved["label"] == benign
        assert saved["parameters"]["expected_title"] == benign
        assert saved["result"]["title"] == benign
    finally:
        jobs.close(wait=True)

    reloaded = TaskManager(ws)
    try:
        loaded = reloaded.get(job["id"])
        assert loaded["label"] == benign
        assert loaded["parameters"]["expected_title"] == benign
        assert loaded["result"]["title"] == benign
    finally:
        reloaded.close(wait=True)


@pytest.mark.parametrize(
    ("failure_mode", "expected_code"),
    [
        ("exception", "RuntimeError"),
        ("callable_result", "worker_returned_callable"),
    ],
)
def test_failed_job_flushes_event_log_before_publishing_terminal_status(
    tmp_path, failure_mode, expected_code
):
    ws = tmp_path / f"ordered_log_{failure_mode}"
    jobs = TaskManager(ws)
    log_entered = Event()
    allow_log_finish = Event()
    try:
        orig_log_event = jobs._event_logger.log_event

        def gated_log_event(*args, **kwargs):
            log_entered.set()
            assert allow_log_finish.wait(timeout=5.0), (
                "timed out waiting to unblock log"
            )
            return orig_log_event(*args, **kwargs)

        jobs._event_logger.log_event = gated_log_event

        def worker(_ctx):
            if failure_mode == "exception":
                raise RuntimeError("boom-order-check")
            return lambda: None

        job = jobs.submit("parse", f"ordered-log-{failure_mode}", [], worker)
        assert log_entered.wait(timeout=5.0), "job_failed logging was not entered"

        # While blocked inside log_event, terminal FAILED must NOT be published yet
        in_flight = jobs.get(job["id"])
        assert in_flight["status"] != "FAILED"
        assert in_flight["status"] == "RUNNING"
        disk_receipt = json.loads(
            (ws / "tasks" / f"{job['id']}.json").read_text(encoding="utf-8")
        )
        assert disk_receipt["status"] != "FAILED"

        allow_log_finish.set()
        receipt = wait_job(jobs, job["id"], timeout=5.0)
        assert receipt["status"] == "FAILED"
        assert receipt["error"]["code"] == expected_code

        # Event log MUST already exist and hold matching job_id job_failed event
        log_path = ws / "logs" / "an-events.jsonl"
        assert log_path.is_file()
        events = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        matched = [
            ev
            for ev in events
            if ev.get("event") == "job_failed"
            and ev.get("job_id") == job["id"]
            and ev.get("error_code") == expected_code
        ]
        assert len(matched) == 1
    finally:
        allow_log_finish.set()
        jobs.close(wait=True)


@pytest.mark.parametrize(
    ("failure_mode", "expected_code", "expected_msg"),
    [
        ("exception", "ValueError", "original-boom-preserved"),
        ("callable_result", "worker_returned_callable", "Worker returned a callable"),
    ],
)
def test_failed_job_still_reaches_failed_and_preserves_cause_when_logger_raises(
    tmp_path, failure_mode, expected_code, expected_msg
):
    ws = tmp_path / f"broken_log_{failure_mode}"
    jobs = TaskManager(ws)
    log_attempted = Event()
    try:

        def failing_log_event(*args, **kwargs):
            log_attempted.set()
            raise RuntimeError("simulated logger crash")

        jobs._event_logger.log_event = failing_log_event

        def worker(_ctx):
            if failure_mode == "exception":
                raise ValueError("original-boom-preserved")
            return lambda: None

        job = jobs.submit("parse", f"broken-log-{failure_mode}", [], worker)
        assert log_attempted.wait(timeout=5.0), "job_failed logger was not called"
        receipt = wait_job(jobs, job["id"], timeout=5.0)
        assert receipt["status"] == "FAILED"
        assert (
            receipt["error"]["type"] == expected_code
            if failure_mode == "exception"
            else True
        )
        assert receipt["error"]["code"] == expected_code
        assert expected_msg in receipt["error"]["message"]
        assert "simulated logger crash" not in json.dumps(receipt, ensure_ascii=False)
    finally:
        jobs.close(wait=True)


def test_submit_accepts_pregenerated_job_id_and_rejects_invalid_or_duplicate(tmp_path):
    manager = TaskManager(tmp_path)
    try:
        j1 = manager.submit(
            "acquisition",
            "pregen-1",
            ["10.1000/pregen"],
            lambda _ctx: {"status": "COMPLETED"},
            job_id="custom_job_001",
        )
        assert j1["id"] == "custom_job_001"
        assert (tmp_path / "tasks" / "custom_job_001.json").is_file()
        receipt = wait_job(manager, "custom_job_001")
        assert receipt["status"] == "COMPLETED"

        with pytest.raises(ValueError, match="duplicate job_id"):
            manager.submit(
                "acquisition",
                "dup",
                [],
                lambda _ctx: {"status": "COMPLETED"},
                job_id="custom_job_001",
            )
        for bad_id in ("", " ", "../escape", "sub/dir", ".."):
            with pytest.raises(ValueError, match="invalid job_id"):
                manager.submit(
                    "acquisition",
                    "bad",
                    [],
                    lambda _ctx: {"status": "COMPLETED"},
                    job_id=bad_id,
                )
        with pytest.raises(ValueError, match="resume_of cannot reference self"):
            manager.submit(
                "acquisition",
                "self-ref",
                [],
                lambda _ctx: {"status": "COMPLETED"},
                job_id="self_001",
                resume_of="self_001",
            )
    finally:
        manager.close(wait=True)


def test_materials_lock_surfaces_queued_stage_without_preempting_active_job(tmp_path):
    manager = TaskManager(tmp_path, max_workers=2)
    j1_started, j1_release = Event(), Event()
    j2_started = Event()
    try:

        def worker1(context):
            j1_started.set()
            assert j1_release.wait(5)
            return {"status": "COMPLETED"}

        def worker2(context):
            j2_started.set()
            return {"status": "COMPLETED"}

        j1 = manager.submit("acquisition", "active-job", ["10.1000/1"], worker1)
        assert j1_started.wait(2)
        j2 = manager.submit("acquisition", "queued-job", ["10.1000/2"], worker2)

        deadline = time.monotonic() + 2.0
        snap2 = manager.get(j2["id"])
        while (
            time.monotonic() < deadline
            and snap2.get("waiting_reason") != "materials_lock"
        ):
            time.sleep(0.02)
            snap2 = manager.get(j2["id"])

        assert snap2["status"] == "QUEUED"
        assert snap2["waiting_reason"] == "materials_lock"
        assert "排队等待" in (snap2.get("stage") or "")
        assert "不" in (snap2.get("stage") or "")
        assert not j2_started.is_set()
        assert manager.get(j1["id"])["status"] == "RUNNING"

        j1_release.set()
        r1 = wait_job(manager, j1["id"])
        r2 = wait_job(manager, j2["id"])
        assert r1["status"] == "COMPLETED"
        assert r2["status"] == "COMPLETED"
        assert r2.get("waiting_reason") is None
    finally:
        j1_release.set()
        manager.close(wait=True)


def test_multi_hop_resume_of_persists_across_task_manager_reload(tmp_path):
    manager = TaskManager(tmp_path)
    try:
        j1 = manager.submit(
            "acquisition",
            "hop-1",
            ["10.1000/hop"],
            lambda _ctx: {"status": "PARTIAL"},
            job_id="hop1",
        )
        wait_job(manager, j1["id"])
        j2 = manager.submit(
            "acquisition",
            "hop-2",
            ["10.1000/hop"],
            lambda _ctx: {"status": "FAILED"},
            resume_of=j1["id"],
            job_id="hop2",
        )
        wait_job(manager, j2["id"])
        j3 = manager.submit(
            "acquisition",
            "hop-3",
            ["10.1000/hop"],
            lambda _ctx: {"status": "COMPLETED"},
            resume_of=j2["id"],
            job_id="hop3",
        )
        wait_job(manager, j3["id"])
    finally:
        manager.close(wait=True)

    reloaded = TaskManager(tmp_path)
    try:
        assert reloaded.get("hop1")["resume_of"] is None
        assert reloaded.get("hop2")["resume_of"] == "hop1"
        assert reloaded.get("hop3")["resume_of"] == "hop2"
    finally:
        reloaded.close(wait=True)


def test_cancel_while_paused_in_interaction_survives_save_permission_error(
    tmp_path, monkeypatch
):
    from aletheia_nexus.workbench import jobs as jobs_mod

    manager = TaskManager(tmp_path)
    entered_poll = Event()
    orig_atomic_json = jobs_mod.atomic_json
    fail_on_cancel_interaction = {"active": False}

    def flaky_atomic_json(path, payload):
        if fail_on_cancel_interaction["active"] and (
            payload.get("interaction_resolution") == "cancelled"
            or (
                payload.get("last_interaction") is not None
                and payload.get("last_interaction", {}).get("resolution") == "cancelled"
                and payload.get("status") == "CANCEL_REQUESTED"
            )
        ):
            raise PermissionError(13, "WinError 5 simulated access denied")
        return orig_atomic_json(path, payload)

    monkeypatch.setattr(jobs_mod, "atomic_json", flaky_atomic_json)
    try:

        def worker(context):
            context.begin_interaction({"source": "cnki", "auto_monitoring": True})
            entered_poll.set()
            while True:
                context.poll_interaction(pump=lambda s: time.sleep(min(s, 0.02)))
                time.sleep(0.01)

        job = manager.submit(
            "acquisition", "paused-interaction-cancel", ["10.1000/p"], worker
        )
        assert entered_poll.wait(2)
        wait_for(manager, job["id"], {"INTERACTION_REQUIRED"})
        manager.control(job["id"], "pause")
        wait_for(manager, job["id"], {"PAUSED"})

        fail_on_cancel_interaction["active"] = True
        manager.control(job["id"], "cancel")
        receipt = wait_for(manager, job["id"], {"CANCELLED", "FAILED"})
        assert receipt["status"] == "CANCELLED"
        assert receipt.get("error") is None
        assert receipt["interaction"] is None
        assert receipt["last_interaction"]["resolution"] == "cancelled"
    finally:
        fail_on_cancel_interaction["active"] = False
        manager.close(wait=True)


def test_task_cancelled_finalize_survives_save_oserror_without_becoming_failed(
    tmp_path, monkeypatch
):
    manager = TaskManager(tmp_path)
    started = Event()
    orig_save = manager._save
    fail_cancelled_save = {"active": False}

    def flaky_save(receipt):
        if fail_cancelled_save["active"] and receipt.get("status") == "CANCELLED":
            raise PermissionError(13, "WinError 5 simulated finalize lock")
        return orig_save(receipt)

    monkeypatch.setattr(manager, "_save", flaky_save)
    try:

        def worker(context):
            context.begin_interaction({"source": "publisher", "auto_monitoring": False})
            started.set()
            while True:
                context.poll_interaction(pump=lambda s: time.sleep(min(s, 0.02)))
                time.sleep(0.01)

        job = manager.submit(
            "acquisition", "cancel-finalize-oserror", ["10.1000/c"], worker
        )
        assert started.wait(2)
        wait_for(manager, job["id"], {"INTERACTION_REQUIRED"})
        fail_cancelled_save["active"] = True
        manager.control(job["id"], "cancel")
        receipt = wait_for(manager, job["id"], {"CANCELLED", "FAILED"})
        assert receipt["status"] == "CANCELLED"
        assert receipt.get("error") is None
        assert receipt["interaction"] is None
        assert receipt["last_interaction"]["resolution"] == "cancelled"
    finally:
        fail_cancelled_save["active"] = False
        manager.close(wait=True)


def test_atomic_replace_helper_retries_and_reexports(tmp_path, monkeypatch):
    import errno
    import os

    from aletheia_nexus.services import settings as svc_settings
    from aletheia_nexus.workbench import settings as wb_settings

    assert wb_settings.atomic_replace is svc_settings.atomic_replace

    src = tmp_path / "src.part"
    dst = tmp_path / "dst.json"
    src.write_text('{"ok": true}\n', encoding="utf-8")
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(s, d):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            err = PermissionError(errno.EACCES, "locked")
            err.winerror = 5
            raise err
        return real_replace(s, d)

    monkeypatch.setattr(svc_settings.os, "replace", flaky_replace)
    monkeypatch.setattr(svc_settings.time, "sleep", sleeps.append)
    svc_settings.atomic_replace(src, dst)
    assert attempts == 4
    assert len(sleeps) == 3
    assert json.loads(dst.read_text(encoding="utf-8")) == {"ok": True}
    assert not src.exists()

    # Non-transient error fails immediately without sleeping
    src2 = tmp_path / "src2.part"
    src2.write_text("x", encoding="utf-8")
    sleeps.clear()

    def disk_full(s, d):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(svc_settings.os, "replace", disk_full)
    with pytest.raises(OSError) as exc_info:
        svc_settings.atomic_replace(src2, dst)
    assert exc_info.value.errno == errno.ENOSPC
    assert sleeps == []


def _win_error(exc_type, winerror: int, err: int, msg: str) -> OSError:
    exc = exc_type(err, msg)
    exc.winerror = winerror
    return exc


@pytest.mark.parametrize("winerror", [5, 32])
def test_atomic_json_retries_transient_windows_sharing_errors(
    tmp_path, monkeypatch, winerror
):
    from aletheia_nexus.services import settings as settings_mod

    target = tmp_path / "receipt.json"
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            if winerror == 5:
                raise _win_error(PermissionError, 5, errno.EACCES, "拒绝访问")
            raise _win_error(OSError, 32, 0, "sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(settings_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(settings_mod.time, "sleep", sleeps.append)

    settings_mod.atomic_json(target, {"status": "CANCELLED", "ok": True})

    assert attempts == 4
    assert len(sleeps) == 3
    assert all(0 < s <= 0.05 for s in sleeps)
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "status": "CANCELLED",
        "ok": True,
    }
    assert list(tmp_path.glob("*.part")) == []


def test_atomic_json_reraises_persistent_permission_error_and_cleans_part(
    tmp_path, monkeypatch
):
    from aletheia_nexus.services import settings as settings_mod

    target = tmp_path / "receipt.json"
    target.write_text('{"status": "PAUSED"}\n', encoding="utf-8")
    attempts = 0
    sleeps: list[float] = []

    def always_denied(src, dst):
        nonlocal attempts
        attempts += 1
        raise _win_error(PermissionError, 5, errno.EACCES, "拒绝访问")

    monkeypatch.setattr(settings_mod.os, "replace", always_denied)
    monkeypatch.setattr(settings_mod.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        settings_mod.atomic_json(target, {"status": "CANCELLED"})

    assert attempts == settings_mod._MAX_REPLACE_ATTEMPTS
    assert len(sleeps) == settings_mod._MAX_REPLACE_ATTEMPTS - 1
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "PAUSED"}
    assert list(tmp_path.glob("*.part")) == []


def test_atomic_json_does_not_retry_non_transient_oserror_or_symlink(
    tmp_path, monkeypatch
):
    from aletheia_nexus.services import settings as settings_mod

    target = tmp_path / "receipt.json"
    attempts = 0
    sleeps: list[float] = []

    def non_transient(src, dst):
        nonlocal attempts
        attempts += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(settings_mod.os, "replace", non_transient)
    monkeypatch.setattr(settings_mod.time, "sleep", sleeps.append)

    with pytest.raises(OSError) as exc_info:
        settings_mod.atomic_json(target, {"status": "RUNNING"})

    assert exc_info.value.errno == errno.ENOSPC
    assert attempts == 1
    assert sleeps == []
    assert list(tmp_path.glob("*.part")) == []

    # Symlink / junction guard still rejects immediately before writing .part
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == target)
    with pytest.raises(ValueError, match="symbolic links"):
        settings_mod.atomic_json(target, {"status": "RUNNING"})
    assert list(tmp_path.glob("*.part")) == []
