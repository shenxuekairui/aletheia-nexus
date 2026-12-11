"""Exercise HTML export through native results with self-authored sources only."""

import base64
import os
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from an_testkit.workbench import research as research_fixture

from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.materials import build_package
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import make_result


@pytest.fixture
def native_result(tmp_path):
    fixture = research_fixture.__wrapped__(tmp_path)
    research = next(fixture)
    try:
        task = research.local_plan("合成夹具结果", ["p1"])
        task["export_formats"] = ["markdown"]
        package, _ = build_package(
            task, [research.app.check_document(task["documents"][0], "parsed")]
        )
        source = package["documents"][0]
        block = next(b for b in source["blocks"] if "sample" in b["text"])
        citation = {
            "source_id": source["id"],
            "page": block["page"],
            "block_id": block["id"],
            "quote": block["text"],
        }
        field = {
            "value": "25 C for 2 h",
            "raw_value": "25 C for 2 h",
            "unit": None,
            "status": "reported",
            "nature": "reported",
            "context": "Self-authored fixture, not scientific evidence.",
            "step_ids": [],
            "citations": [citation],
        }
        response = {
            "records": [
                {
                    "id": "r1",
                    "subject": "fixture",
                    "stage": "measurement",
                    "fields": {"finding": field},
                    "steps": [],
                }
            ],
            "claims": [],
            "issues": [],
            "requests": [],
        }
        value = make_result(task, package, {"provider": "deterministic-test"}, response)
        path = research.workspace / "research/runs/fixture/p1.result.json"
        write_json(path, value)
        yield research, path
    finally:
        try:
            next(fixture)
        except StopIteration:
            pass


def test_default_export_does_not_read_source_images(native_result, monkeypatch):
    research, path = native_result
    before = path.read_bytes()

    def unexpected_render(*args, **kwargs):
        raise AssertionError("HTML/source rendering must be explicitly selected")

    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page", unexpected_render
    )
    report = research.export([str(path)])
    assert not (Path(report["directory"]) / "report.html").exists()
    assert (Path(report["directory"]) / "report.md").is_file()
    assert not (Path(report["directory"]) / "table.csv").exists()
    assert not (Path(report["directory"]) / "records.jsonl").exists()
    assert path.read_bytes() == before


@pytest.mark.browser_live
@pytest.mark.slow
def test_visual_download_browser(native_result, tmp_path):
    """Use the actual SPA, file server, local renderer and browser download events."""
    from playwright.sync_api import sync_playwright

    research, original = native_result
    original_bytes = original.read_bytes()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    audit = Path(os.environ.get("AN_PR14_AUDIT_DIR", str(tmp_path)))
    audit.mkdir(parents=True, exist_ok=True)
    log_path = tmp_path / "visual-server.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "aletheia_nexus.ui_cli",
                "--library",
                str(research.library.root),
                "--workspace",
                str(research.workspace.parent),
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
            deadline = time.monotonic() + 35
            with httpx.Client(trust_env=False, timeout=2) as client:
                while True:
                    assert proc.poll() is None, log_path.read_text(encoding="utf-8")
                    try:
                        if client.get(base + "/").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert time.monotonic() < deadline, log_path.read_text(
                        encoding="utf-8"
                    )
                    time.sleep(0.15)
            with sync_playwright() as pw:
                browser = None
                for channel in (None, "msedge", "chrome"):
                    try:
                        browser = pw.chromium.launch(
                            headless=True, **({"channel": channel} if channel else {})
                        )
                        break
                    except Exception:
                        continue
                assert browser is not None, "No installed Chromium browser"
                try:
                    bctx = browser.new_context(accept_downloads=True)
                    page = bctx.new_page()
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.on(
                        "console",
                        lambda msg: (
                            errors.append(msg.text) if msg.type == "error" else None
                        ),
                    )
                    page.goto(base + "/results", wait_until="networkidle")
                    page.get_by_role("button", name="导出结果包", exact=True).click()
                    page.get_by_role("button", name="生成导出文件", exact=True).click()
                    page.get_by_role(
                        "link", name="下载 report.md", exact=True
                    ).wait_for()
                    assert (
                        page.get_by_role(
                            "link", name="下载 report.html", exact=True
                        ).count()
                        == 0
                    )
                    with page.expect_download() as event:
                        page.get_by_role(
                            "link", name="下载 report.md", exact=True
                        ).click()
                    assert "25 C for 2 h" in Path(event.value.path()).read_text(
                        encoding="utf-8"
                    )
                    page.get_by_label("导出格式").click()
                    page.get_by_role(
                        "option", name="离线可视报告（HTML，可打印 PDF）", exact=True
                    ).click()
                    page.get_by_text("导出研究成果与审计包", exact=True).click()
                    page.get_by_role("button", name="生成导出文件", exact=True).click()
                    preview_link = page.get_by_role(
                        "link", name="预览可视报告（可打印 / 保存 PDF）", exact=True
                    )
                    preview_link.wait_for()
                    for width, height in ((1280, 800), (1920, 1080)):
                        page.set_viewport_size({"width": width, "height": height})
                        page.screenshot(path=str(audit / f"results-export-{width}.png"))
                    with page.expect_popup() as popup:
                        preview_link.click()
                    preview = popup.value
                    preview.on("pageerror", lambda exc: errors.append(str(exc)))
                    preview.wait_for_load_state("load")
                    assert (
                        preview.get_by_text("原始值：25 C for 2 h", exact=True).count()
                        == 1
                    )
                    if shutil.which("pdftoppm"):
                        assert preview.locator("img").count() == 1
                    else:
                        assert preview.locator("img").count() == 0
                        assert (
                            page.get_by_text(
                                "可视报告的部分原页未能嵌入", exact=False
                            ).count()
                            > 0
                        )
                        assert (
                            preview.get_by_text(
                                "当前没有嵌入原页，可在溯光研究成果中点击引用核对原文。",
                                exact=True,
                            ).count()
                            == 1
                        )
                    for width, height in ((1280, 800), (1920, 1080), (390, 844)):
                        preview.set_viewport_size({"width": width, "height": height})
                        assert preview.evaluate(
                            "document.documentElement.scrollWidth <= window.innerWidth"
                        )
                        preview.screenshot(
                            path=str(audit / f"visual-report-{width}.png"),
                            full_page=True,
                        )
                    preview.evaluate(
                        "window.print = () => { window.__printed = true; }"
                    )
                    preview.get_by_role(
                        "button", name="打印 / 另存为 PDF", exact=True
                    ).click()
                    preview.wait_for_function("window.__printed === true")
                    assert preview.locator("details:not([open])").count() == 0
                    assert preview.locator("img").evaluate_all(
                        "images => images.every(i => i.complete && i.naturalWidth > 0)"
                    )
                    for name in ("report.html", "native-results.zip"):
                        with page.expect_download() as event:
                            page.get_by_role(
                                "link", name="下载 " + name, exact=True
                            ).click()
                        assert event.value.suggested_filename == name
                        if name.endswith(".zip"):
                            with zipfile.ZipFile(event.value.path()) as archive:
                                assert "native-manifest.json" in archive.namelist()
                        else:
                            assert "原始值：25 C for 2 h" in Path(
                                event.value.path()
                            ).read_text(encoding="utf-8")
                    assert not errors, errors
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
    assert original.read_bytes() == original_bytes


def test_explicit_html_is_offline_and_preserves_native_result(
    native_result, monkeypatch
):
    research, path = native_result
    before = path.read_bytes()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j9xkAAAAASUVORK5CYII="
    )
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page", lambda *a, **k: png
    )
    report = research.export([str(path)], formats=["html"])
    html = (Path(report["directory"]) / "report.html").read_text(encoding="utf-8")
    assert "25 C for 2 h" in html
    assert "data:image/png;base64," in html
    assert report["network_access"] is False
    assert path.read_bytes() == before
    assert not report["warnings"]


def test_source_changed_during_render_discards_images(native_result, monkeypatch):
    research, path = native_result
    before = path.read_bytes()
    calls = []

    def verify():
        calls.append(True)
        if len(calls) > 1:
            raise ProcessingError("source_changed")

    monkeypatch.setattr(
        research.app,
        "check_document",
        lambda *a, **k: SimpleNamespace(pdf="unused", verify=verify),
    )
    monkeypatch.setattr(
        "aletheia_nexus.processing.materials.render_page",
        lambda *a, **k: b"untrusted-image",
    )
    report = research.export([str(path)], formats=["html"])
    html = (Path(report["directory"]) / "report.html").read_text(encoding="utf-8")
    assert report["warnings"]
    assert "25 C for 2 h" in html
    assert "data:image/png;base64," not in html
    assert path.read_bytes() == before


def test_html_without_renderer_keeps_text_and_reports_omitted_images(
    native_result, monkeypatch
):
    research, path = native_result
    before = path.read_bytes()

    def unavailable(*args, **kwargs):
        raise ProcessingError("page_renderer_unavailable")

    monkeypatch.setattr("aletheia_nexus.processing.materials.render_page", unavailable)
    report = research.export([str(path)], formats=["html"])
    html = (Path(report["directory"]) / "report.html").read_text(encoding="utf-8")
    assert report["warnings"]
    assert "25 C for 2 h" in html
    assert "data:image/png;base64," not in html
    assert path.read_bytes() == before
