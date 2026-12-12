"""Read-only, redacted AN browser diagnostics without navigation or form values."""

import argparse
import json
import re
from pathlib import Path

from si_benchmark_runtime import existing_edge, safe


def main():
    from aletheia_nexus.acquire.access.browser_route import _report_for_page
    from aletheia_nexus.acquire.fulltext.resolution.identity import _metadata_dois
    from aletheia_nexus.acquire.fulltext.resolution.parser import parse_html

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doi")
    parser.add_argument(
        "--open-case", help="Open one official article in a background owned tab"
    )
    parser.add_argument("--probe-transport", action="store_true")
    args = parser.parse_args()
    with existing_edge() as session:
        owned = None
        if args.open_case:
            manifest = json.loads(
                (
                    Path(__file__).resolve().parents[1]
                    / "benchmarks/si_modules_20261202/manifest.r2.json"
                ).read_text("utf-8")
            )
            case = next(
                case for case in manifest["cases"] if case["id"] == args.open_case
            )
            args.doi = case["doi"]
            owned = session.new_background_page()
            owned.goto(
                case["article_url"], wait_until="domcontentloaded", timeout=30000
            )
            owned.wait_for_timeout(1500)
        for page in session._ensure_started().pages:
            try:
                if (
                    page is not owned
                    and args.doi
                    and args.doi.split("/", 1)[1].lower() not in str(page.url).lower()
                ):
                    continue
                html = page.content()
                parsed = parse_html(html)
                dois = list(_metadata_dois(parsed))
                row = {
                    "html_bytes": len(html.encode("utf-8")),
                    "url": str(page.url),
                    "title": page.title()[:180],
                    "dois": dois,
                    "ready": page.evaluate("document.readyState"),
                    "challenge": _report_for_page(page).kind.value,
                }
                if args.doi in dois:
                    from aletheia_nexus.acquire.fulltext.resolution.identity import (
                        _ACCESS_DENIED_TERMS,
                        _CHALLENGE_TERMS,
                    )
                    from aletheia_nexus.workbench.supplements import (
                        discover_attachments,
                    )

                    text = page.evaluate("document.body.innerText")
                    result = discover_attachments(
                        html,
                        str(page.url),
                        doi=args.doi,
                        visible_text=text,
                        browser_access_clear=True,
                    )
                    row["si_classifier"] = {
                        key: result.get(key)
                        for key in ("status", "page_type", "excluded")
                    }
                    row["si_candidate_count"] = len(result.get("items", []))
                    row["explicit_mmc_in_html"] = bool(re.search(r"-mmc\d+", html))
                    row["script_mmc_links"] = [
                        link.url
                        for link in parsed.links
                        if link.tag == "script" and "-mmc" in link.url
                    ][:8]
                    row["broad_term_hits"] = [
                        term
                        for term in [*_ACCESS_DENIED_TERMS, *_CHALLENGE_TERMS]
                        if term in text.lower()
                    ]
                if args.doi in dois:
                    row["links"] = page.evaluate(
                        """() => Array.from(document.querySelectorAll('a[href]')).filter(e => /supplement|supporting|source.?data/i.test((e.innerText||'')+' '+e.href)).map(e => ({label:(e.innerText||'').slice(0,120),url:e.href})).slice(0,40)"""
                    )
                print(json.dumps(safe(row), ensure_ascii=False))
            except Exception as exc:
                print(json.dumps({"error_type": type(exc).__name__}))
        if owned is not None:
            owned.close()
        if args.probe_transport:
            from aletheia_nexus.workbench.supplements_browser import (
                SupplementBrowserTransport,
            )

            adapter = SupplementBrowserTransport(session, doi=args.doi)
            try:
                found = adapter.page_fetch("https://doi.org/" + args.doi)
                print(json.dumps({"transport_probe": "OK", "page": found.final_url}))
            except Exception as exc:
                print(
                    json.dumps(
                        {
                            "transport_probe": type(exc).__name__,
                            "reason": str(exc)[:100],
                        }
                    )
                )
            finally:
                print(json.dumps(safe(adapter.diagnostics), ensure_ascii=False))
                adapter.close()


if __name__ == "__main__":
    main()
