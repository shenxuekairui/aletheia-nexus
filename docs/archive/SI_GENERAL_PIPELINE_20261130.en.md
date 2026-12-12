# General SI pipeline and main-text coupling acceptance (2026-11-30)

[中文](SI_GENERAL_PIPELINE_20261130.md)

This increment improves publisher-independent recognition, delivery, validation and reuse in `an-v082-storage`. HEAD remains `5ac7db2`; changes are uncommitted development, not a release. It supersedes current-state uncertainties in the [fixed-window report](SI_FIXED_WINDOW_20261130.en.md) while retaining historical failures.

## Shared pipeline

Independent DOI acquisition and verified main-text acquisition share identity/origin checks, combined discovery, role classification, bounded delivery, file validation and outcome calculation. Existing publisher adapters remain additional evidence sources rather than per-paper answers.

- **Recognition:** anchors/buttons with `data-download-url`, `data-download-href`, `data-href`, `data-url`, nested labels, article-associated JSON-LD attachments and one nested `encoding`/`DataDownload` level. Explicit supplementary directories use existing two-page/one-depth bounds. Short Supplement labels are recognized without overriding peer review, source data or reporting-summary roles. No page script is executed to guess download URLs.
- **Delivery:** main text and SI share completed native-download staging and SHA-256 in 1 MiB chunks. Pre-transfer and streaming caps, zero-byte rejection, owned-page/frame/event matching and safe cleanup remain in force.
- **Validation:** DOI/title/version, official origin, format, official size/MD5 when available, SHA and parent-source checks remain. ZIP/OOXML/OpenDocument payloads now receive CRC checks after member-count, declared-size, encryption and format guards, without filesystem extraction or execution. SI with the same SHA as its main article cannot be bound as that article's attachment.
- **Reuse:** independent acquisition and default binding verify only the requested DOI directory once, avoiding whole-library scans and repeated SHA passes. Same-role identical content is deduplicated without overwriting original files or receipts.
- **Outcomes:** clean, untruncated empty discovery returns `SI_NOT_FOUND`; failures, truncation, manual interaction and oversized files retain distinct outcomes. A verified main text with no SI found can complete successfully.

## Real main-text plus SI acquisition

A fresh library and DOI-only input `10.1098/rspa.2024.0224` ran through normal `AcquisitionService` with SI enabled in the same existing AN Edge `human-handoff` window:

| Material | Actual bytes | Outcome |
| --- | ---: | --- |
| Main PDF | 3,315,884 | VERIFIED |
| SI PDF | 334,595 | Verified and bound |
| SI MP4 | 777,501 | Verified and bound |
| SI MP4 | 705,605 | Verified and bound |

Overall and SI status are `COMPLETED`, with one ARTICLE and three SUPPLEMENT records. Each attachment matches both parent PDF and parent source-record hashes, and differs from the main PDF SHA. No model calls. The bundle `F:/AI4S/outputs/AN_SI_GENERAL_20261130/AN_Edge_main_and_3_SI_20261130.zip` contains actual files, source records and a hash manifest, without browser authentication or workspace data.

The run used an existing local CDP endpoint with `cdp_resume_existing_page=False`, creating owned temporary tabs in the same window and launching no new window. Earlier driver-interface and wrong-existing-page failures remain in `coupled-rspa/` and `coupled-rspa-live/`; success is in `coupled-rspa-batch/`. Its `protocol.json` captures the live source snapshot. Later generic role-priority, viewer-staging and message changes are regression-tested; this is not a claim of rerunning the public workflow on byte-identical final source.

## Controlled performance evidence

The same 17-file library reused one RSC attachment with fixture discovery. Completed-file staging used a 16 MiB input, with imports completed before memory measurement:

| Metric | Prior installed stage | Current source |
| --- | ---: | ---: |
| File-body SHA reads | 35 | 1 |
| Bytes read for SHA | 39,651,867 | 1,106,403 |
| Peak Python staging allocations | 16,911,115 | 2,363,065 |

Evidence is in `benchmark-before-staging-only/` and `benchmark-after-staging-only/`. These measure local I/O and Python allocation overhead, not network throughput, whole-library runtime or universal speed multipliers.

## Fixed window, manual gates and outcomes

The shared browser connection now handles a confirmed unlisted, empty-URL, windowless internal target without hanging SDK initialization. A bounded local relay suppresses only that proven target's attach event and detaches only its own debugging session. Visible blank pages, changed identities and uncertain targets are protected. Real tabs, authentication and proxies are preserved. Shared challenge waiting tries to foreground the actual gate page before notifying the user; login and CAPTCHA remain manual.

An AN keepawake helper remains running for the existing profile. State: `F:/AI4S/outputs/AN_SI_FIXED_WINDOW_20261130/awake-state.json`. It periodically maintains DevTools page lifecycle activity, without changing Edge sleeping-tab preferences or launching a missing browser. Command: `aletheia-nexus browser-awake --profile human-handoff --stop-file <stop-file>`. Creating that file stops the helper and leaves the browser open. This works while the helper and original browser run; it is not a permanent reboot-persistent setting.

After the user's successful AIP login, `10.1063/5.0336439` was identity-checked against the official article and public repository routes and returned **SI_NOT_FOUND**, without attachment errors. Its hidden Supplementary Material navigation item is not attachment evidence. It is no longer classified as lacking access. Evidence: `AN_SI_FIXED_WINDOW_20261130/aip-confirmed-absence/`.

The default limit remains **100 MiB / 104,857,600 bytes**. Oversized files record `SKIPPED_TOO_LARGE`; users can explicitly raise the UI limit or CLI `--max-bytes`. The known 193,367,083-byte Royal Society ZIP is skipped and not counted as delivered.

## Verification and limits

Final results: **4360 passed / 156 skipped** in the full suite, **224 passed** in focused checks, and **202 passed / 1 skipped** from the isolated installed package. Details and source hashes are in the [machine record](validation/si-general-pipeline-20261130.json). All 235 Python modules in the development wheel match final source bytes. Isolated installation does not modify global Python. Ruff lint and formatting of changed files pass; repository-wide formatting still reports pre-existing differences in unchanged `workbench/ui.py`, which was not reformatted incidentally.

The previously delivered **13 papers, 17 SI files, 19,272,732 bytes** were revalidated for format, hash and provenance, with original files and receipts unchanged. Four DOCX files and one ZIP passed the additional CRC checks. Delivered publishers are ACS, AIP, Taylor & Francis, Royal Society, Wiley, RSC and Elsevier. The coupled run's three SI files already belong to that unique-content set and are not counted twice.

There is no exhaustive all-publisher SI gold standard. COMPLETED covers supported discovered routes; CRC, format and identity checks do not certify scientific correctness or semantic completeness. Springer browser-side blocking remains unresolved; MDPI absence is limited to checked routes. Historical failures remain. No production-library, authentication or system-proxy changes, paid model calls or formal publication occurred.
