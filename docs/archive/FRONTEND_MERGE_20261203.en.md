# Frontend rewrite merge: 2026-12-03

[中文](FRONTEND_MERGE_20261203.md)

Merge the complete `feat/v0.8-frontend-rewrite` history into `feat/si-independent-acquisition`, adopting the former's frontend in full. Working directory remains `F:/AI4S/worktrees/an-v082-storage`.

- Frontend source: `996dce175035e62c4dbf1a74a2e09fd485f25e9f`.
- Preserve the existing SI fixes, tests, datasets and evidence documentation in local checkpoint `c1777db479bd2858f1d5e88394720e0464a80ed8`. All 96 previously dirty files also have an external byte-hashed ZIP backup.
- All frontend additions, modifications, deletions and renames are included: 171 checked paths, counting both rename endpoints. The 57 frontend/entry-point files match the source Git content exactly. Legacy UI removal follows the frontend branch; 214 backend modules match the SI checkpoint. Shared messages retain both branches' additions.
- Adopt version `0.8.3.dev0` and CSS package-data declarations. The frontend route tests depend on NiceGUI 3.19's `builder_annotations`, so align the UI dependency floor from 3.18 to 3.19 without changing frontend code or styles.
- Extend `.gitattributes` to retain frozen SI dataset bytes. Twenty JSON/CSV files match the pre-merge backup exactly; intentional Markdown hard breaks in the frontend inventory are preserved.

Regression imported the merged worktree via `PYTHONPATH` using the frontend environment's NiceGUI 3.19: **4249 passed / 154 skipped, 285.54 seconds**. Command: `python -m pytest -q --ignore=tests/workbench/web/smoke`. The original browser-smoke assertions were separately executed in the existing AN Edge window, avoiding the test's default additional browser launch.

The UI smoke passed home plus eight navigation pages, SPA state retention without full reload, the selection basket and simulated task interaction console, including the original zero-browser-errors assertion. Only one owned background tab was created and subsequently closed; the AN session was retained. This demonstrates UI integration, not publisher acquisition or scientific validity. Publisher benchmarks were not rerun.

Retain the initial NiceGUI 3.18 collection failure and raw CDP attachment timeout. NiceGUI 3.19 and the existing bounded AN CDP relay resolved those environment issues. Ruff over `src tests`, merge whitespace, frontend equality and backend preservation checks passed.

[Machine record](validation/frontend-merge-20261203.json) · [Backup, test logs and UI smoke evidence](F:/AI4S/outputs/AN_FRONTEND_MERGE_20261203)

Local merge only; no remote push or release. Running the integrated UI requires dependencies satisfying the new declaration, including NiceGUI ≥3.19. Historical SI measurements remain scoped to their original engine and manifest.
