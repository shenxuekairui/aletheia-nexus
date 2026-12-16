# Local Integration Acceptance with Public Main: 2026-12-11

[中文](WORKBENCH_MAIN_INTEGRATION_ACCEPTANCE_20261211.md) · [Machine record](validation/workbench-main-integration-20261211.json) · [Evidence index](validation/workbench-main-integration-20261211-evidence.json)

## 1. Decision and Baselines

Local acceptance passed. The user has authorized updating public/main after acceptance. This record is a pre-push snapshot; a separate remote readback receipt records the actual update. The unrelated internal local main stays unchanged. No version release is authorized.

- Canonical worktree: `F:\Codex\Home\worktrees\workbench-main-integration\aletheia-nexus`. The .codex alias is a junction; tests use the canonical path without weakening symlink protection.
- Branch: `integration/workbench-main-20261211`.
- Fetched and verified public main: `e93b51b594a58d46d9c7aab9f9c03d10373d76ff`; local main remains `603813978b1d0ab8b43390a11f731165137f692d`.
- Source record correction: `5e3c2c2a29c7f824ed6a62ed1edada0b29642671`; 36 source commits not already in main were integrated.
- Merge: `07b876f2802d7a2d5c48d26431925d486cc51897`; final production/test baseline: `af94a5513a58b356fdfaf67dd33747b4e890d3b6`, tree `b519991b11edd19128b41424cca6f047d996bd58`. This record is saved afterward as documentation only.

## 2. Scope and Resolution

Integrate SI acquisition/browser isolation, shared headless services, schema/test infrastructure, and workbench parse status, diagnostics, title rules/CAS and source disambiguation. Preserve main's short Windows snapshot paths, offline HTML reports and scientific review states.

Of 13 conflicting files, 10 had main-only formatting changes verified against the common-base AST. Combine Playwright argument/result mapping with CDP defaults, preserve page-correlated CNKI popup handling and full new-tab budgets, and carry the terminal SI download fallback into the relocated services implementation. Formatting changes in 71 files were AST-equivalent.

Broader browser gates required reusing one response capture through clicks and nested PDF recovery, consuming its completed files, and preserving explicit visible publisher login fallback after an inert widget without retrying active authentication or an available PDF control. Allow only the two PDF-viewer internal resource prefixes while continuing to reject private/file/settings/host-spoof URLs. Native Save requires launch ownership evidence; selectorEngines alone does not establish ownership of a shared CDP default context. PDF/identity/role/size/path validation remains mandatory.

Fixtures use an_testkit and exact DOI seed responses. HTTP 403/challenge retention, wrong CDN-file rejection, unrelated user tabs and unchanged download directories remain asserted. No thresholds were weakened or failing cases deleted.

## 3. Final Checks

Each group is counted independently; skipped or failed checks are never passed checks.

| Check | passed | skipped | failed/errors | JUnit duration |
| --- | ---: | ---: | ---: | ---: |
| Python 3.11 | 4506 | 166 | 0 | 704.10s |
| Python 3.14 | 4498 | 172 | 0 | 532.52s |
| Browser | 158 | 0 | 0 | 935.70s |
| Real OCR | 2 | 0 | 0 | 18.10s |
| Clean wheel | 1210 | 87 | 0 | 95.40s |

The browser group includes five SPA workbench flows and one HTML report/download flow, plus native downloads, CDP isolation and authentication handoff. Dependency, ruff lint/format, syntax, frozen benchmark, parser qualification, offline workbench, sdist/wheel build, twine, isolated wheel import and CLI checks passed. Real OCR retains inputs and parsed evidence for cache reuse, distinct immutable versions, unchanged old artifacts, mixed-content readings and manual review.

Initial integration and temporary runner failures are retained as diagnostic history and are not counted as final passes. The temporary progress runner encountered import-path and Windows spawn-entry issues; final full suites use standard python -m pytest. See the evidence index and individual JUnit/log files.

## 4. Boundaries and Next Step

Windows local acceptance only; Linux and Python 3.12/3.13 remain for subsequent CI. Tesseract has eng/osd only; chi_sim Chinese raster OCR was not verified. Synthetic browser checks establish neither real publisher entitlement nor scientific accuracy.

Dynamic symlink cases skipped where the Windows account lacks creation privileges. The reused Python 3.14 environment lacks pywintypes for some MCP cases; the independent Python 3.11 environment covers MCP. The lean wheel omits Pillow intentionally, while the full environment covers those optional tests. Individual skip reasons are retained in JSON/JUnit. Real OCR uses a temporary process PATH for Poppler/Tesseract without changing global PATH.

Original historical paid-call artifacts were not located. The earlier bilingual records and JSON now retain reported summaries only; cost is estimated from token usage and configured prices, not reconciled provider settlement. Historical secret-scan coverage is unverified. This task made zero paid model calls.

Local bundle: `F:\AI4S\outputs\WORKBENCH_MAIN_INTEGRATION_20261211\local-integration-evidence-final-20261211.zip`; SHA-256: `2fc3ad34e7c89ff9934c1c14d33a4549bcb446c66d8807695954ef66a2595047`. `PULL_REQUEST_DRAFT.md` is retained as an alternative if a protected-branch workflow is needed. The authorized next step is a normal fast-forward push to public main without force or protection bypass. Its receipt will be saved separately as `public-main-push-receipt.json` beside the bundle; it is not part of this pre-push bundle.
