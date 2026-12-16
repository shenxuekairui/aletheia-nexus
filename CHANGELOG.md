# Changelog

All notable engineering and product changes to **溯光 (Aletheia Nexus)** are documented in this file.
Historical release snapshots and scientific evaluation boundary records remain in [`docs/RELEASE_HISTORY.md`](docs/RELEASE_HISTORY.md) ([English](docs/RELEASE_HISTORY.en.md)).

## [0.9.0] - 2026-12-17

### Fixed
- Local imports distinguish new papers from existing copies. Task details report readable costs and omit discarded upload locations.
- Refresh the recovery options after a file is moved or restored while the dialog is open.
- Keep Python bytecode out of the Windows installation directory when starting the workbench or CLI so a clean uninstall leaves the folder reusable.
- Keep completed PDF downloads when the browser takes over. Report network or certificate errors separately from sign-in requests and stop prompting after the verification tab closes.
- Recheck saved files before retrying a task. Preserve cleared selections and require an explicit choice before repeating an online lookup after local recovery.
- Include Poppler character maps for Chinese documents. Check application-owned files before upgrading an existing Windows installation.
- Include the dependency lock, Windows build inputs and test runner configuration in the Python source distribution.
- Reject structurally empty MP4 and MOV attachments on acquisition and reuse.
- Resolve verified standalone receipts after a recorded library move. Keep the old evidence immutable and show a restart screen after changing storage.
- Distinguish unresolved source discovery from missing files and distinguish text, cell and byte limits in table coverage notices.
- Validate custom browser paths without launching the selected program. Improve keyboard access to library status information.
- Mixed PDF and SI searches now retain stable result order across pages. The workbench invalidates stale results, guards empty scopes, shows skipped tables and supports checked, page and full-result exports with search coverage.
- Library rows render a missing year as a dash and give parse badges more room.

### Added
- **Windows installer**. A per-user installation includes Python 3.12, the workbench, Poppler and Tesseract with English and simplified Chinese OCR. It uses an existing compatible Edge or Chrome browser. Application files are tracked separately from the library, index and workspace.
- **Optional Non-Blocking Release Check (`core/release_check.py`)**: Added fail-safe, offline-safe GitHub Releases version check with HTTPS + SSRF validation, zero telemetry/library data sent, and on-demand check action in `/settings`.
- **Tabular SI Support & Authoritative Coordinate Citations (`WO-10`)**: Added `read_native_delimited` for verified `.csv` and `.tsv` attachments alongside `.xlsx` (`aletheia-nexus/native-source-grid/v1`), live verified on-disk cell index authority across planning/execution/verification/inspector/revisions/exports (blocking plan-copy value spoofing), and out-of-band `table_notices` warnings for oversized workbooks.
- **MCP Standalone SI Inspection & Binding (`WO-11`)**: Exposed `list_standalone_supplements` and `attach_standalone_supplement` on the `--enable-acquisition` stdio MCP server, reusing the shared binding transaction with explicit confirmation, path/parent/receipt/SHA-256 verification, and idempotency.
- **Browser Provisioning Mirror/Proxy, Native PDF Viewer Capability, & Diagnostics (`WO-04`, `WO-06`, `WO-13`)**: Added `--proxy`, `--mirror-base-url`, and `--sha256` to `aletheia-nexus browser-install` with DNS/redirect SSRF validation and independent trust enforcement (custom mirrors require `--sha256` on non-Windows or verified Windows Authenticode + 4-part PE version); unified full-Chromium headless capability selection (`resolve_managed_browser_launch`) and off-callback >5 MiB inline PDF CDP capture; added strict allowlist-only sanitized diagnostic bundle (`.zip`) export, Chinese browser readiness card, custom `browser.executable_path` setting, one-click Library SI reacquire (`补抓 SI`), and standalone SI recovery/retry.
- **3-Tier Test Runner & Hygiene Guards (`scripts/run_tests.py`, `tests/test_tiers.toml`, `WO-01`/`WO-14`)**: Added repo-relative `fast` / `changed` / `full` test execution with fail-closed manifest & required-group checks, 3-class `tests/workbench/web/**` boilerplate anti-regression guards, and deduplicated cross-platform CI (`tests.yml`, `workbench.yml`).
- **CLI Feature Parity & Language-Adaptive Planning (`WO-11`)**: Unified English CLI help/errors across `si_cli.py`, `processing_cli.py`, `research_ask.py`, `browser_awake_cli.py`, `ui_cli.py`, and `research_acquisition.py`; added `--public-only`, `--report`, `--include-si` parity on `acquire` and `--cdp-url` on `si acquire`; aligned `research_planner.py` labels/descriptions with the user goal's language while preserving snake_case IDs.

### Changed
- **Authoritative Scope-Consent Parity & Recovery Lifecycle (`WO-07`, `WO-08`, `WO-10`, `WO-12`)**: Rebuilt server-side allowed material manifests from verified library items & immutable receipts across plan edits, drafts, queue submission, execution, and follow-up rounds (blocking cross-paper SI/table/note smuggling); enforced atomic single-use paid consent grants; integrated `si_only` / `main_failed` / `selected_subset` recovery scopes, `NEEDS_REVIEW` protection against accidental main re-fetch, rediscovery-cancel inventory preservation, persistent inventory write-failure downgrade (`PARTIAL` + offline rebuild), and bare-DOI standalone SI handling (`title=None`).
- **Service Layer, Locator-Scoped Storage Relocation & Schema Registry (`WO-01`–`WO-03`, `WO-09`)**: Consolidated core business logic into `src/aletheia_nexus/services/` (keeping `workbench/` shims compatible), scoped `storage_paths.relocate_values` strictly to locator fields so historical goals/titles/tags/quotes remain verbatim on workspace migration, registered all JSON schemas in `core/schemas.py` with backward read-only compatibility, hardened Windows `os.replace` transient WinError 5/32 retries (`atomic_replace`), exFAT/cross-device verified copy fallback, relative attachment `source` paths with scoped rollback, LRU-bounded `FileRegistry`, and `StorageManager.change` lock ordering.
- **AN v10 Frontend Defects Cleared (`WO-12`)**: Fixed `W-02` through `W-10` across `acquire`, `library`, `search`, `research`, `results`, `settings`, `tasks`, and `translation` dialogs/presenters, backed by real `workbench_app_context` contract tests and `AN v10 Clerestory Gallery` design tokens.
- **Repository Hygiene & Benchmarks (`WO-14`, `WO-15`)**: Consolidated redundant tests and matrices, split `tests/processing/test_workflow.py` into 4 focused modules, migrated benchmarks to `benchmarks/` and `tests/benchmarks/`, repaired benchmark relative links, and archived ~120 historical phase reports into `docs/archive/` with `docs/archive/INDEX.md` migration mapping.

### Security
- Enforced server-side authoritative parent/receipt binding for every main PDF, PDF SI, tabular attachment, and note before any model invocation.
- Enforced strict allowlist-only diagnostic ZIP export (zero bare secrets, unstructured exception inputs, or truncated log snippets) while keeping local logs byte-immutable.
- Enforced SSRF/DNS/redirect validation and independent cryptographic trust (`--sha256` or Windows Authenticode + PE version) on `browser-install --mirror-base-url` and cached runtime reuse.
- Preserved strict `sys.modules['nicegui'] = None` isolation for all CLI/core/service/MCP entrypoints and hardened `FileRegistry`, `diagnostics`, and `settings` against symlink/junction traversal.

## [0.8.2] - 2026-11-04
- Added Storage Management (`library`, `library_state_dir`, `workspace` independent migration), standalone SI acquisition (`si acquire` & workbench pool), and multi-format SI collection (`PDF`, `.xlsx`, `.csv`, `.tsv`, Word, validated archives). See [`docs/archive/RELEASE_NOTES_v0.8.2.md`](docs/archive/RELEASE_NOTES_v0.8.2.md).

## [0.8.1] - 2026-10-30
- Fixed installed-package acceptance result selection and aligned release documentation. See [`docs/archive/RELEASE_NOTES_v0.8.1.md`](docs/archive/RELEASE_NOTES_v0.8.1.md).

## [0.8.0] - 2026-10-30
- Added opt-in AI research extraction (`research`), local workbench (`ui`), and local stdio MCP server (`mcp`). See [`docs/archive/RELEASE_NOTES_v0.8.0.md`](docs/archive/RELEASE_NOTES_v0.8.0.md).

## [0.7.3] - 2026-10-25
- Closed 0.7 series with source-anchored native-text-first parsing, selective OCR, and frozen parser qualification. See [`docs/archive/RELEASE_NOTES_v0.7.3.md`](docs/archive/RELEASE_NOTES_v0.7.3.md).

## [0.6.0] - 2026-10-08
- Initial public release: reproducible DOI/CNKI acquisition, PDF identity/integrity verification, and provenance sidecars. See [`docs/archive/RELEASE_NOTES_v0.6.0.md`](docs/archive/RELEASE_NOTES_v0.6.0.md).
