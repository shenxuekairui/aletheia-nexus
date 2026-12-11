# 工作台解析、任务诊断、标题翻译与任务日志顺序修复验收记录：2026-12-11

[English](WORKBENCH_PARSE_TRANSLATION_ACCEPTANCE_20261211.en.md) · [机器记录](validation/workbench-parse-translation-acceptance-20261211.json)

## 1. 仓库基线与工作树状态

- **工作目录**：`F:/AI4S/worktrees/an-v082-storage`
- **所在分支**：`feat/si-independent-acquisition`
- **提交前 `HEAD`**：`ed71ec582b903a3adb291dbbc2fa158ef344f06c`（`fix(wo06): remove whole-body Fetch.getResponseBody fallback and bound download stream/close timeouts`）
- **基线核对结论**：本轮收尾前核对工作树，所有 33 项既有未提交业务/测试改动与上一轮独立基线保持一致；本轮未修改任何业务代码，仅强化 `tests/workbench/test_jobs_settings.py` 的确定性事件同步日志顺序测试，并新增本组验收文档（共 36 个显式暂存路径，未混入无关改动）。

## 2. 本轮关闭范围与完整依赖

### 2.1 本轮收尾关闭的 3 项问题

1. **合并文献本地解析来源消歧（P2，可关闭）**
   - `src/aletheia_nexus/workbench/web/components/catalog_source_picker.py` 新增 `expand_catalog_source_rows()`，在 `submit_catalog_sources()` 分组前将合并行 `member_ids` 经服务端 `ctx.library.get()` 展开为独立来源记录；单来源或已缩小至单条来源的行保持直通。
   - 消歧弹窗单选文案显式标注各来源的 SI 关联数量（`关联 SI: N 份` / `无关联 SI`），确保明确采信所选来源并仅解析其正文及关联 SI。
   - 覆盖测试：`tests/workbench/web/pages/test_interaction_console_and_revisions.py`（单元测试）与 `tests/workbench/web/smoke/test_browser_workflows.py`（真实浏览器端到端验证）。

2. **导入与获取后自动补译口径统一（P2，可关闭）**
   - `src/aletheia_nexus/workbench/acquisition_workflow.py` 中 `translate_missing_english()` 与 `acquisition_worker()` 的逐篇 `translate()` 后处理统一复用共享规则 `aletheia_nexus.workbench.title_rules.needs_chinese_title()`。
   - 非人工英文污染写入 `title_zh` 时与文献库待译检测保持同一判定并触发补译；已确认/人工译名（含人工英文）及中文原题继续受保护与跳过。
   - 覆盖测试：`tests/workbench/test_title_translation_rules_and_cas.py`。

3. **任务失败事件日志与 `FAILED` 终态顺序（P3，可关闭）**
   - `src/aletheia_nexus/workbench/jobs.py` 中 `worker_returned_callable` 与通用异常两条失败分支均先在容错保护下尝试写入 `job_failed` 事件日志，再调用 `_update(..., status="FAILED", ...)` 发布终态；日志组件抛异常不阻止任务进入 `FAILED` 且保留原始失败原因。
   - 本轮将 `tests/workbench/test_jobs_settings.py` 替换为 `threading.Event` 确定性同步参数化测试（全部带超时并在 `finally` 释放事件与关闭任务管理器），分别验证日志阻塞时任务尚未发布 `FAILED`、日志放行后 `FAILED` 可见且存在匹配 `job_id` 的 `job_failed` 记录，以及日志抛异常时任务仍进入 `FAILED` 并保留原失败原因。

### 2.2 同批纳入的必要前置修复依赖（模块 A / B / C）

为保证本地提交完整、独立可运行，本次提交同时包含上述修复所依赖的前置重构与回归测试：
- **模块 A（解析状态分级与缓存版本校验）**：`content/schema.py`、`content/parser.py`（`PARSER_VERSION` 递增至 `3.10.25` 与共享执行指纹）、`content/backends/adaptive.py`、`content/backends/tesseract.py`、`workbench/research.py`、`tests/content/test_parse_status_classification.py`、`tests/workbench/test_research_parse_versions.py`。
- **模块 B（任务中心诊断脱敏、分期隔离、详情弹窗与文献定位）**：`workbench/task_view.py`、`workbench/labels.py`、`workbench/messages.py`、`workbench/web/status_registry.py`、`workbench/web/components/stage_progress.py`、`workbench/web/presenters/{home,library,tasks}_presenter.py`、`workbench/web/pages/{library,tasks}.py` 及对应单测/端到端测试。
- **模块 C（共享标题规则、CAS 原子写回、双开关批译弹窗与跨页范围保持）**：`workbench/title_rules.py`、`services/library.py`、`workbench/translation.py`、`workbench/web/presenters/translation_presenter.py`、`workbench/web/components/translation_dialog.py` 及对应测试。

## 3. 实际测试与检查结果

### 3.1 本轮新执行结果（补强 `test_jobs_settings.py` 后实跑）

- **定向回归与卫生检查**：
  - 命令：`.venv\Scripts\python.exe -m pytest -q tests/workbench/test_jobs_settings.py tests/workbench/web/pages/test_interaction_console_and_revisions.py tests/workbench/test_title_translation_rules_and_cas.py tests/workbench/test_task_view.py tests/workbench/web/presenters/test_library_presenter.py tests/workbench/web/presenters/test_tasks_presenter.py tests/test_suite_hygiene.py`
  - 结果：**87 passed**（`17.24s`，0 failed，0 skipped）。
- **代码规范与空白检查**：
  - `.venv\Scripts\python.exe -m ruff check src tests`：**All checks passed!**
  - `git diff --check`：退出码 `0`（无空白/冲突标记错误）。

### 3.2 上一轮独立基线结果（业务代码未再变动，仅作历史基线参考）

- 全仓 `tests/`（上一轮独立验证）：`4472 passed, 171 skipped`。
- Playwright 真实浏览器端到端回归（上一轮独立验证，含合并来源解析消歧与 51 篇跨页选择）：`5 passed`。
- 本轮因未修改任何业务代码且定向回归与 lint 全部通过，未机械重复上述全量套件；历史基线与本轮实跑分别列示，不合并计数。

## 4. 跳过项说明与剩余限制

- **真实 OCR 路径未验收（不计为通过）**：当前测试环境未找到 `Tesseract` 可执行程序，且可选依赖 `RapidOCR` 未安装，相关真实 OCR 用例处于跳过状态。本轮未安装 OCR 依赖，也未扩展 OCR 功能。
- **外部付费模型未实调**：标题翻译及自动补译测试均使用本地 `httpx.MockTransport` 模拟响应，未产生真实外部付费调用。
- **提交边界**：本轮仅创建本地修复提交，不推送远端、不合并其他分支、不打标签或发布。
