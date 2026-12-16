"""Layer 3 real-browser SPA smoke suite across all 9 routes, basket, and live 4-stage tasks."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from an_testkit.pdf import write_pdf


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


@pytest.mark.browser_live
@pytest.mark.slow
def test_real_browser_spa_routes_basket_and_live_task_console(tmp_path):
    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf = tmp_path / "paper.pdf"
    write_pdf(pdf, width=596, height=843)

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


@pytest.mark.browser_live
@pytest.mark.slow
def test_real_browser_tasks_parse_diagnostics_library_locate_and_batch_translation_modal(
    tmp_path,
):
    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdfs = []
    for idx in range(3):
        p = tmp_path / f"paper_{idx}.pdf"
        write_pdf(p, width=590 + idx * 5, height=840)
        pdfs.append(p)

    port = _free_port()
    runner = tmp_path / "e2e_v2_server.py"
    runner.write_text(
        f"""
import time
from pathlib import Path
from nicegui import ui
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.web import build_ui

ctx = create_context(Path(r"{lib}"), Path(r"{ws}"))
it0 = ctx.library.import_pdf(Path(r"{pdfs[0]}"), title="Electrocatalytic CO2 Reduction Alpha", folder="催化")
it1 = ctx.library.import_pdf(Path(r"{pdfs[1]}"), title="Electrocatalytic CO2 Reduction Beta", folder="催化")
it2 = ctx.library.import_pdf(Path(r"{pdfs[2]}"), title="中文原题无需翻译", folder="催化")
ctx.translation.edit(it1["id"], "人工保护译名", confirmed=True)

# Submit a completed parse job with 35 rows so pagination (#31..35) and row detail modal are exercised
def parse_worker(_ctx):
    items = []
    for idx in range(1, 36):
        items.append({{
            "id": it0["id"] if idx == 1 else f"paper_synth_{{idx:02d}}",
            "paper_id": it0["id"] if idx == 1 else f"paper_synth_{{idx:02d}}",
            "title": "Electrocatalytic CO2 Reduction Alpha" if idx == 1 else f"Synthetic Paper {{idx}}",
            "status": "PARTIAL" if idx == 1 else "PARSED",
            "reused": idx == 2,
            "quality": {{
                "page_coverage": {{"parsed": 10, "total": 10, "ratio": 1.0}},
                "anchor_coverage": {{"anchored": 18, "total": 18, "ratio": 1.0}},
                "text_characters": 38420,
                "manual_review_required": idx in {{1, 3}},
                "ocr_supplemented_blocks": 0,
            }},
            "warnings": (
                [
                    {{"code": "PAGE_WITHOUT_TEXT", "detail": "page 4 empty", "page": 4}},
                    {{"code": "VECTOR_TEXT_UNVERIFIED", "detail": "vector text without page"}},
                ]
                if idx == 1
                else ([{{"code": "VECTOR_TEXT_UNVERIFIED", "detail": "fig 1", "page": 2}}] if idx == 3 else [])
            ),
            "errors": [],
        }})
    return {{"status": "PARTIAL", "items": items, "network_access": False}}

job = ctx.jobs.submit("parse", "全文本地解析核验批次", [{{"id": it0["id"]}}], parse_worker)
deadline = time.monotonic() + 10
while ctx.jobs.get(job["id"])["status"] not in {{"COMPLETED", "PARTIAL", "FAILED"}}:
    if time.monotonic() > deadline:
        break
    time.sleep(0.05)

build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="e2e-v2-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "e2e_v2.log"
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
                    bctx = browser.new_context(viewport={"width": 1360, "height": 860})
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

                    # 1. /tasks: parse dimension badges, pagination >30, clickable detail modal, open in library
                    page.goto(base + "/tasks", wait_until="networkidle")
                    page.wait_for_selector("text=全文本地解析核验批次", timeout=15000)
                    page.wait_for_selector("text=解析 · 部分完成", timeout=10000)
                    page.wait_for_selector("text=其中 1 份复用解析工件", timeout=10000)
                    assert page.locator("text=解析 · COMPLETED").count() == 0

                    # Go to page 2 to reach item #35
                    page.locator("button", has_text="下一页").click()
                    page.wait_for_selector("text=Synthetic Paper 35", timeout=10000)

                    # Return to page 1 and click row 1 to open v10 .an-modal-card
                    page.locator("button", has_text="上一页").click()
                    page.wait_for_selector(
                        ".an-task-detail-row:has-text('Electrocatalytic CO2 Reduction Alpha')",
                        timeout=10000,
                    )
                    page.locator(
                        ".an-task-detail-row",
                        has_text="Electrocatalytic CO2 Reduction Alpha",
                    ).first.click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('处理 10/10 页（其中 1 页无可提取文本）')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('页码未单独记录（见原始说明）')",
                        timeout=10000,
                    )

                    # Click "在文献库打开" -> navigates to /library?paper=<id> and opens right inspector
                    page.locator(
                        ".an-modal-card button", has_text="在文献库打开"
                    ).click()
                    page.wait_for_selector("text=文献速览", timeout=15000)
                    assert "paper=" in page.url

                    # 2. /library: topbar 待补中文标题 (1) cross-page select + batch translation modal
                    page.wait_for_selector(
                        "button:has-text('待补中文标题 (1)')", timeout=10000
                    )
                    page.locator("button", has_text="待补中文标题 (1)").click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('中文标题管理与批译')", timeout=10000
                    )

                    # Both override switches default OFF, consent default OFF
                    force_box = page.locator(
                        ".q-checkbox", has_text="忽略缓存，重新翻译已有机器译名"
                    )
                    manual_box = page.locator(
                        ".q-checkbox", has_text="同时允许覆盖已有人工译名"
                    )
                    consent_box = page.locator(
                        ".q-checkbox", has_text="我明确授权本次对未缓存英文原题"
                    )
                    assert force_box.get_attribute("aria-checked") == "false"
                    assert manual_box.get_attribute("aria-checked") == "false"
                    assert consent_box.get_attribute("aria-checked") == "false"

                    # Checking consent then toggling override switch MUST clear consent
                    consent_box.click()
                    page.wait_for_timeout(200)
                    assert consent_box.get_attribute("aria-checked") == "true"
                    force_box.click()
                    page.wait_for_timeout(400)
                    assert consent_box.get_attribute("aria-checked") == "false"

                    # Closing dialog preserves checked rows in selection dock
                    page.locator(".an-modal-card button", has_text="关闭").last.click()
                    page.wait_for_selector(
                        ".an-selection-dock:has-text('已勾选 1 篇')", timeout=10000
                    )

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


@pytest.mark.browser_live
@pytest.mark.slow
def test_real_browser_merged_group_scoped_untranslated_selection_persists_across_dock_reopen(
    tmp_path,
):
    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf_src = tmp_path / "source.pdf"
    write_pdf(pdf_src, width=590, height=840)

    port = _free_port()
    runner = tmp_path / "e2e_merged_scope_server.py"
    runner.write_text(
        f"""
import hashlib
from pathlib import Path
from nicegui import ui
from aletheia_nexus.acquire.fulltext.storage import write_json_sidecar
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.catalog_groups import catalog_groups
from aletheia_nexus.workbench.web import build_ui

lib_root = Path(r"{lib}")
pdf_bytes = Path(r"{pdf_src}").read_bytes()
digest = hashlib.sha256(pdf_bytes).hexdigest()

# Place two verified acquisition sources sharing identical PDF + DOI -> one merged catalog group
for idx, sub in enumerate(("来源甲", "来源乙"), 1):
    dest = lib_root / "催化" / sub / "paper.pdf"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(pdf_bytes)
    write_json_sidecar(
        dest,
        {{
            "schema": "aletheia-nexus/acquisition-record/v1",
            "status": "VERIFIED",
            "target": {{
                "doi": "10.1000/merged-scope",
                "title": "Merged Electrocatalyst Paper",
            }},
            "retrieval": {{"sha256": digest, "source": f"publisher_{{idx}}"}},
            "pdf_validation": {{"valid_pdf": True, "page_count": 1}},
            "identity_validation": {{"status": "MATCH", "document_role": "ARTICLE"}},
        }},
    )

ctx = create_context(lib_root, Path(r"{ws}"))
items = sorted(ctx.library.scan()["items"], key=lambda r: r["folder"])
assert len(items) == 2, items
groups = catalog_groups(items)
assert len(groups) == 1 and len(groups[0]["member_ids"]) == 2, groups

# Protect the second source with a confirmed manual translation; leave the first needing translation
ctx.translation.edit(items[1]["id"], "人工确认合并来源译名", confirmed=True)

build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="e2e-merged-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "e2e_merged.log"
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
                    bctx = browser.new_context(viewport={"width": 1360, "height": 860})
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

                    page.goto(base + "/library", wait_until="networkidle")
                    page.wait_for_selector(
                        "button:has-text('待补中文标题 (1)')", timeout=15000
                    )

                    # 1. Direct click on 待补中文标题 (1): modal receives ONLY s1 (1 source, 0 manual protected)
                    page.locator("button", has_text="待补中文标题 (1)").click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('本次范围：计划处理 1 条')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('受人工保护 0 条')",
                        timeout=10000,
                    )

                    # 2. Close modal and reopen via bottom selection dock's "中文标题"
                    page.locator(".an-modal-card button", has_text="关闭").last.click()
                    page.wait_for_selector(
                        ".an-selection-dock:has-text('1 条待译来源')",
                        timeout=10000,
                    )
                    page.locator(
                        ".an-selection-dock button", has_text="中文标题"
                    ).click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('本次范围：计划处理 1 条')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('受人工保护 0 条')",
                        timeout=10000,
                    )

                    # 3. Even enabling "同时允许覆盖已有人工译名" must NOT pull excluded manual sibling s2 in
                    page.locator(
                        ".an-modal-card .q-checkbox",
                        has_text="同时允许覆盖已有人工译名",
                    ).click()
                    page.wait_for_timeout(400)
                    assert (
                        page.locator(
                            ".an-modal-card:has-text('本次范围：计划处理 1 条')"
                        ).count()
                        == 1
                    )
                    assert (
                        page.locator(".an-modal-card:has-text('覆盖提示')").count() == 0
                    )

                    # 4. Deselect, then use "更多" -> "仅勾选待补中文标题" -> dock "中文标题"
                    page.locator(".an-modal-card button", has_text="关闭").last.click()
                    page.locator(".an-selection-dock button").last.click()
                    page.wait_for_timeout(300)
                    page.locator("button", has_text="更多").click()
                    page.locator(
                        ".q-menu .q-item", has_text="仅勾选待补中文标题"
                    ).click()
                    page.wait_for_selector(
                        ".an-selection-dock:has-text('1 条待译来源')",
                        timeout=10000,
                    )
                    page.locator(
                        ".an-selection-dock button", has_text="中文标题"
                    ).click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('本次范围：计划处理 1 条')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('受人工保护 0 条')",
                        timeout=10000,
                    )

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


@pytest.mark.browser_live
@pytest.mark.slow
def test_real_browser_select_current_page_on_page2_preserves_page1_narrowed_scope(
    tmp_path,
):
    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf_merged = tmp_path / "merged.pdf"
    write_pdf(pdf_merged, width=590, height=840)
    for idx in range(1, 51):
        p = lib / "催化" / f"P{idx:02d}" / f"paper_{idx:02d}.pdf"
        p.parent.mkdir(parents=True, exist_ok=True)
        write_pdf(p, width=400 + idx, height=600)

    port = _free_port()
    runner = tmp_path / "e2e_51_cross_page_server.py"
    runner.write_text(
        f"""
import hashlib
from pathlib import Path
from nicegui import ui
from aletheia_nexus.acquire.fulltext.storage import write_json_sidecar
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.catalog_groups import catalog_groups
from aletheia_nexus.workbench.web import build_ui

lib_root = Path(r"{lib}")
pdf_bytes = Path(r"{pdf_merged}").read_bytes()
digest = hashlib.sha256(pdf_bytes).hexdigest()

# Page 1 merged group: two verified sources (s1 untranslated + s2 confirmed manual)
for idx, sub in enumerate(("A00_甲", "A00_乙"), 1):
    dest = lib_root / "催化" / sub / "paper_00.pdf"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(pdf_bytes)
    write_json_sidecar(
        dest,
        {{
            "schema": "aletheia-nexus/acquisition-record/v1",
            "status": "VERIFIED",
            "target": {{
                "doi": "10.1000/cross-page-merged",
                "title": "A00 Merged Electrocatalyst Paper",
            }},
            "retrieval": {{"sha256": digest, "source": f"publisher_{{idx}}"}},
            "pdf_validation": {{"valid_pdf": True, "page_count": 1}},
            "identity_validation": {{"status": "MATCH", "document_role": "ARTICLE"}},
        }},
    )

# 50 more single-source papers -> 51 catalog rows (52 physical sources) across 2 pages (50 + 1)
for idx in range(1, 51):
    p = lib_root / "催化" / f"P{{idx:02d}}" / f"paper_{{idx:02d}}.pdf"
    b = p.read_bytes()
    write_json_sidecar(
        p,
        {{
            "schema": "aletheia-nexus/acquisition-record/v1",
            "status": "VERIFIED",
            "target": {{
                "doi": f"10.1000/cross-page-{{idx:02d}}",
                "title": f"P{{idx:02d}} Single Catalyst Study",
            }},
            "retrieval": {{"sha256": hashlib.sha256(b).hexdigest(), "source": "pub"}},
            "pdf_validation": {{"valid_pdf": True, "page_count": 1}},
            "identity_validation": {{"status": "MATCH", "document_role": "ARTICLE"}},
        }},
    )

ctx = create_context(lib_root, Path(r"{ws}"))
items = sorted(ctx.library.scan()["items"], key=lambda r: r["folder"])
assert len(items) == 52, len(items)
groups = catalog_groups(items)
assert len(groups) == 51, len(groups)

# Protect second source of merged group (A00_乙) manually
s2 = next(r for r in items if r["folder"].endswith("A00_乙"))
ctx.translation.edit(s2["id"], "人工确认跨页合并译名", confirmed=True)
# Give the 51st paper (on page 2) a machine translation so it starts unchecked after 待补中文标题 (50)
p50 = next(r for r in items if r["folder"].endswith("P50"))
ctx.library.update_metadata(
    p50["id"],
    title_zh="已有机器译名第五十一篇",
    translation={{"source": "model", "confirmed": False}},
)

build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="e2e-51-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "e2e_51.log"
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
                    bctx = browser.new_context(viewport={"width": 1360, "height": 860})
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

                    page.goto(base + "/library", wait_until="networkidle")
                    page.wait_for_selector(
                        "button:has-text('待补中文标题 (50)')", timeout=15000
                    )

                    # 1. Click 待补中文标题 (50): 50 papers / 50 sources (manual sibling s2 excluded)
                    page.locator("button", has_text="待补中文标题 (50)").click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('本次范围：计划处理 50 条')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('受人工保护 0 条')",
                        timeout=10000,
                    )
                    page.locator(".an-modal-card button", has_text="关闭").last.click()

                    # 2. Switch AG Grid to Page 2 and run "更多" -> "全选当前页"
                    page.locator(
                        ".ag-paging-panel [aria-label='下一页'], .ag-paging-panel [aria-label='Next Page']"
                    ).first.click()
                    page.wait_for_timeout(300)
                    page.locator("button", has_text="更多").click()
                    page.locator(".q-menu .q-item", has_text="全选当前页").click()
                    page.wait_for_selector(
                        ".an-selection-dock:has-text('已勾选 51 篇（已限定 51 条来源）')",
                        timeout=10000,
                    )

                    # 3. Reopen batch translation modal from dock: MUST have 51 sources total (50 untranslated + 1 machine), NOT 52!
                    page.locator(
                        ".an-selection-dock button", has_text="中文标题"
                    ).click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('本次范围：计划处理 50 条')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('受人工保护 0 条 · 已有机器译名 1 条')",
                        timeout=10000,
                    )

                    # 4. Even enabling "同时允许覆盖已有人工译名" must NOT drag page-1 manual sibling s2 into scope
                    page.locator(
                        ".an-modal-card .q-checkbox",
                        has_text="同时允许覆盖已有人工译名",
                    ).click()
                    page.wait_for_timeout(400)
                    assert (
                        page.locator(".an-modal-card:has-text('覆盖提示')").count() == 0
                    )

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


@pytest.mark.browser_live
@pytest.mark.slow
def test_real_browser_merged_source_parse_disambiguation_parses_chosen_source_and_si(
    tmp_path,
):
    import json

    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf_main = tmp_path / "main.pdf"
    pdf_si = tmp_path / "si_doc.pdf"
    write_pdf(
        pdf_main,
        "Main article electrocatalysis performance data",
        width=590,
        height=840,
    )
    write_pdf(
        pdf_si, "Supporting information characterization tables", width=590, height=840
    )

    port = _free_port()
    runner = tmp_path / "e2e_merged_parse_server.py"
    runner.write_text(
        f"""
import hashlib
from pathlib import Path
from nicegui import ui
from aletheia_nexus.acquire.fulltext.storage import write_json_sidecar
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.catalog_groups import catalog_groups
from aletheia_nexus.workbench.web import build_ui

lib_root = Path(r"{lib}")
pdf_bytes = Path(r"{pdf_main}").read_bytes()
digest = hashlib.sha256(pdf_bytes).hexdigest()

for idx, sub in enumerate(("来源甲", "来源乙"), 1):
    dest = lib_root / "催化" / sub / "paper.pdf"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(pdf_bytes)
    write_json_sidecar(
        dest,
        {{
            "schema": "aletheia-nexus/acquisition-record/v1",
            "status": "VERIFIED",
            "target": {{
                "doi": "10.1000/merged-parse-si",
                "title": "Merged Parse Disambiguation Paper",
            }},
            "retrieval": {{"sha256": digest, "source": f"publisher_{{idx}}"}},
            "pdf_validation": {{"valid_pdf": True, "page_count": 1}},
            "identity_validation": {{"status": "MATCH", "document_role": "ARTICLE"}},
        }},
    )

ctx = create_context(lib_root, Path(r"{ws}"))
items = sorted(ctx.library.scan()["items"], key=lambda r: r["folder"])
assert len(items) == 2, items
groups = catalog_groups(items)
assert len(groups) == 1 and len(groups[0]["member_ids"]) == 2, groups

# Attach 1 SI PDF to the SECOND source (来源乙) only
s2 = next(r for r in items if r["folder"].endswith("来源乙"))
ctx.library.import_attachment(
    s2["id"], Path(r"{pdf_si}"), role="SUPPLEMENT", title="Supporting Info B"
)
# Save expected s2 id to workspace marker for strict post-run verification
(Path(r"{ws}") / "expected_s2.txt").write_text(s2["id"], encoding="utf-8")

build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="e2e-merged-parse-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "e2e_merged_parse.log"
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
                    bctx = browser.new_context(viewport={"width": 1360, "height": 860})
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

                    page.goto(base + "/library", wait_until="networkidle")
                    page.wait_for_selector(".ag-row", timeout=15000)

                    # Select the single merged row via AG Grid row checkbox
                    page.locator(".ag-row .ag-selection-checkbox").first.click()
                    page.wait_for_selector(
                        ".an-selection-dock:has-text('已勾选 1 篇')", timeout=10000
                    )

                    # Open 本地解析 dialog and click 开始本地解析
                    page.locator(
                        ".an-selection-dock button", has_text="本地解析"
                    ).click()
                    page.wait_for_selector(
                        ".an-modal-card:has-text('全文本地解析与版本切换')",
                        timeout=10000,
                    )
                    page.locator(
                        ".an-modal-card button", has_text="开始本地解析"
                    ).click()

                    # Disambiguation modal MUST open showing BOTH sources and SI count!
                    page.wait_for_selector(
                        ".an-modal-card:has-text('同一 PDF 存在多条目录记录')",
                        timeout=10000,
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('来源甲')", timeout=10000
                    )
                    page.wait_for_selector(
                        ".an-modal-card:has-text('来源乙'):has-text('关联 SI: 1 份')",
                        timeout=10000,
                    )

                    # Select the second source (来源乙, which has the SI PDF) and confirm
                    page.locator(".an-modal-card .q-radio", has_text="来源乙").click()
                    page.locator(
                        ".an-modal-card button", has_text="确认来源并解析"
                    ).click()

                    # Navigates to /tasks and completes parsing of BOTH s2 main PDF and s2 SI PDF
                    page.wait_for_url("**/tasks*", timeout=15000)
                    # Reopening the current tab must not disconnect live progress.
                    page.locator(
                        "aside.an-sidebar button.an-nav-item", has_text="任务中心"
                    ).click()
                    expected_s2 = (
                        (ws / "expected_s2.txt").read_text(encoding="utf-8").strip()
                    )
                    parse_deadline = time.monotonic() + 20
                    parse_job = None
                    while time.monotonic() < parse_deadline:
                        for task_file in (ws / "tasks").glob("*.json"):
                            data = json.loads(task_file.read_text(encoding="utf-8"))
                            if data.get("kind") == "parse" and data.get("status") in {
                                "COMPLETED",
                                "PARTIAL",
                                "FAILED",
                            }:
                                parse_job = data
                                break
                        if parse_job is not None:
                            break
                        time.sleep(0.15)

                    assert parse_job is not None, "Expected completed parse job receipt"
                    assert parse_job["status"] == "COMPLETED"
                    assert parse_job["parameters"]["ids"] == [expected_s2]
                    page.locator(".an-queue-card", has_text="本地解析").first.locator(
                        ".an-queue-mini-bar.is-done"
                    ).wait_for(state="attached", timeout=10000)
                    parsed_items = (parse_job.get("result") or {}).get("items") or []
                    assert len(parsed_items) == 2
                    roles = {it.get("document_role") for it in parsed_items}
                    assert roles == {"ARTICLE", "SUPPLEMENT"}
                    assert all(it.get("paper_id") == expected_s2 for it in parsed_items)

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
