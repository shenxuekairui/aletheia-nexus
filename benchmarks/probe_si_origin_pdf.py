"""Probe bounded normal same-origin browser fetch for a public PDF CDN."""

import base64
import ctypes
import json
from pathlib import Path
from urllib.parse import urlsplit

from benchmark_si_modules import known_attachment
from si_benchmark_runtime import existing_edge, save


def main():
    from aletheia_nexus.acquire.access.browser_engine.viewer import _PDF_FETCH_SCRIPT
    from aletheia_nexus.acquire.access.browser_route import _resource_from_bytes
    from aletheia_nexus.acquire.discovery.models import FullTextCandidate
    from aletheia_nexus.workbench.supplements import validate_downloaded_attachment

    folder = Path(__file__).resolve().parents[1]
    manifest = json.loads(
        (folder / "benchmarks/si_modules_20261202/manifest.r2.json").read_text("utf-8")
    )
    case = next(case for case in manifest["cases"] if case["id"] == "elsevier-02")
    reference = case["reference"]["files"][0]
    attachment = known_attachment(case, reference)
    url = reference["urls"][0]
    parts = urlsplit(url)
    root = Path("F:/AI4S/outputs/SI20_ORIGIN_PDF_PROBE_20261203")
    root.mkdir(exist_ok=False)
    foreground = ctypes.windll.user32.GetForegroundWindow
    before = foreground()
    with existing_edge() as session:
        page = session.new_background_page()
        try:
            page.goto(
                f"{parts.scheme}://{parts.netloc}/",
                wait_until="domcontentloaded",
                timeout=15000,
            )
            result = page.evaluate(
                _PDF_FETCH_SCRIPT,
                {
                    "url": url,
                    "maxBytes": 16 * 1024**2,
                    "timeoutMs": 120000,
                    "cache": "default",
                    "returnBody": True,
                    "diagnostics": True,
                },
            )
            body = result.pop("bodyBase64", None)
            if body:
                resource = _resource_from_bytes(
                    candidate=FullTextCandidate(
                        doi=case["doi"], url=url, provenance=()
                    ),
                    final_url=result["url"],
                    status=result.get("status"),
                    content_type="application/pdf",
                    body=base64.b64decode(body, validate=True),
                    output_dir=root,
                )
                validation = validate_downloaded_attachment(
                    resource, attachment, max_bytes=manifest["limits"]["max_bytes"]
                )
                result.update(
                    validation=validation,
                    path=str(resource.local_path),
                    sha256=resource.sha256,
                )
            result.update(focus_preserved=before == foreground())
            save(root / "result.json", result)
            print(json.dumps(result, ensure_ascii=False))
        finally:
            page.close()


if __name__ == "__main__":
    main()
