"""Read AN Edge download states only; never change download/security decisions."""

import json

from si_benchmark_runtime import existing_edge, safe


def main():
    with existing_edge() as session:
        page = session._ensure_started().new_page()
        try:
            page.goto("edge://downloads/", wait_until="domcontentloaded")
            page.wait_for_timeout(300)
            rows = page.evaluate("""() => {
              const manager = document.querySelector('downloads-manager');
              const items = manager?.items_ || manager?.shadowRoot?.querySelector('#downloadsList')?.items || [];
              return Array.from(items).slice(0,15).map(x => ({filename:x.fileName,state:x.state,
                dangerType:x.dangerType,percent:x.percent,progress:x.progressStatusText,
                reason:x.lastReasonText,receivedBytes:x.receivedBytes,totalBytes:x.totalBytes}));
            }""")
            print(json.dumps(safe(rows), ensure_ascii=False, indent=2))
            if not rows:
                print(
                    json.dumps(
                        page.evaluate("""() => ({title:document.title,
                    text:document.body.innerText.slice(0,2200),
                    tags:Array.from(document.body.children).map(e=>e.tagName)})"""),
                        ensure_ascii=False,
                    )
                )
        finally:
            page.close()


if __name__ == "__main__":
    main()
