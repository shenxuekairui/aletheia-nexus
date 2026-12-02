# Live SI batch delivery through AN Edge (2026-11-29)

[中文](SI_EDGE_REAL_BATCH_20261129.md)

> Follow-up: the [2026-11-30 completeness and automatic waiting review](SI_COMPLETENESS_20261130.en.md) recovered an omitted PMC PDF, bringing delivery to 11 papers and 15 files. The original seven interaction results were not all CAPTCHA cases. A 193 MB ZIP remains undelivered. The frozen batch below is preserved; `COMPLETED` does not prove exhaustive SI coverage.

**A frozen 20-DOI batch delivered 14 real SI files for 11 papers, totaling 16,269,479 bytes.** The AN Edge session and shared product service acquired the files into a new empty library. Inputs contained no titles, SI URLs, main papers or old local files. Earlier failed observations remain preserved rather than replaced.

## Changes and causes

- Local fake-IP DNS caused native HTTP safety checks to reject reserved addresses, while an older session had proxy failures. A new explicitly direct AN Edge session works without changing Windows proxy settings, copying login data or weakening native DNS/SSRF checks.
- Official ACS/AIP/Royal Society/Taylor & Francis manifests can now be read through fixed public Figshare API GET navigation with `resource_doi` filtering and record IDs. Existing parent DOI/title, official portal, supplement DOI, public status, size and MD5 checks remain mandatory. No account API or arbitrary repository is enabled. See [Figshare's public API documentation](https://docs.figshare.com/old_docs/api/articles/).
- Edge may emit only the final CDN URL in a download event without another Playwright route callback. Only the exact manifest file ID/name/publisher bucket and owned frame authorize that event; completion, size, format and hashes are still checked before registration.
- SI CLI defaults to Edge and adds `--direct-connection`. Browser use remains explicit with `--browser`. Bound-main and independent SI share the route; MCP retains its existing public HTTP scope. Observed browser JSON text hashes are not described as raw HTTP packet-capture hashes.

## Frozen batch

Before execution, all 15 ACS/AIP/Royal Society/Taylor & Francis entries plus all five historical difficult cases were selected from the existing 67-paper regression manifest. Source and manifest hashes are preserved. The empty library used Edge profile `si-bulk-edge-20261129`, a 100 MiB/file cap, 20 files/paper, and 25-second request timeouts. No model calls or CAPTCHA automation occurred.

| Status | Papers |
| --- | ---: |
| COMPLETED | 10 |
| PARTIAL | 1 |
| INTERACTION_REQUIRED | 7 |
| FAILED | 1 |
| NOT_FOUND | 1 |

The partial Royal Society paper delivered its PDF; an additional ZIP exceeded the cap. Seven cases still require manual verification, Springer navigation/observation failed, and MDPI exposed no supported explicit SI link after identity confirmation. Existence and completeness of SI were not independently established for every paper; 11/20 is an observed delivery count, not general SI recall.

Delivered files: ACS 3 papers/3 files; AIP 2/3; Taylor & Francis 1/2; Wiley 1/1; Royal Society 4/5. All 14 are `SUPPLEMENT`: six PDF, three DOCX, one PNG, two MP4, one CSV and one ZIP.

Every file was independently checked against disk size, SHA-256, receipt and format. Thirteen matched official manifest MD5/size. Wiley `10.1002/cctc.202201687` recovered a real 1,236,133-byte PDF through an explicit link on its DOI-confirmed official article page; its SHA-256 is recorded without inventing an official MD5. This is recovery of a previously difficult case.

Receipts remain `DOI_ONLY`, main text `NOT_REQUESTED`, and ARTICLE count zero. ZIP directory/CRC was checked without extraction or execution. A separate actual CLI pilot delivered three files for two ACS/AIP papers; it is not added to the 20-paper denominator. The extra Royal Society ZIP, historically about 193 MB, was not downloaded under the 100 MiB cap.

## Validation and limits

See the [machine acceptance record](validation/si-edge-real-batch-20261129.json) for the final full suite, Edge tests, installed-wheel checks and reuse observations. All browser tests after the user's Edge instruction used Edge. An initial native-save test failed because it treated Edge's own `edge://downloads-hub/` as a new user tab. The revised assertion allows only that exact internal UI and still verifies all original pages and markers remain intact.

- Full suite: **4289 passed, 154 skipped, zero failures**.
- Edge browser acceptance: **18 passed**, including public manifests, CDN file ownership, PDF/PNG and native saving.
- Installed-wheel tests: **161 passed**; all 232 Python modules match the tested source bytes.
- Retesting the 11 papers in a fresh named Edge session **reused all 14 files, saved zero new files**, and preserved original file/receipt hashes.
- Wheel SHA-256: `3c78676be9437842fd4418aa2043fd57dd6fa46d37d24a5a2e68d7ff451879a9`.

The first batch summarizer assumed every file had Figshare MD5 fields and failed on the Wiley article-page attachment after the product had saved all results/files. A separate verifier correctly handles both provenance types. Failed scripts, the earlier CDN event-correlation failure, and product receipts remain preserved.

The first reuse attempt hit a CDP attachment timeout in the existing named Edge session after its WebSocket connected. Verification pages and delivered files were preserved. The separate retry using a fresh named Edge session is recorded without changing first-pass delivery counts. Manual gates, rate limits, browser attachment and large files remain real boundaries.

Evidence root: `F:/AI4S/outputs/AN_SI_BULK_REAL_20261129/`. The SI ZIP includes original files, receipts, a CSV hash manifest, verified summary and frozen input, without browser authentication directories. Worktree remains `an-v082-storage`, branch `feat/si-independent-acquisition`, based on `5ac7db2`; the development wheel is not a public release. See the [user guide](WORKBENCH_USER_GUIDE.en.md#independent-si-without-the-main-text) for commands.
