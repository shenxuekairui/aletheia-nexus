# Cross-publisher SI dataset: 20 papers

[中文](README.md)

Status: **staged live discovery, download and reuse benchmarking completed on 2026-12-03**. Delivered 33 SI and 2 source-data files; see the [report](../../docs/archive/SI_MODULES_BENCHMARK_20261203.en.md) for failures and limits. Original inputs/results are retained. Current inputs are [manifest.r2.json](manifest.r2.json) and [inventory.r2.csv](inventory.r2.csv). An obsolete RSC URL returns 404; its current official endpoint is separately documented in [reference_review_20261203.json](reference_review_20261203.json).

All 20 papers have independently confirmed SI, with two papers per publisher across ten publishers. The corrected inventory contains **33 SI files and 2 source-data files**, plus **2 peer-review files excluded from default scoring**. A delivered archive counts as one file; figures, sheets and archive members do not count separately.

Disclosed errata correct one Royal Society title and a reference-collector omission of four PLOS SI files (one becomes five). See [metadata errata](metadata_errata.json) and [reference errata](reference_errata.json). The same twenty DOI remain selected, and both engines are regraded against identical corrected references. Reference defects are not credited as engine improvements.

Later live evidence also reproduces the original Royal title in third-party DOI metadata, so the initial transcription-error explanation was incomplete. R2 uses the official repository title for discovery inputs. DOI-only acquisition still receives no title and must resolve official parent metadata itself; edited test inputs do not establish that capability.

## Per-paper counts

The complete DOI-linked table is in the [Chinese inventory](README.md#逐篇数量); the language-neutral [CSV](inventory.r2.csv) and [manifest](manifest.r2.json) provide every paper's explicit SI, source-data, reporting-summary and excluded peer-review counts.

| Publisher | Papers | SI files | Source data | Excluded peer review |
|---|---:|---:|---:|---:|
| Springer Nature | 2 | 4 | 2 | 2 |
| RSC | 2 | 2 | 0 | 0 |
| ACS | 2 | 2 | 0 | 0 |
| AIP | 2 | 3 | 0 | 0 |
| Wiley | 2 | 2 | 0 | 0 |
| Elsevier | 2 | 2 | 0 | 0 |
| Royal Society | 2 | 8 | 0 | 0 |
| Taylor & Francis | 2 | 2 | 0 | 0 |
| PLOS | 2 | 6 | 0 | 0 |
| MDPI | 2 | 2 | 0 | 0 |
| **Total** | **20** | **33** | **2** | **2** |

Reporting-summary count is zero; its separate machine-readable field is retained.

## Coverage and evidence

The set covers Nature CDN links and role separation; legacy and extensionless RSC file endpoints; ACS/AIP/Royal Society/Taylor & Francis official Figshare manifests; Wiley supporting-information tables and DOI/file query selectors; Elsevier dynamic pages and `mmc` CDN files; PLOS numbered query-based attachments; and MDPI `/s1` downloads. MDPI entry points delivered ZIP filenames; reference downloads were cancelled and archive members were not counted individually. Listed formats include PDF, DOCX, XLSX, ZIP and TIF; actual bytes must still pass validation.

- [selection.json](selection.json): selection fixed before evaluation; failures must not be replaced with easier papers.
- [manifest.r2.json](manifest.r2.json): current titles, DOI, page families, file identities, roles, counts, official evidence and available sizes/checksums. Original manifests are retained.
- [reference_annotations.json](reference_annotations.json): independently checked RSC/Wiley official listings.
- [freeze.json](freeze.json): timestamp, source hashes and baseline version.
- [audit.json](audit.json): offline integrity, scoped novelty audit and unbenchmarked status.

References are assistant-checked official listings or exact-parent-DOI publisher repository records, not human/expert gold. Extra engine candidates require independent official-source review before reference inclusion. Fifteen repository files have exact official sizes and MD5; the other twenty-two files, including two peer-review files, have unknown exact sizes. Rounded page sizes are not exact byte counts. Unknown sizes remain subject to the 100 MiB transfer cap.

The novelty audit found no matching DOI in tracked `benchmarks`, `docs/validation` or `tests` at frozen HEAD `1f15c6c`. It does not cover all external history. Current R2 SHA-256: `3e9b082c59768918a72133e85dfa088750a6a95de74a5a48add7555b2e0ad4e7`. The original hash remains in `freeze.json`.

## Benchmark protocol

1. Discovery receives DOI, bibliographic title and article URL only. Reference file URLs are reserved for grading. Report known-reference recall and missing files.
2. DOI-only acquisition starts with an isolated empty library for each paper. A repeat uses that library to check reuse and file/receipt integrity.
3. Known-link acquisition explicitly receives official file URLs and association evidence. Validate actual bytes, size, checksums and format independently of discovery success.
4. Reuse the fixed AN Edge `human-handoff` session. Preserve authentication and wait for manual challenges. Apply the default 100 MiB cap with a separate oversized status. Empty libraries do not imply cold browser/network caches.

Keep failures, pending and unrecorded cases visible in the planned denominator of twenty. Additional live candidates require adjudication before calling them false positives. Listing coverage does not establish exhaustive whole-article completeness. This all-positive dataset alone cannot measure SI-absence classification, real oversized-file handling or false-positive rate; separate controlled cases are needed.

`scripts/benchmark_si_modules.py` records raw results and engine hashes by run. Work is limited to SI and necessary shared browser transport mechanisms; frontend and production libraries are unchanged. Ordinary tabs open in the background; only genuine manual interactions may show a page. No model calls are made. The separate benchmark report is authoritative for final measurements.
