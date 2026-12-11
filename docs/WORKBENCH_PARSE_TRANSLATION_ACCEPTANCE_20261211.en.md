# Workbench Parse, Task Diagnostics, Title Translation & Job Log Ordering Acceptance Record: 2026-12-11

[中文](WORKBENCH_PARSE_TRANSLATION_ACCEPTANCE_20261211.md) · [Machine record](validation/workbench-parse-translation-acceptance-20261211.json)

## 1. Repository Baseline and Worktree State

- **Worktree**: `F:/AI4S/worktrees/an-v082-storage`
- **Branch**: `feat/si-independent-acquisition`
- **Pre-commit `HEAD`**: `ed71ec582b903a3adb291dbbc2fa158ef344f06c` (`fix(wo06): remove whole-body Fetch.getResponseBody fallback and bound download stream/close timeouts`)
- **Baseline check**: Prior to wrap-up, all 33 uncommitted implementation and test files matched the previous independent audit baseline with no drift. No production business code was modified in this wrap-up turn; only `tests/workbench/test_jobs_settings.py` was strengthened with deterministic `threading.Event` synchronization, plus these 3 acceptance record files (36 explicitly staged paths total, zero unrelated changes).

## 2. Closure Scope and Required Dependencies

### 2.1 Three Final Closure Items

1. **Merged-source disambiguation for local PDF parsing (P2, ready to close)**
   - Added `expand_catalog_source_rows()` in `src/aletheia_nexus/workbench/web/components/catalog_source_picker.py` so `submit_catalog_sources()` expands `member_ids` via server-held `ctx.library.get()` before grouping by PDF fingerprint; single-source or narrowed single-member rows still pass straight through.
   - Disambiguation radio labels surface each source's attached SI count (`关联 SI: N 份` / `无关联 SI`), ensuring the user explicitly selects one source and parses only that source's main PDF and attached SI.
   - Covered by `tests/workbench/web/pages/test_interaction_console_and_revisions.py` (unit) and `tests/workbench/web/smoke/test_browser_workflows.py` (real browser E2E).

2. **Unified `needs_chinese_title()` predicate in auto-translation workflows (P2, ready to close)**
   - Updated both `translate_missing_english()` and per-paper `acquisition_worker()` postprocessing in `src/aletheia_nexus/workbench/acquisition_workflow.py` to reuse `aletheia_nexus.workbench.title_rules.needs_chinese_title()`.
   - Non-manual English text written into `title_zh` is detected consistently with library candidate scanning and queued for translation, while manual/confirmed translations (even English) and Chinese original titles remain protected and skipped.
   - Covered by `tests/workbench/test_title_translation_rules_and_cas.py`.

3. **Failure event log flush before publishing terminal `FAILED` status (P3, ready to close)**
   - Both `worker_returned_callable` and general exception failure branches in `src/aletheia_nexus/workbench/jobs.py` now attempt `_log_job_event("job_failed", ...)` under an exception guard before `_update(..., status="FAILED", ...)`.
   - Strengthened `tests/workbench/test_jobs_settings.py` with parameterized `threading.Event`-synchronized tests (bounded timeouts and guaranteed `finally` cleanup) verifying: (a) `FAILED` is not published while `log_event` is blocked, (b) once unblocked, `FAILED` is visible and `an-events.jsonl` holds the matching `job_id` `job_failed` event, and (c) if the logger raises an exception, the job still transitions to `FAILED` while preserving its original failure cause.

### 2.2 Bundled Required Dependencies (Modules A / B / C)

To keep the local commit self-contained and runnable, it also includes the required predecessor fixes and tests on which these items depend:
- **Module A (parse status classification & versioned cache validation)**: `content/schema.py`, `content/parser.py` (`PARSER_VERSION` bumped to `3.10.25` with shared execution fingerprint), `content/backends/adaptive.py`, `content/backends/tesseract.py`, `workbench/research.py`, and their test suites.
- **Module B (task diagnostics sanitization, stage separation, detail modal & library deep-link)**: `workbench/task_view.py`, `workbench/labels.py`, `workbench/messages.py`, `workbench/web/status_registry.py`, `workbench/web/components/stage_progress.py`, `workbench/web/presenters/{home,library,tasks}_presenter.py`, `workbench/web/pages/{library,tasks}.py`, and their tests.
- **Module C (shared title rules, atomic CAS replacement, dual-switch translation dialog & cross-page selection scope)**: `workbench/title_rules.py`, `services/library.py`, `workbench/translation.py`, `workbench/web/presenters/translation_presenter.py`, `workbench/web/components/translation_dialog.py`, and their tests.

## 3. Observed Verification Results

### 3.1 Checks Executed in This Wrap-Up Turn (After Updating `test_jobs_settings.py`)

- **Targeted regression and suite hygiene**:
  - Command: `.venv\Scripts\python.exe -m pytest -q tests/workbench/test_jobs_settings.py tests/workbench/web/pages/test_interaction_console_and_revisions.py tests/workbench/test_title_translation_rules_and_cas.py tests/workbench/test_task_view.py tests/workbench/web/presenters/test_library_presenter.py tests/workbench/web/presenters/test_tasks_presenter.py tests/test_suite_hygiene.py`
  - Result: **87 passed** (`17.24s`, 0 failed, 0 skipped).
- **Lint and diff checks**:
  - `.venv\Scripts\python.exe -m ruff check src tests`: **All checks passed!**
  - `git diff --check`: exit code `0`.

### 3.2 Prior Independent Audit Baseline (Unchanged Production Code; Historical Reference Only)

- Full `tests/` suite (prior independent run): `4472 passed, 171 skipped`.
- Real-browser Playwright E2E suite (prior independent run, including merged-source parse disambiguation and 51-paper cross-page selection): `5 passed`.
- Because no business code changed in this turn and all targeted tests and lint checks passed, the full suite was not mechanically re-run; historical baseline numbers are recorded separately and not merged with this turn's executed results.

### 3.3 Follow-Up Verification Pass (Real OCR + Real Paid DeepSeek API)

The following preserves the follow-up report executed on top of local commit `393cd6f4cb87b29b099f30728289f08e175f63b3` (with zero production code changes). Original live-model verification scripts, sanitized receipts, usage, and cache-verification artifacts were not archived with this record, and no reviewable copies were located in this round. The reported call counts, outputs, and secret-scan conclusions remain historical summaries rather than independently confirmed results of this round. Independent OCR verification is recorded in 3.4.

1. **Real OCR paths (Poppler 26.09.0-0 + Tesseract 5.4.0 + RapidOCR 3.10.0 / onnxruntime 1.32.0)**:
   - Readiness: `aletheia-nexus doctor --json` (with Poppler and Tesseract on session `PATH`) reported `poppler_ready: true`, `tesseract_ready: true`, and `recommendations: []`.
   - Official integration tests: `AN_RUN_OCR_SMOKE=1` + `AN_RUN_IMAGE_OCR_SMOKE=1` on `tests/content/test_ocr_integration.py` and `tests/content/test_image_ocr_integration.py` (the latter with sockets blocked to verify bundled offline models): **2 passed** (`6.18s`).
   - End-to-end workbench verification:
     - `WorkbenchResearch.parse(..., options={"ocr": True})` on `benchmarks/v07_fixtures/sparse_scan.pdf`: `status="PARSED"`, `parser.version="3.10.25"`, `ocr_supplemented_blocks=5`, `text_characters=138`, only process warnings (`OCR_TRIGGERED`, `OCR_TEXT_SUPPLEMENTED`); second run reused the versioned artifact (`reused=True`) and `new_version=True` produced a distinct immutable artifact.
     - `AdaptiveOcrBackend` + `TesseractOcrConfig(image_ocr="rapidocr")` on a mixed native-text + full-page raster measurement PDF recovered `"Current 12.5 mA"` (`ocr_supplemented_blocks=3`, `errors=[]`) while conservatively retaining `IMAGE_DOMINANT_PAGE` (`status="PARTIAL"`, `manual_review_required=True`).
   - Post-install regression sanity check (`test_parse_status_classification.py`, `test_research_parse_versions.py`, `test_cli.py`): **66 passed** (`6.92s`).

2. **Real paid LLM path (DeepSeek `deepseek-flash`, strictly bounded micro-budget `max_calls=1` / `max_cost=0.05 CNY`)**:
   - Scenario 1 (`TranslationService.translate` + manual/Chinese protection + cache reuse):
     - `"Electrocatalytic CO2 Reduction on Cu(I) Catalysts"` translated live to `"Cu(I)催化剂上的电催化CO2还原"` (`TRANSLATED`); confirmed manual English title recorded `PRESERVED_MANUAL` (not sent); Chinese original recorded `SKIPPED` (`chinese_original_title`, not sent).
     - The historical report records 1 call and an estimated cost of `0.001034 CNY`, calculated from returned token usage and configured prices (reported `billing_uncertain=False`); a second call with `consent=False` hit valid local cache (`CACHED`, `reused=True`, 0 remote calls, 0 cost).
   - Scenario 2 (`translate_missing_english` auto-translation workflow):
     - Polluted non-manual English `title_zh` on `"High-Entropy Alloy Catalysts for Oxygen Evolution"` was detected by `needs_chinese_title()` and translated live to `"用于析氧反应的高熵合金催化剂"`; confirmed manual English sibling remained untouched.
     - The historical report records 1 call and an estimated cost of `0.001036 CNY`, calculated from returned token usage and configured prices (reported `billing_uncertain=False`).
   - Total reported estimated cost: **`0.002070 CNY`** across 2 calls; no provider invoice reconciliation was performed. `accounted_cost()` prefers the call ledger's `estimated_cost`; `billing_uncertain=False` does not establish the provider's actual settled charge. The historical report states that receipt and cache JSON files contained no `DEEPSEEK_API_KEY` leakage, but the source artifacts and scan manifest are unavailable in the acceptance record, so scan coverage cannot be independently confirmed in this round.

### 3.4 Independent Review and Evidence Retention Correction

- Independent review baseline: `c1b11eba31aea26c1c2837d35f5995f369a5beaa`. This correction changes acceptance records only; it changes no production code and repeats no paid API calls.
- The previous independent review actually executed real OCR, task-log, and related regression checks: **97 passed** (`20.58s`). Real workbench English raster parsing, same-options cache reuse, distinct new versions, and unchanged historical artifacts passed. An offline RapidOCR mixed-content sample recovered `12.5 mA` while retaining `PARTIAL` and manual review. These independent results are separate from the execution report in 3.3 and are not added together.
- Live paid-call evidence status: **historical summary only; original artifacts not located**. No reviewable paths or hashes are available for verification scripts, sanitized request/response receipts, usage, cache checks, or the secret-scan manifest. Preserve the historical summary without fabricating artifacts or hashes. If originals are recovered later, sanitize and verify them before adding an index.
- The cost basis is inspectable in `accounted_cost()` and `estimated_cost` calculations in `src/aletheia_nexus/processing/provider.py`, and the ledger aggregation in `src/aletheia_nexus/workbench/translation.py`. Provider settlement is **not reconciled**; the secret-scan conclusion is **reported by the executing agent, not independently verified**.

## 4. Remaining Boundaries and Notes

- **Tesseract language data**: Local `C:\Program Files\Tesseract-OCR\tessdata` contains `eng` and `osd` (`chi_sim` not separately installed); real Tesseract tests covered English raster PDFs while RapidOCR covered offline bundled figure-OCR models.
- **Local commit boundary**: Local commits only — no push, no merge, no release.
