"""Real NiceGUI + Chromium smoke tests for recovery scope UI (F1, F2, F3 & lineage)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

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


def _wait_server(proc: subprocess.Popen, base: str, log_path: Path) -> None:
    deadline = time.monotonic() + 35
    with httpx.Client(trust_env=False, timeout=2) as client:
        while True:
            assert proc.poll() is None, log_path.read_text(encoding="utf-8")
            try:
                if client.get(base + "/").status_code == 200:
                    return
            except (httpx.ConnectError, httpx.ConnectTimeout):
                pass
            if time.monotonic() > deadline:
                raise AssertionError(log_path.read_text(encoding="utf-8"))
            time.sleep(0.15)


@pytest.mark.browser_live
@pytest.mark.slow
def test_real_browser_recovery_scope_si_only_banner_execution_and_tasks_displays(
    tmp_path,
):
    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()
    pdf_a = tmp_path / "paper_si.pdf"
    pdf_b = tmp_path / "paper_cancelled.pdf"
    write_pdf(pdf_a, width=590, height=840, title="SI Only UI Paper")
    write_pdf(pdf_b, width=590, height=840, title="Cancelled Partial SI Paper")

    port = _free_port()
    state_json = tmp_path / "ui_seed.json"
    runner = tmp_path / "recovery_ui_server.py"
    runner.write_text(
        f"""
import hashlib
import json
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from nicegui import ui

from aletheia_nexus.acquire.access import batch
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.services.supplement_inventory import (
    candidate_id,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench import supplements
from aletheia_nexus.workbench.settings import atomic_json
from aletheia_nexus.workbench.web import build_ui

ctx = create_context(Path(r"{lib}"), Path(r"{ws}"))
acq_settings = dict(ctx.settings.get("acquisition") or {{}})
acq_settings.update(
    include_si=False,
    public_only=True,
    browser_enabled=False,
    auto_official_api=False,
    bulk_interval=0,
)
ctx.settings.set("acquisition", acq_settings)
ctx.settings.set("workflow", {{"auto_parse": False, "title_translation": {{"enabled": False}}}})

def make_verified_paper(src_pdf: Path, doi: str, title: str, folder: str):
    dest_dir = ctx.library.root / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (doi.rsplit("/", 1)[1] + ".pdf")
    dest.write_bytes(src_pdf.read_bytes())
    sidecar = acquisition_sidecar_path(dest)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps({{
            "schema": "aletheia-nexus/acquisition-record/v1",
            "status": "VERIFIED",
            "target": {{"doi": doi, "expected_title": title}},
            "retrieval": {{"sha256": sha256_file(dest)}},
            "pdf_validation": {{"valid_pdf": True, "page_count": 1}},
            "identity_validation": {{"status": "MATCH", "document_role": "ARTICLE"}},
        }}),
        encoding="utf-8",
    )
    gate = validate_parser_input(dest, requested_doi=doi)
    req = PaperRequest(doi=doi, title=title, folder=folder)
    rec = {{
        "doi": doi,
        "status": "VERIFIED",
        "verified_path": str(dest),
        "sha256": gate.pdf_sha256,
        "sidecar_sha256": gate.sidecar_sha256,
    }}
    return dest, req, rec

pdf_si, req_si, rec_si = make_verified_paper(Path(r"{pdf_a}"), "10.1000/ui-si-only", "SI Only UI Paper", "催化")
req_main_fail = PaperRequest(doi="10.1000/ui-main-fail", title="Main Fail UI Paper", folder="催化")

cp_mixed = ctx.acquisition.state_dir / "checkpoints" / "mixed.checkpoint.json"
cp_mixed.parent.mkdir(parents=True, exist_ok=True)
atomic_json(cp_mixed, {{
    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
    "records": {{
        req_si.batch_key: rec_si,
        req_main_fail.batch_key: {{"status": "EXHAUSTED", "doi": req_main_fail.doi, "attempts": 1}},
    }},
}})

mixed_parent = ctx.jobs.submit(
    "acquisition",
    "混合部分失败父任务",
    [asdict(req_si), asdict(req_main_fail)],
    lambda _task: {{
        "status": "PARTIAL",
        "items": [
            {{"request": asdict(req_si), "status": "VERIFIED", "main_status": "VERIFIED", "si_status": "FAILED", "pdf": str(pdf_si)}},
            {{"request": asdict(req_main_fail), "status": "EXHAUSTED", "main_status": "EXHAUSTED", "si_status": "NOT_ATTEMPTED"}},
        ],
        "checkpoint": str(cp_mixed),
    }},
    parameters={{
        "library": str(ctx.root),
        "requests": [asdict(req_si), asdict(req_main_fail)],
        "options": {{"include_si": True, "bulk_interval": 0}},
        "include_si": True,
        "public_only": True,
        "browser_enabled": False,
        "checkpoint": str(cp_mixed),
    }},
)
while ctx.jobs.get(mixed_parent["id"])["status"] != "PARTIAL":
    time.sleep(0.05)

# Seed a CANCELLED parent job with partial SI inventory in records (result=None)
pdf_can, req_can, rec_can = make_verified_paper(Path(r"{pdf_b}"), "10.1000/ui-cancelled", "Cancelled Partial SI Paper", "材料")
cp_can = ctx.acquisition.state_dir / "checkpoints" / "cancelled.checkpoint.json"
atomic_json(cp_can, {{"schema": "aletheia-nexus/access-batch-checkpoint/v1", "records": {{req_can.batch_key: rec_can}}}})

cand1 = {{"url": "https://www.nature.com/files/ui-s1.csv", "role": "SUPPLEMENT", "label": "SI-01.csv"}}
cand2 = {{"url": "https://www.nature.com/files/ui-s2.pdf", "role": "SUPPLEMENT", "label": "SI-02.pdf"}}
sources = []
record_source(sources, "article", "official_article", {{"status": "DISCOVERED"}}, items=[cand1, cand2])
inv = reconcile_inventory(req_can.doi, sources, [cand1, cand2])
deliveries = []
record_delivery(deliveries, cand1, {{"status": "SAVED", "sha256": "b" * 64, "path": str(pdf_can.parent / "SI" / "SI-01.csv")}})
record_delivery(deliveries, cand2, {{"status": "CANCELLED", "reason": "CANCELLED"}})
partial_inv = reconcile_delivery(inv, deliveries, stop_reason="CANCELLED")

def cancelled_worker(task):
    task.record(
        req_can.key,
        "VERIFIED",
        main_status="VERIFIED",
        si_status="CANCELLED",
        request=asdict(req_can),
        pdf=str(pdf_can),
        supplements={{
            "status": "CANCELLED",
            "items": [{{"status": "SAVED", "role": "SUPPLEMENT", "path": str(pdf_can.parent / "SI" / "SI-01.csv"), "sha256": "b" * 64}}],
            "inventory": partial_inv,
        }},
    )
    ctx.jobs.control(cancelled_parent["id"], "cancel")
    task.checkpoint()
    return {{"status": "COMPLETED"}}

cancelled_parent = ctx.jobs.submit(
    "acquisition",
    "部分 SI 交付后取消父任务",
    [asdict(req_can)],
    cancelled_worker,
    parameters={{
        "library": str(ctx.root),
        "requests": [asdict(req_can)],
        "options": {{"include_si": True, "bulk_interval": 0}},
        "include_si": True,
        "checkpoint": str(cp_can),
    }},
)
while ctx.jobs.get(cancelled_parent["id"])["status"] != "CANCELLED":
    time.sleep(0.05)

# Seed a NEEDS_REVIEW child job with parent-child lineage and recovery_scope=si_only
needs_review_child = ctx.jobs.submit(
    "acquisition",
    "恢复获取（1 篇）",
    [asdict(req_can)],
    lambda _task: {{
        "status": "FAILED",
        "needs_review": True,
        "items": [{{
            "id": req_can.key,
            "request": asdict(req_can),
            "status": "NEEDS_REVIEW",
            "main_status": "NEEDS_REVIEW",
            "si_status": "NOT_ATTEMPTED",
            "needs_review": True,
            "phase": "需要重新核对",
            "reason": "所选正文、来源记录、哈希或保存位置已发生变化，需要重新核对；已停止仅补取 SI，未自动重新下载正文。",
        }}],
    }},
    parameters={{
        "library": str(ctx.root),
        "requests": [asdict(req_can)],
        "include_si": True,
        "recovery_scope": "si_only",
        "source_job_id": cancelled_parent["id"],
        "lineage_root_id": cancelled_parent["id"],
        "checkpoint_source": str(cp_can),
    }},
    resume_of=cancelled_parent["id"],
)
while ctx.jobs.get(needs_review_child["id"])["status"] != "FAILED":
    time.sleep(0.05)

# Stub network leaves offline so real presenter/service/worker run cleanly in-process
batch._acquire_item = lambda *a, **k: (_ for _ in ()).throw(AssertionError("si_only must not enter main fetch"))

def offline_acquire_si(source_pdf, *a, **k):
    si_dir = Path(source_pdf).parent / "SI"
    si_dir.mkdir(parents=True, exist_ok=True)
    saved = si_dir / (Path(source_pdf).stem + "__SI-01.csv")
    body = b"k,v\\n1,2\\n"
    saved.write_bytes(body)
    return {{
        "status": "COMPLETED",
        "items": [{{"status": "SAVED", "role": "SUPPLEMENT", "path": str(saved), "sha256": hashlib.sha256(body).hexdigest()}}],
        "truncated": False,
        "errors": [],
        "inventory": {{"discovery": {{"status": "CHECKED", "issues": []}}}},
    }}

supplements.acquire_supplements = offline_acquire_si

Path(r"{state_json}").write_text(
    json.dumps({{
        "mixed_parent_id": mixed_parent["id"],
        "cancelled_parent_id": cancelled_parent["id"],
        "needs_review_child_id": needs_review_child["id"],
        "workspace": str(ctx.workspace),
    }}),
    encoding="utf-8",
)

build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="recovery-ui-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "recovery_ui.log"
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
            _wait_server(proc, base, log_path)
            import json

            seed = json.loads(state_json.read_text(encoding="utf-8"))
            mixed_id = seed["mixed_parent_id"]
            cancelled_id = seed["cancelled_parent_id"]
            needs_review_id = seed["needs_review_child_id"]

            with sync_playwright() as pw:
                browser = _launch_browser(pw)
                try:
                    bctx = browser.new_context(viewport={"width": 1400, "height": 960})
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

                    # 1. Open /acquire?retry=<mixed_id> where default include_si=False
                    page.goto(f"{base}/acquire?retry={mixed_id}", wait_until="networkidle")
                    dialog = page.get_by_role("dialog")
                    dialog.wait_for(timeout=15000)
                    assert "部分失败重试" in dialog.inner_text()

                    # Switch to "仅选正文失败" -> include_si=False is compatible, NO SI override banner!
                    dialog.get_by_role("button", name="仅选正文失败", exact=True).click()
                    page.wait_for_timeout(300)
                    main_failed_txt = dialog.inner_text()
                    assert "强制启用 SI 获取" not in main_failed_txt

                    # Switch to "仅选缺失 SI" -> warning banner MUST appear
                    dialog.get_by_role("button", name="仅选缺失 SI", exact=True).click()
                    page.wait_for_timeout(300)
                    si_only_txt = dialog.inner_text()
                    assert "同步获取补充材料 (SI)" in si_only_txt and "强制启用 SI 获取" in si_only_txt

                    # Submit si_only recovery
                    dialog.get_by_role("button", name="提交所选恢复任务", exact=True).click()

                    child_receipt = None
                    tasks_dir = Path(seed["workspace"]) / "tasks"
                    for _ in range(100):
                        all_jobs = [json.loads(p.read_text("utf-8")) for p in tasks_dir.glob("*.json")]
                        children = [j for j in all_jobs if j.get("resume_of") == mixed_id]
                        if children and children[0]["status"] in {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}:
                            child_receipt = children[0]
                            break
                        page.wait_for_timeout(100)
                    assert child_receipt is not None
                    assert child_receipt["parameters"]["recovery_scope"] == "si_only"
                    assert child_receipt["parameters"]["include_si"] is True
                    assert child_receipt["status"] == "COMPLETED"
                    assert child_receipt["result"]["items"][0]["si_status"] == "COMPLETED"

                    # Verify /tasks view of that si_only child never shows "SI · 未请求" with "已完成"
                    page.goto(f"{base}/tasks?job={child_receipt['id']}", wait_until="networkidle")
                    page.wait_for_selector("text=恢复范围：仅补取 SI", timeout=15000)
                    child_body = page.locator("body").inner_text()
                    assert "仅补取 SI" in child_body
                    assert "SI · 未请求" not in child_body

                    # 2. Verify /tasks displays partial SI inventory on CANCELLED job and navigates to /acquire?retry=
                    page.goto(f"{base}/tasks?job={cancelled_id}", wait_until="networkidle")
                    page.wait_for_selector("text=SI 来源清单对账", timeout=15000)
                    cancelled_body = page.locator("body").inner_text()
                    assert "10.1000/ui-cancelled" in cancelled_body
                    assert "SI-01.csv" in cancelled_body

                    page.get_by_role("button", name="前往获取页恢复重试 / 补 SI").click()
                    page.wait_for_url(f"**/acquire?retry={cancelled_id}", timeout=15000)
                    retry_dialog = page.get_by_role("dialog")
                    retry_dialog.wait_for(timeout=15000)
                    assert "部分失败重试" in retry_dialog.inner_text()
                    retry_dialog.get_by_role("button", name="取消", exact=True).click()

                    # 3. Verify /tasks displays "需要重新核对", "仅补取 SI", and parent-child lineage
                    page.goto(f"{base}/tasks?job={needs_review_id}", wait_until="networkidle")
                    page.wait_for_selector("text=需要重新核对", timeout=15000)
                    nr_body = page.locator("body").inner_text()
                    assert "需要重新核对" in nr_body
                    assert "仅补取 SI" in nr_body
                    assert "恢复谱系" in nr_body
                    assert f"父任务 #{cancelled_id[:8]}" in nr_body
                    assert f"谱系根任务：#{cancelled_id[:8]}" in nr_body

                    # Open recovery dialog for NEEDS_REVIEW child: must show needs_review guidance, NEVER "仅重试正文失败"
                    page.goto(f"{base}/acquire?retry={needs_review_id}", wait_until="networkidle")
                    nr_dialog = page.get_by_role("dialog")
                    nr_dialog.wait_for(timeout=15000)
                    nr_dlg_txt = nr_dialog.inner_text()
                    assert "存在需重新核对项（已禁止自动重下正文）" in nr_dlg_txt
                    assert "仅重试正文失败" not in nr_dlg_txt
                    assert "强制重新获取正文（忽略缓存）" in nr_dlg_txt
                    nr_dialog.get_by_role("button", name="取消", exact=True).click()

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
def test_real_browser_standalone_si_persistence_incomplete_recovery_zero_redownload(
    tmp_path,
):
    pytest.importorskip("nicegui")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    lib = tmp_path / "lib"
    ws = tmp_path / "ws"
    lib.mkdir()

    port = _free_port()
    state_json = tmp_path / "standalone_ui_seed.json"
    runner = tmp_path / "standalone_recovery_ui_server.py"
    runner.write_text(
        f"""
import hashlib
import json
import time
from pathlib import Path

from nicegui import ui

from aletheia_nexus.acquire.access import batch
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.services.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.services.supplement_inventory import (
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)
from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench.web import build_ui

ctx = create_context(Path(r"{lib}"), Path(r"{ws}"))
custom_profile_root = Path(r"{ws}") / "isolated_si_profiles"
(custom_profile_root / "isolated-si-prof").mkdir(parents=True, exist_ok=True)
# Intentionally configure Tab 1 acquisition with include_si=False to verify standalone dialog uses preview["options"]
acq_settings = dict(ctx.settings.get("acquisition") or {{}})
acq_browser = dict(acq_settings.get("browser") or {{}})
acq_browser["profile_root"] = str(custom_profile_root)
acq_settings.update(
    include_si=False,
    public_only=True,
    browser_enabled=False,
    browser=acq_browser,
    auto_official_api=False,
    bulk_interval=0,
)
ctx.settings.set("acquisition", acq_settings)
ctx.settings.set("workflow", {{"auto_parse": False, "title_translation": {{"enabled": False}}}})

doi_pi = "10.1000/ui-standalone-pi"
doi_hash = hashlib.sha256(doi_pi.encode()).hexdigest()[:16]
doi_dir = ctx.library.root / "SI" / "independent" / doi_hash
doi_dir.mkdir(parents=True, exist_ok=True)
si_file = doi_dir / "ui_si_1.csv"
si_file.write_bytes(b"col1,col2\\n10,20\\n")
fsha = sha256_file(si_file)
url = "https://example.org/ui_si_1.csv"
url_sha = hashlib.sha256(url.encode()).hexdigest()
rec_id = "si_" + hashlib.sha256(f"{{doi_pi}}:SUPPLEMENT:{{url_sha}}:{{fsha}}".encode()).hexdigest()[:24]
rec_path = doi_dir / f"{{rec_id}}.standalone.json"
rec_path.write_text(
    json.dumps({{
        "schema": "aletheia-nexus/standalone-attachment-source/v1",
        "id": rec_id,
        "doi": doi_pi,
        "title": None,
        "association_status": "DOI_ONLY",
        "main_pdf": None,
        "role": "SUPPLEMENT",
        "sha256": fsha,
        "file_name": "ui_si_1.csv",
        "source_url_sha256": url_sha,
        "source_url": url,
    }}),
    encoding="utf-8",
)

cand = {{"role": "SUPPLEMENT", "url": url, "label": "ui_si_1.csv"}}
sources = []
record_source(sources, "article", "official_article", {{"status": "DISCOVERED"}}, items=[cand])
inv = reconcile_inventory(doi_pi, sources, [cand])
delivs = []
record_delivery(delivs, cand, {{"status": "SAVED", "sha256": fsha, "path": str(si_file), "source_record": str(rec_path)}})
prior_inv = reconcile_delivery(inv, delivs)
prior_inv["delivery"]["persisted"] = False
prior_inv["delivery"]["persistence_error"] = {{"status": "SI_INVENTORY_WRITE_FAILED", "error": "PermissionError"}}

pi_job = ctx.jobs.submit(
    "si_acquisition",
    "独立 SI 获取（1 篇）",
    [{{"doi": doi_pi, "title": None}}],
    lambda _t: {{
        "status": "PERSISTENCE_INCOMPLETE",
        "persistence_incomplete": True,
        "main_status": "NOT_REQUESTED",
        "association_status": "DOI_ONLY",
        "items": [{{
            "status": "PERSISTENCE_INCOMPLETE",
            "doi": doi_pi,
            "items": [{{"status": "SAVED", "role": "SUPPLEMENT", "path": str(si_file), "sha256": fsha, "source_record": str(rec_path)}}],
            "inventory": prior_inv,
            "inventory_persisted": False,
            "inventory_path": None,
            "main_status": "NOT_REQUESTED",
            "association_status": "DOI_ONLY",
        }}],
    }},
    parameters={{
        "library": str(ctx.library.root),
        "requests": [{{"doi": doi_pi, "title": None}}],
        "max_files": 15,
        "max_bytes": 50 * 1024 * 1024,
        "include_peer_review": False,
    }},
)
while ctx.jobs.get(pi_job["id"])["status"] not in {{"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}}:
    time.sleep(0.05)

# Seed a NEEDS_REVIEW standalone SI job (corrupted receipt on separate DOI)
doi_nr = "10.1000/ui-standalone-nr"
nr_hash = hashlib.sha256(doi_nr.encode()).hexdigest()[:16]
nr_dir = ctx.library.root / "SI" / "independent" / nr_hash
nr_dir.mkdir(parents=True, exist_ok=True)
(nr_dir / "si_000000000000000000000000.standalone.json").write_text("{{bad-json", encoding="utf-8")
nr_job = ctx.jobs.submit(
    "si_acquisition",
    "独立 SI 核对测试",
    [{{"doi": doi_nr, "title": None}}],
    lambda _t: {{
        "status": "NEEDS_REVIEW",
        "needs_review": True,
        "main_status": "NOT_REQUESTED",
        "association_status": "DOI_ONLY",
        "items": [{{
            "status": "NEEDS_REVIEW",
            "doi": doi_nr,
            "items": [],
            "reason": "独立 SI 单件来源回执损坏，请人工核对。",
            "main_status": "NOT_REQUESTED",
            "association_status": "DOI_ONLY",
        }}],
    }},
    parameters={{"library": str(ctx.library.root), "requests": [{{"doi": doi_nr, "title": None}}]}},
)
while ctx.jobs.get(nr_job["id"])["status"] not in {{"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}}:
    time.sleep(0.05)

# Block both main acquisition AND standalone network fetch to prove zero duplicate downloads
batch._acquire_item = lambda *a, **k: (_ for _ in ()).throw(AssertionError("standalone SI must not fetch main"))
StandaloneSupplementService.acquire = lambda *a, **k: (_ for _ in ()).throw(AssertionError("local inventory repair must not download"))

Path(r"{state_json}").write_text(
    json.dumps({{
        "pi_job_id": pi_job["id"],
        "nr_job_id": nr_job["id"],
        "doi_pi": doi_pi,
        "doi_hash": doi_hash,
        "lib_root": str(ctx.library.root),
        "workspace": str(ctx.workspace),
    }}),
    encoding="utf-8",
)

build_ui(ctx)
ui.run(host="127.0.0.1", port={port}, reload=False, show=False, storage_secret="standalone-ui-secret")
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    log_path = tmp_path / "standalone_recovery_ui.log"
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
            _wait_server(proc, base, log_path)
            import json

            seed = json.loads(state_json.read_text(encoding="utf-8"))
            pi_id = seed["pi_job_id"]
            nr_id = seed["nr_job_id"]

            with sync_playwright() as pw:
                browser = _launch_browser(pw)
                try:
                    bctx = browser.new_context(viewport={"width": 1400, "height": 960})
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

                    # 1. /tasks shows PERSISTENCE_INCOMPLETE and navigates to /acquire?retry=
                    page.goto(f"{base}/tasks?job={pi_id}", wait_until="networkidle")
                    page.wait_for_selector("text=前往获取页恢复重试 / 补 SI", timeout=15000)
                    pi_body = page.locator("body").inner_text()
                    assert "持久化未完成" in pi_body
                    assert "正文依据在排队或执行前发生变化" not in pi_body

                    page.get_by_role("button", name="前往获取页恢复重试 / 补 SI").click()
                    page.wait_for_url(f"**/acquire?retry={pi_id}", timeout=15000)

                    dialog = page.get_by_role("dialog")
                    dialog.wait_for(timeout=15000)
                    dlg_txt = dialog.inner_text()
                    assert "独立 SI 恢复与清单重建预览" in dlg_txt
                    assert "DOI_ONLY" in dlg_txt
                    assert "NOT_REQUESTED" in dlg_txt
                    assert "磁盘已保存" in dlg_txt
                    assert "清单重建：是" in dlg_txt
                    assert "仅重建本地 SI 清单" in dlg_txt
                    assert "强制重新获取正文" not in dlg_txt
                    assert "仅选正文失败" not in dlg_txt

                    dialog.get_by_role("button", name="提交所选恢复任务", exact=True).click()

                    child_receipt = None
                    tasks_dir = Path(seed["workspace"]) / "tasks"
                    for _ in range(100):
                        all_jobs = [json.loads(p.read_text("utf-8")) for p in tasks_dir.glob("*.json")]
                        children = [j for j in all_jobs if j.get("resume_of") == pi_id]
                        if children and children[0]["status"] in {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}:
                            child_receipt = children[0]
                            break
                        page.wait_for_timeout(100)
                    assert child_receipt is not None
                    assert child_receipt["kind"] == "si_acquisition"
                    assert child_receipt["status"] == "COMPLETED"
                    assert child_receipt["parameters"]["recovery_scope"] == "inventory_repair"
                    assert child_receipt["result"]["main_status"] == "NOT_REQUESTED"
                    assert child_receipt["result"]["association_status"] == "DOI_ONLY"
                    assert child_receipt["result"]["inventory_rebuilt"] is True
                    assert child_receipt["result"]["reused_count"] == 1
                    assert child_receipt["result"]["saved_count"] == 0
                    assert child_receipt["result"]["needs_network"] is False
                    rebuilt_inv = (
                        Path(seed["lib_root"])
                        / "SI"
                        / "independent"
                        / seed["doi_hash"]
                        / "json"
                        / f"{seed['doi_hash']}.si-inventory.json"
                    )
                    assert rebuilt_inv.is_file()

                    # 2. Verify /tasks on child shows rebuilt inventory and lineage
                    page.goto(f"{base}/tasks?job={child_receipt['id']}", wait_until="networkidle")
                    page.wait_for_selector("text=恢复范围：仅重建本地 SI 清单", timeout=15000)
                    child_body = page.locator("body").inner_text()
                    assert "已重建本地 SI 清单" in child_body
                    assert "已复用 1 份" in child_body
                    assert "SI 来源清单对账" in child_body

                    # 3. Verify standalone NEEDS_REVIEW never shows main-paper wording or forced main refetch
                    page.goto(f"{base}/tasks?job={nr_id}", wait_until="networkidle")
                    page.wait_for_selector("text=独立 SI 附件来源回执", timeout=15000)
                    nr_body = page.locator("body").inner_text()
                    assert "正文依据在排队或执行前发生变化" not in nr_body

                    page.goto(f"{base}/acquire?retry={nr_id}", wait_until="networkidle")
                    nr_dialog = page.get_by_role("dialog")
                    nr_dialog.wait_for(timeout=15000)
                    nr_dlg_txt = nr_dialog.inner_text()
                    assert "独立 SI 恢复与清单重建预览" in nr_dlg_txt
                    assert "强制重新获取正文" not in nr_dlg_txt
                    nr_dialog.get_by_text("独立 SI 恢复参数（沿用原任务配置）").click()
                    nr_dialog.get_by_label("浏览器会话").click()
                    page.wait_for_selector("text=isolated-si-prof", timeout=10000)
                    page.keyboard.press("Escape")
                    nr_dialog.get_by_role("button", name="取消", exact=True).click()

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
