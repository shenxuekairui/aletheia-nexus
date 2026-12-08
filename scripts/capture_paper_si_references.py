"""Complete independent official SI references in one background AN Edge tab."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from capture_si_benchmark_references import inspect, save_reference
from freeze_si_modules_benchmark import ReferenceLinks, file_reference
from si_benchmark_runtime import BenchmarkContext, existing_edge


def binary_directory(page, case, context):
    """Observe an explicit DOI-bound MDPI package filename; cancel its body."""
    from aletheia_nexus.acquire.access.browser_engine.downloads import (
        CdpDownloadCapture,
    )

    parsed = ReferenceLinks()
    parsed.feed(page.content())
    if parsed.dois != {case["doi"]}:
        return [], {}
    expected = "https://www.mdpi.com/article/" + case["doi"] + "/s1"
    links = page.evaluate(
        "() => Array.from(document.querySelectorAll('a[href]')).map(e=>e.href)"
    )
    if expected not in links:
        return [], {}
    capture = CdpDownloadCapture(page.context, context.root / case["id"])
    downloads = []

    def observed(download):
        downloads.append(download)
        download.cancel()

    page.on("download", observed)
    try:
        try:
            page.goto(expected, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            if "Download is starting" not in str(exc):
                raise
        page.wait_for_timeout(1000)
        if not downloads:
            return [], {"directory": expected, "status": "NO_BINARY_FILENAME"}
        download = downloads[0]
        item = file_reference(expected, download.suggested_filename)
        item["extension"] = Path(download.suggested_filename).suffix.lower()
        return [item], {
            "directory": expected,
            "filename": download.suggested_filename,
            "reference_body_cancelled": True,
            "parent_doi": case["doi"],
        }
    finally:
        page.remove_listener("download", observed)
        capture.close(remove_files=False)


def main():
    from aletheia_nexus.acquire.access.browser_route import _resolve_page_challenge
    from aletheia_nexus.workbench.supplement_interaction import SIInteraction

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=args.resume)
    working = args.output / "working-manifest.json"
    manifest = json.loads(
        (working if args.resume and working.exists() else args.input).read_text("utf-8")
    )
    context = BenchmarkContext(args.output)
    with existing_edge() as session:
        session._ensure_started()
        page = session.new_background_page()
        try:
            for case in manifest["cases"]:
                if case["reference"]["status"] == "KNOWN_POSITIVE":
                    continue
                context.case, context.stage = case["id"], "independent_reference"
                context.checkpoint()
                context.state("RUNNING", doi=case["doi"])
                interaction = SIInteraction(context, case["doi"], 0)
                try:
                    page.goto(
                        case["article_url"],
                        wait_until="domcontentloaded",
                        timeout=45000,
                    )
                    page.wait_for_timeout(1500)
                    files, evidence = inspect(page, case)
                    if not files:
                        config = interaction.config(
                            session.config, session, "reference_listing"
                        )
                        _resolve_page_challenge(
                            page, config=config, return_host=urlsplit(page.url).hostname
                        )
                        page.wait_for_timeout(1500)
                        files, evidence = inspect(page, case)
                    if not files and case["publisher"] == "MDPI":
                        files, binary = binary_directory(page, case, context)
                        evidence.update(binary)
                    if files:
                        case["reference"].update(
                            status="KNOWN_POSITIVE",
                            scope="OBSERVED_OFFICIAL_RENDERED_LISTING",
                            files=files,
                            errors=[],
                        )
                        case["reference"]["evidence"].append(evidence)
                    else:
                        case["reference"].setdefault("browser_errors", []).append(
                            evidence
                        )
                    # Keep a public evidence projection; no forms, cookies or raw HTML.
                    save_reference(
                        args.output / (case["id"] + ".json"),
                        {"case": case["id"], "reference": case["reference"]},
                    )
                    save_reference(working, manifest)
                    context.state(
                        "REFERENCE_RECORDED",
                        count=len(files),
                        positive=case["reference"]["status"] == "KNOWN_POSITIVE",
                    )
                    print(
                        json.dumps(
                            {
                                "case": case["id"],
                                "files": len(files),
                                "status": case["reference"]["status"],
                            }
                        ),
                        flush=True,
                    )
                except Exception as exc:
                    from aletheia_nexus.workbench.jobs import TaskCancelled

                    if isinstance(exc, TaskCancelled):
                        raise
                    case["reference"].setdefault("browser_errors", []).append(
                        {"error_type": type(exc).__name__}
                    )
                    save_reference(working, manifest)
                    context.state("REFERENCE_UNRESOLVED", error_type=type(exc).__name__)
                finally:
                    interaction.close()
        finally:
            if context.wait_started is None and not page.is_closed():
                page.close()
    context.state(
        "FINISHED",
        positive=sum(
            c["reference"]["status"] == "KNOWN_POSITIVE" for c in manifest["cases"]
        ),
    )
    print(
        json.dumps(
            {
                "positive": sum(
                    c["reference"]["status"] == "KNOWN_POSITIVE"
                    for c in manifest["cases"]
                )
            }
        )
    )


if __name__ == "__main__":
    main()
