# 溯光 (Aletheia Nexus) local research workbench user guide

[中文主文档](WORKBENCH_USER_GUIDE.md) · English translation

## Working with 0.9.0

- **Switching folders**　Wait for active writes to finish. Use Settings to move the library, library state or workspace. Check the paths on the restart screen, stop the workbench service and start it again. Reloading the tab cannot activate the new paths. Check originals, attachments and history before deciding whether to keep the old folders. The migration records the path mapping.
- **Resuming attachments**　Verification covers the selected files. If other sources require login or still have unresolved links, select the item to continue discovery. Saving and parsing are separate operations. The video check inspects container and payload structure. Verify playback and scientific content separately.
- **Unsearched tables**　Check which budget was exceeded. Byte, cell and evidence character limits are separate. For a character limit, split the table or reduce the number of sheets before attaching it again. Check unsearched data in the original before drawing conclusions.
- **Custom browser**　The path check does not start a browser. On Windows choose the main executable of a trusted Edge or Chrome installation. Startup and session checks happen at runtime. Verify access with the site yourself. Keep blocked verification windows open and keep credentials out of feedback.

## Before you start

This guide covers Aletheia Nexus (溯光) 0.9.0. The workbench uses Chinese labels. Windows users can use the installer. Python package users need Python 3.11 or later. Check the available version on the [releases page](https://github.com/shenxuekairui/aletheia-nexus/releases) or [PyPI](https://pypi.org/project/aletheia-nexus/).
Scientific extraction still has limitations in chart relationships, omissions, and condition assignment. Passing UI engineering checks does not establish scientific accuracy.
The latest ten-paper workflow comparison, historical reuse, source review, and statistical boundaries are documented in the [scientific comparison report](V08_TEN_PAPER_COMPARISON.en.md).

For your first session, import one local PDF, open the original, parse it and try a search. See the [earlier workflow observations](archive/WORKBENCH_USABILITY.md) for background.

## Installation and first launch

### Windows installer

1. On x64-compatible Windows, download `AletheiaNexus-Setup-0.9.0-win64.exe` and its matching `.exe.sha256` file. Open PowerShell in the download folder and run `Get-FileHash -Algorithm SHA256 .\AletheiaNexus-Setup-0.9.0-win64.exe`. Compare the hash with the digest in the checksum file. If they differ, stop and check the source of the download.
2. Choose the current-user installation. Use a dedicated empty folder for a fresh install. Keep the library, index and workspace outside the program folder. The installer includes Python 3.12, Poppler and Tesseract with English and Simplified Chinese data.
3. Open 溯光（Aletheia Nexus） from the Start menu. Leave the service window open. The workbench opens in your browser at `http://127.0.0.1:8080` by default. Use the same shortcut to restart the service.
4. Open 设置 → 默认参数与环境诊断 to check local dependencies. Browser-assisted acquisition requires a compatible Edge or Chrome version 155 or later. The installer omits Chromium. To download a separate runtime, open PowerShell in the installation folder and run `.\aletheia-nexus.cmd browser-install` with internet access. In that folder, use `.\aletheia-nexus.cmd` for the `aletheia-nexus` commands in this guide.

**Upgrades and removal**　Wait for tasks to finish, record and back up the library, index and workspace, then stop the service. Upgrade in place if Setup recognizes the existing installation. If prompted for an empty folder, keep the old folder intact and choose a new one. Verify the three data locations and open an existing paper and attachment after upgrading. Uninstalling removes recorded program files. You can reuse separately stored data after reinstalling.

### Python package or source checkout

Use a virtual environment. Once PyPI lists the target version, run the following commands. For a source installation, replace the first line with `python -m pip install -e ".[ui]"` in the project root.

```powershell
python -m pip install "aletheia-nexus[ui]==0.9.0"
aletheia-nexus ui
```

For MCP, use the `[ui,mcp]` extras. The Windows installer does not include MCP. The Python `[ui]` extra installs Playwright without downloading a browser. AN checks for an existing Edge, Chrome or AN browser runtime.

### Before downloading

Institutional access still requires a valid, lawful session. Users perform login and verification; AN does not automatically bypass them.
Attachment download URLs may require separate login or verification: being able to open the main article does not mean SI access is cleared.
Public ACS supplements can use official Figshare manifests after parent DOI/title and file-checksum checks, without opening a browser. The existing native PMC route retains priority. Explicit supplementary metadata and links on official pages are also recognized. Missing manifests, identity conflicts or institutional-access requirements retain diagnostics and the existing page/authorized-browser fallback; automatic delivery is not guaranteed. See [native SI capability and observations](archive/SI_NATIVE_ACQUISITION.en.md).

**Reading attachment results**　When all selected files and their receipts pass verification but some other sources could not be checked, the task shows completion with a coverage notice. Open the files directly or select that paper in recovery to continue searching. Default recovery skips verified deliveries. The per-paper record retains the strict `PARTIAL` status and reports delivery separately in `task_status`. Missing files, failed inventory writes, damaged files and ownership conflicts still require attention.
If a task still requests login or verification, keep the relevant AN browser page open and complete the requested action.
For Python installations, local OCR requires `[ui,ocr]`, Poppler, Tesseract and the relevant language data. RapidOCR requires a separate `image-ocr` installation.
Original-page images also use the existing Poppler installation. Opening a complete browser PDF and downloading the original file are separate actions.

Use `--port 8098` to avoid an existing service, and `--no-open` to prevent automatic browser opening.
`--workspace` sets the directory for settings, tasks, caches, parse snapshots, and results. Its default is
the saved location or `.aletheia-nexus/workbench/` beneath your home directory. Only one task-manager process may use a workspace at a time. Restart the service after closing it; reinstalling is unnecessary.
The workbench binds only to `127.0.0.1`; there is no public-network or multi-user mode.

An existing AN library can be used directly as the root, without downloading again. Manage locations as described below.

## Data storage management

Open 设置 → 三类目录与迁移 to check the current library, index and workspace paths.

| Data | Default without saved preferences | Purpose |
| --- | --- | --- |
| Library | `~/.aletheia-nexus/library` | PDFs, SI, other literature files and per-paper tags |
| Library index | `<library>/.an-workbench` | `library.json`, collections, classifications, tags, views and operation records; still JSON |
| Workspace | `~/.aletheia-nexus/workbench` | Settings, tasks, parse snapshots, research results and runtime data |
| Path preferences | `~/.aletheia-nexus/storage-paths.json` | Independent location pointers and relocation mappings |

`~` represents your home directory. Use `$env:USERPROFILE` in Windows PowerShell or `$HOME` on Linux and macOS. Explicit arguments take precedence over saved locations, then defaults. Use `--library-state-dir` to select a separate index directory.

Enter the new absolute path in 新目录完整绝对路径 under the location you want to change. A new folder can be created there.

- Leave 迁移并逐文件核验已有数据（推荐） checked to copy and verify every file while keeping the original folder. An index inside the library moves with it. A separate index remains independent.
- Clear that checkbox to start with an empty folder. Existing data stays in the old location. An empty index or workspace will have no previous records.

Review your choice, then click 切换并应用 for that location.

Targets must be empty and must not overlap current data folders. Files are never overwritten. Wait for queued, running, paused or interaction-waiting tasks to finish. Failure keeps the previous location active; partial copies may remain in the target, so retry with another empty folder. Other processes must not modify the data during copying.

After a switch the current session stops writing. Stop the service and restart from the Start menu or run `aletheia-nexus ui`. Remove or update old `--library`, `--workspace` and `--library-state-dir` arguments because they override saved paths. Restart after each move. Historical research files retain their original bytes. Recorded mappings locate the new copies.

**If your library looks empty after upgrading**, check all three paths. On first launch without a saved workspace, AN looks for a legacy `.aletheia-nexus/workbench/settings.json` in the current directory. For custom locations, stop the service and open PowerShell in the installation folder. The example assumes the original index is inside the library. Substitute your existing paths and add `--library-state-dir` with the old index path if it was separate.

```powershell
.\launch_workbench.cmd --library "$env:USERPROFILE\AN-Library" --workspace "$env:USERPROFILE\AN-Workspace"
```

Python package users can replace `.\launch_workbench.cmd` with `aletheia-nexus ui`. A successful launch saves the locations. Verify the original library before deciding whether to migrate it.

On Linux/macOS use `aletheia-nexus ui --library "$HOME/AN-Library" --workspace "$HOME/AN-Workspace"`.

When a model is first needed, open 设置 → API 密钥管理 and enter a new key and the official base URL,
and click “保存 API 配置” (Save API configuration). By default the key is used only in the current process. Leaving it blank retains the current key, whose value is never displayed.
Windows optionally supports storing it in the user credential manager for this workspace. Other platforms use the session or environment variables;
`DEEPSEEK_API_KEY` and `DEEPSEEK_BASE_URL` are also supported. Presets, tasks, logs, and exports do not contain keys or cookies.
“检查连接（仅列模型，不发论文）” (Check connection without sending papers) only queries the model list. It neither saves newly entered settings nor generates scientific content.
Wait for running tasks before changing configuration. Configuration alone does not verify authentication, balance, or model permissions.
Each remote workflow still needs its own authorization. Launching the application, browsing a library, parsing, and keyword search do not call a model by default.

New workspaces use the starting defaults below. Upgrades do not silently overwrite explicitly saved global settings or named presets.
New ordinary UI research tasks default to reading followed by assembly. Loaded tasks retain their strategy; legacy tasks omitting it still use direct single-pass extraction, as described under “AI research, results, and revisions.”

| Setting | New-workspace default |
| --- | --- |
| Acquisition sources | Public sources first, then institutional-browser fallback if unsuccessful; an environment API key does not automatically enable official API acquisition |
| Browser | Visible and interactive, using an independent AN session, selecting an available runtime automatically and following the system proxy |
| Login and verification | A wait of zero seconds is indefinite. You can disable automatic checking in advanced options. Resume explicitly paused tasks manually. |
| Batch scheduling | One second between ordinary papers; CNKI intervals and failure backoff follow the existing supported parameters |
| SI and parsing | Attempt SI; automatically parse successful main PDFs and linked PDF SI using native text first, without forcing replacement of old versions |
| File naming | Year, journal and Chinese title, falling back to the original title when a translation is unavailable. You can choose to retain the original title. |
| OCR and model fees | OCR off; title translation on import/acquisition off. AI input organization, title translation, and scientific analysis each require separate authorization |

Detecting Playwright only establishes that the Python dependency exists. It does not establish successful browser startup or institutional/publisher permissions.
Public-source success need not launch an institutional browser. Access blocks retain their actual failure status.

## Home page and in-application instructions

The application opens on Home. Based on the current library and real task records, it shows paper counts, linked SI, parse coverage,
the current selection, recent tasks, and saved results. An empty library presents starting actions rather than invented demonstration papers.
Home links directly to acquisition, library, search, and research. The selection list, task center, and settings are available at the upper right.

Choose 操作指南 in the navigation panel for offline guidance on acquisition, library management, parsing, search, AI research, results, recovery and settings. Filter chapters with keywords such as SI, 授权 (authorization), 回滚 (rollback) and 原页 (original page).

For first use, import one paper, open its original, add a tag, parse, and search before creating a research plan.
Local plan creation does not call a model. Title translation, model planning, and research execution separately confirm actual outgoing content and cost.

## Independent SI without the main text

Open 获取论文 → 独立 SI 获取池 and enter one DOI per line. Check the file count, per-file MiB limit and session under 更多 SI 获取选项. Click 启动独立 SI 获取. Follow progress in 任务中心 and return to the SI pool to review saved attachments.

This entry defaults to public native routes: applicable PMC metadata/XML, official ACS/AIP/Royal Society/Taylor & Francis Figshare manifests, and explicit links on official article pages. It does not download the main text or call AI. Access failures and identity conflicts remain explicit; they do not prove absence of SI. Peer-review files are excluded by default and retain their own role when explicitly included. Source data and reporting summaries also remain distinct.

Independent SI follows the browser policy on the acquisition page. With browser access enabled, select 浏览器会话 and optionally enable 自动检测人工验证完成. A wait of zero seconds is indefinite. A positive value limits the wait. Leave the page open after login. AN checks the page and file source, DOI, format and size. Public-only mode disables the browser session and interaction controls.

Files live under `<library>/SI/independent/`, with DOI-linked provenance, known title, declared/detected format and hashes. They initially show “尚未关联正文” (not linked to a main paper). A standalone SI PDF is not registered as an ARTICLE or sent to article parsing. Records survive restarts and library-folder migration.

After importing a real main paper, select an attachment and “关联到同 DOI 正文” to link it to the same-DOI paper. Successful normal main-text acquisition also attempts to link cached independent attachments. DOI, available title constraints and hashes are checked again; independent originals/receipts remain intact and a normal linked copy is created. Linked PDF SI can be parsed with the paper; archives are not extracted or executed. Association evidence is not human verification of scientific content.

The CLI shares this service and saved path preferences:

```powershell
aletheia-nexus si acquire 10.1063/5.0334034 --library "$env:USERPROFILE\AN-Library"
aletheia-nexus si acquire 10.1039/d4cc01176g --browser --browser-profile human-handoff --library "$env:USERPROFILE\AN-Library"
aletheia-nexus si list --pending-only --library "$env:USERPROFILE\AN-Library"
aletheia-nexus si attach --main-pdf "$env:USERPROFILE\AN-Library\real-main-paper.pdf" --library "$env:USERPROFILE\AN-Library"
```

`acquire` accepts multiple DOIs. `--title` constrains a single DOI only. Defaults are 20 files per paper and 100 MiB per file; use `--max-files`, `--max-bytes`, `--timeout` and optionally `--include-peer-review`. Repeat `--attachment-id` on `attach` to select files, or omit it to link all matching DOI entries. All three commands accept `--library-state-dir` and do not rewrite saved path preferences. Repeat acquisition checks current manifests and local hashes before reuse. Partial failures or caps preserve successfully saved files.

**Individual SI files larger than 100 MiB are skipped by default.** When an official manifest provides the size, the file is skipped before requesting its body. Unknown sizes remain subject to response-header and streamed-byte limits. Each skipped file records `SKIPPED_TOO_LARGE`, its name, known byte size, configured limit, and source; this is distinct from a network failure or complete delivery. The task center exposes these reasons in attachment details, while other delivered files remain intact. To request a large file, explicitly raise the UI per-file MiB cap or use `--max-bytes 268435456` (256 MiB) and acquire again. DOI, format, origin, and checksum checks remain in force.

CLI `--browser` explicitly enables an AN session, selected with `--browser-profile` and optionally `--browser-channel`. Its default `--interaction-policy wait --interaction-timeout 0` retains the page, waits and automatically continues after verified clearance; Ctrl+C cancels. Unattended measurements can explicitly select `--interaction-policy skip` to record manual gates and continue the batch. That measurement does not establish failure after human clearance. MCP independent-SI approval remains limited to public HTTP.

The SI CLI defaults to Edge (`msedge`). If the local system proxy is unavailable, `--direct-connection` selects a direct connection for this browser invocation without changing Windows proxy settings. An already open session with different network settings is not silently changed; select another named session. For example:

```powershell
aletheia-nexus si acquire 10.1021/acsomega.4c08274 10.1063/5.0334034 --browser --browser-channel msedge --browser-profile si-edge-direct --direct-connection --library "$env:USERPROFILE\AN-SI"
```

The browser reads official public Figshare and PMC identity evidence. PMC/JATS and publisher manifests are reconciled so a video-only route does not hide an appendix PDF; identical same-role bytes become one library entry. Parent DOI/title/version, official origin, file ID/name/bucket, size and MD5 gates remain intact. No main PDF is required, and CAPTCHA answers are never supplied automatically. COMPLETED means the files found within this acquisition scope were processed, not that every possible attachment was exhaustively proven. See the [latest completeness correction](archive/SI_COMPLETENESS_20261130.en.md).

Existing main-text/SI acquisition still requires a real verified main text. A failed normal main-text job does not automatically become an independent SI job. See [independent SI observations](archive/SI_INDEPENDENT_20261104.en.md).

Main-text coupling and independent SI share discovery, delivery, validation and outcome rules. Recognition includes explicit official article links, download buttons, associated structured attachments, bounded directory expansion and official repositories. Files undergo size, format, checksum and provenance checks. Bound attachments retain parent PDF and source-record hashes. Successful, untruncated empty discovery displays `SI_NOT_FOUND`; a valid main text can complete normally. Failed checks, truncation, manual gates and oversized files remain distinct. See [general SI pipeline and real coupling](archive/SI_GENERAL_PIPELINE_20261130.en.md).

To keep an existing dedicated AN window active, run `aletheia-nexus browser-awake --profile human-handoff --stop-file "$env:USERPROFILE\AN-awake.stop"`. That file must not already exist; create it to stop the helper while leaving the browser open. The helper maintains AN page debugging lifecycle, without navigation, Edge sleep-preference changes or launching a missing browser. It works while both helper and browser remain running.

## Acquiring papers

1. Open 获取论文 → 论文获取. Paste DOIs or Chinese or English titles, or upload a TXT, CSV or JSON list. Set batch categories and tags if needed, then click 解析预览.
2. Check identity, category and tags for each row. Use the edit icon for one paper or select multiple rows and click 批量设置选中行分类/标签. Preview again after changing the input.
3. For a title without a DOI, choose 检索消歧 when prompted. If several candidates appear, compare titles, authors and sources before choosing 确认是此论文. Chinese titles may use the CNKI bibliographic route subject to your permissions.
4. Choose 同步获取补充材料 (SI) for supplements and 入库后自动本地解析（零费用） for local parsing. Translating titles through an external model requires separate review of the data sent and the cost limit.
5. Expand 更多高级选项（浏览器接管、SI 上限与命名模板）. For public sources only, choose 仅使用公开免费渠道（不启动浏览器）. For institutional access, allow the AN browser and check 浏览器会话.
6. Click 启动获取任务. Follow progress below the form or inspect individual results in 任务中心.

### Progress on this page and login handling

Progress appears below the acquisition form. Closing or reloading a tab leaves background work running. Reopen 任务中心 to check progress. If the service stops, unfinished tasks may be marked interrupted. Inspect saved results and checkpoints before choosing a recovery scope.

New workspaces allow a dedicated visible AN browser by default. Check local dependencies in 设置 → 默认参数与环境诊断 and confirm 浏览器会话 in the form. New workspaces use `human-handoff`. Existing workspaces may have another session. Changing sessions does not transfer login data and may require another login.

- **Waiting for you.** Complete institutional login, CAPTCHA or multi-factor verification in the appropriate AN window. Keep the paper or attachment page open. With 自动检测人工验证完成 enabled, AN rechecks the page. If automatic detection is off, use 立即重新检查 to request a check. The check still has to succeed.
- **Paused.** Resume manually. You can select 跳过当前论文 to skip a paper or cancel the task. Zero seconds waits indefinitely and a positive value sets a time limit.
- **Attempt finished.** 继续后续论文 proceeds to the next paper. To retry the current one, wait for the batch to end and open 部分失败重试 / 补 SI.

Pause and cancellation take effect at safe boundaries; transfers and authorized model requests already started may still finish.

Main-text progress counts paper requests; attachments and parsing count actual files, so a paper may have several SI files.
With SI enabled, successful main-text verification continues into multi-file attachment collection. Supported formats include PDF, DOC/DOCX, XLS/XLSX, PPT/PPTX, RTF, OpenDocument, CSV/TSV, text, ZIP/GZIP/RAR, Python source and applicable image/audio/video formats including MPG/MPEG. Saving a file does not imply content parsing: only PDFs with the SUPPLEMENT role enter existing PDF SI parsing. Source data, peer-review files and reporting summaries retain separate roles. When a strong content signature contradicts the filename, save with the actual format while retaining the declared format and source record; file bytes are not rewritten.
The advanced SI file limit defaults to 20 and allows up to 100; the per-file byte cap is separate. More discovered files or explicitly unsupported attachments keep coverage incomplete. Adjust limits and use SI-only recovery; successful files are reused after source/hash checks. Archives are not extracted and files are not executed. See [SI rules, publisher adapters and observations](SI_PUBLISHER_COVERAGE.en.md).
“All main texts verified” does not mean the task is finished: check translation, naming, or parsing and wait for its terminal state.
After each paper's main-text and SI attempts, the selected workflow translates missing titles, synchronizes main/attachment naming, and parses before starting the next paper.
These postprocessing failures retain their reasons without turning an already verified main text into an acquisition failure.
Even if the main text is verified and all physical pages have parse coverage, genuine warnings may make parsing and the overall task partially complete.
Inspect main text, SI, page coverage, and warnings separately. Do not download a verified main text again merely to clear the aggregate status. Page coverage is not scientific extraction accuracy.

Automatic title translation shares the **whole batch's** cost and request caps. Immediate per-paper translation usually needs at least one request for each new title, and retries also count;
for example, twenty allowed requests cannot cover twenty-five entirely new titles. Cached and protected translations need no new model requests, and the software does not silently increase the budget.
Unknown cost retains a reservation and blocks further new translation requests. Existing cache remains usable, naming can fall back to original titles, and source files/completed results remain preserved.

If the UI says “Main text succeeded; attachments need separate human login or verification,” complete it on the retained attachment page and keep that paper's article page open.
Attachment URLs may differ; neither an open main text nor an earlier login proves attachment verification. The software does not solve CAPTCHA automatically.
While the task is waiting, complete the action on the relevant page and wait for automatic detection or click 立即重新检查. If the task has ended, select the paper in the recovery preview. AN rechecks and reuses verified articles. The site may still restrict access. A “not found” result only describes the supported sources checked in this attempt. You can link a local attachment from paper details.

### The article opens, but the PDF has not been saved

Article pages, main PDF pages, and SI downloads may require separate login or verification. After verifying the article page,
check newly opened PDF or attachment pages for their own prompts. Reading the article does not establish that PDF transfer or attachment verification is complete.
Keep the article and related PDF/verification pages in the current AN browser session. Do not close the whole group or browser before retrying.

“阅读器已响应，PDF 尚未交付” (Reader responded; PDF not yet delivered) means the program received a PDF-reader page but has not obtained a verifiable PDF file to save.
It is not download success, nor does that message alone prove an authorization problem. Original diagnostics remain available for troubleshooting.
Only after receiving the file and verifying source identity does the main text display “来源已验证” (Source verified).

If the current attempt is still waiting, follow the selected automatic recheck or manual continuation policy. If it has failed,
complete the required page actions, wait for the task to reach a terminal state, and use the entry below to retry only that paper.
Manually saving a reader PDF does not automatically create a verified acquisition result. Import it under the source-record and local-import rules if needed.

### Retrying unsuccessful papers and retrieving missing SI

1. In acquisition progress click 部分失败重试 / 补 SI, or choose 前往获取页恢复重试 / 补 SI in 任务中心. For completed tasks choose 核对证据 / 检查 SI.
2. The preview checks local files, source records and the inventory. If you restored files, click 重新核对磁盘证据. Compare previous saves, files currently reusable and files still needed. Resolve conflicts by checking the originals and source records.
3. Select the papers to retry. For article tasks use 仅选缺失 SI for missing attachments or 仅选正文失败 for failed article downloads. In standalone SI recovery, papers with all selected attachments verified and only additional sources left to check start unchecked. Select them to continue searching online. An empty selection keeps submission disabled after a refresh.
4. Confirm the scope and count, then click 提交所选恢复任务. If submission reports that the attachments have been restored, refresh the disk evidence before deciding whether to search further.

With a verified main text and valid checkpoint, SI retrieval reuses the real engine's identity verification and main-text reuse rather than downloading the main text again.
After renaming or moving the main text, unique location still requires both PDF and source-record hashes; file existence alone is insufficient.
The original SI service checks and reuses existing attachments. Not-found, partial-failure, and incomplete-coverage outcomes remain explicit.

The original task remains in history. Check the browser session when the form offers a choice. Article retries use a separate checkpoint.
Paid title translation is not enabled again by default. Re-enabling it requires renewed titles-only transmission and cost authorization.

The same batch cannot be retried concurrently while its original task runs. With a missing checkpoint or nonunique source verification, older successes are marked for review;
they are not silently redownloaded from their old status. Restore the original materials or explicitly create a new acquisition request.

### Manual and model-assisted normalization of arbitrary text

Paste a list containing numbering, explanatory paragraphs, category headings, or citations, then organize it into per-paper acquisition previews.
**Organizing input, accepting it, and starting acquisition are three separate steps.** Organization does not download papers or automatically create category directories.

Without a model, click “解析预览” (Preview). Edit the source text as needed, using one DOI or full title per line,
and use the grouped headings, `分类=...`, and `标签=...` syntax below to specify organization. Manual preview makes no remote model call and incurs no model fee.
Local rules recognize explicit input rather than inferring scientific categories. Check that irregular citations or commentary were recognized as papers correctly.

For messy input requiring model-assisted splitting, use “AI 智能整理清单” (Organize input with AI):

1. Review the pasted text to send, model, and cost cap, then explicitly authorize the request. Only this pasted text is sent;
   selecting a library does not upload PDFs or the entire library. Normalization consent does not authorize later title translation or AI research.
   For a long list, review the suggested batch settings and cost limit. Check the authorization again after editing the input or settings.
2. View progress and returned cost records in the task center. Closing the page does not revoke an issued request. Check unknown costs first;
   do not treat them as zero or repeatedly click Retry.
3. Check each DOI, complete original title, matching source-text location, category, and tags. Model suggestions do not verify paper identity,
   and an absent DOI suggested by a model is not established. Existing title resolution and main-text source verification still apply.
4. “采用并预览” (Accept and preview) transfers results into the existing acquisition preview. If the source text or current draft changed while waiting, resolve the version conflict first;
   do not overwrite new input with an old result. The original text remains the checking reference.
5. Continue editing categories, tags, and acquisition inclusion in the per-paper preview; check enabled counts and duplicate conflicts, then start acquisition separately.

Use the edit icon at the end of a row to adjust its category and tags. The batch default applies only to rows that inherit it. Choose 保存当前为预设 to save options for reuse. Paid authorization is excluded from presets.

Review explicit source groupings and model-suggested categories separately; a suggestion is not a user-confirmed directory.
After accepting a preview, choose existing categories, new subdirectories, or restored inheritance. **Root directory** explicitly means no category subdirectory;
**No tags** explicitly means no tags. Neither means a blank that later inherits defaults again.

Different papers in a batch may use different categories. A paper still has one primary storage location. Use multiple tags or fixed research collections
to include it in several research scopes. Duplicate identities proposed in different directories become conflicts rather than duplicate downloads or main-text copies.

A failed model request does not start acquisition. If a result arrived but could not be accepted, first correct or reselect the existing preview locally,
avoiding a repeated paid request for a local organization issue. Programmatic integration is described in the [normalization API notes](archive/WORKBENCH_NORMALIZATION_API.md).

### Saving papers in a batch to different categories

An already grouped A–D list of twenty-five papers can be pasted as a whole. Group headings are not papers, and numbered DOIs are not mistaken for titles without DOIs.
Groups read explicitly supplied directories and tags only; no AI or content-based category inference is involved. First confirm that preview finds twenty-five papers,
then check group categories, tags, and duplicates before starting.

The following demonstrates input syntax only. These DOIs are placeholders, not downloadable papers; replace them with your own:

```text
A. 电合成/羧酸还原 | 标签=待读,羧酸
1. 10.1234/example-a01
2. 10.1234/example-a02

B. 电合成/醇氧化
标签=待读,醇
3. 10.1234/example-b01

C. 表征方法
4. 10.1234/example-c01 | 标签=方法参考

D. 待整理
5. 10.1234/example-d01 | 分类=/ | 标签=[]
```

Papers inherit their group settings; explicit inline settings override the corresponding group fields. Fields without group settings inherit the defaults in the right-hand form.
The final paper above explicitly uses the library root and no tags, even if default category or tags have values.

Other explicit formats are supported:

- Bracketed categories, such as `[电合成/羧酸还原]`; a heading may include `| 标签=待读,羧酸`.
- Markdown hierarchy: `## 电合成` followed by `### 羧酸还原` produces relative directory `电合成/羧酸还原`.
- No groups: one `DOI | 分类=电合成/羧酸还原 | 标签=待读,羧酸` per line. Tabs may also separate fields.

`分类=/` or `分类=根目录` explicitly selects the library root. `标签=` with nothing after the equals sign, `标签=空`, `标签=[]`, and `标签=无标签`
all explicitly mean no tags. Omit the whole field to inherit. `分类=` cannot be empty; omit it to inherit the category.
Inline tags replace group tags. Directories are always relative to the current library;
absolute paths or `../` cannot escape it. Syntax/directory errors report line numbers, and an invalid group does not silently inherit the preceding group.

### Selecting and batch-editing after preview

The checkboxes on the left control both batch editing and which papers to acquire. Select the rows to edit, choose 批量设置选中行分类/标签, then click 应用安排. If you cleared other rows to edit one group, reselect any papers you still want to download before starting.

Categories can retain per-paper settings, restore default inheritance, use one explicit relative category, or explicitly select the root. Tags can retain settings, restore inheritance,
replace, append, remove, or clear. Append/remove uses each paper's actual current tags, preserving per-paper differences. Applying it creates an independent override;
later default-tag changes no longer alter that row. Choose inheritance if it should continue following defaults.

| Intent | Setting to use | Effect of later form-default changes |
| --- | --- | --- |
| Follow this batch's default category or tags | Inherit defaults | Affects rows still inheriting |
| Keep a paper's independent category or tags | Per-paper override / explicit value | Does not change that override |
| Store at library root | Explicitly choose root | Does not restore the default category |
| Give this paper no tags | Explicitly clear tags | Does not restore default tags |
| Leave this field unchanged in this operation | Retain per-paper settings | Retains its inheritance or override mode |

Blank input must not simultaneously mean both inherit and clear. Use explicit root/no-tag actions and verify actual preview categories and tags.
To change a DOI or title, edit the input and click 解析预览 again. Check the selection, categories and tags again.

Identical identities with identical settings are reported and deduplicated. The same DOI in different categories or with different tags is explicitly a conflict,
not silently resolved by taking the first, merging tags, or downloading two copies. Retain the correct settings, disable duplicates, then check enabled counts.
Editing a DOI or accepting a title candidate after preview can introduce duplicates, so Start checks again. Input deduplication does not replace verification of existing files.

### Browsing categories and creating subdirectories

Click 选目录 beside the batch or import category, or 浏览/新建目录 in the category and tag dialog. In 选择或新建分类目录, search for a category, select it and click 使用此分类.

To create a category, select a parent, enter one child name and click 新建子目录. This creates the directory. Click 使用此分类 to apply it to the form. Create nested categories one level at a time. Choose 文库根目录 to use the library root.

The tree enumerates directories within the current authorized library only and does not read PDF content. `SI/`, `json/`, internal-data directories, symlinks, and Windows junctions are not categories.
The default limits are 1,000 displayed directories including root, 24 levels, and 20,000 examined entries. Reaching a limit explicitly reports an incomplete listing.
For many directories, enter and validate an existing relative path directly. Search covers loaded directories only, not unenumerated portions.

Successful title resolution is not successful PDF acquisition. Only main texts verified by the existing trusted engine show “来源已验证” (Source verified).
Automatic SI supports explicit official attachment links on DOI-matching pages. PDF SI is stored with an explicit parent as a locally declared identity,
not presented as main-text verification. SI failure does not invalidate a verified main text. See
[acquisition and SI support](archive/WORKBENCH_ACQUISITION.md) for coverage.

Main texts are flat within each category; attachments share its SI directory:

```text
文献库/羧酸还原/
  2026-期刊-论文甲.pdf
  2025-期刊-论文乙.pdf
  SI/
    2026-期刊-论文甲__SI-01.pdf
    2026-期刊-论文甲__SI-02.xlsx
    2025-期刊-论文乙__SI-01.pdf
  json/ ...原始来源与独立标签记录...
```

Filenames do not establish linkage; parent identity and hashes link main text and SI. Each category has its own `SI/`.
Research-report abstracts, source data, peer-review files, and actual SI are registered separately.

## Organizing the library and batch Chinese naming

“文献库” (Library) imports PDFs/folders, selects existing roots, and searches original titles, Chinese translations, display names, DOIs, and filenames,
with category, AND/OR tag, fixed-collection, and untranslated filters. Double-click a paper for metadata, attachments, provenance, and PDF.
Parse status filters include complete, partial, failed, and unparsed, and are restored with saved filters.
Expand “来源、缺失文件与重复副本诊断” (Source, missing-file, and duplicate diagnostics) below the list to inspect actual problematic paths and reasons without a terminal.

Multiple automatically verified main-text sources sharing both DOI and PDF fingerprint display as one paper by default. Different PDF versions and locally declared sources are not merged.
Original source IDs, files, parse versions, and each source's SI remain intact. Double-click to inspect each source, or switch to per-source rows.
Directories, tags, and collections filter original sources before display grouping. Selecting a row includes only explicitly matching sources, not other unselected copies.
When new parsing, local planning, or remote planning selects several sources from the same group, choose the one actually intended for this run, with path, authors, parse status, and attachments shown.
A single selected source or unrelated papers require no extra choice. Canceling creates neither a task nor model calls and leaves the selection list and history unchanged.

The header checkbox or “全选当前页面” (Select current page) selects only that page. “加入全部筛选结果” (Add all filtered results) handles all matching papers and displays the actual count.
“加入选择清单” (Add to selection list) adds checked papers to a global list for accumulation across pages, deduplication, removal, collection saving, parsing, or research.
“解析已勾选” / “检索已勾选” (Parse/Search checked papers) operates on the current table checks without changing the cross-page selection list; the UI displays both scope counts separately.
Apply search with Enter. Clear filters to see the full library again, and refresh/apply filters after material changes.
Selecting papers does not mean all attachments are automatically uploaded. Confirm main-text/SI scope before AI execution.

Five concepts are stored separately: original bibliographic title, model/human Chinese translation, custom display name, physical filename, and category directory.
Changing a display name is not a disk rename. Tags are mutable metadata; collections hold explicit members, saved filters hold conditions, and views hold presentation choices.
Changing collections or tags does not change historical research inputs.

### Adding Chinese titles directly

Check one or more papers in the library and click “补中文标题” (Add Chinese titles), without opening batch rename.
The untranslated filter finds papers lacking translations. Paper details offer the same action.

- For one paper, enter a title directly under “手动填写 / 修改（不联网）” (Manual entry/edit, offline), check it, and save. For multiple papers, select individual items there to fill them in.
- Batch mode defaults to filling missing Chinese titles only and retaining existing translations. Inspect processing, cache-reuse, and outgoing counts. Human-edited or confirmed translations remain protected.
- For model use, review the model and request/cost caps, authorize only these original titles, then start translation/cache reuse. PDFs, body text, and the whole library are not sent; an entirely cache-reusable batch needs no paid-request authorization.
- Save parameters as a title-translation preset. Loading one or changing scope requires renewed transmission consent. Model, timeout, interval, and cache-retranslation controls are advanced.

The dialog shows translation status; the task center shows per-paper results, cache, and cost records. Closing it does not cancel submitted tasks.
For failure or unknown cost, inspect the cause before retrying repeatedly. Human translations added while queued or running are protected from model overwrites.
Saved titles update the library display. Original titles, document identity, PDF bytes, and physical filenames remain independent.
To use a translation as a disk filename, preview and execute an actual file operation in “整理已勾选文献” (Organize checked papers).

New-workspace acquisition naming defaults to year-journal-Chinese title, falling back to the original title without automatically buying a translation.
The naming list includes year-journal-original title; actual templates can be edited, named, and saved. Existing global preferences are not silently overwritten.
Only name presentation removes known paired formatting tags such as `<sup>` and `<sub>` and decodes entities: `Ti<sup>3+</sup>` becomes `Ti3+`,
and journal `&amp;` becomes `&`. Scientific text inside tags remains, and mathematical comparisons are not broadly stripped.
This does not change original titles, human translations, or translation cache; it triggers no retranslation or automatic file organization. Preview and execute renaming for existing names explicitly.

### Importing existing materials and explicitly linking SI

Open 获取论文 → 本地 PDF 导入 and enter the destination category and initial tags. Use 选择或拖拽本地 PDF（支持多选） to select or drop one or more PDFs. The limit is 200 MiB per file. Review the staged list and use 清空列表 to start over if needed. Click 开始导入文库 and check the result in the task center.

Browser uploads include only the selected PDF files and cannot read neighboring source JSON files. AN checks the PDF structure and records a locally declared identity. To retain existing AN verification and history, open the original library, index and workspace.

Link existing SI as follows:

1. In 文献库 open the parent paper, check its title and DOI, then expand 导入关联 SI / 附件（存入同分类共享 SI/）.
2. Set 附件角色 first and optionally enter 附件备注名称. Roles include supplements, data, code, corrections and other attachments.
3. Click 选择附件. Selecting a file starts upload and verification automatically. After the success message, reopen the paper to confirm the association.

Copies are stored in the unique `SI/` directory for the main paper's category, using its actual base name and sequential attachment numbers; extensions are retained.
Repeated import of the same attachment reuses a verified record. PDF SI can then be parsed, searched, and selected for research with the main paper.
Verified XLSX, CSV and TSV tables support cell-level source checks. Review coverage notices and inspect any skipped content in the original files.
The local attachment limit is currently 200 MiB, accepting supported document, data, image, and media types. Attachments are not executed and archives are not unpacked.

Ordinary PDF/folder import cannot turn known SI into an independent main paper. If provenance already names another parent,
the workbench rejects reassignment and explains why. Choose the correct parent; renaming files or overwriting provenance is not a linkage repair.
Separate main articles from attachments before uploading. When a task shows partial completion, check each item.

### Tags, groups, and library-wide changes

“标签与分组” (Tags and groups) adds/removes free tags on the current selection list and maintains optional groups.
Typing a tag suggests existing tags; Enter creates one. Multiple selection and comma-separated batch input are supported.
Library-wide tag rename/delete affects all relevant papers in the current library and updates tag conditions in groups and saved filters.
Renaming can merge with an existing tag. Deletion does not alter PDFs, immutable provenance, fixed collections, or historical task snapshots.

Before executing, check whether the scope is the current selection or the whole library. Deleting a tag used in a saved filter reduces its constraints
and can broaden future matches. Inspect that filter again before creating a new research material list.

### Managing fixed collections, saved filters, and tag groups

The library toolbar's “管理集合 / 筛选 / 分组” (Manage collections / Filters / Groups) maintains these separate membership, filtering, and tag-organization objects.
For a fixed collection, use current table checks or the global selection list to replace, append, or remove members.
Preview old/new counts and the specific added/removed papers, then explicitly confirm. With no papers selected, membership cannot be changed arbitrarily.
Collection renaming updates saved-filter references. A collection referenced by saved filters cannot be deleted directly; the UI lists those references.
Adjust them first, then preview deletion again. Stale previews must be regenerated and cannot overwrite a newer state produced elsewhere.

Saved filters can adopt current library conditions or run directly. Editing a tag group's tags does not change paper tags.
These operations do not alter physical PDFs, provenance, or old research tasks. To change research scope, explicitly create a new task from the updated collection.

Enter batch organization through “整理已勾选文献” (Organize checked papers) or the selection list:

1. Choose a template supporting `{year}`, `{journal}`, `{first_author}`, `{title_original}`, `{title_zh}`, and `{custom_name}`.
   Category destinations explicitly distinguish keeping the current category, moving to a specified category, and moving to library root; attachments moved to root use its shared `SI/`.
2. For missing Chinese titles, choose DeepSeek translation, skipping, or original-title fallback. Review cache/human translations and budgets;
   calls require both title-transmission and cost authorization. Even unconfirmed human edits are protected against batch model overwrites.
   Load translation presets into the actual form, then confirm this transmission and budget again. Forced retranslation does not automatically carry over consent.
3. Generate complete previews for main papers and all attachments. Check old/new paths, shared-category SI paths, translation provenance, missing fields, conflicts, and executable counts.
4. Adjust individual final base names or exclude papers, then regenerate preflight and execute the real file transaction after review.
5. Inspect task-center results and file-operation logs. For interruption/failure, follow logs for verified rollback rather than manually moving hidden staging files.

Source evidence and old parsed artifacts remain byte-identical. New research materials use independent snapshots, so old tasks can continue after renaming.
If historical contracts or old CLI checkpoints cannot be safely relocated, the item is rejected with the risky files listed rather than silently rewritten.
Workbench acquisition checkpoints support hash-bound copy relocation. Arbitrary historical references outside authorized directories cannot be discovered automatically.
Transactions currently require one library root and a filesystem supporting hard links; cross-volume moves are unsupported. Exceptions roll back or explicitly require recovery.
Paths exceeding the portable 240-character threshold are blocked. Preview explains normalization of illegal characters and overly long base names.

## Table views

Built-in views cover standard literature, file organization, acquisition management, and research processing. Use “列/排序/视图” (Columns/Sort/View) to choose columns and save a named view.
Drag headers to change order/width and click to sort; changes persist automatically. The title column can be pinned and long titles wrapped.
Settings offer two-line Chinese/original titles, Chinese-first, original-first, and custom-short-name-first display.
Custom views also save their title preference; only older views lacking it use the global default.
Checkboxes occupy a separate fixed column, so multi-select still works with only original/translated titles and the display-title column hidden.
Missing metadata remains blank rather than inventing authors, years, journal abbreviations, or parse accuracy.
File integrity indicates fingerprint consistency. Source identity distinguishes local declaration from trusted acquisition verification; they are separate concepts.
OCR status distinguishes disabled, configured but unverified, and actually used. Research-task columns show only existing real links.

## Parsing, search, and evidence

Batch parse a filtered scope, fixed collection, or current selection list. Reuse trusted old artifacts or explicitly create a new parse version;
old versions are not overwritten. Configure native text/OCR, languages, DPI, page/block/resource limits, paragraph merging, and related settings.
Complete, partial, and failed parsing, page coverage, warnings, errors, parser versions, and source checks are shown separately.

Choose the entire library, the current basket, a named collection, or a selection handed over from the library.
Use AND, OR, or an exact phrase to search articles and associated SI. Clearing a collection never expands the search to the entire library.
Run the search again after changing a filter. If a handoff link has missing or invalid paper IDs, select the papers again in the library and open a new search from there.

The results show the total hits, page range, papers matched, and any unsearched or partially parsed sources.
When a table exceeds a limit, check the listed file and sheets. Zero hits applies only to material actually searched.
Open a hit to inspect the original page or cell. Checked hits survive paging and grouping by paper. A new search clears them.

Actions default to the current page. Checking a hit switches to the checked items across pages. You can also explicitly choose all hits.
Markdown and JSON exports include the query, original search coverage, omissions, and exported subset.
The basket and research actions transfer the papers behind those hits. Review the full texts, attachments, and permission to send them on the research page.

## AI research, results, and revisions

After selecting papers, enter a natural-language goal in “AI 研究” (AI research). Generate a local plan first with zero model calls, or explicitly authorize
DeepSeek planning using the goal and metadata. Planning authorization is separate from sending paper contents.
Before execution, edit actual materials, fields/types, task type, steps, comparison, text/selected-page image mode, model, and token/image/
call/cost budgets. The expert area exposes the complete contract, but the ordinary workflow does not require a JSON file path.

New ordinary UI tasks default to the validated net-beneficial reading-then-assembly strategy. Direct single-pass extraction remains available; both reuse the same research engine.
Loaded tasks retain their explicit strategy. Legacy tasks omitting it continue as direct single-pass extraction rather than migrating to the new default.
Standard reading-then-assembly usually needs at least two model requests per paper. Cross-paper comparison, extra page reading, and retries count separately; cache can reduce new calls.
Choose sufficient request/cost limits. The program does not raise them for you. Strategy is saved in tasks and presets, with old choices preserved on load;
after changing it, preview again and review scope/authorization. Retired field-independent reading is neither an ordinary option nor silently substituted during execution.
The default strategy does not enable remote permission. Local preparation still uses zero model calls; metadata-planning and content-transmission consent remain separate.

Actual inputs are fixed snapshots of PDFs, provenance, and parse versions. After changing a plan, validate again and authorize remote content transmission for this scope.
Models may return insufficient-material, missing-SI, partial-result, or failure states. These are actual states, not guarantees of scientific completeness.
Paid failures are not automatically resent by default. Unknown billing retains a budget reservation; review it before creating a recovery task using the historical contract.

“研究成果” (Research results) places structured fields, claims, steps, and diagnostics on the left and PDF evidence on the right. Select data and choose “核对证据” (Check evidence) to locate the physical page;
SI uses its own page numbering. Original-page images and region enlargement support checking, while the complete PDF opens separately.
“人工修订/确认” (Human revision/confirmation) edits values and applicable conditions, records author and reason, and saves a new version while retaining the original.
For changes involving an automated assistant, choose “AI 辅助修订” (AI-assisted revision). It prohibits human confirmation, makes no model call, and does not record assisted checking as expert confirmation.
Replacing complex citations or entire procedural structures still uses expert editing. Ordinary values, original readings, units, states, and conditions do not require handwritten JSON.
Human confirmation is a separate explicit choice; a resolvable citation or contract-valid model output must never automatically select it.
Export supports Markdown, CSV, JSONL, and necessary task/version information, with historical scope reusable for a new task.
Each export also provides a ZIP containing native results, tasks, material manifests, revision history, and hashes. It does not include every original PDF;
complete backup still requires both library and workspace. Reading existing results and offline export make no repeated model calls.

## Unified task center and settings

Closing or refreshing a page does not cancel background tasks. Pause waits for the current indivisible operation; “Paused” appears only at a safe boundary.
Cancellation also waits for safe boundaries. Issued HTTP/model requests may have occurred or incurred fees and cannot be treated as revoked.
When institutional login/verification is needed, explicitly continue, skip the current item, or cancel; CAPTCHA, MFA, and subscription restrictions are not automatically handled.
After process exit, unfinished tasks become interrupted with completed items and checkpoints preserved, without restarting themselves.
Transaction logs record restored and pending items and conflict reasons. Rename preview scans historical references in the background;
it does not mean files moved. Only confirmed execution commits the disk transaction. Results and recovery records remain available in the task center.

Ordinary errors provide a Chinese cause and suggested next step. File locks, naming conflicts, historical-reference risks, and unknown fees need distinct handling;
do not repeatedly click Execute to probe them. Unrecognized errors retain redacted raw expert diagnostics.
Missing records, inconsistent sources, and insufficient budgets are not displayed as success.

Common settings appear on task forms; timeouts/OCR/budgets appear in advanced panels; low-level parameters and full contracts are in expert areas.
Global defaults, named presets, and temporary overrides are saved separately. Presets contain parameter combinations, not keys or cookies.
Open 设置 → 默认参数与环境诊断 to check Python, browser, Poppler and OCR status. For troubleshooting choose 导出脱敏诊断包 (.zip), then 下载脱敏诊断包 (.zip). Inspect the archive before sharing and keep keys, credentials and browser profile folders private.
API configuration shows only whether a key exists and its source, not the key. Detecting Playwright or a key does not mean browser, institutional access, or model requests were successfully tested.

## Support matrix and follow-up

| Capability | Current support | Boundary |
| --- | --- | --- |
| Local NiceGUI installation/startup, home/help, five business pages, global tools | Implemented | Single user, `127.0.0.1` |
| DOI/English-title/CNKI/institutional parameters | Existing capabilities adapted | Real institutional login requires lawful accounts; no fabricated acceptance claim |
| Official SI, multiple attachments, shared-category layout | Generic pipeline implemented; publisher coverage partial | DOI/version and explicit official-link gates. If needed, the allowed session may open its own missing article page; existing user pages are observed only. Not-found, challenges, and nondelivery are not success |
| Automatic main-text/SI waiting recheck and human pause | Implemented and configurable | Original task retains gate pages and waits. Explicit pauses require resume; ended tasks need reviewed retry or SI-only retrieval |
| Retry one/several failures or retrieve SI only | Implemented | Confirm actual scope and revalidate. Valid main texts are reused, SI retrieval keeps main filenames, and paid translation is not silently repeated |
| Explicit local SI/attachment linkage | Implemented | Human-selected parent; type/size limits; non-PDF attachments not automatically parsed |
| Free tags, groups, library-wide rename/delete | Implemented | Tag deletion may broaden saved filters; historical tasks remain unchanged |
| Independent translation, cache, human protection, per-paper postprocessing | Implemented; shared-budget behavior has deterministic regression coverage | Immediate translation shares batch request/cost caps; unknown billing is not automatically resent. An earlier real end-of-batch call is not fresh real per-paper acceptance; estimates are not provider bills |
| Same-PDF paper display grouping and original-source choice | Implemented | Original identities/SI are not merged. Research selects actual sources within the selected scope, without changing historical inputs |
| DeepSeek session configuration / Windows user credentials | Implemented | Explicit saving required; other platforms lack this credential persistence. Configuration does not authorize transmission |
| Actual batch rename/move, logs, rollback | Implemented | Same root/volume. Scientific-format cleanup affects new-name presentation only, not provenance/translations; unsafe historical references are explicitly rejected |
| Custom columns/width/order/sort/views | Implemented | List cache is not a content-search index |
| Parse versions, OCR configuration, keyword search | Implemented | OCR needs optional tools; no semantic-recall guarantee |
| Plan editing, consent, snapshots, execution, history | Implemented | Unknown billing is not automatically resent |
| Split evidence view, region images, revisions, export | Implemented | Images require Poppler; no precise text-coordinate highlighting or full annotation system |
| Semantic/vector libraries, ELN, general-purpose Agent, multi-user cloud | Outside this scope | No complex system added for hypothetical future needs |

Acceptance details, platforms, and known limitations are in the [original acceptance record](archive/WORKBENCH_ACCEPTANCE.md) and
[latest normalization, SI, and scale increment](archive/WORKBENCH_NORMALIZATION_ACCEPTANCE.md). The latter distinguishes actual attachment downloads,
normal article-page observations, blocked access, and pending human actions; it does not combine them into universal publisher support. Back up both the library
(including `json`, `SI`, and `.an-workbench`) and workspace (snapshots, parses, tasks, results, and translation cache),
not merely a PDF filename list. Restore the same directory layout first; explicit historical paths moved elsewhere require relocation checks.
