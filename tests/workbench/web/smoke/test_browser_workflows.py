"""Layer 3 real-browser SPA smoke suite across all 9 routes, basket, and live 4-stage tasks."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright
from pypdf import PdfWriter


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _launch_browser(pw):
    for kwargs in (
        {"headless": True},
        {"headless": True, "channel": "msedge"},
        {"headless": True, "channel": "chrome"},
    ):
        try:
            return pw.chromium.launch(**kwargs)
        except Exception:
            continue
    raise RuntimeError(
        "No headless Chromium/Edge/Chrome available for Playwright smoke test."
    )


def _write_pdf(path: Path, seed: int) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=595 + seed, height=842 + seed)
    with path.open("wb") as handle:
        writer.write(handle)


def test_real_browser_spa_routes_basket_and_live_task_console(tmp_path):
    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf = tmp_path / "paper.pdf"
    _write_pdf(pdf, 1)

    port = _free_port()
    runner = tmp_path / "smoke_server.py"
    runner.write_text(
        f"""
import time, threading
from pathlib import Path
from nicegui import ui
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.supplement_inventory import candidate_id, reconcile_delivery, reconcile_inventory, record_source
from aletheia_nexus.workbench.web import build_ui

ctx = create_context(Path(r"{lib}"), Path(r"{ws}"))
item = ctx.library.import_pdf(
    Path(r"{pdf}"),
    title="High-Entropy Electrocatalyst Stability",
    folder="电化学/催化",
    doi="10.1038/s41467-019-08805-x",
    tags=["HEA", "DFT"],
)
ctx.library.set_selection([item["id"]], mode="replace")

cand = {{"role": "SUPPLEMENT", "url": "https://example.org/si.pdf"}}
sources = []
record_source(sources, "publisher", "publisher_html", {{"status": "DISCOVERED", "manifests": [{{"expected_count": 1, "listing_complete": True, "candidate_ids": []}}]}}, items=[cand])
inv = reconcile_inventory("10.1038/s41467-019-08805-x", sources, [cand])
reconciled = reconcile_delivery(inv, deliveries=[{{"candidate_id": candidate_id(cand), "status": "SAVED", "sha256": "a" * 64}}])

def live_worker(job_ctx):
    job_ctx.progress(index=1, total=2, item="10.1038/s41467-019-08805-x", stage="正在下载第 1/2 篇并获取 SI", inventory=reconciled)
    job_ctx.begin_interaction({{
        "site": "nature.com",
        "doi": "10.1038/s41467-019-08805-x",
        "browser_session": "Nature 机构会话",
        "kind": "SSO",
        "auto_resume": True,
        "message": "请在本地浏览器完成机构登录验证后点击立即重新检查。",
    }})
    while not job_ctx.cancelled:
        job_ctx.checkpoint()
        time.sleep(0.1)

ctx.jobs.submit("acquisition", "高熵合金论文与 SI 获取", [{{"doi": "10.1038/s41467-019-08805-x"}}], live_worker)
build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="smoke-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "smoke.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(runner)],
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
                    assert proc.poll() is None, log_path.read_text(encoding="utf-8")
                    try:
                        if client.get(base + "/").status_code == 200:
                            break
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        pass
                    if time.monotonic() > deadline:
                        raise AssertionError(log_path.read_text(encoding="utf-8"))
                    time.sleep(0.15)

            with sync_playwright() as pw:
                browser = _launch_browser(pw)
                try:
                    bctx = browser.new_context(viewport={"width": 1280, "height": 800})
                    page = bctx.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
                    page.on(
                        "console",
                        lambda msg: (
                            errors.append(f"console.{msg.type}: {msg.text}")
                            if msg.type == "error"
                            else None
                        ),
                    )

                    page.goto(base + "/", wait_until="networkidle")
                    page.wait_for_selector(".an-stat-card", timeout=15000)
                    page.evaluate("window.__anSmokeSpa = 'alive'")

                    for nav_label, marker in (
                        ("获取论文", "text=人工验证与续取控制台"),
                        ("文献库", ".ag-row"),
                        ("科研检索", "text=科研检索与原文直读"),
                        ("研究任务", "text=AI 研究任务工作台"),
                        ("成果与核对", "text=研究成果与分屏核对"),
                        ("任务中心", "text=人工验证与续取控制台"),
                        ("设置", "text=工作台设置与环境诊断"),
                        ("操作指南", "text=1. 本地零费用与安全边界"),
                    ):
                        page.locator(
                            "aside.an-sidebar button.an-nav-item", has_text=nav_label
                        ).click()
                        page.wait_for_selector(marker, timeout=15000)
                        assert page.evaluate("window.__anSmokeSpa") == "alive", (
                            f"Navigation to {nav_label} caused a full page reload"
                        )

                    # Verify SelectionBasket drawer renders bilingual title
                    page.locator("header.an-topbar button", has_text="选材篮").click()
                    page.wait_for_selector("text=保存为固定研究集合", timeout=10000)
                    assert not errors, f"Browser console/page errors: {errors}"
                    bctx.close()
                finally:
                    browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
