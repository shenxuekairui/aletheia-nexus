"""Test owned-page rendering emulation without changing OS focus or authentication."""

import ctypes
import json
from dataclasses import replace
from pathlib import Path

from benchmark_si_modules import download_reference
from si_benchmark_runtime import BenchmarkContext, existing_edge, save


def main():
    folder = Path(__file__).resolve().parents[1]
    manifest = json.loads(
        (folder / "benchmarks/si_modules_20261202/manifest.r2.json").read_text("utf-8")
    )
    case = next(case for case in manifest["cases"] if case["id"] == "elsevier-02")
    root = Path("F:/AI4S/outputs/SI20_BACKGROUND_PDF_PROBE_20261203")
    root.mkdir(exist_ok=False)
    context = BenchmarkContext(root)
    context.case, context.stage = case["id"], "background_pdf_probe"
    foreground = ctypes.windll.user32.GetForegroundWindow
    before = foreground()
    controls = []
    with existing_edge() as session:
        session.config = replace(session.config, interactive=False)
        original = session.new_background_page

        def rendered_background_page():
            page = original()
            control = session._context.new_cdp_session(page)
            control.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            controls.append(control)
            return page

        session.new_background_page = rendered_background_page
        try:
            result = download_reference(
                case,
                case["reference"]["files"][0],
                root / "file",
                session,
                context,
                manifest["limits"],
                1,
            )
            result.update(
                foreground_before=before,
                foreground_after=foreground(),
                focus_preserved=before == foreground(),
            )
            save(root / "result.json", result)
            print(
                json.dumps(
                    {
                        key: result.get(key)
                        for key in ("status", "bytes", "sha256", "focus_preserved")
                    },
                    ensure_ascii=False,
                )
            )
        finally:
            for control in controls:
                try:
                    control.detach()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
