# SI completeness review and automatic waiting: 2026-11-30

[中文](SI_COMPLETENESS_20261130.md)

This follows the [20-paper live Edge batch](SI_EDGE_REAL_BATCH_20261129.en.md). Its 11 papers and 14 files did not establish complete SI coverage. Review found and actually recovered an omitted appendix PDF. Delivery now contains **11 papers, 15 SI files, and 16,604,074 bytes**. One known large ZIP remains undelivered.

Changes remain uncommitted in `feat/si-independent-acquisition`, HEAD `5ac7db2`. All browser validation used Edge. There were no model calls or changes to the user library, system proxy, or global Python environment; nothing was released.

## Why files were not obtained

The original seven `INTERACTION_REQUIRED` results were not all CAPTCHA cases.

| Cases | Observations |
| --- | --- |
| ACS `10.1021/acs.biomac.6c00423`; AIP `10.1063/5.0336439` | Authentication/sign-in gate on the official article page; legitimate user authentication remains necessary. |
| RSC `10.1039/d4cc01176g`; Elsevier `10.1016/j.elecom.2022.107204` | CAPTCHA/403 on official routes; no delivery. |
| Three original T&F interaction results | Browser core reported no challenge, while static HTML contained hidden challenge widgets or main-article purchase prompts. Classification now uses rendered visible text and core challenge state. Retest of `10.1080/03461238.2026.2694073` encountered an actual CAPTCHA. `10.1080/13611267.2026.2690259` and `10.1080/08964289.2026.2658525` had no supported explicit SI links found. |
| Springer `10.1007/s11814-019-0365-0` | Edge reported `net::ERR_BLOCKED_BY_CLIENT`. The specific browser component causing it is unproven; this does not establish absence of SI. |
| MDPI `10.3390/nano13050931` | Unique DOI confirmed, but no supported explicit SI link found. This does not prove that SI does not exist. |
| Royal Society `10.1098/rspb.2022.1062` | PDF delivered. An additional 193,367,083-byte ZIP originally exceeded the 100 MiB cap. A retest with a 256 MiB cap received HTTP 200 and the correct declared size, but did not finish within 90 seconds. It was cancelled and excluded from delivery; status remains `PARTIAL`. |

Retests occurred at different times and are not represented as a new frozen 20-paper benchmark.

## Waiting follows the main-article mechanism

SI now reuses the main acquisition core's challenge waiting and stable clearance checks. The workbench defaults to browser acquisition, automatic waiting, and automatic continuation. A wait timeout of `0` means indefinite waiting, with skip and cancel controls. Browser CLI mode defaults to `--interaction-policy wait`; unattended measurements can explicitly choose `skip`. Human verification time does not consume the ordinary network request deadline. After clearance, the same task resumes discovery, download, and validation without resubmitting the DOI. Clicking Continue alone never treats an unresolved challenge as cleared.

Live Edge fixtures covered both article and file gates: each cleared after three seconds with a two-second network timeout, then delivered automatically without clicking Continue. This validates the mechanism; **it does not mean a user completed real publisher authentication or CAPTCHA**. Undelivered cases are not retroactively counted as successes. Lower-level APIs retain explicit nonwaiting behavior, and MCP's public HTTP authorization is unchanged.

## Completeness and provenance

- `10.1098/rspa.2024.0224` originally delivered two Figshare MP4 files but omitted a 334,595-byte appendix PDF from the official PMC version. It has now been recovered under DOI, title, OA/retraction, version, and JATS XML MD5 gates. Its SHA-256 is `ed22b030c29aefa7e9716e26312294220d493207551f1f91187a95d2c1c1b265`.
- Discovery now merges supported PMC and publisher Figshare manifests rather than stopping after the first route returns files. Identical role/SHA-256 content is delivered once across sources. Main-article-associated and standalone SI share the mechanism.
- The 15 files comprise seven PDFs, three DOCX files, one PNG, two MP4s, one CSV, and one ZIP. Disk bytes, formats, SHA-256, and source records were checked. The original 14 files and receipts are unchanged. Official MD5 is only claimed where supplied; none was invented for Wiley.
- All **12 previously known SI files** from the November 4 records within the same 20-paper scope are now covered by SHA-256. The additional 193 MB ZIP is explicitly missing. Peer review is excluded by default. No exhaustive per-paper reference standard across every official route has been established. `COMPLETED` means the discovered, supported attachments finished, not that all possible SI has been exhausted.
- Saving files does not establish content parsing. All remain `DOI_ONLY`; main articles were not requested, and ARTICLE count is zero.

| Publisher | Papers tested | Papers with delivered SI | Current files |
| --- | ---: | ---: | ---: |
| ACS | 4 | 3 | 3 |
| AIP | 3 | 2 | 3 |
| Taylor & Francis | 4 | 1 | 2 |
| Royal Society | 4 | 4 | 6 |
| Wiley | 1 | 1 | 1 |
| RSC | 1 | 0 | 0 |
| Elsevier | 1 | 0 | 0 |
| Springer | 1 | 0 | 0 |
| MDPI | 1 | 0 | 0 |
| Total | 20 | 11 | 15 |

Royal Society and RSC are distinct publishers. Nine publishers were tested; five supplied delivered files.

## Comparison with earlier results

The November 4 observations within the same 20-paper scope contained ten papers and twelve SI files; current delivery contains eleven papers and fifteen files. Additional delivery comprises one Wiley file and two Royal Society MP4s; the omitted PMC PDF has also been restored. The complete earlier 67-paper set mixed material roles and is not a valid direct comparator. Environments differed, so these are capability and coverage observations, not a controlled recall improvement measurement.

Improvements include Edge access to public Figshare manifests, ownership checks for official CDN downloads, merging and deduplicating sources, fewer static-page misclassifications, and automatic continuation after verification. Existing cache reuse was verified with 14 `REUSED` and zero newly saved files, with unchanged receipts; reuse itself was not invented in this change. **There is no controlled throughput or latency comparison under the same network, time, and concurrency conditions, so no speed percentage or multiple is established.** Additional source checks can take longer.

## Validation and artifacts

- Full suite: 4297 passed / 156 skipped, before the final main-associated PMC wiring patch; related tests after that patch: 120 passed / 1 skipped.
- Edge: 20 passed, including live article/file wait-and-resume fixtures. Dedicated waiting checks: seven passed.
- Final wheel installed in isolation, with its import path verified: 138 passed. All 233 Python modules match final source bytes.
- Development wheel SHA-256: `aaace01c5cfc03055f2decfe6e167ebdcff50aa1c4da76e150af7961e2e646f2`.
- Machine record: [si-completeness-20261130.json](validation/si-completeness-20261130.json). Original failures, retests, and receipts remain under `F:/AI4S/outputs/AN_SI_COMPLETENESS_20261130/`.
- ZIP: `F:/AI4S/outputs/AN_SI_COMPLETENESS_20261130/AN_Edge_SI_11篇15文件_20261130.zip`, containing the 15 files, 15 source records, CSV inventory, and audit summary. It excludes the incomplete large ZIP and browser profiles.
- Final development wheel: `F:/AI4S/outputs/AN_SI_COMPLETENESS_20261130/final-dist/aletheia_nexus-0.8.2-py3-none-any.whl`. This is not a formal release.
