"""Regression tests for Track P2: Diagnostics Zero-Leak, Mirror Independent Trust, and Benchmark Links."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import secrets
import socket
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus import cli
from aletheia_nexus.acquire.access.browser_engine import installer, runtime
from aletheia_nexus.core.diagnostics import DIAGNOSTIC_BUNDLE_SCHEMA
from aletheia_nexus.core.logging_utils import redact_sensitive
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter

_REAL_HTTPX_CLIENT = httpx.Client


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _manifest_bytes(
    *,
    version: str,
    platform: str,
    url: str,
    sha256: str | None = None,
) -> bytes:
    row: dict[str, str] = {"platform": platform, "url": url}
    if sha256 is not None:
        row["sha256"] = sha256
    payload = {
        "channels": {
            "Stable": {
                "version": version,
                "downloads": {"chrome": [row]},
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def _install_mock_httpx(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    *,
    resolve_ip: str = "93.184.216.34",
) -> None:
    transport = httpx.MockTransport(handler)

    def _client_factory(**kwargs):
        filtered = {k: v for k, v in kwargs.items() if k != "proxy"}
        return _REAL_HTTPX_CLIENT(transport=transport, **filtered)

    monkeypatch.setattr(installer.httpx, "Client", _client_factory)
    monkeypatch.setattr(
        installer.socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolve_ip, port))
        ],
    )


def _sha256_files(paths: list[Path]) -> dict[str, str]:
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(paths)
        if p.is_file()
    }


def test_r2_redact_sensitive_scrubs_bare_tokens_headers_cookies_and_proxy_creds() -> (
    None
):
    """Defense-in-depth redactor scrubs bare API tokens, full Cookie headers, query params, and proxy creds."""
    bare_sk = "sk-" + secrets.token_hex(16)
    bare_ghp = "ghp_" + secrets.token_hex(16)
    bare_gho = "gho_" + secrets.token_hex(16)
    bare_aiza = "AIza" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    bare_xoxb = "xoxb-1234567890-abcdef123456"
    bare_akia = "AKIAIOSFODNN7EXAMPLE"
    bare_jwt = (
        "eyJhbGciOiJIUzI1NiJ9."
        "eyJzdWIiOiJ1c2VyMTIzIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    cookie_one = "ANfixture" + secrets.token_hex(8)
    cookie_two = "ANfixture" + secrets.token_hex(8)
    preview_tok = "ANfixture" + secrets.token_hex(8)
    auth_tok = "ANfixture" + secrets.token_hex(8)
    proxy_user = "proxyuser" + secrets.token_hex(4)
    proxy_pass = "proxypass" + secrets.token_hex(4)
    q_secret = "ANfixture" + secrets.token_hex(8)
    q_pass = "ANfixture" + secrets.token_hex(8)
    q_auth = "ANfixture" + secrets.token_hex(8)

    text = (
        f"float failed on '{bare_sk}' and '{bare_ghp}' and '{bare_gho}'\n"
        f"google={bare_aiza} slack={bare_xoxb} aws={bare_akia}\n"
        f"jwt={bare_jwt}\n"
        f"Cookie: sid={cookie_one}; custom={cookie_two}\n"
        f"Set-Cookie: sid={cookie_one}; HttpOnly; custom={cookie_two}\n"
        f"Authorization: Bearer {auth_tok}\n"
        f"X-AN-Preview-Token: {preview_tok}\n"
        f"proxy=socks5://{proxy_user}:{proxy_pass}@127.0.0.1:1080\n"
        f"params secret={q_secret} password={q_pass} auth={q_auth}\n"
        f"paper_key=keep-paper-key Basic principles of electrocatalysis"
    )
    scrubbed = redact_sensitive(text, max_str_len=None)
    assert "paper_key=keep-paper-key" in scrubbed
    assert "Basic principles of electrocatalysis" in scrubbed
    assert "socks5://127.0.0.1:1080" in scrubbed

    for forbidden in (
        bare_sk,
        bare_ghp,
        bare_gho,
        bare_aiza,
        bare_xoxb,
        bare_akia,
        bare_jwt,
        cookie_one,
        cookie_two,
        preview_tok,
        auth_tok,
        proxy_user,
        proxy_pass,
        q_secret,
        q_pass,
        q_auth,
    ):
        assert forbidden not in scrubbed, f"Redactor leaked {forbidden!r}"


@pytest.mark.slow
def test_r2_diagnostics_zero_leak_actual_legacy_and_repeated_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full diag_full + same_commit/diag scenarios: 0 leaks across Settings & CLI, repeated exports, disk immutable."""
    monkeypatch.setattr(
        "aletheia_nexus.core.diagnostics.importlib.util.find_spec",
        lambda name: None,
    )
    monkeypatch.setattr(
        "aletheia_nexus.core.diagnostics.fixed_installed_browser",
        lambda: None,
    )
    monkeypatch.setattr(
        "aletheia_nexus.core.diagnostics.fixed_portable_browser",
        lambda: None,
    )
    monkeypatch.setattr("aletheia_nexus.core.diagnostics.shutil.which", lambda _: None)
    monkeypatch.setattr(cli.util, "find_spec", lambda name: None)
    monkeypatch.setattr(cli, "fixed_installed_browser", lambda: None)
    monkeypatch.setattr(cli, "fixed_portable_browser", lambda: None)
    monkeypatch.setattr(cli.shutil, "which", lambda _: None)

    markers = {
        key: "ANfixture" + secrets.token_hex(10)
        for key in (
            "auth",
            "cookie",
            "key",
            "token",
            "url",
            "sig",
            "header",
            "bare",
            "text",
            "truncated",
            "second",
            "legacy",
            "preview",
            "cell",
            "history",
            "unknown",
            "goal",
            "note",
            "legacy_err",
            "proxy_pass",
        )
    }
    markers["bare"] = "sk-" + secrets.token_hex(16)

    def found(text: str) -> list[str]:
        return sorted(k for k, v in markers.items() if v in text)

    payload = {
        "Authorization": "Bearer " + markers["auth"],
        "Cookie": "sid=" + markers["cookie"],
        "api_key": markers["key"],
        "X-AN-Preview-Token": markers["preview"],
        "nested": [
            "https://example.invalid/doc?X-Amz-Signature="
            + markers["url"]
            + "&token="
            + markers["token"]
            + "&sig="
            + markers["sig"]
        ],
    }
    assert found(str(redact_sensitive(payload))) == []

    with workbench_app_context(tmp_path / "app") as ac:
        ctx = ac.lease

        # 1. Submit real failing jobs with synthetic secrets, bare sk-, raw cell/user text, and proxy creds.
        for raw_msg in (
            f"Cookie: sid={markers['cookie']}; custom={markers['second']}",
            f"Authorization: Bearer {markers['auth']}",
            f"api_key={markers['key']}",
            f"https://example.invalid/?X-Amz-Signature={markers['url']}&token={markers['token']}&sig={markers['sig']}",
            f"X-AN-Preview-Token: {markers['preview']}",
            markers["bare"],
            markers["text"],
            markers["cell"],
            f"socks5://user:{markers['proxy_pass']}@127.0.0.1:1080",
        ):

            def _fail(_, msg: str = raw_msg):
                return float(msg)

            job = ctx.jobs.submit(
                "research",
                "Test",
                [{"notes": markers["note"]}],
                _fail,
                parameters={"objective": markers["goal"]},
            )
            rec = wait_job(ctx.jobs, job["id"])
            assert rec["status"] == "FAILED"

        # 2. Submit network & WinError & worker_returned_callable failures to confirm diagnosable fields survive.
        def _http_fail(_ctx):
            req = httpx.Request(
                "GET",
                f"https://u:p@publisher.example/secret/{markers['text']}?X-Amz-Signature={markers['url']}",
            )
            resp = httpx.Response(
                502,
                request=httpx.Request(
                    "GET",
                    f"https://cdn.example/file/{markers['cell']}?token={markers['token']}",
                ),
            )
            raise httpx.HTTPStatusError(
                f"Bad Gateway {markers['bare']}", request=req, response=resp
            )

        def _win_fail(_ctx):
            err = ConnectionResetError(104, f"reset {markers['text']}")
            err.winerror = 10054
            try:
                raise err
            except ConnectionResetError as cause:
                raise RuntimeError(f"wrapper {markers['bare']}") from cause

        http_job = ctx.jobs.submit("acquire", "http", [], _http_fail)
        win_job = ctx.jobs.submit("acquire", "win", [], _win_fail)
        callable_job = ctx.jobs.submit(
            "acquire", "callable", [], lambda _c: lambda: {"status": "COMPLETED"}
        )
        assert wait_job(ctx.jobs, http_job["id"])["status"] == "FAILED"
        assert wait_job(ctx.jobs, win_job["id"])["status"] == "FAILED"
        callable_rec = wait_job(ctx.jobs, callable_job["id"])
        assert callable_rec["status"] == "FAILED"
        assert callable_rec["error"]["code"] == "worker_returned_callable"

        # 3. Legacy task receipt with raw string exception containing bare secret & codes.
        ws = Path(ctx.workspace)
        legacy_task_path = ws / "tasks" / "legacy_string_err.json"
        legacy_task_path.write_text(
            json.dumps(
                {
                    "id": "legacy_string_err",
                    "kind": "research",
                    "status": "FAILED",
                    "updated_at": "2025-06-01T00:00:00Z",
                    "error": (
                        f"ValueError: could not convert string to float: '{markers['bare']}' "
                        f"({markers['legacy_err']}) HTTP 503 WinError 10054"
                    ),
                }
            ),
            encoding="utf-8",
        )

        log = ws / "logs" / "an-events.jsonl"
        assert log.is_file()

        for phase in ("actual", "legacy"):
            if phase == "legacy":
                with log.open("a", encoding="utf-8") as handle:
                    handle.write("\n" + json.dumps(payload) + "\n")
                    handle.write(
                        '{"message":"Cookie: sid='
                        + markers["header"]
                        + "; custom="
                        + markers["legacy"]
                        + '\\n","snippet":"'
                        + markers["truncated"]
                        + "\n"
                    )
                    handle.write(json.dumps({"unknown": markers["unknown"]}) + "\n")
                    handle.write("import old file: " + markers["history"] + ".csv\n")
                    handle.write(
                        '{"schema":"legacy","snippet":"' + markers["truncated"] + "\n"
                    )

            disk_targets = [log, *sorted((ws / "tasks").glob("*.json"))]
            before_hashes = _sha256_files(disk_targets)

            # Repeat exports twice per phase across BOTH SettingsPresenter and CLI doctor.
            for repeat_idx in (1, 2):
                ui_info = SettingsPresenter(ctx).export_diagnostics(files=ac.files)
                ui_zip = Path(ui_info["path"])
                cli_zip = tmp_path / f"{phase}_{repeat_idx}.zip"
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = cli.entrypoint(
                        [
                            "doctor",
                            "--json",
                            "--workspace",
                            str(ws),
                            "--export-diagnostics",
                            str(cli_zip),
                        ]
                    )
                assert rc == 0

                for mode, zpath in (("settings", ui_zip), ("cli", cli_zip)):
                    with ZipFile(zpath) as zf:
                        names = zf.namelist()
                        assert not any(n.endswith(".pdf") for n in names)
                        leaks = {
                            n: found(zf.read(n).decode("utf-8"))
                            for n in names
                            if found(zf.read(n).decode("utf-8"))
                        }
                        assert leaks == {}, (
                            f"{phase}/{mode}#{repeat_idx} leaked markers: {leaks}"
                        )

                        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                        assert manifest["schema"] == DIAGNOSTIC_BUNDLE_SCHEMA

                        failed_tasks = json.loads(
                            zf.read("failed-tasks.json").decode("utf-8")
                        )
                        by_id = {row["id"]: row for row in failed_tasks}

                        # Diagnosable network, WinError, callable, and legacy error codes are preserved.
                        assert by_id[http_job["id"]]["error_type"] == "HTTPStatusError"
                        assert by_id[http_job["id"]]["http_status"] == 502
                        assert (
                            by_id[http_job["id"]]["error"]["request_url"]
                            == "https://publisher.example"
                        )
                        assert (
                            by_id[http_job["id"]]["error"]["response_url"]
                            == "https://cdn.example"
                        )
                        assert by_id[win_job["id"]]["winerror"] == 10054
                        assert by_id[win_job["id"]]["errno"] == 10054
                        assert (
                            by_id[win_job["id"]]["error"]["cause_type"]
                            == "ConnectionResetError"
                        )
                        assert (
                            by_id[callable_job["id"]]["error_code"]
                            == "worker_returned_callable"
                        )
                        assert by_id["legacy_string_err"]["error_type"] == "ValueError"
                        assert by_id["legacy_string_err"]["http_status"] == 503
                        assert by_id["legacy_string_err"]["winerror"] == 10054

                        # Log lines are strictly valid JSONL; corrupted lines have safe metadata only.
                        log_entries = [
                            json.loads(line)
                            for line in zf.read("logs/an-events.jsonl")
                            .decode("utf-8")
                            .splitlines()
                            if line.strip()
                        ]
                        assert log_entries
                        for entry in log_entries:
                            assert "snippet" not in entry
                            assert "raw" not in entry
                        if phase == "legacy":
                            corrupted = [
                                e
                                for e in log_entries
                                if e.get("status") == "corrupted_or_truncated_line"
                            ]
                            assert len(corrupted) == 3
                            for item in corrupted:
                                assert isinstance(item["line_number"], int)
                                assert (
                                    isinstance(item["byte_length"], int)
                                    and item["byte_length"] > 0
                                )

            assert _sha256_files(disk_targets) == before_hashes


@pytest.mark.parametrize("mirror_mode", ["manifest_sha", "companion_sha256", "none"])
def test_r2_linux_custom_mirror_rejects_self_attestation_without_explicit_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mirror_mode: str
) -> None:
    """Linux custom mirror MUST fail closed before archive download unless --sha256 is supplied."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("linux64", "chrome-linux64/chrome")
    )
    major_calls: list[Path] = []
    monkeypatch.setattr(
        installer,
        "_runtime_major",
        lambda exe, plat: (major_calls.append(exe), 155)[1],
    )

    version = "155.0.7.1"
    mirror_base = "https://mirror.example.edu/cft"
    archive_url = f"{mirror_base}/{version}/linux64/chrome-linux64.zip"
    archive_bytes = _zip_bytes({"chrome-linux64/chrome": b"#!/bin/sh\necho 155\n"})
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest = _manifest_bytes(
        version=version,
        platform="linux64",
        url=archive_url,
        sha256=archive_sha if mirror_mode == "manifest_sha" else None,
    )

    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        fetched.append(url)
        if url == f"{mirror_base}/last-known-good-versions-with-downloads.json":
            return httpx.Response(200, content=manifest)
        if url == f"{archive_url}.sha256" and mirror_mode == "companion_sha256":
            return httpx.Response(200, text=f"{archive_sha}  chrome-linux64.zip\n")
        if url == archive_url:
            return httpx.Response(200, content=archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, handler)

    # Without --sha256 -> MUST fail closed BEFORE downloading archive or .sha256.
    with pytest.raises(ValueError, match="--sha256"):
        installer.main(mirror_base_url=mirror_base)
    assert fetched == [f"{mirror_base}/last-known-good-versions-with-downloads.json"]
    assert major_calls == []
    root = fake_home / ".aletheia-nexus/browser-runtimes"
    assert not (root / f"chrome-{version}").exists()

    # With independent --sha256 -> succeeds and records explicit_sha256.
    fetched.clear()
    assert installer.main(mirror_base_url=mirror_base, expected_sha256=archive_sha) == 0
    assert len(major_calls) == 1
    prov = json.loads(
        (root / f"chrome-{version}" / runtime.PROVENANCE_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert prov["verification_mode"] == "explicit_sha256"
    assert prov["source_type"] == "mirror"
    assert prov["authenticode_verified"] is False

    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="linux"))
    assert (
        runtime.fixed_portable_browser()
        == root / f"chrome-{version}/chrome-linux64/chrome"
    )


def test_r2_windows_custom_mirror_requires_authenticode_and_pe_version_without_explicit_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows custom mirror cannot self-attest via manifest/.sha256: Authenticode + 4-part PE are mandatory."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        installer, "_runtime_platform", lambda: ("win64", "chrome-win64/chrome.exe")
    )
    monkeypatch.setattr(installer, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    version = "155.0.8.2"
    mirror_base = "https://mirror.example.edu/cft"
    archive_url = f"{mirror_base}/{version}/win64/chrome-win64.zip"
    archive_bytes = _zip_bytes({"chrome-win64/chrome.exe": b"signed-pe-fixture"})
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest_with_sha = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256=archive_sha
    )
    manifest_no_sha = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256=None
    )
    active_manifest = {"bytes": manifest_with_sha}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{mirror_base}/last-known-good-versions-with-downloads.json":
            return httpx.Response(200, content=active_manifest["bytes"])
        if url == f"{archive_url}.sha256":
            return httpx.Response(200, text=f"{archive_sha}  chrome-win64.zip\n")
        if url == archive_url:
            return httpx.Response(200, content=archive_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_httpx(monkeypatch, handler)
    root = fake_home / ".aletheia-nexus/browser-runtimes"

    # 1. Mirror with manifest sha256 + INVALID Authenticode -> FAILS CLOSED.
    def _bad_sig(_path: Path) -> bool:
        raise ValueError(
            "Browser binary Authenticode signature is missing (TRUST_E_NOSIGNATURE)"
        )

    monkeypatch.setattr(installer, "_verify_windows_authenticode", _bad_sig)
    monkeypatch.setattr(installer, "windows_browser_version", lambda p: (155, 0, 8, 2))
    with pytest.raises(ValueError, match="Authenticode"):
        installer.main(mirror_base_url=mirror_base)
    assert not (root / f"chrome-{version}").exists()
    assert not list(root.glob("an-runtime-*"))

    # 2. Mirror with companion .sha256 (manifest sha=None) + INVALID Authenticode -> FAILS CLOSED.
    active_manifest["bytes"] = manifest_no_sha
    with pytest.raises(ValueError, match="Authenticode"):
        installer.main(mirror_base_url=mirror_base)
    assert not (root / f"chrome-{version}").exists()

    # 3. Valid Authenticode + TAMPERED PE version -> FAILS CLOSED.
    monkeypatch.setattr(installer, "_verify_windows_authenticode", lambda p: True)
    monkeypatch.setattr(installer, "windows_browser_version", lambda p: (155, 0, 8, 99))
    with pytest.raises(ValueError, match="PE version"):
        installer.main(mirror_base_url=mirror_base)
    assert not (root / f"chrome-{version}").exists()

    # 4. Valid Authenticode + unreadable (None) PE version -> FAILS CLOSED.
    monkeypatch.setattr(installer, "windows_browser_version", lambda p: None)
    with pytest.raises(ValueError, match="PE version"):
        installer.main(mirror_base_url=mirror_base)
    assert not (root / f"chrome-{version}").exists()

    # 5. Mismatched manifest sha256 even when Authenticode=True & PE matches -> FAILS CLOSED (transport check).
    monkeypatch.setattr(installer, "windows_browser_version", lambda p: (155, 0, 8, 2))
    active_manifest["bytes"] = _manifest_bytes(
        version=version, platform="win64", url=archive_url, sha256="0" * 64
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        installer.main(mirror_base_url=mirror_base)
    assert not (root / f"chrome-{version}").exists()

    # 6. Valid Authenticode + matching 4-part PE version -> PASSES with authenticode_verified=True!
    active_manifest["bytes"] = manifest_with_sha
    assert installer.main(mirror_base_url=mirror_base) == 0
    installed = root / f"chrome-{version}/chrome-win64/chrome.exe"
    prov_path = root / f"chrome-{version}" / runtime.PROVENANCE_FILENAME
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    assert prov["verification_mode"] == "windows_authenticode_and_pe_version"
    assert prov["source_type"] == "mirror"
    assert prov["authenticode_verified"] is True
    assert runtime.fixed_portable_browser() == installed

    # 7. Cached runtime with legacy self-attested mirror_sha256_file provenance -> REFUSED on reuse!
    prov["verification_mode"] = "mirror_sha256_file"
    prov["authenticode_verified"] = False
    prov_path.write_text(json.dumps(prov), encoding="utf-8")
    assert runtime.fixed_portable_browser() is None
    with pytest.raises(
        RuntimeError, match="independent verification|integrity/provenance verification"
    ):
        installer.main(mirror_base_url=mirror_base)


def test_r2_benchmarks_markdown_relative_links_all_resolve() -> None:
    """All relative markdown links under benchmarks/ resolve to existing files (0 broken links)."""
    repo_root = Path(__file__).resolve().parents[2]
    benchmarks_root = repo_root / "benchmarks"
    assert benchmarks_root.is_dir()

    broken: list[tuple[str, int, str]] = []
    checked = 0
    for md_path in sorted(benchmarks_root.rglob("*.md")):
        content = md_path.read_text(encoding="utf-8")
        for lineno, line in enumerate(content.splitlines(), start=1):
            for match in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", line):
                href = match.group(1).strip()
                if href.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                rel = href.split("#", 1)[0]
                if not rel:
                    continue
                checked += 1
                if not (md_path.parent / rel).resolve().exists():
                    broken.append(
                        (
                            str(md_path.relative_to(repo_root)),
                            lineno,
                            href,
                        )
                    )
    assert checked >= 49
    assert broken == [], f"Broken relative links in benchmarks/: {broken}"


def test_r2_p2_01_hyphen_underscore_prefixed_bare_secrets_and_template_allowlist(
    tmp_path: Path,
) -> None:
    """P2-01 regression: hyphen/underscore-prefixed bare tokens and freeform templates must not leak."""
    from aletheia_nexus.core.diagnostics import (
        _safe_template_value,
        export_diagnostic_bundle,
    )
    from aletheia_nexus.core.logging_utils import (
        contains_bare_secret_token,
        redact_sensitive,
    )

    prefixed_tokens = [
        ("{year}-sk-indep-holdout-998877665544", "sk-indep-holdout-998877665544"),
        ("{title}-ghp_AbCdEfGhIjKlMnOpQrStUv", "ghp_AbCdEfGhIjKlMnOpQrStUv"),
        ("err-sk-1234567890abcdef", "sk-1234567890abcdef"),
        ("prefix_AIzaSyAbCdEfGhIjKlMnOpQrStUvWx", "AIzaSyAbCdEfGhIjKlMnOpQrStUvWx"),
        ("code_AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ]
    for sample, raw_secret in prefixed_tokens:
        assert contains_bare_secret_token(sample), f"Missed bare secret in {sample!r}"
        redacted = redact_sensitive(sample)
        assert isinstance(redacted, str)
        assert raw_secret not in redacted, (
            f"Failed to redact {raw_secret!r} in {sample!r}"
        )

    # Benign words ending in 'sk' before a hyphen must NOT trigger false positives.
    for benign in (
        "task-1234567890abcdef",
        "disk-1234567890abcdef",
        "flask-1234567890abcdef",
    ):
        assert not contains_bare_secret_token(benign), f"False positive on {benign!r}"
        assert redact_sensitive(benign) == benign

    # Safe placeholder-only templates are preserved; freeform literals / secrets collapse to <CUSTOM>.
    assert (
        _safe_template_value("{year}-{journal}-{title_zh}")
        == "{year}-{journal}-{title_zh}"
    )
    assert _safe_template_value("{title_original}") == "{title_original}"
    assert _safe_template_value("{year}-sk-indep-holdout-998877665544") == "<CUSTOM>"
    assert _safe_template_value("{title}-ghp_AbCdEfGhIjKlMnOpQrStUv") == "<CUSTOM>"
    assert _safe_template_value("{year}-SecretProjectLab-245.17") == "<CUSTOM>"
    assert _safe_template_value("{unknown_field}-{year}") == "<CUSTOM>"

    # End-to-end bundle export via Settings UI and CLI doctor must leak zero prefixed tokens.
    with workbench_app_context(tmp_path / "app") as ac:
        ctx = ac.lease
        ws = Path(ctx.workspace)
        settings_path = ws / "settings.json"
        settings_doc = json.loads(settings_path.read_text(encoding="utf-8"))
        settings_doc.setdefault("defaults", {}).setdefault("workflow", {})[
            "template"
        ] = "{year}-sk-indep-holdout-998877665544"
        settings_doc["defaults"].setdefault("naming", {})["template"] = (
            "{title}-ghp_AbCdEfGhIjKlMnOpQrStUv"
        )
        settings_path.write_text(json.dumps(settings_doc), encoding="utf-8")

        ui_zip = Path(SettingsPresenter(ctx).export_diagnostics(files=ac.files)["path"])
        cli_zip = tmp_path / "p2_01_cli.zip"
        export_diagnostic_bundle(cli_zip, workspace=ws)

        for zpath in (ui_zip, cli_zip):
            with ZipFile(zpath) as zf:
                exported_settings = json.loads(zf.read("settings.json").decode("utf-8"))
                assert (
                    exported_settings["defaults"]["workflow"]["template"] == "<CUSTOM>"
                )
                assert exported_settings["defaults"]["naming"]["template"] == "<CUSTOM>"
                raw_bundle = "\n".join(
                    zf.read(n).decode("utf-8") for n in zf.namelist()
                )
                assert "sk-indep-holdout-998877665544" not in raw_bundle
                assert "ghp_AbCdEfGhIjKlMnOpQrStUv" not in raw_bundle
