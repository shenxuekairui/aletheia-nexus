# Main-paper and SI acceptance dataset: 20 papers

[中文](README.md)

Status: all twenty cold cases and twenty same-library repeats finished at 17:25 Asia/Singapore on 2026-12-03. Verdict: **ACCEPTANCE_NOT_MET**. [Final report](../../docs/archive/PAPER_SI_ACCEPTANCE_20261203.en.md): cold main 20/20, listed-reference discovery 35/36, delivery 34/36, joint listed-reference pass 18/20, strict complete 16/20; unchanged payload/receipt reuse 7/20. Engine revision `b3f7c6d7461384cfe302697605546d6c2d10f8d91de7307f40f85489625bd9a6` stayed fixed throughout this run. The twenty DOI were absent from existing worktree benchmarks/docs/tests before candidate creation; this does not cover all external history.

**34 SI + 2 source-data files**, plus **2 peer-review files excluded from scoring**; two papers per ten publishers. Count delivered files, not archive members, figures or sheets. All cases have independently checked official SI evidence; this all-positive set cannot measure SI absence accuracy.

| Case | Publisher | DOI | SI | Data | Excluded peer review |
|---|---|---|---:|---:|---:|
| nature-01 | Springer_Nature | 10.1038/s41467-025-63181-z | 3 | 1 | 1 |
| nature-02 | Springer_Nature | 10.1038/s41467-025-63844-x | 3 | 1 | 1 |
| rsc-01 | RSC | 10.1039/d5sc04541j | 1 | 0 | 0 |
| rsc-02 | RSC | 10.1039/d4sc01841a | 1 | 0 | 0 |
| acs-01 | ACS | 10.1021/acsomega.4c11115 | 1 | 0 | 0 |
| acs-02 | ACS | 10.1021/acsomega.4c05968 | 1 | 0 | 0 |
| aip-01 | AIP | 10.1063/5.0345451 | 1 | 0 | 0 |
| aip-02 | AIP | 10.1063/5.0335085 | 1 | 0 | 0 |
| wiley-01 | Wiley | 10.1002/cey2.608 | 1 | 0 | 0 |
| wiley-02 | Wiley | 10.1002/adsu.202300475 | 1 | 0 | 0 |
| elsevier-01 | Elsevier | 10.1016/j.electacta.2024.144193 | 1 | 0 | 0 |
| elsevier-02 | Elsevier | 10.1016/j.bios.2024.116124 | 2 | 0 | 0 |
| royal-01 | Royal_Society | 10.1098/rsos.240601 | 2 | 0 | 0 |
| royal-02 | Royal_Society | 10.1098/rsos.240274 | 3 | 0 | 0 |
| tandf-01 | Taylor_Francis | 10.1080/14686996.2024.2327274 | 1 | 0 | 0 |
| tandf-02 | Taylor_Francis | 10.1080/14686996.2024.2309912 | 1 | 0 | 0 |
| plos-01 | PLOS | 10.1371/journal.pone.0293734 | 1 | 0 | 0 |
| plos-02 | PLOS | 10.1371/journal.pone.0315779 | 7 | 0 | 0 |
| mdpi-01 | MDPI | 10.3390/molecules29071518 | 1 | 0 | 0 |
| mdpi-02 | MDPI | 10.3390/catal14110757 | 1 | 0 | 0 |

[Manifest](manifest.json) SHA-256: `2e67cd54ac71452ce4a566b1035d20084233c2843c45e7187079d32a536f5513`. See [inventory](inventory.csv), [candidates](candidates.json), [selection](selection.json), [novelty audit](novelty_audit.json), [source hashes](source-freeze.json) and [reference curation](reference_curation.json). Official page/registry references are independent of AN SI recognition; assistant labels are not expert gold or exhaustive article completeness.

The engine receives DOI only. Each cold case uses a new isolated library, acquires the verified main article and then coupled SI. Verify bytes/formats and the exact main-PDF, sidecar, article-ID and DOI parent relation. Main failures get separately labeled DOI-only SI diagnostics, never a coupled pass. Repeat verified main cases in the same libraries and compare artifact/receipt hashes. Strict execution states remain separate from listed-reference coverage.

Reuse the original AN Edge human-handoff window; ordinary owned tabs stay in the background and real manual gates wait. Default cap: 100 MiB per SI/browser main file. Browser/network caches and authentication are retained; reference capture warms pages. Unknown size is not zero; oversized files stay explicit. Coupled defaults may also fetch peer review, which remains outside the 36 graded targets.

Keep failed, pending and unrun cases in the denominator of twenty. Pre-acceptance reference errors/corrections remain visible. Raw results: `F:/AI4S/outputs/P20A_20261203`; final CSV, machine records and verified package: `F:/AI4S/outputs/P20A_REPORT_20261203`. Elsevier video delivery and MDPI-01 source-page inspection still fail; completed testing does not mean these defects were fixed. No production engine/frontend/library edits, model calls or release.
