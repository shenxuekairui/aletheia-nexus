# 溯光 (Aletheia Nexus) Windows Lightweight Installer Packaging

This directory contains the reproducible Inno Setup 6 build pipeline for the lightweight Windows installer of **溯光 (Aletheia Nexus)**.

## Bundled Components (No Chromium Bundled)
- **Embedded Python `3.12.10` (`win_amd64`)**: `python-3.12.10-embed-amd64.zip` (SHA-256 pinned in `build_installer.ps1`) with `python312._pth` configured for isolated `Lib\site-packages`.
- **`aletheia-nexus[ui,ocr]` locked wheels**: Installed offline from the build-time `cp312`/`win_amd64` wheelhouse.
- **Poppler (`v26.09.0-0`)**: `pdftoppm.exe` and runtime DLLs (SHA-256 pinned in `build_installer.ps1`).
- **Tesseract OCR**: `tesseract.exe`, runtime DLLs, `eng.traineddata`, `osd.traineddata`, and SHA-256-verified `chi_sim.traineddata` (`tessdata_fast`).
- **Browser Runtime Omitted Intentionally**: Does **not** bundle the ~700 MB Chromium archive. Installed instances automatically reuse compatible system Edge/Chrome (`>=155`), or users can run `aletheia-nexus.cmd browser-install [--proxy URL] [--mirror-base-url URL]`.

## Build Command
Run from the repository root (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\build_installer.ps1 -OutDir F:\path\to\isolated-build
```

Optional flags:
- `-AssetCacheDir <dir>`: Reuse verified downloaded archives across builds.
- `-TesseractDir <dir>`: Override local Tesseract installation path (default: `C:\Program Files\Tesseract-OCR`).
- `-SkipDownload`: Build completely offline using cached assets and wheelhouse.

## Security & Data-Safety Invariants
1. **Non-Admin Default**: `PrivilegesRequired=lowest` with `DefaultDirName={localappdata}\Programs\Aletheia Nexus`, supporting `/CURRENTUSER` and `/VERYSILENT`.
2. **Environment Isolation**: `launch_workbench.cmd` and `aletheia-nexus.cmd` clear host `PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, and `PYTHONUSERBASE`, prepending only bundled `python`, `poppler\Library\bin`, and `tesseract` to `PATH`.
3. **User Data Preservation**: `[Files]` and `[UninstallDelete]` never touch `library`, `library_state_dir`, `workspace`, or `%USERPROFILE%\.aletheia-nexus` on overwrite upgrade or uninstall.
4. **Asset Integrity**: Every downloaded binary archive (`python-3.12.10-embed-amd64.zip`, `Release-26.09.0-0.zip`, `chi_sim.traineddata`) is verified against a pinned SHA-256 checksum before extraction.
