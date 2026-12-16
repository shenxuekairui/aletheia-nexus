"""200-paper synthetic library performance and scan-count benchmark.

Measures wall-clock time, LibraryService.scan() / Path.rglob() / sha256_file()
call counts, tracemalloc allocations, and process RSS memory across:
  1. LibraryService.scan() (cold vs warm cache) and find_by_pdf_path()
  2. LibraryService.get() (cold instance vs warm cache)
  3. SelectionBasket.summary() (subset and full-library selection)
  4. TranslationPresenter.estimate_batch() (subset and full-library batch)

Usage:
  python benchmarks/verify_200_paper_perf.py --output path/to/report.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sys
import tempfile
import time
import tracemalloc
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aletheia_nexus
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.services import library as library_mod
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.workbench.settings import SettingsStore
from aletheia_nexus.workbench.translation import TranslationService
from aletheia_nexus.workbench.web.drafts import DraftStore
from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
)
from aletheia_nexus.workbench.web.selection import SelectionBasket


def _minimal_pdf_bytes(title: str) -> bytes:
    safe_title = title.replace("(", "[").replace(")", "]").replace("\\", "/")
    stream = f"BT /F1 12 Tf 50 720 Td ({safe_title}) Tj ET".encode("latin-1", "replace")
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
        ),
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        (
            f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
            + stream
            + b"\nendstream endobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer << /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def _process_rss_bytes() -> int | None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        get_proc = ctypes.windll.kernel32.GetCurrentProcess
        get_proc.restype = wintypes.HANDLE
        proc = get_proc()
        fn = getattr(ctypes.windll.kernel32, "K32GetProcessMemoryInfo", None)
        if fn is None:
            fn = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        fn.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        fn.restype = wintypes.BOOL
        if fn(proc, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return None
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return kb * 1024
    except OSError:
        return None
    return None


@contextmanager
def _measure_operation(name: str):
    counts = {"scan_calls": 0, "rglob_calls": 0, "sha256_calls": 0}
    orig_scan = LibraryService.scan
    orig_rglob = Path.rglob
    orig_sha = library_mod.sha256_file

    def counted_scan(self, *args, **kwargs):
        counts["scan_calls"] += 1
        return orig_scan(self, *args, **kwargs)

    def counted_rglob(self, *args, **kwargs):
        counts["rglob_calls"] += 1
        return orig_rglob(self, *args, **kwargs)

    def counted_sha(path, *args, **kwargs):
        counts["sha256_calls"] += 1
        return orig_sha(path, *args, **kwargs)

    LibraryService.scan = counted_scan  # type: ignore[method-assign]
    Path.rglob = counted_rglob  # type: ignore[method-assign]
    library_mod.sha256_file = counted_sha

    rss_before = _process_rss_bytes()
    tracemalloc.start()
    start = time.perf_counter()
    metrics: dict[str, Any] = {"operation": name}
    try:
        yield metrics
    finally:
        elapsed = time.perf_counter() - start
        current_mem, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rss_after = _process_rss_bytes()

        LibraryService.scan = orig_scan  # type: ignore[method-assign]
        Path.rglob = orig_rglob  # type: ignore[method-assign]
        library_mod.sha256_file = orig_sha

        metrics.update(
            {
                "elapsed_ms": round(elapsed * 1000.0, 3),
                "elapsed_s": round(elapsed, 6),
                "scan_calls": counts["scan_calls"],
                "rglob_calls": counts["rglob_calls"],
                "sha256_calls": counts["sha256_calls"],
                "tracemalloc_current_bytes": current_mem,
                "tracemalloc_peak_bytes": peak_mem,
                "rss_before_bytes": rss_before,
                "rss_after_bytes": rss_after,
                "rss_delta_bytes": (
                    rss_after - rss_before
                    if rss_before is not None and rss_after is not None
                    else None
                ),
            }
        )


def _seed_synthetic_library(
    root: Path, count: int
) -> tuple[LibraryService, list[dict[str, Any]]]:
    lib_root = root / "library"
    lib_root.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        folder = lib_root / f"topic_{idx % 5}"
        folder.mkdir(parents=True, exist_ok=True)
        pdf_path = folder / f"paper_{idx:04d}.pdf"
        title = f"Synthetic Catalysis Study {idx:04d} on Copper Electrodes"
        pdf_data = _minimal_pdf_bytes(title)
        pdf_path.write_bytes(pdf_data)
        digest = hashlib.sha256(pdf_data).hexdigest()
        sidecar = acquisition_sidecar_path(pdf_path)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "acquired_at": "2026-12-13T00:00:00+00:00",
                    "status": "VERIFIED",
                    "target": {
                        "doi": f"10.1000/perf.{idx:04d}",
                        "expected_title": title,
                        "title": title,
                        "article_id": f"doi:10.1000/perf.{idx:04d}",
                    },
                    "retrieval": {"sha256": digest, "transport": "synthetic_perf"},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    lib = LibraryService(lib_root)
    initial = lib.scan()
    return lib, initial["items"]


def run_benchmark(paper_count: int = 200) -> dict[str, Any]:
    if paper_count < 10:
        raise ValueError("paper_count must be at least 10")
    tmp_root = Path(tempfile.mkdtemp(prefix="an_200_perf_")).resolve()
    try:
        seed_start = time.perf_counter()
        _, seeded_items = _seed_synthetic_library(tmp_root, paper_count)
        seed_elapsed = time.perf_counter() - seed_start
        lib_root = tmp_root / "library"
        ws_root = tmp_root / "workspace"
        ws_root.mkdir(parents=True, exist_ok=True)

        assert len(seeded_items) == paper_count
        sample_ids = [item["id"] for item in seeded_items]
        target_row = seeded_items[paper_count // 2]
        subset_10 = sample_ids[:10]

        results: dict[str, dict[str, Any]] = {}

        # 1a. LibraryService.scan() cold
        cold_lib = LibraryService(lib_root)
        with _measure_operation("library_list_scan_cold") as m:
            scanned_cold = cold_lib.scan()
        m["items_returned"] = len(scanned_cold["items"])
        results["library_list_scan_cold"] = m

        # 1b. LibraryService.scan() warm cache refresh
        with _measure_operation("library_list_scan_warm_cache") as m:
            scanned_warm = cold_lib.scan()
        m["items_returned"] = len(scanned_warm["items"])
        results["library_list_scan_warm_cache"] = m

        # 1c. LibraryService.find_by_pdf_path() on cold instance
        finder_lib = LibraryService(lib_root)
        with _measure_operation("library_find_by_pdf_path_cold") as m:
            found_row = finder_lib.find_by_pdf_path(target_row["pdf_path"])
        m["found"] = found_row is not None and found_row["id"] == target_row["id"]
        results["library_find_by_pdf_path_cold"] = m

        # 2a. LibraryService.get() on cold instance
        get_lib = LibraryService(lib_root)
        with _measure_operation("library_get_cold") as m:
            got_cold = get_lib.get(target_row["id"])
        m["found"] = got_cold is not None and got_cold["id"] == target_row["id"]
        results["library_get_cold"] = m

        # 2b. LibraryService.get() on warm cache
        with _measure_operation("library_get_warm") as m:
            got_warm = get_lib.get(target_row["id"])
        m["found"] = got_warm is not None and got_warm["id"] == target_row["id"]
        results["library_get_warm"] = m

        # 3a. SelectionBasket.summary() with 10 selected papers (cold cache)
        sel_lib = LibraryService(lib_root)
        sel_lib.set_selection(subset_10)
        sel_ctx = SimpleNamespace(library=sel_lib)
        drafts = DraftStore(ws_root, lib_root)
        basket = SelectionBasket(sel_ctx, drafts)
        sel_lib._invalidate_cache()
        with _measure_operation("selection_basket_summary_10_cold") as m:
            summary_10 = basket.summary()
        m["paper_count"] = summary_10["paper_count"]
        m["source_count"] = summary_10["source_count"]
        results["selection_basket_summary_10_cold"] = m

        # 3b. SelectionBasket.summary() with all 200 papers (cold cache)
        sel_lib.set_selection(sample_ids)
        sel_lib._invalidate_cache()
        with _measure_operation("selection_basket_summary_all_cold") as m:
            summary_all = basket.summary()
        m["paper_count"] = summary_all["paper_count"]
        m["source_count"] = summary_all["source_count"]
        results["selection_basket_summary_all_cold"] = m

        # 4a. TranslationPresenter.estimate_batch() on 10 papers (cold cache)
        trans_lib = LibraryService(lib_root)
        settings = SettingsStore(ws_root)
        trans_svc = TranslationService(trans_lib, ws_root)
        trans_ctx = SimpleNamespace(
            library=trans_lib,
            settings=settings,
            translation=trans_svc,
        )
        presenter = TranslationPresenter(trans_ctx)
        with _measure_operation("translation_estimate_batch_10_cold") as m:
            est_10 = presenter.estimate_batch(subset_10)
        m["eligible_count"] = len(est_10["eligible_ids"])
        m["pending_count"] = len(est_10["estimate"]["pending"])
        results["translation_estimate_batch_10_cold"] = m

        # 4b. TranslationPresenter.estimate_batch() on all 200 papers (cold cache)
        trans_lib._invalidate_cache()
        with _measure_operation("translation_estimate_batch_all_cold") as m:
            est_all = presenter.estimate_batch(sample_ids)
        m["eligible_count"] = len(est_all["eligible_ids"])
        m["pending_count"] = len(est_all["estimate"]["pending"])
        results["translation_estimate_batch_all_cold"] = m

        zero_scan_ops = (
            "library_find_by_pdf_path_cold",
            "library_get_cold",
            "library_get_warm",
            "selection_basket_summary_10_cold",
            "selection_basket_summary_all_cold",
            "translation_estimate_batch_10_cold",
            "translation_estimate_batch_all_cold",
        )
        violations = [
            op
            for op in zero_scan_ops
            if results[op]["scan_calls"] != 0 or results[op]["rglob_calls"] != 0
        ]

        return {
            "schema": "aletheia-nexus/200-paper-perf/v1",
            "synthetic_materials": True,
            "paper_count": paper_count,
            "seed_elapsed_ms": round(seed_elapsed * 1000.0, 3),
            "python_version": platform.python_version(),
            "package_version": aletheia_nexus.__version__,
            "package_file": str(Path(aletheia_nexus.__file__).resolve()),
            "zero_scan_guard_passed": not violations,
            "zero_scan_violations": violations,
            "operations": results,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run 200-paper synthetic Library/Selection/Translation performance benchmark."
    )
    parser.add_argument(
        "--papers",
        type=int,
        default=200,
        help="Number of synthetic papers (default: 200)",
    )
    parser.add_argument(
        "--output", type=Path, default=None, help="Optional JSON output path"
    )
    args = parser.parse_args(argv)
    report = run_benchmark(args.papers)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output is not None:
        out_path = args.output.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["zero_scan_guard_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
