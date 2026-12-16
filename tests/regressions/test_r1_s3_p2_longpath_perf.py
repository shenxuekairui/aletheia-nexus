"""Round-1 S3-2 regression tests: historical P2s, Windows long-path precheck, perf scan guard, & syntax hygiene."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from an_testkit.library import make_attachment, make_verified_paper
from an_testkit.pdf import write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.processing import native_table as nt_mod
from aletheia_nexus.processing.native_table import (
    read_native_delimited,
    read_native_xlsx,
)
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.research_app import (
    ResearchApplication,
    _snapshot_paths,
    workspace_path_precheck,
)
from aletheia_nexus.services import standalone_supplements as ss_mod
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.workbench import defaults as defaults_mod
from aletheia_nexus.workbench.acquisition_workflow import acquisition_worker
from aletheia_nexus.workbench.defaults import validate_custom_browser_executable
from aletheia_nexus.workbench.settings import SettingsStore
from aletheia_nexus.workbench.translation import TranslationService
from aletheia_nexus.workbench.web.components import ag_table
from aletheia_nexus.workbench.web.drafts import DraftStore
from aletheia_nexus.workbench.web.presenters import acquire_presenter as ap_mod
from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
    AcquirePresenter,
    cleanup_staged_uploads,
)
from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
)
from aletheia_nexus.workbench.web.selection import SelectionBasket

ROOT = Path(__file__).resolve().parents[2]


def _minimal_xlsx_bytes() -> bytes:
    import io
    from zipfile import ZIP_DEFLATED, ZipFile

    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="book" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="s1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="s1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>Sample</t></is></c></row>'
            "</sheetData></worksheet>"
        ),
    }
    buf = io.BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v.encode("utf-8"))
    return buf.getvalue()


# ---------------- P2-M1-01: Ancestor reparse checks in read_native_table / native_table ----------------


def test_p2_m1_01_read_native_table_and_native_readers_reject_ancestor_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = tmp_path / "roots"
    ws = tmp_path / "ws"
    linked_dir = ws / "linked_sub"
    linked_dir.mkdir(parents=True)
    roots.mkdir()

    csv_file = linked_dir / "data.csv"
    csv_file.write_text("A,B\n1,2\n", encoding="utf-8")
    xlsx_file = linked_dir / "data.xlsx"
    xlsx_file.write_bytes(_minimal_xlsx_bytes())

    app = ResearchApplication([roots], ws)
    try:
        # Sanity: works cleanly when no ancestor is a reparse point
        assert app.read_native_table(str(csv_file))["ok"] is True
        assert app.read_native_table(str(xlsx_file))["ok"] is True

        # Simulated reparse ancestor inside workspace (catches both direct & '..' traversal)
        import aletheia_nexus.research_app as ra_mod

        monkeypatch.setattr(
            ra_mod,
            "is_reparse_point",
            lambda p: (
                Path(p).resolve() == linked_dir.resolve()
                or os.path.abspath(p).casefold()
                == os.path.abspath(linked_dir).casefold()
            ),
        )
        with pytest.raises(ProcessingError, match="path_outside_allowed_directories"):
            app.read_native_table(str(csv_file))
        with pytest.raises(ProcessingError, match="path_outside_allowed_directories"):
            app.read_native_table(str(linked_dir / ".." / "linked_sub" / "data.xlsx"))

        monkeypatch.setattr(
            nt_mod,
            "is_reparse_point",
            lambda p: (
                os.path.abspath(p).casefold() == os.path.abspath(linked_dir).casefold()
            ),
        )
        with pytest.raises(ValueError, match="reparse point|symbolic link"):
            read_native_xlsx(xlsx_file)
        with pytest.raises(ValueError, match="reparse point|symbolic link"):
            read_native_delimited(csv_file)
    finally:
        app.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_p2_m1_01_windows_real_junction_ancestor_rejected(tmp_path: Path) -> None:
    roots = tmp_path / "roots"
    ws = tmp_path / "ws"
    target_dir = ws / "real_tables"
    target_dir.mkdir(parents=True)
    roots.mkdir()
    csv_file = target_dir / "table.csv"
    csv_file.write_text("col\nval\n", encoding="utf-8")

    # External junction pointing into workspace must be rejected before .resolve()
    ext_junction = tmp_path / "ext_junction"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(ext_junction), str(target_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"Windows mklink /J unavailable: {proc.stderr or proc.stdout}")

    app = ResearchApplication([roots], ws)
    try:
        via_junction = ext_junction / "table.csv"
        with pytest.raises(ProcessingError, match="path_outside_allowed_directories"):
            app.read_native_table(str(via_junction))
        with pytest.raises(ValueError, match="reparse point|symbolic link"):
            read_native_delimited(via_junction)
    finally:
        app.close()
        if ext_junction.exists():
            ext_junction.rmdir()


# ---------------- P2-M1-02: acquisition_workflow new_pdf=None finder reuse ----------------


def test_p2_m1_02_acquisition_worker_reuses_finder_when_new_pdf_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = LibraryService(tmp_path / "lib")
    paper = make_verified_paper(
        lib,
        doi="10.1000/p2-m1-02",
        title="Already Named Paper",
        filename="Already Named Paper.pdf",
    )

    scan_calls = 0
    orig_scan = LibraryService.scan

    def spy_scan(self, *args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan(self, *args, **kwargs)

    monkeypatch.setattr(LibraryService, "scan", spy_scan)

    finder_calls: list[str] = []
    orig_finder = lib.find_by_pdf_path

    def spy_finder(pdf_path):
        finder_calls.append(str(pdf_path))
        return orig_finder(pdf_path)

    monkeypatch.setattr(lib, "find_by_pdf_path", spy_finder)
    # Force execute_rename to return a SKIPPED / empty READY item so new_pdf is None
    monkeypatch.setattr(
        lib,
        "preview_rename",
        lambda *_a, **_kw: {"items": [], "skipped": [{"id": paper["id"]}]},
    )
    monkeypatch.setattr(
        lib,
        "execute_rename",
        lambda preview: {"status": "COMPLETED", "preview": preview, "moves": []},
    )
    lib._invalidate_cache()
    scan_calls = 0

    class FakeAcq:
        def run(self, requests, options, *, on_item=None, **_kw):
            row = on_item(
                {
                    "id": paper["id"],
                    "status": "VERIFIED",
                    "pdf_path": paper["pdf_path"],
                    "request": requests[0],
                }
            )
            return {"status": "COMPLETED", "items": [row]}

    ctx = SimpleNamespace(
        library=lib,
        acquisition=FakeAcq(),
        translation=SimpleNamespace(),
        research=SimpleNamespace(),
    )
    worker = acquisition_worker(
        ctx,
        [{"doi": "10.1000/p2-m1-02"}],
        {"public_only": True, "browser_enabled": False, "include_si": False},
        {
            "template": "{title_original}",
            "auto_parse": False,
            "title_translation": {"enabled": False},
        },
    )
    report = worker(
        SimpleNamespace(
            checkpoint=lambda **_: None,
            progress=lambda *a, **k: None,
            record=lambda *a, **k: None,
            should_skip=lambda *_: False,
        )
    )
    assert report["status"] == "PARTIAL"
    assert scan_calls == 0
    assert (
        len(finder_calls) == 2
    )  # initial lookup + post-rename reuse when new_pdf=None


# ---------------- P2-M2-01: cleanup_staged_uploads lexical is_relative_to before is_reparse_point ----------------


def test_p2_m2_01_cleanup_staged_uploads_checks_lexical_before_reparse_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    staged_dir = ws / "uploads" / "job123"
    staged_dir.mkdir(parents=True)
    staged_file = staged_dir / "paper.pdf"
    staged_file.write_bytes(b"%PDF-1.4\n")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.pdf"
    outside_file.write_bytes(b"keep-me")

    probed_paths: list[str] = []
    orig_reparse = ap_mod.is_reparse_point

    def spy_reparse(path: Path) -> bool:
        probed_paths.append(os.path.abspath(path))
        return orig_reparse(path)

    monkeypatch.setattr(ap_mod, "is_reparse_point", spy_reparse)

    traversal_path = ws / "uploads" / "job123" / ".." / ".." / "outside" / "secret.pdf"
    removed = cleanup_staged_uploads(
        ws,
        [outside_file, traversal_path, staged_file],
    )
    assert removed == 1
    assert not staged_file.exists()
    assert not staged_dir.exists()
    assert outside_file.exists()

    outside_abs = os.path.abspath(outside_file).casefold()
    outside_dir_abs = os.path.abspath(outside_dir).casefold()
    assert not any(p.casefold() in {outside_abs, outside_dir_abs} for p in probed_paths)


# ---------------- P2-M3-02: validate_custom_browser_executable abspath + ancestors ----------------


def test_p2_m3_02_validate_custom_browser_executable_normalizes_relative_and_checks_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "browsers" / "bin"
    bin_dir.mkdir(parents=True)
    from an_testkit.browser_fakes import browser_path_fixture

    exe = browser_path_fixture(bin_dir, monkeypatch)

    monkeypatch.chdir(tmp_path)
    normalized = validate_custom_browser_executable(f"browsers/bin/{exe.name}")
    assert normalized is not None
    assert Path(normalized).is_absolute()
    assert Path(normalized) == Path(os.path.abspath(exe))

    # Survives CWD changes after saving
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    assert Path(normalized).is_file()

    # Rejects reparse point in ancestor
    monkeypatch.setattr(
        defaults_mod,
        "is_reparse_point",
        lambda p: (
            os.path.abspath(p).casefold()
            == os.path.abspath(tmp_path / "browsers").casefold()
        ),
    )
    with pytest.raises(ValueError, match="符号链接|目录联接"):
        validate_custom_browser_executable(exe)


# ---------------- P2-M3-03 & S1-P2: submit_standalone_si profile_root + _confirm_and_submit finally ----------------


@pytest.mark.slow
def test_p2_m3_03_and_s1_p2_standalone_si_forwards_profile_root_and_acquire_ui_resets_consent_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with workbench_app_context(tmp_path / "ctx1") as app_ctx:
        ctx = app_ctx.raw_context
        presenter = AcquirePresenter(app_ctx.lease)

        with pytest.raises(ValueError, match="浏览器会话名称"):
            presenter.submit_standalone_si("10.1000/ws", browser_session="   ")

        profile_root = tmp_path / "custom_profiles"
        (profile_root / "inst-prof").mkdir(parents=True)
        ctx.settings.set(
            "acquisition",
            {
                "public_only": False,
                "browser_enabled": True,
                "browser": {
                    "profile_root": str(profile_root),
                    "profile_name": "inst-prof",
                },
            },
        )
        seen_opts: list[dict[str, Any]] = []

        def fake_acquire_many(self, requests, *, context=None, **options):
            seen_opts.append(options)
            return {
                "status": "COMPLETED",
                "items": [],
                "browser_used": True,
                "browser_profile": options["browser_config"].profile_name,
            }

        monkeypatch.setattr(
            ss_mod.StandaloneSupplementService, "acquire_many", fake_acquire_many
        )
        job = presenter.submit_standalone_si(
            "10.1000/si-profile-root",
            browser_session="inst-prof",
            public_only=False,
            browser_enabled=True,
        )
        done = wait_job(ctx.jobs, job["id"])
        assert done["status"] == "COMPLETED"
        cfg = seen_opts[0].get("browser_config")
        assert isinstance(cfg, BrowserAccessConfig)
        assert cfg.profile_name == "inst-prof"
        assert str(cfg.profile_root) == str(profile_root)
        assert "browser_profile" not in seen_opts[0]
        assert "browser_session" not in seen_opts[0]

    # S1-P2: failed submit in /acquire UI still resets trans_consent_cb via try/finally
    pytest.importorskip("nicegui")
    from nicegui import core, ui
    from nicegui.events import ClickEventArguments

    from aletheia_nexus.workbench.web.pages.acquire import render_acquire_page

    root_layout = ui.context.client.layout

    async def ui_scenario() -> None:
        core.loop = asyncio.get_running_loop()
        containers: list[Any] = []
        try:
            with root_layout, workbench_app_context(tmp_path / "ctx2") as app_ctx:
                with ui.column() as c:
                    containers.append(c)
                    render_acquire_page(app_ctx)
                    elems = list(c.descendants())

                doi_box = next(
                    el
                    for el in elems
                    if isinstance(el, ui.textarea)
                    and "每行输入 DOI" in str(el._props.get("placeholder", ""))
                )
                enable_cb = next(
                    d
                    for el in elems
                    if isinstance(el, ui.element)
                    and "an-option-row" in " ".join(el._classes or [])
                    and any(
                        "自动补充中文译名" in (getattr(lbl, "text", "") or "")
                        for lbl in el.descendants()
                        if isinstance(lbl, ui.label)
                    )
                    for d in el.descendants()
                    if isinstance(d, ui.checkbox)
                )
                consent_cb = next(
                    el
                    for el in elems
                    if isinstance(el, ui.checkbox)
                    and "明确授权自动翻译产生外部模型费用" in (el.text or "")
                )
                submit_btn = next(
                    el
                    for el in elems
                    if isinstance(el, ui.button) and "启动获取任务" in (el.text or "")
                )

                doi_box.set_value("10.1000/fail-after-grant")
                enable_cb.set_value(True)
                await asyncio.sleep(0.05)
                consent_cb.set_value(True)
                await asyncio.sleep(0.05)
                assert consent_cb.value is True

                # Force jobs.submit to fail AFTER consume_consent_grant runs
                def boom(*_a, **_kw):
                    raise RuntimeError("simulated queue failure")

                monkeypatch.setattr(app_ctx.lease.jobs, "submit", boom)
                with submit_btn:
                    for listener in list(submit_btn._event_listeners.values()):
                        if listener.type == "click":
                            res = listener.handler(
                                ClickEventArguments(
                                    sender=submit_btn, client=submit_btn.client
                                )
                            )
                            if asyncio.iscoroutine(res):
                                await res
                await asyncio.sleep(0.05)
                assert consent_cb.value is False
        finally:
            for c in containers:
                try:
                    c.delete()
                except Exception:
                    pass
            core.loop = None

    asyncio.run(ui_scenario())


# ---------------- P2-M5-01: Benchmark READMEs & Bilingual V08_ENTRYPOINTS Parity ----------------


def test_p2_m5_01_benchmark_readmes_and_v08_entrypoints_historical_parity() -> None:
    for rel in (
        "benchmarks/README.md",
        "benchmarks/v07_fixtures/README.md",
        "benchmarks/v07_public_oa/README.md",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "scripts/" not in text, f"Stale scripts/ path remained in {rel}"
    assert "benchmarks/verify_frozen_benchmark.py" in (
        ROOT / "benchmarks/README.md"
    ).read_text(encoding="utf-8")
    assert "benchmarks/evaluate_v07_parser.py" in (
        ROOT / "benchmarks/v07_fixtures/README.md"
    ).read_text(encoding="utf-8")
    assert "benchmarks/qualify_v07_public_oa.py" in (
        ROOT / "benchmarks/v07_public_oa/README.md"
    ).read_text(encoding="utf-8")

    zh_doc = (ROOT / "docs/V08_ENTRYPOINTS.md").read_text(encoding="utf-8")
    en_doc = (ROOT / "docs/V08_ENTRYPOINTS.en.md").read_text(encoding="utf-8")
    assert "历史文档说明" in zh_doc and "8e3e82b" in zh_doc and "2763" in zh_doc
    assert "Historical Note" in en_doc and "8e3e82b" in en_doc and "2763" in en_doc


# ---------------- Windows Long-Path Precheck & Error Messaging ----------------


def test_windows_long_path_precheck_headroom_and_early_materials_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_ws = Path("C:/") / ("x" * 170) / "ws"
    budget = workspace_path_precheck(long_ws, windows=True)
    assert budget["ok"] is False
    assert budget["approaching"] is True
    assert budget["available_headroom_chars"] == 0
    assert budget["recommended_short_path"] == "C:\\an-ws"
    assert "工作区路径过长" in budget["message_zh"]
    assert "Workspace path too long" in budget["message_en"]

    with pytest.raises(ProcessingError) as exc_info:
        _snapshot_paths(long_ws, "a" * 64, "b" * 64, windows=True)
    err = exc_info.value
    assert err.code == "workspace_path_too_long"
    assert err.diagnostics is not None
    assert err.diagnostics["recommended_short_path"] == "C:\\an-ws"
    assert "工作区路径过长" in str(err)
    assert "Workspace path too long" in str(err)

    if os.name == "nt":
        # Create an actual deep-but-valid Windows workspace (>145 chars, <240 chars)
        # and verify prepare_documents fails cleanly BEFORE creating materials/
        roots = tmp_path / "roots"
        roots.mkdir()
        pdf = roots / "sample.pdf"
        write_pdf(pdf)

        pad_len = max(20, 155 - len(str(tmp_path)))
        ws_155 = tmp_path / ("d" * pad_len) / "ws"
        ws_155.mkdir(parents=True, exist_ok=True)
        assert 146 <= len(str(ws_155)) < 240

        app = ResearchApplication([roots], ws_155)
        try:
            with pytest.raises(ProcessingError) as prep_exc:
                app.prepare_documents([str(pdf)])
            assert prep_exc.value.code == "workspace_path_too_long"
            assert not (ws_155 / "materials").exists()
            assert not (ws_155 / "m").exists()
        finally:
            app.close()

        # >= 240 char workspace fails cleanly at ResearchApplication initialization
        pad_240 = max(100, 242 - len(str(tmp_path)))
        ws_245 = tmp_path / ("y" * 120) / ("z" * max(10, pad_240 - 120))
        with pytest.raises(ProcessingError) as init_exc:
            ResearchApplication([roots], ws_245)
        assert init_exc.value.code == "workspace_path_too_long"


# ---------------- Escape Warning Hygiene ----------------


@pytest.mark.slow
def test_ag_table_and_source_compile_zero_syntax_warnings(tmp_path: Path) -> None:
    ag_path = Path(ag_table.__file__)
    source = ag_path.read_text(encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        compile(source, str(ag_path), "exec")
    rendered_js = ag_table.status_pill_cell_renderer()
    assert r"/^(正文|SI|解析)\s*·\s*/" in rendered_js

    proc = subprocess.run(
        [
            sys.executable,
            # Keep forced recompilation away from the running workbench's cache.
            "-X",
            f"pycache_prefix={tmp_path}",
            "-W",
            "error::SyntaxWarning",
            "-m",
            "compileall",
            "-f",
            "-q",
            str(ROOT / "src"),
            str(ROOT / "benchmarks"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------- Performance Scan-Count Guard ----------------


def test_library_get_selection_summary_and_translation_estimate_zero_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_root = tmp_path / "lib"
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    lib = LibraryService(lib_root)
    papers = [
        make_verified_paper(
            lib,
            doi=f"10.1000/perf-guard-{idx}",
            title=f"Performance Guard Paper {idx}",
            folder=f"grp_{idx % 2}",
        )
        for idx in range(6)
    ]
    make_attachment(papers[0], suffix=".csv", library=lib)
    lib.set_selection([papers[0]["id"], papers[3]["id"]])

    # Fresh cold instance so caches are empty
    cold_lib = LibraryService(lib_root)
    scan_calls = 0
    rglob_calls = 0
    orig_scan = LibraryService.scan
    orig_rglob = Path.rglob

    def spy_scan(self, *args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan(self, *args, **kwargs)

    def spy_rglob(self, *args, **kwargs):
        nonlocal rglob_calls
        rglob_calls += 1
        return orig_rglob(self, *args, **kwargs)

    monkeypatch.setattr(LibraryService, "scan", spy_scan)
    monkeypatch.setattr(Path, "rglob", spy_rglob)

    got = cold_lib.get(papers[0]["id"])
    assert got is not None and got["id"] == papers[0]["id"]
    assert len(got["attachments"]) == 1
    assert scan_calls == 0 and rglob_calls == 0

    cold_lib._invalidate_cache()
    found = cold_lib.find_by_pdf_path(papers[2]["pdf_path"])
    assert found is not None and found["id"] == papers[2]["id"]
    assert scan_calls == 0 and rglob_calls == 0

    cold_lib._invalidate_cache()
    drafts = DraftStore(ws_root, lib_root)
    drafts.save("selection_basket", {"ids": [papers[0]["id"], papers[3]["id"]]})
    # Construct basket with selection already reconciled, then invalidate cache and call summary()
    basket = SelectionBasket(SimpleNamespace(library=cold_lib), drafts)
    cold_lib._invalidate_cache()
    scan_calls = 0
    rglob_calls = 0
    summary = basket.summary()
    assert summary["paper_count"] == 2
    assert summary["source_count"] == 2
    assert scan_calls == 0 and rglob_calls == 0

    cold_lib._invalidate_cache()
    settings = SettingsStore(ws_root)
    trans_svc = TranslationService(cold_lib, ws_root)
    presenter = TranslationPresenter(
        SimpleNamespace(library=cold_lib, settings=settings, translation=trans_svc)
    )
    est = presenter.estimate_batch([papers[1]["id"], papers[4]["id"]])
    assert len(est["eligible_ids"]) == 2
    assert scan_calls == 0 and rglob_calls == 0
