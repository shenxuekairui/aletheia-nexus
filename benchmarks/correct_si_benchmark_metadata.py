"""Apply auditable bibliographic errata without editing frozen SI answers."""

import hashlib
import json
from pathlib import Path


def corrected_manifest(original, errata):
    result = json.loads(json.dumps(original))
    for change in errata["corrections"]:
        if change["field"] != "title":
            raise ValueError("Only bibliographic title corrections are allowed")
        case = next(case for case in result["cases"] if case["id"] == change["case"])
        if case["doi"] != change["doi"] or case["title"] != change["old"]:
            raise ValueError("Erratum does not match the frozen input")
        case["title"] = change["new"]
    result["metadata_errata"] = errata
    return result


def main():
    folder = Path(__file__).resolve().parents[1] / "benchmarks/si_modules_20261202"
    original = folder / "manifest.json"
    errata_path = folder / "metadata_errata.json"
    result = corrected_manifest(
        json.loads(original.read_text("utf-8")),
        json.loads(errata_path.read_text("utf-8")),
    )
    result["original_manifest_sha256"] = hashlib.sha256(
        original.read_bytes()
    ).hexdigest()
    output = folder / "manifest.r1.json"
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
