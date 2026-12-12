"""Independently revisit one official listing without AN's SI recognizer."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from capture_si_benchmark_references import inspect, save_reference
from si_benchmark_runtime import existing_edge


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    case = next(
        c
        for c in json.loads(args.manifest.read_text("utf-8"))["cases"]
        if c["id"] == args.case
    )
    args.output.mkdir(parents=True, exist_ok=False)
    host = urlsplit(case["article_url"]).hostname
    result = {
        "case": case["id"],
        "doi": case["doi"],
        "label_authority": "assistant_checked_official_listing_not_expert_gold",
        "files": [],
    }
    with existing_edge() as session:
        context = session._ensure_started()
        for page in context.pages:
            if urlsplit(page.url).hostname != host:
                continue
            files, evidence = inspect(page, case)
            if files:
                result.update(files=files, evidence=evidence, page_reused=True)
                break
        else:
            page = session.new_background_page()
            try:
                page.goto(
                    case["article_url"], wait_until="domcontentloaded", timeout=45000
                )
                page.wait_for_timeout(2000)
                files, evidence = inspect(page, case)
                result.update(files=files, evidence=evidence, page_reused=False)
            except Exception as exc:
                result["error_type"] = type(exc).__name__
            finally:
                # Retain an unresolved page, without activating or falsely confirming it.
                if result["files"] and not page.is_closed():
                    page.close()
        result["status"] = (
            "OFFICIAL_LISTING_CHECKED"
            if result["files"]
            else "REFERENCE_REVIEW_UNRESOLVED"
        )
    save_reference(args.output / "reference.json", result)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
