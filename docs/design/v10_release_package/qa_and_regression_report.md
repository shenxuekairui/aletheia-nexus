# 溯光（Aletheia Nexus）v10 最终真实性核查、多倍率与全量回归验收报告

> **记录范围**：以下第 1–5 节为接手时已有的精修阶段验收记录，保留其原始数据与限制。截图和浏览器实测未在本轮重新执行；截图仅保存在本地完整离线归档中。本轮合并到 `feat/si-independent-acquisition` 的强制回归结果见第六节。

---

## 一、科研数据真实性边界核查与说明

1. **真实公开文献示例 vs 合成压测夹具的严格区分**
   - `/acquire` 界面提示及快捷面板中的示例 DOI `10.1038/s41467-019-08805-x` 为真实已发表公开 DOI，仅用于单条获取/预览输入占位演示，**绝不在测试或界面中伪造其未联网获取的全文内容**。
   - 本次 E2E 规模验证使用的 22 篇 PDF（覆盖 4 个目录、3 个研究集合、4 份共享 SI 与 6 篇全文本地解析）均显式采用合成测试 DOI（`10.9999/an-fixture.{year}.{seq:03d}`），明确标示为自动化结构测试数据，不混淆真实出版物记录。
2. **引文与原文上下文逐字一致性验证**
   - 本轮生成并核验的 `.result.json`（及人工修订 `v2`）经过脚本逐条核对：每条指标的 `citations[].quote` 与 `raw_value` 均逐字存在于对应 `source_id` 关联 PDF 物理页已解析语义块内（`verify_v10_release.py` 运行断言通过）。
3. **测试结果适用边界声明**
   - **重要边界**：上述 22 篇合成 PDF 上的界面测试、分页定位与结果核对交互验证，仅证明 **前端展示、文件来源绑定、页码跳转与不可变修订机制工程实现正确**；**不得将其视为大语言模型处理真实复杂科研 PDF 时科学信息提取准确率的证明**（真实科学准确性仍取决于原文质量、解析引擎与科研人员在 `/results` 分屏核对中的人工确认）。

---

## 二、全站工作效率与工程验收实测指标

| 检查维度 | 验收标准 / 检查方法 | 实测结果 |
| :--- | :--- | :---: |
| **去工程化排版审计** | 遍历 9 个页面渲染 `document.body.innerText`，检查 11 项全大写工程标签（`LITERATURE LEDGER`、`VERIFICATION MONOGRAPH`、`LOCKED SOURCES`、`CHAPTER 0`、`任务队列 · QUEUE` 等） | **0 处残留** |
| **文献库 `1280×800` 列显效率** | 实测 `/library` 桌面标准屏 AG Grid 首行 `journal` 单元格渲染坐标与宽度 | 完整显示不裁切，实测单元格宽 **`104 px`** |
| **`125%` 浏览器缩放首屏可见行数** | 在 `1024×640`（`DPR=1.25`）下统计不滚动时首屏直接露出的论文记录数 | **`4 篇`**（超出 ≥3 篇目标） |
| **无障碍语义地标** | DOM 检查 `<main.an-main-viewport>`、`aside.an-sidebar[aria-label]`、`header.an-topbar` 与标题 | `mainCount = 1`、`navLabel = "主导航"`、`headerCount = 1` |
| **多任务分组并发队列** | 在 `/tasks` 同时注入 1 项等待机构登录 + 1 项并发运行规划 + 2 项已完成任务 | 正确分出 `需人工处理 (1)` / `运行中 (1)` / `已完成 (2)` |
| **控制台与页面报错** | 全程 24 张截图与交互自动化期间监控 `console.error` 与 `pageerror` | **0 条** |

---

## 三、SPA 无刷新路由耗时实测（含 22 篇数据与表格重排）

| 目标路由 | 耗时 (ms) | 目标路由 | 耗时 (ms) |
| :--- | :---: | :--- | :---: |
| `/` → `/acquire` | `252.6 ms` | `/results` → `/tasks` | `107.4 ms` |
| `/acquire` → `/library`（22 篇表格） | `652.9 ms` | `/tasks` → `/settings` | `117.4 ms` |
| `/library` → `/search` | `91.4 ms` | `/settings` → `/guide` | `155.6 ms` |
| `/search` → `/research` | `233.3 ms` | `/guide` → `/` | `150.5 ms` |
| `/research` → `/results` | `301.4 ms` | — | — |

---

## 四、7 组跨设备 DPR、OS 缩放、浏览器缩放与文本放大验证矩阵

| 场景类别 | 逻辑视口 | 设备像素比 (`DPR`) | 缩放机制 | 检查路由数 | 最大水平溢出 | 对应截图 |
| :--- | :---: | :---: | :--- | :---: | :---: | :--- |
| 标准桌面 | `1280 × 800` | `1.0` | 原生 100% | 9 路由 | **`0 px`** | 01（本地归档：`./screenshots/01_home_populated.png`）、06（本地归档：`./screenshots/06_library_calm.png`） 等 |
| 宽屏桌面 | `1920 × 1080` | `1.0` | 原生 100% | 3 路由 | **`0 px`** | 20（本地归档：`./screenshots/20_desktop_1920x1080_library.png`） |
| HiDPI 视网膜屏 | `1280 × 800` | `2.0` | 仅 DPR=2.0 | 1 路由 | **`0 px`** | 21（本地归档：`./screenshots/21_hidpi_dpr2_1280x800_home.png`） |
| Windows 系统缩放 150% | `1280 × 720` | `1.5` | OS 150% | 4 路由 | **`0 px`** | 22（本地归档：`./screenshots/22_os_scale_150_1280x720_library.png`） |
| 紧凑笔记本 + OS 缩放 | `1024 × 768` | `1.5` | OS 125–150% | 9 路由 | **`0 px`** | 23（本地归档：`./screenshots/23_os_scale_narrow_1024x768_results.png`） |
| 浏览器页面缩放 125% | `1024 × 640` | `1.25` | Browser 125% | 4 路由 | **`0 px`** | 24（本地归档：`./screenshots/24_browser_zoom_125_library.png`） |
| 根字号文本放大 125% | `1024 × 640` | `1.25` | `html font-size: 125%` | 2 路由 | **`0 px`** | 自动化断言验证 |

---

## 五、精修阶段工程回归记录（接手前）

| 测试命令与覆盖范围 | 通过数 | 失败 / 跳过 | 耗时 |
| :--- | :---: | :---: | :---: |
| `.\.venv\Scripts\python.exe -m pytest tests/workbench/web/ -q` | **33 passed** | `0 failed / 0 skipped` | `12.29s` |
| `.\.venv\Scripts\python.exe -m pytest tests/workbench/test_ui_boundary.py tests/workbench/test_ui_defaults.py tests/workbench/test_ui_server.py tests/workbench/test_workbench_library.py tests/workbench/test_research.py tests/workbench/test_acquisition_status.py tests/workbench/test_task_view.py -q` | **92 passed** | `0 failed / 0 skipped` | `17.39s` |
| **合计（最终版本）** | **125 passed** | **0 failed / 0 skipped** | `29.68s` |


## 六、本轮 SI 分支合并回归（2026-12-06）

### 合并范围与完整性

- 目标分支：`feat/si-independent-acquisition`，合并前提交 `1771be1ace9727f9dcfbc248af7e3abb3d99e2e2`。
- 来源分支：`feat/v0.8-frontend-rewrite`，来源提交 `74f74a2acb3433ce64b9199081cb9492c9ccd4b4`。
- 使用 `--no-ff` 保留提交历史；旧合并记录保留，当前运行前端完整采用本轮 v10 快照。
- 全部 56 个受控前端文件的 Git tree 与来源一致：`a360b5602200557df001d08e22214b9074e0a157`；无旧版本独有文件残留。
- 接手时的 31 个修改文件均与原始交付内容一致。相对 SI 分支旧前端，净差异为 30 个前端文件（`stage_progress.py` 最终内容与 SI 分支原版本一致）。
- 后端、安全逻辑、存储、数据契约、依赖配置、冻结夹具及测试文件均保持目标分支原内容；11 条 SPA 路由及表现器徽章契约由前端测试覆盖。
- 两项修复完整保留：中英文阅读状态兼容归一化；解包 `evidence.included[*].blocks`，并在无 `pdftoppm` 且已有解析工件时默认打开上下文。
- 文档仅收录本目录 5 份 Markdown；HTML、48 张 PNG 及早期探索草稿保留在本地归档，不入库。本轮未执行推送。

### 实跑测试

在目标 worktree `F:\AI4S\worktrees\an-v082-storage` 中运行，确认导入的包来自该目录 `src`。验证用 `.venv` 复用现有前端环境的依赖（NiceGUI 3.19.0），未改变项目依赖声明。

| 命令 | 实跑结果 | 耗时 |
| :--- | :--- | :--- |
| `.\.venv\Scripts\python.exe -m pytest tests/workbench/web/ -q` | **33 passed / 0 failed / 0 skipped**；1 个既有警告 | `16.24s` |
| `.\.venv\Scripts\python.exe -m pytest tests/workbench/ -q` | **1280 passed / 0 failed / 24 skipped** | `151.33s` |

前端测试警告来自 `components/ag_table.py:34` 中 JavaScript 正则的 `\s`：Python 报 `SyntaxWarning: invalid escape sequence`，测试通过。本轮保留原始 v10 源码内容，未顺带改动。`git diff --check` 与暂存差异检查通过。未重新执行截图或视觉风格调整。

### 相对目标分支合并前的完整改动清单

```text
docs/design/v10_release_package/README.md
docs/design/v10_release_package/changelog_v10_final.md
docs/design/v10_release_package/design_system_v10.md
docs/design/v10_release_package/qa_and_regression_report.md
docs/design/v10_release_package/routes_and_pages_inventory.md
src/aletheia_nexus/workbench/web/assets/theme.css
src/aletheia_nexus/workbench/web/components/action_guard.py
src/aletheia_nexus/workbench/web/components/ag_table.py
src/aletheia_nexus/workbench/web/components/catalog_source_picker.py
src/aletheia_nexus/workbench/web/components/command_palette.py
src/aletheia_nexus/workbench/web/components/folder_picker.py
src/aletheia_nexus/workbench/web/components/inline_help.py
src/aletheia_nexus/workbench/web/components/normalization_dialog.py
src/aletheia_nexus/workbench/web/components/organization_drawer.py
src/aletheia_nexus/workbench/web/components/parse_dialog.py
src/aletheia_nexus/workbench/web/components/placement_dialog.py
src/aletheia_nexus/workbench/web/components/recovery_dialog.py
src/aletheia_nexus/workbench/web/components/rename_drawer.py
src/aletheia_nexus/workbench/web/components/revision_dialog.py
src/aletheia_nexus/workbench/web/components/source_reader.py
src/aletheia_nexus/workbench/web/components/stat_card.py
src/aletheia_nexus/workbench/web/components/translation_dialog.py
src/aletheia_nexus/workbench/web/pages/acquire.py
src/aletheia_nexus/workbench/web/pages/guide.py
src/aletheia_nexus/workbench/web/pages/home.py
src/aletheia_nexus/workbench/web/pages/library.py
src/aletheia_nexus/workbench/web/pages/research.py
src/aletheia_nexus/workbench/web/pages/results.py
src/aletheia_nexus/workbench/web/pages/search.py
src/aletheia_nexus/workbench/web/pages/settings.py
src/aletheia_nexus/workbench/web/pages/tasks.py
src/aletheia_nexus/workbench/web/presenters/library_presenter.py
src/aletheia_nexus/workbench/web/presenters/results_presenter.py
src/aletheia_nexus/workbench/web/shell.py
src/aletheia_nexus/workbench/web/tokens.py
```
