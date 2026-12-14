"""Installed optional UI renders a real page, without browser/login/API access."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

pytest.importorskip("nicegui")


@pytest.mark.slow
@pytest.mark.parametrize("stdio_encoding", ["cp1252"])
def test_local_server_renders_and_rejects_external_origin(tmp_path, stdio_encoding):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    log_path = tmp_path / "server.log"
    environment = dict(os.environ)
    environment["USERPROFILE"] = str(tmp_path / "home")
    environment["HOME"] = str(tmp_path / "home")
    # A real subprocess must take NiceGUI's production path, not its in-process
    # pytest/screen fixture path inherited from the test runner.
    environment.pop("PYTEST_CURRENT_TEST", None)
    if stdio_encoding:
        environment["PYTHONIOENCODING"] = stdio_encoding + ":strict"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "aletheia_nexus.ui_cli",
                "--library",
                str(tmp_path / "文库"),
                "--workspace",
                str(tmp_path / "工作区"),
                "--port",
                str(port),
                "--no-open",
            ],
            cwd=tmp_path,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            url = f"http://127.0.0.1:{port}/"
            deadline = time.monotonic() + 35
            with httpx.Client(trust_env=False, timeout=2) as client:
                while True:
                    if process.poll() is not None:
                        pytest.fail(log_path.read_text(encoding="utf-8"))
                    try:
                        response = client.get(url)
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if time.monotonic() > deadline:
                            pytest.fail(log_path.read_text(encoding="utf-8"))
                        time.sleep(0.1)
                assert response.status_code == 200, log_path.read_text(encoding="utf-8")
                assert "溯光" in response.text and "Aletheia Nexus" in response.text
                base = f"http://127.0.0.1:{port}"
                for route_path in (
                    "/acquire",
                    "/library",
                    "/library?q=HEA&tag=DFT",
                    "/search",
                    "/research",
                    "/research/job-123",
                    "/results",
                    "/results/res-123",
                    "/tasks",
                    "/settings",
                    "/guide",
                ):
                    route_resp = client.get(base + route_path)
                    assert route_resp.status_code == 200, (
                        f"{route_path} -> {route_resp.status_code}"
                    )
                    assert "溯光" in route_resp.text
                assert (
                    client.get(
                        url, headers={"Origin": "https://external.invalid"}
                    ).status_code
                    == 403
                )
                assert (
                    client.get(url, headers={"Host": "external.invalid"}).status_code
                    == 403
                )
                for forbidden_404 in (
                    "/an-file/unknown",
                    "/an-file/..%2F.env",
                    "/an-page/unknown/1",
                    "/an-api/unknown",
                    "/nonexistent-an-route",
                ):
                    resp_404 = client.get(base + forbidden_404)
                    assert resp_404.status_code == 404, (
                        f"{forbidden_404} -> {resp_404.status_code}"
                    )
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    assert Path(tmp_path / "工作区" / "settings.json").exists()


@pytest.mark.slow
def test_old_page_lease_cannot_target_a_different_library(tmp_path):
    from aletheia_nexus.ui_cli import create_context

    context = create_context(tmp_path / "one", tmp_path / "workspace")
    try:
        page = context.lease()
        assert page.library.root == (tmp_path / "one").resolve()
        context.switch_root(tmp_path / "two")
        with pytest.raises(ValueError, match="刷新"):
            page.library.import_pdf("unused")
        assert context.lease().library.root == (tmp_path / "two").resolve()
    finally:
        context.jobs.close(wait=True)
        context.research.close()
