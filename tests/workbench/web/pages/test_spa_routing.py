"""Tests for explicit SPA routing, density zones, SSR title, and 404 prefix safety."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from aletheia_nexus.workbench.web.router import (
    SPA_PAGE_PATHS,
    normalize_route_base,
    route_density_class,
    route_title,
)


def test_route_normalization_and_density_zones():
    assert "/{_:path}" not in SPA_PAGE_PATHS
    assert normalize_route_base("/research/task-001?tab=logs") == "/research"
    assert normalize_route_base("/results/res-9?page=2") == "/results"
    assert normalize_route_base("/library?q=DFT") == "/library"
    assert route_title("/library") == "文献库"
    assert route_density_class("/") == "an-zone-comfortable"
    assert route_density_class("/settings") == "an-zone-comfortable"
    assert route_density_class("/guide") == "an-zone-comfortable"
    assert route_density_class("/library") == "an-zone-compact"
    assert route_density_class("/tasks") == "an-zone-compact"
    assert route_density_class("/results/res-1") == "an-zone-compact"


def test_sub_pages_route_handlers_preserve_real_page_arguments_annotations():
    pytest.importorskip("nicegui")
    from nicegui import PageArguments
    from nicegui.elements.sub_pages import builder_annotations

    from aletheia_nexus.workbench.web.router import build_route_table

    routes = build_route_table(None)
    for route_key in ("/library", "/research/{task_id}", "/results/{artifact_id}"):
        assert builder_annotations(routes[route_key]).get("args") is PageArguments


@pytest.mark.slow
def test_explicit_spa_routes_render_and_never_swallow_404_prefixes(tmp_path):
    pytest.importorskip("nicegui")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    log_path = tmp_path / "spa.log"
    env = dict(os.environ)
    env["USERPROFILE"] = str(tmp_path / "home")
    env["HOME"] = str(tmp_path / "home")
    env.pop("PYTEST_CURRENT_TEST", None)

    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "aletheia_nexus.ui_cli",
                "--library",
                str(tmp_path / "lib"),
                "--workspace",
                str(tmp_path / "ws"),
                "--port",
                str(port),
                "--no-open",
            ],
            cwd=tmp_path,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 35
            with httpx.Client(trust_env=False, timeout=2) as client:
                while True:
                    if proc.poll() is not None:
                        pytest.fail(log_path.read_text(encoding="utf-8"))
                    try:
                        root_resp = client.get(base + "/")
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if time.monotonic() > deadline:
                            pytest.fail(log_path.read_text(encoding="utf-8"))
                        time.sleep(0.1)

                assert root_resp.status_code == 200
                assert "溯光" in root_resp.text
                assert "Aletheia Nexus" in root_resp.text

                for path in (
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
                    r = client.get(base + path)
                    assert r.status_code == 200, f"{path} -> {r.status_code}"
                    assert "溯光" in r.text

                for forbidden_404 in (
                    "/an-file/unknown",
                    "/an-file/..%2F.env",
                    "/an-page/unknown/1",
                    "/an-api/unknown",
                    "/nonexistent-an-route",
                ):
                    r = client.get(base + forbidden_404)
                    assert r.status_code == 404, f"{forbidden_404} -> {r.status_code}"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def test_storage_lock_page_renders_without_crash(tmp_path):
    pytest.importorskip("nicegui")
    from nicegui import ui

    from aletheia_nexus.workbench.web.shell import render_storage_lock_page

    ctx = SimpleNamespace(
        storage=SimpleNamespace(
            busy=True,
            restart_required=True,
            current_data_dir=lambda: tmp_path,
        )
    )
    with ui.column():
        render_storage_lock_page(ctx)
