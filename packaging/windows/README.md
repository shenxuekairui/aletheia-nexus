# 溯光（Aletheia Nexus）Windows 轻量安装包构建说明

[English](README.en.md)

安装向导在点击“安装”前显示中英文使用说明，提醒用户仅将溯光用于有合法访问权限的内容。首次安装和升级沿用同一确认页。

本目录包含 **溯光（Aletheia Nexus）** Windows 轻量安装包的锁定与 Inno Setup 6 构建流水线。

## 打包内容（不捆绑 Chromium）
- **嵌入式 Python `3.12.10`（`win_amd64`）**：`python-3.12.10-embed-amd64.zip`（在 `build_installer.ps1` 中固定 SHA-256），并配置独立的 `python312._pth` 指向 `Lib\site-packages`。
- **与 `uv.lock` 严格一致的 `aletheia-nexus[ui,ocr]` 依赖**：通过 `packaging/windows/lock_requirements.py` 按 `cp312` / `win_amd64` 平台标记直接从 `uv.lock` 解析全部依赖与 SHA-256 摘要，清理 `$OutDir\wheelhouse` 中的陈旧或漂移 wheel，并使用 `pip download/install --require-hashes --no-deps` 严格校验后离线安装（绝不修改 `uv.lock`）。
- **Poppler（`v26.09.0-0`）**：`pdftoppm.exe` 与运行时 DLL（在 `build_installer.ps1` 中固定 SHA-256）。
- **Tesseract OCR（`5.4.0.20240606`，UB-Mannheim Windows 分发版，Apache-2.0）**：`tesseract.exe`、全部 51 个运行时 DLL、`eng.traineddata`、`osd.traineddata`、`configs`、`tessconfigs`、再分发许可 `doc/LICENSE` 与 `doc/AUTHORS` 均由 `packaging/windows/tesseract_manifest.json` 固定版本、文件大小与 SHA-256（拒绝任何未锁定额外 DLL 或摘要偏差）；`chi_sim.traineddata`（`tessdata_fast`）另行校验固定 SHA-256。
- 构建后端固定为 PyPI 的 [setuptools 84.2.1](https://pypi.org/project/setuptools/84.2.1/)。在 `<AssetCacheDir>\build-tools` 中只放 `setuptools-84.2.1-py3-none-any.whl`。脚本在使用前核对 SHA-256，缓存缺失时在线模式下载指定版本，离线模式停止。摘要不符或混有其他文件时请改用仅含正确文件的独立缓存。构建不回退到宿主 setuptools。
- **不捆绑浏览器内核**：默认复用本机兼容的 Edge/Chrome（`>=155`），或由用户按需执行 `aletheia-nexus.cmd browser-install [--proxy URL] [--mirror-base-url URL]`。

部分中文 PDF 依赖 `poppler\share\poppler` 中的字符映射。缺少映射时渲染程序可能返回成功并显示空白页。`third-party/pdftoppm.txt` 保留渲染程序输出的版本和署名，`third-party/poppler-files.sha256` 逐项列出随包的程序、DLL 和字符映射。

安装目录中的 `third-party/SOURCES.txt` 列出上游项目、版本和摘要。`third-party/tesseract_manifest.json` 保留 OCR 来源与再分发说明。`third-party/poppler-data/COPYING*` 原样保留压缩包中数据文件的说明。发布前仍需单独核对 Poppler 二进制及随附 DLL 的再分发条件。

## 构建命令
在仓库根目录运行 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\build_installer.ps1 -OutDir F:\path\to\isolated-build
```

常用参数：
- `-OutDir <dir>`：隔离构建与产物输出目录（默认 `<repo>\dist\windows`）。
- `-AssetCacheDir <dir>`：跨构建复用已校验的下载归档与 `build-tools` 缓存。
- `-TesseractDir <dir>`：覆盖本机 Tesseract 安装目录（默认 `C:\Program Files\Tesseract-OCR`）。
- `-SkipDownload`：完全离线模式，复用缓存归档与 `$OutDir\wheelhouse`，仍执行全部 SHA-256、`uv.lock` 与 `tesseract_manifest.json` 校验。

## 输出清单与产物
- `<OutDir>\locked-requirements-cp312-win_amd64.txt`：含 `--hash=sha256:...` 的平台锁定需求列表。
- `<OutDir>\wheelhouse-lock.json`：对应 `uv.lock` 的 wheel 文件名与摘要清单。
- `<OutDir>\staging-manifest.json`：规范化暂存清单，记录已安装分发版（来自 `.dist-info\METADATA`）、wheelhouse 摘要、外部资产摘要及 staged `aletheia_nexus` 运行时 `.py` 计数与摘要。
- `<OutDir>\installer\AletheiaNexus-Setup-<version>-win64.exe` 及 `.sha256`。

## 安全与数据保护不变量
1. **非管理员默认安装**：`PrivilegesRequired=lowest`，支持 `/CURRENTUSER /VERYSILENT /DIR=<isolated_path>`。
2. **环境隔离**：`launch_workbench.cmd` 与 `aletheia-nexus.cmd` 清空宿主 `PYTHONPATH`、`PYTHONHOME`、`VIRTUAL_ENV`、`PYTHONUSERBASE`，仅将打包内置 `python`、`poppler\Library\bin` 与 `tesseract` 前置到 `PATH`。
   构建时从本地轮包目录按版本安装应用，剔除依赖构建机解释器的控制台启动器及其 RECORD 条目，并检查应用元数据没有残留本地轮包路径。
3. 首次安装选择空文件夹。覆盖前检查注册位置、启动器和应用文件名清单 `an-owned-files.txt`。检测到非本应用目录、运行时目录中未知文件或目录联接时，请保留原目录并选择独立的空目录。卸载由安装日志逐项移除已安装文件，保留无关文件和运行时生成的缓存。不要把文库、索引或工作区放在程序的运行时目录下。从 R3 或 R4 的 Build A 覆盖升级时，安装程序按路径和 SHA-256 识别旧启动器及其安装来源记录。这两个旧文件不参与新版启动，卸载后可能仍保留。
4. **全链路摘要校验**：嵌入式 Python、Poppler、Tesseract 主程序/DLL/语言包、wheelhouse 均在暂存与打包前逐项校验 SHA-256。
