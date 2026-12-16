"""Read only DOI metadata and SI links on the selected official reference page."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from si_benchmark_runtime import existing_edge


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True)
    args = parser.parse_args()
    selection = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "benchmarks/si_modules_20261202/selection.json"
        ).read_text("utf-8")
    )
    case = next(c for c in selection["cases"] if c["id"] == args.case)
    with existing_edge() as session:
        for page in session._ensure_started().pages:
            if (
                urlsplit(page.url).hostname != urlsplit(case["article_url"]).hostname
                or urlsplit(page.url).path != urlsplit(case["article_url"]).path
            ):
                continue
            data = page.evaluate("""() => ({title:document.title,ready:document.readyState,
              metadata:Array.from(document.querySelectorAll('meta')).filter(e => /doi|identifier/i.test(e.name||e.getAttribute('property')||'')).map(e => ({name:e.name||e.getAttribute('property'),content:e.content})),
              links:Array.from(document.querySelectorAll('a[href]')).filter(e => /supplement|moesm|source.?data|supporting/i.test((e.innerText||'')+' '+e.href)).map(e => ({label:(e.innerText||'').slice(0,150),href:e.href})).slice(0,50)
            })""")
            print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
