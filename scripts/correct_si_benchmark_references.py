"""Produce an immutable derived reference correction, retaining the original."""

import csv
import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode

from finalize_si_benchmark_references import counts, validate
from freeze_si_modules_benchmark import file_reference


def main():
    folder = Path(__file__).resolve().parents[1] / "benchmarks/si_modules_20261202"
    original = folder / "manifest.r1.json"
    manifest = json.loads(original.read_text("utf-8"))
    errata = json.loads((folder / "reference_errata.json").read_text("utf-8"))
    case = next(case for case in manifest["cases"] if case["id"] == errata["case"])
    assert case["doi"] == errata["doi"]
    files = []
    for item in errata["files"]:
        base = "https://journals.plos.org/plosone/article/file?"
        ref = file_reference(
            base + urlencode({"type": "supplementary", "id": item["selector"]}),
            item["label"],
        )
        ref["urls"].append(
            base + urlencode({"id": item["selector"], "type": "supplementary"})
        )
        ref["extension"] = item["extension"]
        files.append(ref)
    case["reference"]["files"] = files
    case["reference"]["evidence"].append(
        {"url": errata["official_source"], "declared_si_count": len(files)}
    )
    case["reference_counts"] = counts(case)
    manifest["reference_errata"] = errata
    manifest["previous_manifest_sha256"] = hashlib.sha256(
        original.read_bytes()
    ).hexdigest()
    validate(manifest)
    output = folder / "manifest.r2.json"
    with output.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    fields = [
        "id",
        "publisher",
        "doi",
        *case["reference_counts"],
        "page_family",
        "article_url",
    ]
    with (folder / "inventory.r2.csv").open(
        "x", encoding="utf-8-sig", newline=""
    ) as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for entry in manifest["cases"]:
            writer.writerow(
                {
                    **{key: entry[key] for key in fields if key in entry},
                    **entry["reference_counts"],
                }
            )
    print(
        json.dumps(
            {
                "manifest_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "totals": {
                    key: sum(counts(case)[key] for case in manifest["cases"])
                    for key in counts(case)
                },
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
