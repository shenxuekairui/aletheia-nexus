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

## 4. Skipped Items and Remaining Limitations

- **Real OCR paths not verified (not counted as passed)**: Neither `Tesseract` nor optional `RapidOCR` dependencies are installed in this environment, so real OCR tests remain skipped. No OCR installation or feature expansion was performed.
- **No live paid LLM calls**: Automated translation tests use local `httpx.MockTransport` mocks.
- **Local commit boundary**: Local commit only — no push, no merge, no release.
