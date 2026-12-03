"""One isolated DOI-only main-paper plus SI acceptance in the existing AN Edge."""

import argparse
import json
from pathlib import Path

from si_benchmark_metrics import digest
from si_benchmark_runtime import BenchmarkContext, existing_edge, save


class Context(BenchmarkContext):
    def progress(self, completed_count, total_count, **details):
        self.state(
            "PROGRESS",
            completed_count=completed_count,
            total_count=total_count,
            details=details,
        )

    def record(self, key, status, **details):
        self.state("ITEM_RECORDED", key=key, outcome=status, **details)

    def should_skip(self, _key):
        self.checkpoint()
        return False


def main():
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench.acquisition import AcquisitionService
    from aletheia_nexus.workbench.library import LibraryService

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--doi", default="10.1038/s41467-025-56189-y")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    # Endpoint validation only: the actual service owns the sole CDP connection.
    config = existing_edge().config
    context = Context(args.output)
    context.case, context.stage = args.doi, "main_plus_si"
    library = LibraryService(args.output / "library")
    result = AcquisitionService(library.root, library=library).run(
        [{"doi": args.doi}],
        context=context,
        options={
            "public_only": False,
            "browser_enabled": True,
            "include_si": True,
            "interaction_policy": "wait",
            "auto_resume_interaction": True,
            "interaction_timeout": 0,
            "timeout": 30,
            "max_si_files": 20,
            "si_max_bytes": 100 * 1024**2,
            "metadata_max_attempts": 1,
            "discovery_max_attempts": 1,
            "max_attempts_per_route": 1,
            "max_attempts_per_file": 1,
            "max_route_attempts": 6,
            "max_file_attempts": 6,
            "source_preference": "exclude_cnki",
            "browser": {
                "profile_name": "human-handoff",
                "channel": "msedge",
                "cdp_endpoint": config.cdp_endpoint,
                "cdp_resume_existing_page": False,
                "interactive": True,
            },
        },
    )
    save(args.output / "result.json", result)
    row = result["items"][0]
    if row["status"] != "VERIFIED":
        context.state("FINISHED", main_status=row["status"])
        return
    main_pdf = validate_parser_input(row["pdf"])
    files = []
    for item in row.get("supplements", {}).get("items", []):
        if item["status"] not in {"SAVED", "REUSED"}:
            continue
        receipt = json.loads(Path(item["source_record"]).read_text("utf-8"))
        if (
            digest(Path(item["path"])) != item["sha256"]
            or receipt["parent"]["pdf_sha256"] != main_pdf.pdf_sha256
        ):
            raise ValueError("coupled SI or main association hash mismatch")
        files.append(
            {
                "role": item["role"],
                "path": item["path"],
                "sha256": item["sha256"],
                "source_record": item["source_record"],
                "source_record_sha256": digest(Path(item["source_record"])),
            }
        )
    save(
        args.output / "verified.json",
        {
            "main_status": row["status"],
            "main_pdf": row["pdf"],
            "main_sha256": main_pdf.pdf_sha256,
            "si_status": row.get("supplements", {}).get("status"),
            "files": files,
        },
    )
    context.state(
        "FINISHED",
        main_status=row["status"],
        si_status=row.get("supplements", {}).get("status"),
        files=len(files),
    )


if __name__ == "__main__":
    main()
