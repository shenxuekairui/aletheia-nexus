# Live SI module benchmark and improvements: 2026-12-03

[中文](SI_MODULES_BENCHMARK_20261203.md)

Twenty fixed papers across ten publishers. Corrected references contain **33 SI and 2 source-data files**, plus 2 excluded peer-review files. Both engines are regraded against [manifest.r2.json](../benchmarks/si_modules_20261202/manifest.r2.json), SHA `3e9b082c59768918a72133e85dfa088750a6a95de74a5a48add7555b2e0ad4e7`. Engine defects, reference errata, execution failures and unresolved access remain distinct.

Final delivery contains **35 real files / 121,524,559 bytes** with verified artifact/receipt hashes. The [package](F:/AI4S/outputs/SI20_DELIVERY_20261203/AN_SI_20papers_35files.zip) excludes reference-only ZIPs. Strict statuses are 18 COMPLETED and 2 PARTIAL: all eight Royal reference files were delivered, but two additional ZIP endpoints contain only external-hosting notes and are rejected. Earlier acceptance remains in historical records; fresh and cached validation now reject these notes.

Frozen-URL direct discovery matching is **34/35**. One RSC URL returns 404; an independent exact-DOI listing check in the existing window confirms its current SI endpoint. Both engines use the same [review](../benchmarks/si_modules_20261202/reference_review_20261203.json) for current-listed-file coverage. This is not proof of byte equivalence to the unavailable old URL. Known frozen-link downloads remain 34/35 successful.

| Metric | Baseline | Updated |
|---|---:|---:|
| Known-reference discovery | 29/35 | 35/35 |
| Known-reference delivery | 17/35 | 35/35 |
| DOI-only COMPLETED | 5/20 | 18/20 |
| First recorded DOI-only COMPLETED before recovery | 5/20 | 15/20 |
| Extra DOI-only recovery attempts | 0 | 10 |
| DOI-only all known references delivered | 7/20 | 20/20 |
| Unique delivered files, summed within DOI | 17 | 35 |
| Verified bytes, summed within DOI | 19641634 | 121524559 |

## Per-paper results

| Case | Publisher | SI | Data | Discovery | Delivered references | DOI workflow | Unique files | Warm new files |
|---|---|---:|---:|---:|---:|---|---:|---:|
| nature-01 | Springer_Nature | 1 | 1 | 2/2 | 2/2 | COMPLETED | 2 | 0 |
| nature-02 | Springer_Nature | 3 | 1 | 4/4 | 4/4 | COMPLETED | 4 | 0 |
| rsc-01 | RSC | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| rsc-02 | RSC | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| acs-01 | ACS | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| acs-02 | ACS | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| aip-01 | AIP | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| aip-02 | AIP | 2 | 0 | 2/2 | 2/2 | COMPLETED | 2 | 0 |
| wiley-01 | Wiley | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| wiley-02 | Wiley | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| elsevier-01 | Elsevier | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| elsevier-02 | Elsevier | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| royal-01 | Royal_Society | 6 | 0 | 6/6 | 6/6 | PARTIAL | 6 | 0 |
| royal-02 | Royal_Society | 2 | 0 | 2/2 | 2/2 | PARTIAL | 2 | 0 |
| tandf-01 | Taylor_Francis | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| tandf-02 | Taylor_Francis | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| plos-01 | PLOS | 5 | 0 | 5/5 | 5/5 | COMPLETED | 5 | 0 |
| plos-02 | PLOS | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| mdpi-01 | MDPI | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |
| mdpi-02 | MDPI | 1 | 0 | 1/1 | 1/1 | COMPLETED | 1 | 0 |

## Timing observations (seconds)

| Phase | Baseline active | Updated active | Updated interaction wait |
|---|---:|---:|---:|
| discovery | 285.91 | 159.73 | 0.00 |
| workflow | 1175.01 | 1303.57 | 185.36 |
| download | 0.00 | 511.43 | 135.87 |
| warm | 44.13 | 332.41 | 0.00 |

## Evidence and scope

Known-link states: `{"VERIFIED": 34, "ROLE_EXCLUDED": 2, "FAILED": 1}`; independently verified known-link checksums: 35. Warm states: `{"COMPLETED": 18, "PARTIAL": 2}`. Reuse does not imply zero network traffic. Files are deduplicated by role/SHA within each DOI. Incomplete cases: `[{"case": "royal-01", "status": "PARTIAL", "missing": []}, {"case": "royal-02", "status": "PARTIAL", "missing": []}]`.

Evidence: [raw results](F:/AI4S/outputs/SI20_R4_20261203/results.jsonl), [frozen inputs/engine hashes](F:/AI4S/outputs/SI20_R4_20261203/protocol.json), [per-paper comparison](F:/AI4S/outputs/SI20_COMPARISON_20261203/per-paper.csv), [machine record](validation/si-modules-benchmark-20261203.json). Actual files and receipts are rehashed; official sizes/MD5 are checked where available.

## General module changes

- Reject same-document navigation and sign-in/purchase/citation controls without file evidence. Probe explicit untyped SI resources within bounded page/depth limits.
- Recognize DOI/article-ID-bound public SI on abstracts independently of main-text subscriptions. Respect the shared rendered gate rather than denial wording in licensing footers. Real CAPTCHA, credential forms and SSO/MFA still require normal resolution.
- Detect file responses at SI directory endpoints from headers/download events, cancel discovery transfer, retain parent association, and apply full validation during actual delivery. Controlled tests read zero binary body bytes during discovery.
- Support valid Elsevier PII with an X check character while preserving exact parent PII checks. Prefer the RSC landing route supplied by metadata over forced legacy full-text routing.
- Admit narrow storage filename whitespace/hyphen normalization only with the same publisher bucket, exact file ID and complete official checksum/size contract.
- Extend downloads on owned byte progress while keeping idle and bounded total budgets (at most four times the original budget), the 100 MiB default and separate oversized status. Actual Nature 15 MB ZIP and Wiley approximately 30.6 MB DOCX deliveries succeeded.
- Create owned targets in the background in the existing window, with no foreground fallback. Disable automatic Edge viewer activation by default. Only real manual interaction may show a page. A live foreground-window-handle check stayed unchanged.
- Preserve authorized attachment metadata through native transport and correlate redirected events using existing file guards and the owned frame. No broad CDN allowlist was added.
- Bootstrap DOI-only requests from registered official publisher parent metadata rather than conflicting third-party title inflections; explicit title constraints remain strict. Recognize typed bundles only for the same journal/article ID and exact DOI token.
- Fetch CDN PDFs in their normal origin in an owned background tab, with unchanged CORS/CSP/authentication. The memory transport cap is 16 MiB; native transfers retain the 100 MiB user limit.
- Let owned native PDF transfers finish before viewer fallback. Bounded small-text inspection rejects ZIPs containing only external material pointers, without following links or extracting/executing members; cached archives are checked too.

## Limitations and validation

Official-source errata add four omitted PLOS SI references and align one Royal title to the official repository. Calling the Royal variation a transcription error was too narrow: live DOI-only third-party metadata reproduces the different inflection. Original inputs/results remain. Baseline Royal discovery was repeated with the original engine and official title. DOI-only baseline input was never seeded with reference titles. Baseline discovery and DOI-only acquisition cover all twenty; baseline warm/known-link phases are not complete comparisons.

This is staged recovery validation. The initial protocol, subsequent resume protocols and per-row engine revisions retain code boundaries. Five workflows were retried in new empty libraries; prior failures, artifacts and timing remain. The final twenty outcomes are not an independent clean run of one final engine revision. Tables distinguish first recorded outcomes from recovered outcomes, with failed attempt costs retained in phase timing.

After the main run, the reference-only archive guard was repaired. [Two final cases](F:/AI4S/outputs/SI20_ROYAL_VERIFY_20261203/results.jsonl) reran in new empty libraries with the final engine, then repeated in the same libraries. These latest states/files replace earlier erroneous acceptance in the derived report; raw history remains. Timing totals include recorded rows, excluding interrupted unfinished attempts.

These are listed-reference results, not exhaustive whole-article gold (`article_completeness=UNCONFIRMED`). The all-positive dataset cannot measure SI absence classification or global precision. Extra live candidates require adjudication. Later independently supplied known-link bytes can add checksums for grading/mirror matching, but never enter discovery inputs. Caches were not cleared; interaction waits include stable-clearance observations and operator technical recheck waiting, not measured human activity. Timing does not establish a general Internet speed multiplier.

Final regression: **1640 passed / 26 skipped** ([log](F:/AI4S/outputs/SI20_ROYAL_VERIFY_20261203/pytest-final-source.txt)). All 237 production modules match the final verification protocol byte-for-byte. Ruff, changed-file formatting and whitespace checks passed. Work is limited to SI and necessary shared browser mechanisms; no frontend/production-library changes, model calls, release or new wheel.

Reuse limitation: mirror URL aliases are not all persisted, so bytes can be retransferred before content deduplication. Nature's warm source-data ZIP records a 15,153,272-byte native transfer. Zero newly saved files does not mean zero traffic or waiting. A frozen known URL returning 404 remains a failed URL test even when the paper was delivered through its current endpoint.

Isolated coupled acceptance succeeded for Nature DOI `10.1038/s41467-025-56189-y`: main text VERIFIED, followed by 1 SI, 1 source-data and 1 separately counted peer-review file with matching parent SHA association ([receipt](F:/AI4S/outputs/SICPL_R1_20261203/verified.json)). Peer review is outside the 35-file benchmark. The first driver attempt failed before acquisition on a progress-callback argument collision; its evidence remains, and the corrected driver completed without engine changes. The final message-table formatting change has identical AST, recorded in `format-audit.json`.
