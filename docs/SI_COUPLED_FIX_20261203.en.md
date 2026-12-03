# Trusted main-article reuse and coupled SI fixes: 2026-12-03

[中文](SI_COUPLED_FIX_20261203.md)

This module-focused change addresses inline video delivery, main-to-SI source handoff, extra-entry status accounting and trusted DOI-based main-article reuse. No frontend changes, commit or release.

## Behavior

- Shared batch acquisition indexes receipt metadata once, then validates current PDF hashes, VERIFIED provenance, DOI, ARTICLE role, readable page count and filesystem boundaries before reuse. DECLARED imports, SI, missing/corrupt files and external links cannot assert hits. Default DOI requests can reuse renamed or relocated verified articles across new checkpoints without rewriting payloads or provenance. Versions remain separate, with deterministic preference for retained verified acquisitions; reuse does not establish the latest publisher version. Explicit placement/naming requests retain their existing constraints.
- Module APIs `AcquisitionService.run(..., refresh=True)` and batch `refresh=True` explicitly bypass both library and checkpoint reuse. New `reused` is distinct from checkpoint `resumed`. Mutable tags can be added without rewriting acquisition receipts. No frontend refresh control was added.
- Ignore non-HTTP initiating pages such as `about:blank`; derive article entries from generic main-file `/pdf`, `/epdf` and `/pdfdirect` endpoints. Recheck up to two existing alternate article routes after an empty first browser observation, retaining history/errors. No DOI-specific attachment answers.
- Inline media use a normal same-origin browser response stream, persisted in bounded chunks with SHA. Require full HTTP 200, EOF and applicable Content-Length; reject partial 206, HTML, unauthorized redirects, oversized and incomplete responses. IPC chunks are at most 1 MiB. Authentication stays in the existing browser; source, parent, size and format gates remain.
- Exact official filenames can connect same-parent, same-role alternatives only with an unambiguous manifest MD5. Actual cached bytes still need their current SHA, official MD5/size and exact parent provenance. Ambiguous names do not inherit checksums.
- External-hosting-note ZIPs remain rejected as SI payloads, now recorded as `REFERENCE_ONLY` with zero delivered files. They do not make otherwise complete material delivery PARTIAL. A note-only outcome remains PARTIAL, never SI absence or delivered material. Whole-article completeness remains UNCONFIRMED.

## Observed validation

Real targeted regressions used copies of the original benchmark libraries and the original AN Edge `human-handoff` window. Engine input was DOI only; normal owned tabs stayed background and real gates waited.

| Case | Main | SI | Listed reference delivery | Run |
|---|---|---|---:|---|
| Elsevier `10.1016/j.bios.2024.116124` | Reused, hashes unchanged | COMPLETED | 2/2 | targets-r1 |
| Royal Society `10.1098/rsos.240601` | Reused, hashes unchanged | COMPLETED; note ZIP separate | 2/2 | targets-r1 |
| T&F `10.1080/14686996.2024.2309912` | Reused, hashes unchanged | COMPLETED | 1/1 | targets-r1 |
| MDPI `10.3390/molecules29071518` | Reused, hashes unchanged | COMPLETED | 1/1 | final targets-r3 |

The two previously missing files were actually saved: Elsevier MP4 1,888,417 bytes and MDPI ZIP 1,702,418 bytes, totaling 3,590,835 bytes. The video used a complete browser response; the ZIP came from an explicit `/s1` link on the DOI-confirmed official article and passed CRC. Read-only trusted-main lookup hit all 20 original libraries; this is not another twenty-paper download or end-to-end reuse benchmark.

A locally fulfilled browser smoke test streamed 2.9 MB and rejected partial 206 and oversize responses. Synthetic transport evidence is not publisher delivery or scientific validity.

This is staged development evidence: the first three cases used R1 source, MDPI used final R3 source. Initial R1 MDPI still returned SI_NOT_FOUND; independent page inspection then exposed the link and R2 delivered it. After the bounded empty-page recheck, R3 delivered again. Retain all failures. A Windows state-file replacement interruption was preserved and recovered after a bounded writer retry; do not label the interrupted invocation completed. Royal's gate cleared automatically before a later user reply reported no visible page.

Final module regression: **2379 passed / 150 skipped, 184.92 seconds**. Of the earlier 25 failures, 23 legacy in-memory browser-fixture failures reproduced against the before-source snapshot (23 failed / 184 passed). Fixture isolation was corrected without weakening production background-tab behavior. Two assertions were updated for the explicitly changed reference-note and recovered-article-entry contracts. Logs remain available.

Final source: 240 Python modules, revision `2a5424e7c39cfa497b15ee7fb541aac63c141ae8491b9c732101af81c5a1af58`, byte-matching `engine-final`. All 67 original benchmark payloads and 87 provenance receipts were rehashed unchanged.

[Machine record](validation/si-coupled-fix-20261203.json), [evidence](F:/AI4S/outputs/AN_SI_COUPLED_FIX_20261203), [test log](F:/AI4S/outputs/AN_SI_COUPLED_FIX_20261203/pytest-final-module.txt), [two repaired SI files with verified parents and receipts](F:/AI4S/outputs/AN_SI_COUPLED_FIX_20261203/AN_SI_repaired_missing_files_with_parents.zip). Package SHA-256 `91a55c913c0c8d7ae008e77021b75edcbe55acc94f6dccc459eae0e42b99770b`; CRC and payload/receipt hashes passed.

The frozen twenty-paper result remains 34/36 and acceptance not met; it is not rewritten as a uniform final-engine pass. References are assistant-checked official listed files, not expert gold or exhaustive article completeness. Deep RAR validation, locked-SI-PDF readability and media frame decoding were outside this change and retain previously documented gaps. No production-library, frontend, network/proxy/DNS/authentication or paid-model changes.
