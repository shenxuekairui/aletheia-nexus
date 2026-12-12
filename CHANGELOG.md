# Changelog

All notable engineering and product changes to **溯光 (Aletheia Nexus)** are documented in this file.
Historical release snapshots and scientific evaluation boundary records remain in [`docs/RELEASE_HISTORY.md`](docs/RELEASE_HISTORY.md) ([English](docs/RELEASE_HISTORY.en.md)).

## [0.9.0] - 2026-12-13

### Added
- **Lightweight Windows Installer (`packaging/windows/`)**: Added reproducible Inno Setup 6 build pipeline (`build_installer.ps1`, `aletheia-nexus.iss`, `launch_workbench.cmd`, `launch_workbench.vbs`) bundling embedded Python 3.12, `aletheia-nexus[ui,ocr]` wheels, Poppler (`pdftoppm`), and Tesseract (`eng` + `chi_sim`), without bundling Chromium (~700 MB saved). Supports non-admin `/CURRENTUSER` and `/VERYSILENT` installs, Desktop/Start Menu shortcuts (`溯光（Aletheia Nexus）`), and data-preserving upgrades/uninstalls (`library`, `library_state_dir`, `workspace` untouched).
- **Optional Non-Blocking Release Check (`core/release_check.py`)**: Added fail-safe, offline-safe GitHub Releases version check with HTTPS + SSRF validation, zero telemetry/library data sent, and on-demand check action in `/settings`.
- **Tabular SI Support & Coordinate Citations (`WO-10`)**: Added `read_native_delimited` for verified `.csv` and `.tsv` attachments alongside `.xlsx` (`aletheia-nexus/native-source-grid/v1`), exact sheet/cell coordinate evidence propagation, and out-of-band `table_notices` warnings for oversized workbooks (`validate_task` schema-compliant).
- **Browser Provisioning Mirror/Proxy & Diagnostics (`WO-13`)**: Added `--proxy`, `--mirror-base-url`, and `--sha256` to `aletheia-nexus browser-install` with DNS/redirect SSRF validation and fail-closed checksum checks; added one-click sanitized diagnostic bundle (`.zip`) export, Chinese browser readiness card, custom `browser.executable_path` setting, one-click Library SI reacquire (`补抓 SI`), and standalone SI browser session selector.
- **CLI Feature Parity & Language-Adaptive Planning (`WO-11`)**: Unified English CLI help/errors across `si_cli.py`, `processing_cli.py`, `research_ask.py`, `browser_awake_cli.py`, `ui_cli.py`, and `research_acquisition.py`; added `--public-only`, `--report`, `--include-si` parity on `acquire` and `--cdp-url` on `si acquire`; aligned `research_planner.py` labels/descriptions with the user goal's language while preserving snake_case IDs.
- **Cross-Platform CI (`tests.yml`, `workbench.yml`)**: Unified `push` triggers on `main`, added `macos-latest` (Python 3.11) deterministic job, `mypy`, `test_schema_compatibility.py`, and `test_suite_hygiene.py` gates.

### Changed
- **Service Layer & Schema Registry (`WO-01`–`WO-03`, `WO-09`)**: Consolidated core business logic into `src/aletheia_nexus/services/` (keeping `workbench/` shims compatible), registered all 47 JSON schemas in `core/schemas.py` with backward read-only compatibility, hardened Windows `os.replace` transient WinError 5/32 retries (`atomic_replace`), exFAT/cross-device verified copy fallback (`_link_or_verified_copy`), relative attachment `source` paths with atomic rename/rollback, LRU-bounded `FileRegistry` with stat-cached PDF metadata, and `StorageManager.change` lock ordering.
- **AN v10 Frontend Defects Cleared (`WO-12`)**: Fixed `W-02` through `W-10` across `acquire`, `library`, `search`, `research`, `results`, `settings`, `tasks`, and `translation` dialogs/presenters, backed by real `workbench_app_context` contract tests and `AN v10 Clerestory Gallery` design tokens.
- **Repository Hygiene & Benchmarks (`WO-14`, `WO-15`)**: Consolidated fragmented tests, split `tests/processing/test_workflow.py` into 4 focused modules, migrated `scripts/` to `benchmarks/` and `tests/scripts/` to `tests/benchmarks/` (`pythonpath = [".", "tests"]`), and archived ~120 historical phase reports into `docs/archive/` with `docs/archive/INDEX.md`.

### Security
- Enforced SSRF/DNS/redirect validation on `browser-install --mirror-base-url` and optional `release_check`.
- Preserved strict `sys.modules['nicegui'] = None` isolation for all CLI/core/service entrypoints.
- Hardened `FileRegistry`, `diagnostics`, and `settings` against symlink/junction traversal and credential leakage.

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
