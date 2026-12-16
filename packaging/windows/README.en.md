# 溯光 (Aletheia Nexus) Windows Lightweight Installer Packaging

[中文](README.md)

Before you select Install, the setup wizard reminds you in Chinese and English to use Aletheia Nexus only for content you have permission to access. New installations and upgrades use the same confirmation page.

This directory contains the reproducible Inno Setup 6 build and dependency-pinning pipeline for the lightweight Windows installer of **溯光 (Aletheia Nexus)**.

## Bundled Components (No Chromium Bundled)
- **Embedded Python `3.12.10` (`win_amd64`)**: `python-3.12.10-embed-amd64.zip` (SHA-256 pinned in `build_installer.ps1`) with `python312._pth` configured for isolated `Lib\site-packages`.
- **`uv.lock`-pinned `aletheia-nexus[ui,ocr]` wheels**: `packaging/windows/lock_requirements.py` resolves all `cp312`/`win_amd64` runtime and transitive dependencies directly from `uv.lock` with SHA-256 digests, purges stale or drifted wheels from `$OutDir\wheelhouse`, and runs `pip download` / `pip install --no-index --require-hashes --no-deps` (never mutating `uv.lock`).
- **Poppler (`v26.09.0-0`)**: `pdftoppm.exe` and runtime DLLs (SHA-256 pinned in `build_installer.ps1`).
- **Tesseract OCR (`5.4.0.20240606`, UB-Mannheim Windows build, Apache-2.0)**: `tesseract.exe`, all 51 runtime DLLs, `eng.traineddata`, `osd.traineddata`, `configs`, `tessconfigs`, and redistribution notices (`doc/LICENSE`, `doc/AUTHORS`) are pinned by exact version, size, and SHA-256 in `packaging/windows/tesseract_manifest.json` (any unpinned extra DLL or hash mismatch fails the build); `chi_sim.traineddata` (`tessdata_fast`) is verified against its pinned SHA-256.
- The build backend is [setuptools 84.2.1](https://pypi.org/project/setuptools/84.2.1/). Keep only `setuptools-84.2.1-py3-none-any.whl` in `<AssetCacheDir>\build-tools`. The script checks its SHA-256 before use. A missing wheel is downloaded in online mode and stops an offline build. Use a dedicated cache if the digest differs or the directory contains other files. Host setuptools is never used as a fallback.
- **Browser Runtime Omitted Intentionally**: Does **not** bundle the ~700 MB Chromium archive. Installed instances automatically reuse compatible system Edge/Chrome (`>=155`), or users can run `aletheia-nexus.cmd browser-install [--proxy URL] [--mirror-base-url URL]`.

Some Chinese PDFs require character maps under `poppler\share\poppler`. Missing maps can produce a blank page even when the renderer exits successfully. `third-party/pdftoppm.txt` records the renderer’s own version and credits. `third-party/poppler-files.sha256` lists all included Poppler tools, DLLs and character maps.

Installed `third-party/SOURCES.txt` lists upstream projects, versions and hashes. `third-party/tesseract_manifest.json` preserves OCR sources and redistribution notes. `third-party/poppler-data/COPYING*` retains the original data notices from the Poppler archive. Review the redistribution terms of the Poppler binaries and bundled DLLs separately before distribution.

## Build Command
Run from the repository root (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\build_installer.ps1 -OutDir F:\path\to\isolated-build
```

Optional flags:
- `-OutDir <dir>`: Isolated build and output directory (defaults to `<repo>\dist\windows`).
- `-AssetCacheDir <dir>`: Reuse verified downloaded archives and `build-tools` across builds.
- `-TesseractDir <dir>`: Override local Tesseract installation path (default: `C:\Program Files\Tesseract-OCR`).
- `-SkipDownload`: Build completely offline using cached assets and wheelhouse (still enforces all SHA-256, `uv.lock`, and `tesseract_manifest.json` checks).

## Generated Manifests & Artifacts
- `<OutDir>\locked-requirements-cp312-win_amd64.txt`: `--require-hashes` requirements list generated from `uv.lock`.
- `<OutDir>\wheelhouse-lock.json`: Locked wheel filenames and SHA-256 digests matching `uv.lock`.
- `<OutDir>\staging-manifest.json`: Normalized staging manifest recording staged `.dist-info\METADATA` distributions, wheelhouse hashes, asset hashes, and staged `aletheia_nexus` runtime `.py` count/hashes.
- `<OutDir>\installer\AletheiaNexus-Setup-<version>-win64.exe` and `.sha256`.

## Security & Data-Safety Invariants
1. **Non-Admin Default**: `PrivilegesRequired=lowest` with `DefaultDirName={localappdata}\Programs\Aletheia Nexus`, supporting `/CURRENTUSER`, `/VERYSILENT`, and `/DIR=<isolated_path>`.
2. **Environment Isolation**: `launch_workbench.cmd` and `aletheia-nexus.cmd` clear host `PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, and `PYTHONUSERBASE`, prepending only bundled `python`, `poppler\Library\bin`, and `tesseract` to `PATH`.
   The build installs the versioned app from the local wheelhouse, removes host-dependent console launchers and their RECORD entries, and checks the app metadata for a local wheel path.
3. Choose an empty directory for a new installation. Updates check the registered location, launchers and `an-owned-files.txt` inventory. Use a separate empty directory if an unrelated installation, unknown runtime file or junction is detected. Uninstall uses the installation log to remove individual installed files. Unrelated files and generated caches are retained. Keep your library, index and workspace outside application runtime directories. When upgrading R3 or R4 Build A, setup checks both path and SHA-256 for the legacy launcher and installation source record. The current launcher uses neither file. Both may remain after uninstall.
4. **End-to-End Integrity Verification**: Embedded Python, Poppler, Tesseract binaries/DLLs/tessdata, and the wheelhouse are SHA-256 verified before and after staging.
