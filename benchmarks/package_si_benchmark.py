"""Package verified latest workflow artifacts without changing the test libraries."""

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

from report_si_modules_benchmark import rows, unique_files, verify_file
from si_benchmark_metrics import digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--correction", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if json.loads((args.run / "state.json").read_text("utf-8"))["status"] != "FINISHED":
        raise ValueError("Benchmark must finish before packaging")
    manifest = json.loads(args.manifest.read_text("utf-8"))
    latest = {r["case"]: r for r in rows(args.run) if r["mode"] == "workflow"}
    if args.correction:
        if (
            json.loads((args.correction / "state.json").read_text("utf-8"))["status"]
            != "FINISHED"
        ):
            raise ValueError("Correction run must finish before packaging")
        latest.update(
            {r["case"]: r for r in rows(args.correction) if r["mode"] == "workflow"}
        )
    entries, payloads, bundles = [], [], []
    for case in manifest["cases"]:
        for item in unique_files(latest[case["id"]]):
            md5 = verify_file(item)
            path = Path(item["path"])
            from aletheia_nexus.workbench.supplements import _validate_attachment

            _validate_attachment(path, path.suffix.lower())
            name = f"{case['id']}/{item['role']}-{item['sha256'][:16]}{path.suffix.lower()}"
            entries.append(
                {
                    "case": case["id"],
                    "doi": case["doi"],
                    "publisher": case["publisher"],
                    "role": item["role"],
                    "archive_path": name,
                    "bytes": path.stat().st_size,
                    "sha256": item["sha256"],
                    "md5": md5,
                    "original_filename": path.name,
                    "source_record_sha256": item["source_record_sha256"],
                }
            )
            payloads.extend(
                [(path, name), (Path(item["source_record"]), name + ".source.json")]
            )
            if path.suffix.lower() == ".zip":
                with zipfile.ZipFile(path) as bundle:
                    if bundle.testzip() is not None:
                        raise ValueError("Retained ZIP CRC mismatch")
                    members = []
                    for info in bundle.infolist():
                        if info.is_dir():
                            continue
                        with bundle.open(info) as stream:
                            checksum = hashlib.file_digest(stream, "md5").hexdigest()
                        members.append(
                            {
                                "name": info.filename,
                                "bytes": info.file_size,
                                "md5": checksum,
                            }
                        )
                    bundles.append(
                        {"case": case["id"], "archive_path": name, "members": members}
                    )
    index = {
        "scope": "Latest staged DOI-only workflow artifacts; unique role/SHA per DOI; archive members are not extra reference files",
        "manifest_sha256": digest(args.manifest),
        "files": entries,
        "file_count": len(entries),
        "bytes": sum(i["bytes"] for i in entries),
        "bundles": bundles,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.output, "x", compression=zipfile.ZIP_DEFLATED) as package:
        for path, name in payloads:
            package.write(path, name)
        package.writestr("index.json", json.dumps(index, ensure_ascii=False, indent=2))
    with zipfile.ZipFile(args.output) as package:
        if package.testzip() is not None:
            raise ValueError("Delivery package CRC mismatch")
    args.output.with_suffix(".index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(
        json.dumps(
            {
                "package": str(args.output),
                "sha256": digest(args.output),
                "files": len(entries),
                "bytes": index["bytes"],
            }
        )
    )


if __name__ == "__main__":
    main()
