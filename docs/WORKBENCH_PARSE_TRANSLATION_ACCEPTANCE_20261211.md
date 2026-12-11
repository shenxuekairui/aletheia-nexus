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

### 3.3 补测实跑结果（真实 OCR + 真实付费 DeepSeek API）

以下保留在本地提交 `393cd6f4cb87b29b099f30728289f08e175f63b3` 之上执行的补测报告（未改动业务源码）。真实模型调用的原始验证脚本、脱敏回执、usage 与缓存校验工件未归档至本记录，也未在本轮定位到可复核副本；相关调用次数、输出及密钥扫描结论属于历史报告摘要，不作为本轮独立确认的结果。真实 OCR 的独立复核见 3.4。

1. **真实 OCR 路径（Poppler 26.09.0-0 + Tesseract 5.4.0 + RapidOCR 3.10.0 / onnxruntime 1.32.0）**：
   - 环境就绪：`aletheia-nexus doctor --json`（临时会话 `PATH` 挂载 Poppler 与 Tesseract）返回 `poppler_ready: true`、`tesseract_ready: true`、`recommendations: []`。
   - 官方集成测试：`AN_RUN_OCR_SMOKE=1` + `AN_RUN_IMAGE_OCR_SMOKE=1` 运行 `tests/content/test_ocr_integration.py` 与 `tests/content/test_image_ocr_integration.py`（后者阻断网络 socket 验证离线内置模型）：**2 passed**（`6.18s`）。
   - 工作台端到端验证：
     - `WorkbenchResearch.parse(..., options={"ocr": True})` 解析 `benchmarks/v07_fixtures/sparse_scan.pdf`：`status="PARSED"`、`parser.version="3.10.25"`、`ocr_supplemented_blocks=5`、`text_characters=138`，仅记录过程类警告 `OCR_TRIGGERED` / `OCR_TEXT_SUPPLEMENTED`；二次解析命中版本缓存（`reused=True`），`new_version=True` 生成独立新工件。
     - `AdaptiveOcrBackend` + `TesseractOcrConfig(image_ocr="rapidocr")` 解析混合原生文本与整页栅格读数 PDF：成功恢复图内读数 `"Current 12.5 mA"`（`ocr_supplemented_blocks=3`、`errors=[]`），同时按保守策略保留 `IMAGE_DOMINANT_PAGE`（`status="PARTIAL"`、`manual_review_required=True`）。
   - 安装依赖后的回归核查：`tests/content/test_parse_status_classification.py`、`tests/workbench/test_research_parse_versions.py`、`tests/test_cli.py`：**66 passed**（`6.92s`）。

2. **真实付费模型路径（DeepSeek `deepseek-flash`，严格微预算约束 `max_calls=1` / `max_cost=0.05 CNY`）**：
   - 场景 1（`TranslationService.translate` + 保护规则 + 本地缓存复用）：
     - 英文原题 `Electrocatalytic CO2 Reduction on Cu(I) Catalysts` 实调译为 `Cu(I)催化剂上的电催化CO2还原`（`TRANSLATED`）；已确认人工英文标题记为 `PRESERVED_MANUAL` 未外发；中文原题记为 `SKIPPED`（`chinese_original_title`）未外发。
     - 历史报告记载 1 次调用，按返回 token 用量与配置单价计算的估算费用为 `0.001034 CNY`（报告中的 `billing_uncertain=False`）；二次调用以 `consent=False` 命中有效本地缓存（`CACHED`、`reused=True`、0 次外发、0 费用）。
   - 场景 2（`translate_missing_english` 自动补译）：
     - 预置非人工英文污染 `title_zh` 的 `High-Entropy Alloy Catalysts for Oxygen Evolution` 被 `needs_chinese_title()` 识别并实调译为 `用于析氧反应的高熵合金催化剂`；同批已确认人工英文标题保持原样未被覆盖。
     - 历史报告记载 1 次调用，按返回 token 用量与配置单价计算的估算费用为 `0.001036 CNY`（报告中的 `billing_uncertain=False`）。
   - 两次调用的报告估算费用合计 **`0.002070 CNY`**，未与供应商账单核对。`accounted_cost()` 优先读取调用账本的 `estimated_cost`，无法由 `billing_uncertain=False` 推导供应商实际扣款已确认。历史报告称回执与缓存 JSON 未发现 `DEEPSEEK_API_KEY` 泄漏；因原始文件及扫描清单未留存至验收记录，本轮不能独立确认扫描覆盖范围。

### 3.4 独立复核与证据留存修正

- 独立复核基线：`c1b11eba31aea26c1c2837d35f5995f369a5beaa`。本轮修正仅涉及验收记录；不修改业务代码，也不重复付费调用。
- 上一轮独立复核实际执行了真实 OCR、任务日志和相关回归：**97 passed**（`20.58s`）。工作台英文扫描页真实解析、同参缓存复用、独立新版本和旧工件不变均已验证；离线 RapidOCR 混合图文样例恢复 `12.5 mA`，保留 `PARTIAL` 与人工复核标记。这些结果与 3.3 中执行方报告分开记录，不相加计数。
- 真实付费调用的证据状态为 **仅有历史汇总，原始工件未定位**：验证脚本、脱敏请求/响应回执、usage、缓存校验结果及密钥扫描清单均没有可供本记录索引的路径或哈希。保留历史摘要，不补造工件或哈希；若后续找回原文件，再经脱敏校验后补充索引。
- 费用计算依据可核对 `src/aletheia_nexus/processing/provider.py` 中的 `accounted_cost()` 与 `estimated_cost` 计算，以及 `src/aletheia_nexus/workbench/translation.py` 的账本汇总。供应商结算状态为 **未核对**，密钥扫描结论为 **执行方报告，未独立复核**。

## 4. 剩余边界与说明

- **Tesseract 语言包范围**：本机 `C:\Program Files\Tesseract-OCR\tessdata` 仅包含 `eng` 与 `osd`（未额外安装 `chi_sim`），故 Tesseract 实测覆盖英文扫描页，离线图内识别由 RapidOCR 内置模型覆盖。
- **提交边界**：本轮仅创建本地修复与验收提交，不推送远端、不合并其他分支、不打标签或发布。
