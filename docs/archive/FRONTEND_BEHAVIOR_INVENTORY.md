# 溯光（Aletheia Nexus）前端行为与验收对照清单（Gate 1 审核基线）

[English](FRONTEND_BEHAVIOR_INVENTORY.en.md)

生成日期：2026-12-02 · 适用基线分支：`feat/v0.8-frontend-rewrite`（`0.8.3.dev0`，基线提交 `72f2bb9` / 对照 tag `an-ui-legacy-baseline`）。  
用途：在删除任何旧 `src/aletheia_nexus/workbench/ui*.py` 文件前，逐一锁定旧版全部行为、安全边界、状态不变量、Phase 2 服务下沉清单、混合测试逐行处理边界以及 47 个纯旧 UI 测试的 1 对 1 替换落点。

---

## 1. 盘点总览与精确计数

| 盘点对象 | 数量 | 说明 |
|---|---|---|
| 旧 UI 源码模块（`src/aletheia_nexus/workbench/ui*.py`） | **24** | 约 13.5k 行；4-mixin `WorkbenchUI` 巨类 + 20 个辅助/弹窗模块，目前仍完整保留 |
| 其余涉及 UI/NiceGUI 的生产文件 | **3** | `ui_cli.py`（入口与 `ContextLease`）、`cli.py`（`entrypoint(["ui", ...])`）、`normalization_api.py`（仅在 `app is None` 时懒导入 `nicegui.app`）；其余 `src/` 模块零 `ui*.py` 导入 |
| 路由拓扑 | **1 → 9** | 旧版单路由 `/` 靠 `@ui.refreshable` 切页；新版采用 NiceGUI 3.19 `ui.sub_pages` SPA 路由（`/`、`/acquire`、`/library`、`/search`、`/research`、`/results`、`/tasks`、`/settings`、`/guide`），挂载于 FastAPI API/文件端点之后 |
| `tests/workbench/` 全部 `.py` 文件 | **124** | `conftest.py`（1） + `test_*.py`（123），连同 `tests/acquire/`、`tests/content/`、`tests/processing/` 构成完整测试盘 |
| ↳ 纯后端测试文件（含 `conftest.py`） | **65** | `conftest.py` + 64 个纯服务 `test_*.py`，零 `ui*.py`/`nicegui` 引用，**一字不改** |
| ↳ 边界 / 默认值 / 服务入口保留测试 | **3** | `test_ui_boundary.py`、`test_ui_server.py`、`test_ui_defaults.py` 原地保留（仅 `test_ui_defaults.py:52` 在 Phase 2 后改指 `workbench.acquisition_workflow`） |
| ↳ 混合测试文件（后端为主 + 局部 UI/下沉函数） | **9** | 原计划 6 个 + 盘点新识别 3 个（`test_library_organization_gaps.py`、`test_ui_parse_versions.py`、`test_ui_title_translation.py`）；所有纯后端测试逐字节保留 |
| ↳ 纯旧 UI 测试文件（待 1 对 1 迁移替换） | **47** | 30 个其余 `test_ui_*.py` + 17 个未带 `test_ui_` 前缀纯 UI 测试；全部行为映射至 `tests/workbench/web/{presenters,pages,smoke}/` |
| 新增模块接入 | **1** | 2026-12-02 已完成但暂未接入 UI 的 `workbench/supplement_inventory.py`（`SI_INVENTORY_20261202.md`），本轮正式接入获取/SI/任务中心与状态注册表 |

### 拟退役旧结构（`[DROP]` 候选，请 Gate 1 明确确认）

> [!NOTE]
> **本轮不删除任何面向科研用户的业务功能与安全边界**；仅以下 3 项旧实现形态拟退役或维持既有范围边界：
> 1. **`[DROP-01]` 4-Mixin 巨类与内部私有回调形态**（`WorkbenchUI`、`HomePages`、`LibraryPage`、`AcquisitionPage`、`ResearchPages` 直接混入状态与 `ui.*`）：拆分为 `workbench/web/presenters/*`（纯 Python）+ `pages/*`（薄视图），不再保留 `WorkbenchUI.__new__(WorkbenchUI)` 内部调用契约（对应 47 个纯旧 UI 测试同步按 `tests/workbench/web/` 重写）。
> 2. **`[DROP-02]` 顶栏重功能仅限弹窗、无 URL 与 13 个分散 `ui.timer`**：任务中心/设置/指南升级为独立路由（`/tasks`、`/settings`、`/guide`），选择清单升级为持久化的跨页“选材篮”抽屉；13 个分散定时器统一收口到单客户端 `ClientSnapshotHub`（`live.py`）。
> 3. **`[DROP-03]` 仍不纳入本轮的能力（沿用交接文件与 Q11 决定）**：普通复杂步骤增删排序与完整 citation 替换编辑器（仍保留当前字段/主张/诊断人工修订抽屉 + 专家 JSON）、语义向量检索、ELN、云多用户。

---

## 2. 全量分域行为与安全不变量矩阵

处置标记：`[KEEP]` 原义保留、`[ENHANCE]` 保留核心契约并升级交互/架构、`[CONSOLIDATE]` 多处重复入口合并、`[EXTRACT]` Phase 2 下沉至共享服务、`[DROP]` 退役旧实现形态。

### 2.1 安全边界、租约、文件交付与全局壳层（`SEC`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| SEC-01 | `LoopbackGuard` 仅放行 `127.0.0.1[:port]` / `localhost[:port]`（`port==80` 允许无端口），校验 `Origin` 协议/主机/空路径且拒绝 `Sec-Fetch-Site: cross-site`；违规 HTTP 返回 `403`，WebSocket 返回 `1008`；放行响应附加 `X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`、`Content-Security-Policy: frame-ancestors 'self'` | `security.py:6-67`, `ui_cli.py:202` | `test_ui_boundary.py:21-43`, `test_ui_server.py:66-75` | `[KEEP]` | `security.py`、`ui_cli.py` 不动；保留原测试并纳入 `pages/test_security_routes.py` |
| SEC-02 | `ContextLease` 防旧页面/标签页串写：非 `storage`/`lease` 属性在 `storage.busy` 或 `storage.restart_required` 时抛错；`root`/`library`/`acquisition`/`research`/`translation`/`input_normalization`/`switch_root` 在 `generation` 变更后拒绝操作并提示刷新 | `ui_cli.py:15-42`, `ui.py:80` | `test_ui_server.py:88-101` | `[KEEP]` | `ui_cli.py` 不动；`AppShell` 与所有 Presenter 仅通过 `context.lease()` 访问服务；`pages/test_context_lease.py` |
| SEC-03 | 存储迁移中或已保存待重启时（`context.storage.busy or context.storage.restart_required`），所有前端路由统一展示“请等待完成后重新启动工作台”安全阻断页，不渲染业务页 | `ui.py:1228-1230` | `test_ui_storage.py` | `[KEEP]` | `workbench/web/router.py` 全局路由守卫；`pages/test_storage_lock.py` |
| SEC-04 | `FileRegistry` 单文件令牌能力交付：严禁挂载目录树；拒绝自身或父路径含符号链接；严格限定在 `(library.root, workspace)` 内；阻断 `.authorizations` 与 `.env`；解析时二次校验路径未变为符号链接且 SHA-256 未变 | `ui_common.py:11-51`, `ui.py:1185-1224` | `test_ui_files.py`, `test_ui_server.py:76-77` | `[EXTRACT]` | 下沉至 `workbench/file_delivery.py`；`/an-file/{token}` 与 `/an-page/{token}/{page}` 保持不变；`pages/test_file_endpoints.py` |
| SEC-05 | `guard` 异步/同步异常边界：捕获操作异常并经 `error_record` 转为中文可行动提示；未知异常严禁吞没，弹出“操作未完成”弹窗并附可展开“原始诊断（专家）”（`诊断代码` + `原始原因`）；客户端已销毁时安全退出不触发 `is_deleted` 异常 | `ui_common.py:72-125` | `test_ui_submission_lifecycle.py` | `[KEEP]` | `workbench/web/components/action_guard.py`；`pages/test_action_guard.py` |
| SEC-06 | `ui.run` 启动契约：`host="127.0.0.1"`、`reload=False`、`language="zh-CN"`、`binding_refresh_interval=0.2`；CLI `aletheia-nexus --help` 保持懒加载（不引入 `nicegui`/`playwright`）；`--library` / `--workspace` / `--library-state-dir` / `--port` / `--no-open` 兼容 | `ui_cli.py:136-219`, `cli.py:1065` | `test_ui_defaults.py:222-259`, `test_ui_boundary.py:46-50`, `test_ui_server.py:17-85` | `[ENHANCE]` | `ui_cli.py` 仅将 `.workbench.ui` 改为 `.workbench.web`，并持久化本地非敏感会话盐 `<workspace>/.an-ui-session-key`；保留原 3 个测试文件 |
| SEC-07 | SPA 路由注册顺序与静态资产打包：FastAPI 端点 `/an-file/{token}`、`/an-page/{token}/{page}`、`/an-api/input-normalization/*` 必须在 `ui.sub_pages`（`@ui.page("/")` 与 `@ui.page("/{_:path}")`）之前注册；`pyproject.toml` 配置 `package-data` 包含 `workbench/web/assets/*` | `ui.py:1183-1236`, `pyproject.toml` | 新增 | `[ENHANCE]` | `workbench/web/__init__.py`、`router.py`、`pyproject.toml`；`pages/test_spa_routing.py` + wheel 打包验证 |
| SEC-08 | 单客户端状态刷新源（`ClientSnapshotHub`）：取代 13 个分散 `ui.timer`，每客户端仅 1 个定时器读取 `jobs.list()` 快照，摘要变化才刷新订阅组件，切页或客户端销毁自动退订 | `ui_home.py:273-318`, `ui_tasks.py:360-385`, `ui_acquisition_progress.py:183`, `ui_research.py:1570` 等 13 处 | `test_home_live_tasks.py`, `test_acquisition_live_progress.py` | `[ENHANCE]` | `workbench/web/live.py`；`presenters/test_live_hub.py` |
| SEC-09 | 未提交草稿与选材篮服务端本地持久化（`DraftStore` + `SelectionBasket`）：按 `<workspace>/drafts/<library_sha16>/` 原子存储获取输入、检索条件、研究表单及选材篮；加载/重开**必剥离一切 `consent`/授权字段**；材料范围绝不自动扩大；`revision` 递增防异步旧返回覆盖新输入 | 旧版仅内存态 `search_draft`/`current_task`（交接第 6 节） | 新增 + `test_search_ui_inflight.py` | `[ENHANCE]` | `workbench/web/drafts.py`、`selection.py`；`presenters/test_draft_store.py` |

### 2.2 主页与新手引导（`HOME`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| HOME-01 | 主页顶屏与统计指标：4 项卡片统计论文篇数（按 `catalog_groups` 合并已验证同 PDF 来源，不重复计共享 `SI/`）、关联 SI 份数、已登记解析（`PARSED`/`PARTIAL`）、活跃任务数；支持一键刷新且不自动触发下载或模型调用 | `ui_home.py:138-150, 320-430` | `test_ui_catalog_groups.py`, `test_home_first_steps.py` | `[ENHANCE]` | `presenters/home_presenter.py`, `pages/home.py`；`presenters/test_home_presenter.py` |
| HOME-02 | 空文库新手引导态：文库为空时展示“十分钟五步闭环”卡片（确认文库/API 说明 → 获取或导入第一篇/示例 DOI `10.1038/s41467-019-08805-x`（不自动下载）→ 整理命名 → 解析检索 → 授权研究与核对），如有后台任务显示直达入口 | `ui_home.py:166-242, 363-366` | `test_home_first_steps.py` | `[ENHANCE]` | `pages/home.py`, `copy.py`；`pages/test_home_page.py` |
| HOME-03 | 实库“继续工作”与“近期任务”双栏：左侧显示最近文献与最近 3 项研究成果摘要（区分“跨论文比较 · N 篇”、记录/主张/修订数）直达 `/results/{id}`；右侧显示近期任务与四阶段进度摘要及任务中心直达 | `ui_home.py:121-135, 153-162, 244-318, 431-499` | `test_home_live_tasks.py` | `[ENHANCE]` | `presenters/home_presenter.py`, `pages/home.py`；`pages/test_home_page.py` |
| HOME-04 | 内置中文操作指南（`GUIDE` 8 大主题 + 实时关键词过滤检索）与各页内联折叠帮助 | `ui_home.py:7-118, 501-548` | `test_home_first_steps.py` | `[ENHANCE]` | 升级为独立 `/guide` 页（`pages/guide.py`）+ `components/inline_help.py`；`pages/test_guide_page.py` |

### 2.3 获取论文与输入规范化（`ACQ`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| ACQ-01 | 杂乱清单粘贴与上传预览：支持文本粘贴（`Ctrl+Enter`）、`.txt/.csv/.json`（≤5MB UTF-8-SIG）上传；本地 `preview_inputs` 去重、统计并渲染可编辑预览表；输入变更标脏（`dirty`），未重新预览禁止直接提交；草稿按 `library.root` 隔离保存与恢复 | `ui_acquisition.py:539-600, 813-875, 1013-1022, 1278-1331` | `test_acquisition_ux_review.py`, `test_acquisition_editor.py` | `[ENHANCE]` | `presenters/acquire_presenter.py`, `pages/acquire.py`, `drafts.py`；`pages/test_acquire_page.py` |
| ACQ-02 | 授权模型规范化（`input_normalization`）：`draft_fingerprint` 防草稿漂移覆盖；大文本（>6000B 或 >35 行）自动提示推荐批量参数并重置 `consent`；估算费用 ≥0.01 CNY 且强制 CNY + 明确勾选 `consent`；防重入提交；`0.8s`（新版由快照中心驱动）展示汇总告警与预览；“查看上次整理不调用模型”；仅 `TERMINAL` 且非空才允许“采用并预览”；本地 API `X-AN-Preview-Token` 显式展示 | `ui_input_normalization.py:11-345`, `ui_acquisition.py:826-845` | `test_input_normalization_ui.py`, `test_normalization_dialog_recovery.py` | `[KEEP]` | `components/normalization_dialog.py`, `presenters/acquire_presenter.py`；`pages/test_normalization.py` |
| ACQ-03 | 缺失 DOI 标题候选人工消歧：无 DOI 条目初始标记为 `待解析标题`（未解析不可直接提交）；选中单行调用 `resolve_title`，验证前后 `(doi, title)` 未被中途编辑篡改；`RESOLVED`/`CNKI_TITLE` 自动应用，其余状态列全部候选 + `匹配和冲突依据` JSON 供逐篇点击“确认是此论文”，绝不自动猜选第一条或补造 DOI | `ui_acquisition.py:651-653, 803-811, 1188-1276`, `ui_acquisition_batch.py:96-102` | `test_acquisition_editor.py`, `test_acquisition_ux_review.py` | `[KEEP]` | `presenters/acquire_presenter.py`, `pages/acquire.py`；`pages/test_acquire_disambiguation.py` |
| ACQ-04 | 分组与逐篇分类/标签安排：支持批次默认分类（`choose_library_folder`）+ 默认标签，以及按输入分组或单篇双击打开 `placement_dialog` 设置 `folder_action`（`keep`/`set`/`inherit`/`root`）与 `tag_action`（`keep`/`inherit`/`add`/`remove`/`replace`/`clear`）；`decorate()` 仅检查目录元数据计算“已有目录 / 下载时新建 / 设置无效”，绝不读 PDF；确认提交弹窗完整展示最终目录、共享 `SI/` 路径、有效标签与错误排除提示，防重复提交 | `ui_acquisition_batch.py:11-346`, `ui_acquisition_groups.py:12-339`, `ui_acquisition.py:630-799, 888-914` | `test_acquisition_placement_dialog.py`, `test_ui_acquisition_groups.py` | `[KEEP]` | `presenters/acquire_presenter.py`, `components/placement_dialog.py`；`presenters/test_acquire_presenter.py`, `pages/test_acquire_placement.py` |
| ACQ-05 | 工作流偏好、预设与单次翻译授权：`acquisition_workflow_preferences` / `acquisition_recipe` / `read_acquisition_preset` 兼容旧版纯引擎预设；保存/载入预设及打开界面时**永远剥离/清空 `consent`**；开启自动标题翻译时必须勾选明确授权并设费用与调用上限（`max_cost >= 0.01`、`max_calls`） | `ui_acquisition.py:13-204, 1062-1177` | `test_acquisition_preferences.py`, `test_ui_defaults.py:50-61` | `[EXTRACT]` | 下沉至 `workbench/acquisition_workflow.py`；`presenters/test_acquire_presenter.py` |
| ACQ-06 | 获取参数暴露与自动检测开关：常用参数直接可见（`public_only`、`browser_enabled`、机构浏览器会话、`include_si`、`interaction_policy`、`auto_resume_interaction`、`interaction_timeout` 0=持续等待、`max_si_files`、`si_max_bytes` 字节↔MiB）；支持保存默认与预设 | `ui_acquisition.py:930-1061`, `ui_parameters.py`, `ui_presets.py` | `test_ui_auto_resume_settings.py`, `test_parameter_presets.py`, `test_parameter_sections.py` | `[ENHANCE]` | `components/parameter_form.py`, `pages/acquire.py`；`pages/test_acquire_settings.py` |
| ACQ-07 | 逐篇下载后增量后处理（翻译 → 命名 → 解析）：`acquisition_postprocess_snapshot` 冻结 `parse_options`；仅 `row["status"] == "VERIFIED"` 执行后处理；`PostprocessContext` 保护当前篇后处理不被“跳过下一篇”打断；`translate_missing_english` 跳过已有 `title_zh` 或 CJK 原题并保护人工译名、共用批预算；按模板改名并与 SI 共用基础名后更新行路径，再执行 `research.parse` | `ui_acquisition.py:103-114, 206-519` | `test_acquisition_incremental_postprocess.py`, `test_acquisition_parse_options.py`, `test_scientific_naming.py`, `test_si_retry_preserves_name.py`, `test_ui_workflows.py` | `[EXTRACT]` | 下沉至 `workbench/acquisition_workflow.py`（`AcquisitionPostprocessor`）；`tests/workbench/test_acquisition_workflow.py` |
| ACQ-08 | 当前获取页四阶段实时进度：清晰区分 `正文`、`SI`、`翻译/命名`、`解析`（下载完成仍在后处理时明确显示阶段与件数，不误报卡住）；支持暂停/恢复/继续检查/跳过/取消 | `ui_acquisition_progress.py:16-354`, `ui_acquisition.py:1324-1326` | `test_acquisition_live_progress.py`, `test_ui_acquisition_phases.py` | `[ENHANCE]` | `components/stage_progress.py`, `pages/acquire.py`；`pages/test_acquire_progress.py` |
| ACQ-09 | 部分失败重试与仅补 SI：区分 `COMPLETE`（不可重选）、`SI_INCOMPLETE`（复用已验正文仅补 SI，并保留现有物理文件名不重命名）、`MAIN_FAILED`、`NOT_STARTED`、`NEEDS_REVIEW`；支持“只选这篇”/“仅正文失败”/“仅补 SI”；提交前重新核验 `recovery_preview` 与 `checkpoint`，强制重置付费翻译授权，绑定 `acquisition_live_task` | `ui.py:482-796`, `ui_acquisition_progress.py:343-350` | `test_acquisition_recovery.py:344-487`, `test_ui_retry_selection.py`, `test_ui_submission_lifecycle.py` | `[ENHANCE]` | `presenters/acquire_presenter.py`, `components/recovery_dialog.py`；`pages/test_acquire_recovery.py` |

### 2.4 独立 SI、人工续取与清单对账（`SI`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| SI-01 | 独立 SI 获取入口（无需正文）：按 DOI 校验输入（无 DOI 或错误格式阻断），可配每篇上限（1..100 默认 20）、单文件上限（1..2048 MiB 默认 100 MiB，超限走 `SKIPPED_TOO_LARGE`）、“同时获取审稿材料”（默认关）、AN 浏览器会话、等待秒数（0=持续等待）及自动续取开关；保存为 `DOI_ONLY` | `ui_supplements.py:8-114`, `standalone_supplements.py` | `test_ui_supplements.py`, `test_standalone_supplements.py` | `[ENHANCE]` | 升格为 `/acquire?mode=si` 一等标签页（替代深埋弹窗）+ 文献库快捷入口；`pages/test_si_acquire.py` |
| SI-02 | 独立 SI 已保存列表与关联正文：按当前文库展示已独立保存数与未关联正文数、完整性异常警告；单选打开附件（`FileRegistry`）或关联同 DOI 已入库正文（二次核对文库未切换 + 哈希/题名验证，保留独立原件与来源记录） | `ui_supplements.py:116-218` | `test_ui_supplements.py` | `[ENHANCE]` | `pages/acquire.py`（SI 池面板）+ `pages/library.py`（关联提示）；`pages/test_si_bind.py` |
| SI-03 | 正文与 SI 人工验证续取完整操作台（Q11）：触发 `INTERACTION_REQUIRED` 时在获取页与任务中心醒目展示站点、DOI、浏览器会话名、挑战类型、自动监测状态与指导，提供“立即重新检查 / 跳过当前论文 / 取消”；`paper_boundary` 阶段按钮为“继续后续论文”且禁用跳过 | `ui_tasks.py:20-61, 426-449, 522-587`, `ui_acquisition_progress.py:257-321` | `test_ui_task_controls.py`, `test_ui_interaction_monitoring.py` | `[ENHANCE]` | `components/interaction_console.py`, `pages/acquire.py`, `pages/tasks.py`；`pages/test_interaction_console.py` |
| SI-04 | `2026-12-02` SI 清单对账面板接入：展示 `inventory` 字段（官方清单声明数 `expected_count`、发现候选 `discovered_candidates`、唯一交付文件 `unique_delivered_files`、各路线尝试 `sources`、100 MiB 超限跳过 `SKIPPED_TOO_LARGE` 与审稿排除 `EXCLUDED`），**严格标注 `article_completeness="UNCONFIRMED"`（`MATCHED` 不等于整篇绝对完整）** | `supplement_inventory.py:95-267`, `docs/SI_INVENTORY_20261202.md` | `test_supplement_inventory.py` | `[ENHANCE]` | `presenters/si_inventory_presenter.py`, `components/si_inventory_panel.py`；`presenters/test_si_inventory_presenter.py` |

### 2.5 文献库、筛选、导入与批量整理事务（`LIB`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| LIB-01 | 文献库表格与同 SHA-256 归并：25 列元数据定义、`__selection__` 固定左侧且不可被保存视图隐藏、`headerCheckboxSelectionCurrentPageOnly=True`、`_view_row_key` 锁定组与成员；已验证同 PDF 来源归并展示来源计数，差异字段显示“各来源不同，双击查看”；支持切换“按来源逐条查看”与科学上下标安全渲染；双击组打开多来源明细且不混淆各自附件 | `ui_library.py:22-203, 541-584, 789-790, 957-1042` | `test_ui_catalog_groups.py`, `test_ui_scientific_text.py`, `test_library_organization_gaps.py:87-109, 147-172` | `[ENHANCE]` | `presenters/library_presenter.py`, `components/ag_table.py`, `pages/library.py`；`presenters/test_library_presenter.py`, `pages/test_library_page.py` |
| LIB-02 | 视图、列状态与标题模式持久化：列宽/列序/排序变更持久化到命名视图（排除 `__selection__`）；支持新建/切换命名视图、`wrap` 换行及 `bilingual` / `zh` / `original` / `custom` 标题模式（设置与文库视图联动） | `ui_library.py:58-119, 797-903`, `ui.py:822-840` | `test_library_organization_gaps.py:87-109, 147-172`, `test_ui_grid_edits.py` | `[ENHANCE]` | `presenters/library_presenter.py`, `components/ag_table.py`；`pages/test_library_views.py` |
| LIB-03 | 多维筛选与过期响应丢弃：支持关键词、分类目录、多选标签 + `AND/OR` 模式、未译、解析状态（兼容布尔与状态枚举）、固定集合、已保存筛选预设；同步 URL 查询参数；后台扫描返回前校验 `self.library_filters == requested_filters` 防旧结果覆盖 | `ui_library.py:396-495, 558-674, 904-917` | `test_ui_library_preview_background.py` | `[ENHANCE]` | `pages/library.py`（左侧筛选树 + URL 查询同步）, `presenters/library_presenter.py`；`pages/test_library_filters.py` |
| LIB-04 | 当前页全选 vs 全部筛选结果（跨页）与选材篮：明确区分“全选当前页”、“加入选材篮（仅当前勾选）”与“加入全部筛选结果（跨页全部）”；`marked_library_ids` 仅按服务端 `visible_rows` 展开真实 `member_ids`；选材篮支持查看/移出单条来源/保存为集合/跳转操作与研究，**随工作区持久保存** | `ui_library.py:122-138, 691-739, 931-936`, `ui.py:351-475` | `test_ui_selection_catalog.py`, `test_library_quick_actions.py` | `[ENHANCE]` | `workbench/web/selection.py`（持久化抽屉）+ `presenters/library_presenter.py`；`pages/test_selection_basket.py` |
| LIB-05 | 自由集合、已保存筛选与标签分组管理（`organization`）：防并发乐观锁（`before != baseline`）；禁止删除仍被已保存筛选引用的集合；修改前要求明确确认勾选与成员增减预览；支持文库级标签重命名/删除事务 | `ui_organization.py:9-371`, `ui_library.py:741-776, 1381-1461` | `test_ui_organization.py`, `test_library_organization_gaps.py:112-122` | `[KEEP]` | `presenters/organization_presenter.py`, `components/organization_drawer.py`；`pages/test_organization.py` |
| LIB-06 | 本地 PDF / 文件夹导入与目录选择器安全守卫：拒绝空/空白/引号空路径、相对路径、符号链接及 Windows 重解析点（junction）；支持单篇/多篇上传（≤200MB）与递归目录扫描；分类目录选择器禁止选入 `si`/`json`/`.an-workbench` 等内部目录，支持安全建子目录 | `ui_library.py:224-296, 1223-1379`, `ui_folders.py:13-361`, `ui_import_folders.py:12-348` | `test_ui_folders.py`, `test_import_folders.py`, `test_ui_import_paths.py`, `test_import_controls.py` | `[EXTRACT]` | 路径安全扫描与 `import_worker` 下沉至 `file_delivery.py` 与 `acquisition_workflow.py`；`components/folder_picker.py`；`pages/test_import_dialog.py` |
| LIB-07 | 文献详情与附件导入：编辑 `custom_name`/`title_zh`/`confirmed`/`tags`/`reading_status`；上传或指定本地附件（支持 `.tar.gz` 等双后缀与 5 种角色），保存至同分类共享 `SI/` 并保持父文绑定 | `ui_library.py:298-349, 1044-1221` | `test_import_controls.py` | `[ENHANCE]` | `components/paper_details_drawer.py`；`pages/test_paper_details.py` |
| LIB-08 | 批量补中文标题（保护人工已确认/手填译名）：`title_translation_scope` 严格排除人工保护项；支持离线单篇修改（不依赖模型预算）；远程批译需勾选明确授权、预估费用并设上限；入队后任务内重算范围，并发人工编辑优先 | `ui_title_translation.py:16-331`, `ui_library.py` | `test_ui_title_translation.py`（除 L222-240）, `test_ui_organization_translation_guard.py` | `[KEEP]` | `components/translation_dialog.py`, `presenters/translation_presenter.py`；`pages/test_translation_dialog.py` |
| LIB-09 | 命名模板、预览冲突与真实磁盘批量改名/移动/回滚：`NamingTemplateControl` + `organize_dialog`（保留/指定分类/移回根目录、缺失译名策略 `fallback`/`skip`/`translate`、表格改名编辑与表单漂移重预览校验）；正文在分类根、附件严格随所属正文迁入同分类共享 `SI/`（不移动其他论文 SI）；生成不可取消的 `"rename"`/`"rollback"` 原子事务并记录文件操作日志与验证回滚 | `ui_naming.py:6-122`, `ui_library.py:1463-2005`, `ui_tasks.py:656-704` | `test_ui_naming.py`, `test_ui_organization_translation_guard.py`, `test_ui_final_workflow.py` | `[ENHANCE]` | `presenters/rename_presenter.py`, `components/rename_drawer.py`；`pages/test_rename_transaction.py` |

### 2.6 解析、OCR 与关键词检索、上下文直读（`SRCH`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| SRCH-01 | 解析与 OCR 参数、版本切换与诊断：`parse_dialog` 分级展示普通/高级/专家参数（`ocr` 默认关、`include_si` 默认开）；展示前 20 篇已有解析版本并允许切换（只影响后续任务）；`render_parse_summary` 明确声明“页覆盖不表示科学信息准确率” | `ui_research.py:153-187, 272-414` | `test_ui_parse_versions.py:32-135`, `test_ui_catalog_sources.py` | `[ENHANCE]` | `components/parse_dialog.py`, `presenters/search_presenter.py`；`pages/test_parse_dialog.py` |
| SRCH-02 | 多来源同 PDF 消歧弹窗（`ui_catalog_sources`）：当选择集包含同 PDF 多条目录记录时，`submit_catalog_sources` 弹出 `ui.radio` 显式选定其一；无歧义或多选一快速直通；提交前再次核对未切换文库 | `ui_catalog_sources.py:10-148` | `test_ui_catalog_sources.py`, `test_ui_catalog_submission.py` | `[KEEP]` | `components/catalog_source_picker.py`；`pages/test_catalog_sources.py` |
| SRCH-03 | 关键词检索、双视图与并发防覆盖：支持范围（本次文库勾选交接 / 全库 / 选材篮 / 固定集合）、目录/标签/角色/章节过滤、`and`/`or`、精确匹配、分页；`state["searching"]` 锁防重复；返回时校验文库未切换且表单与范围未变化，否则丢弃过期结果；证据视图 vs 论文聚合视图切换 | `ui_research.py:416-820`, `ui_catalog_sources.py:39-70` | `test_search_ui_inflight.py`, `test_ui_catalog_groups.py` | `[ENHANCE]` | `presenters/search_presenter.py`, `pages/search.py`, `drafts.py`；`pages/test_search_page.py` |
| SRCH-04 | 原文上下文直接阅读（Q11 新增）与证据包导出：点击检索命中，右侧直接内嵌 `source_reader` 展示命中物理页前后多段原生上下文（`read_document_context(..., context_pages=1)`）、解析表格与图注，支持切页与切原页高清图像，无需手抄工件路径；保留一键加入选材篮、跳转 AI 研究与导出 MD/JSON 证据包 | `ui_research.py:690-745`, `research_app.py:1297-1343` | 新增 + `test_ui_reader.py` | `[ENHANCE]` | `components/source_reader.py`, `pages/search.py`；`pages/test_source_reader.py` |

### 2.7 AI 研究任务规划、策略与执行（`RES`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| RES-01 | 研究范围与材料快照：支持从选材篮/检索/结果复用进入，空选材提示引导至文献库或检索；明确可选 `include_si` 并提示非 PDF 附件支持边界；后续标签/集合变更不隐式改变历史快照 | `ui_research.py:833-861, 1170-1246` | `test_ui_research_submission.py`, `test_ui_final_workflow.py` | `[ENHANCE]` | `presenters/research_presenter.py`, `pages/research.py`；`pages/test_research_page.py` |
| RES-02 | 提取策略默认值与历史契约隔离：新建普通任务默认 `source_first`（“先读后组装”）；载入缺少 `extraction_strategy` 的历史任务严格保留 `direct`，不静默改写契约或自动抬高预算；载入预设拒绝已退役或未知策略值 | `ui_research.py:896-908, 974-1049, 1070` | `test_research_strategy.py:152-241` | `[KEEP]` | `presenters/research_presenter.py`；`presenters/test_research_presenter.py`, `pages/test_research_strategy.py` |
| RES-03 | 本地与远程自然语言规划：本地规划零模型调用并保留用户选定的执行模式；远程规划仅发送元数据且需勾选 `planning_consent` 与独立费用上限；`active_planning_job` 防重复提交；可编辑字段表格 + 文档页码/图像布局（`page`/`page_and_tiles`）+ 专家合同覆盖 | `ui_research.py:46-59, 912-1315, 1397-1573` | `test_ui_research_submission.py`, `test_ui_grid_edits.py` | `[ENHANCE]` | `presenters/research_presenter.py`, `pages/research.py`；`pages/test_research_planning.py` |
| RES-04 | 外发授权、额外页授权与草稿清权门禁：远程模式执行前必校验 `content_consent`；`max_supplement_rounds > 0` 时额外强制校验 `extra_pages_consent`；载入计划、应用预设、恢复草稿或修改关键范围时一律清除所有付费授权；`active_research_task` 按 `digest(task)` 防重复提交；实时展示两阶段执行与费用 | `ui_research.py:27-43, 952-958, 1038-1081, 1258-1396` | `test_ui_research_submission.py`, `test_ui_submission_lifecycle.py`, `test_ui_settings_wiring.py` | `[KEEP]` | `presenters/research_presenter.py`, `drafts.py`；`presenters/test_draft_store.py`, `pages/test_research_execution.py` |

### 2.8 研究成果分屏核对、原文阅读、修订与导出（`RSLT`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| RSLT-01 | 成果版本选择器与阅读别名：`result_version_label` 区分跨论文比较与常规目标；`result_source_names` 与 `display_claim_text` 生成 `文献1`、`文献1的SI1` 可读别名（Tooltip 与专家 JSON 保留不可变 `source_id`） | `ui_research.py:62-150, 1581-1600` | `test_ui_result_delivery.py` | `[ENHANCE]` | `presenters/results_presenter.py`, `pages/results.py`；`presenters/test_results_presenter.py` |
| RSLT-02 | 左右分屏核对与 `source_reader`（原页图像 + 区域放大 + 原文前后段上下文 + 完整 PDF）：点击记录字段/步骤/主张引用，调用 `citation_document` 校验来源一致性并瞬时定位右屏物理页（区分正文与 SI 独立页码）；支持缩放 100–250%、预设/自定义 0–1 坐标裁剪放大、`read_original_page_text`、`read_document_context`（Q11），Poppler 缺失友好降级；支持深链 `/results/{id}?source=...&page=...` | `ui_research.py:1648-1909`, `ui.py:135-349` | `test_ui_reader.py`, `test_ui_result_delivery.py`, `test_ui_files.py` | `[ENHANCE]` | `components/source_reader.py`, `pages/results.py`；`pages/test_results_split.py`, `pages/test_source_reader.py` |
| RSLT-03 | 材料不足与补充任务衔接：列出 `issues` 与 `requests`，支持一键跳转所属论文详情、查看请求原页或触发 `supplement_task`（不调用模型）生成新研究计划 | `ui_research.py:189-249, 1611-1646, 1794-1805` | `test_ui_result_delivery.py` | `[KEEP]` | `pages/results.py`, `presenters/results_presenter.py`；`pages/test_results_materials.py` |
| RSLT-04 | 不可变修订抽屉与版本历史：第 1 版原始结果永不修改；修订表单按记录/主张/诊断分别编辑，`not_reported` 自动清空值/单位/性质；**AI 修订与诊断项禁用并清除 `confirm`（人工确认仅限人工核对项）**；保留专家 JSON 替换与完整版本历史表 | `ui_revisions.py:9-108`, `ui_research.py:1806-1826, 1911-2129` | `test_ui_revisions.py`, `test_research.py:324-478` | `[EXTRACT]` | 纯转换函数下沉至 `workbench/revisions.py`；`components/revision_dialog.py`；`pages/test_revisions.py` |
| RSLT-05 | 多格式导出与基于范围新建任务：导出 `MD / CSV / JSONL` 与原生审计包（`FileRegistry` 注册下载链接），“基于此范围创建新任务”生成新 ID 跳转 `/research` | `ui_research.py:1827-1866`, `ui.py:123-133` | `test_ui_result_delivery.py`, `test_ui_final_workflow.py` | `[KEEP]` | `pages/results.py`；`pages/test_results_export.py` |

### 2.9 任务中心（`TASK`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| TASK-01 | 任务列表过滤与详情面板：搜索框、状态筛选（`全部` / `运行中` / `需关注` / `已完成`）、分页增量加载、四阶段汇总、逐文献/逐附件状态表、任务费用与不确定计费警告、规划清单链接、失败重试入口、CLI/MCP 原生科研运行历史载入 | `ui_tasks.py:77-359, 450-521, 705-788` | `test_ui_task_controls.py`, `test_ui_interaction_monitoring.py` | `[ENHANCE]` | 升级为 `/tasks` 独立双栏页（`presenters/tasks_presenter.py`, `pages/tasks.py`）；`pages/test_tasks_page.py` |
| TASK-02 | 浏览器连接诊断卡（`browser_connection_summaries`）：按论文聚合同会话诊断，仅识别封闭诊断码与封闭字段，不泄露原始 URL/异常文本、不自动重连、非浏览器任务绝不出现恢复按钮、已完成任务不显示重试提示 | `ui_tasks.py:64-74`, `task_view.py:87-202` | `test_browser_connection_cards.py:194-276` | `[KEEP]` | `components/browser_diagnostic_card.py`；`pages/test_tasks_browser_cards.py` |
| TASK-03 | 安全任务控制状态机：暂停/恢复/继续/跳过/取消；`rename`/`rollback` 非 `QUEUED` 时为原子事务禁止暂停/取消；`postprocess` 阶段或 `paper_boundary` 或非交互状态 `si_acquisition` 准确禁用跳过；点击时重验最新任务状态；事务期间抑制回滚区操作 | `ui_tasks.py:20-61, 522-704` | `test_ui_task_controls.py`, `test_ui_interaction_monitoring.py` | `[KEEP]` | `presenters/tasks_presenter.py`, `pages/tasks.py`；`presenters/test_tasks_presenter.py` |

### 2.10 设置、API 凭据与存储迁移（`SET`）

| ID | 行为与安全不变量 | 原模块与行号 | 原覆盖测试 | 处置 | 目标新模块与新测试落点 |
|---|---|---|---|---|---|
| SET-01 | API 密钥配置（`render_api_settings`）：打开不发送外网请求；不回显已有密钥（仅显示来源 `environment`/`windows`/`session`/`missing`）；受 `can_change_api_configuration`（无运行任务与存储迁移）锁定；支持 Windows 凭据管理器原子持久化与失败回滚；保存后清空输入框；“检查连接（不发论文）”仅流式请求模型列表 | `ui_api_settings.py:8-156`, `api_settings.py:33-387` | `test_ui_api_settings.py`, `test_api_settings_context.py` | `[ENHANCE]` | 升级为 `/settings?tab=api`（`presenters/settings_presenter.py`, `pages/settings.py`）；`pages/test_settings_api.py` |
| SET-02 | 三类目录存储管理与跨盘迁移向导（`storage_dialog`）：展示并支持修改文库、独立索引、工作区目录（禁止嵌套/重叠/符号链接/重解析点/非空目录）；迁移逐文件 SHA-256 核对、保留原件、工作区 Windows 凭据随迁、触发后禁用所有修改按钮并要求重启；活动任务或原生 `.owner` 锁存在时禁止修改 | `ui_storage.py:9-197`, `storage.py:20-189` | `test_ui_storage.py`, `test_storage.py`, `test_storage_startup.py` | `[ENHANCE]` | `/settings?tab=storage`；`pages/test_settings_storage.py` |
| SET-03 | 默认值、预设管理、环境诊断与界面密度：加载/保存标题显示模式、获取/入库命名/科研/翻译/解析默认值（保存不执行请求且不携带授权）、可复用预设 JSON 编辑、环境依赖诊断表（Poppler/Tesseract/Playwright/API）+ 新增表格行高密度选择（32/36/44px） | `ui.py:798-1080` | `test_ui_settings_wiring.py` | `[ENHANCE]` | `/settings?tab=defaults` & `tab=ui`；`pages/test_settings_defaults.py` |

---

## 3. Phase 2 共享业务规则下沉清单（删旧 UI 前独立提交与验证）

| 目标新模块 | 下沉来源（旧文件与行号） | 拟抽取函数 / 类 | 同期更新的调用与测试 |
|---|---|---|---|
| `workbench/revisions.py` | `ui_revisions.py:9-72` | `revised_field(original, kind, values)`、`revision_history_rows(result)` | `test_research.py:333` 改导 `workbench.revisions` |
| `workbench/acquisition_workflow.py` | `ui_acquisition.py:13-114, 206-519`；`ui_library.py:206-349` | `acquisition_workflow_preferences`、`acquisition_recipe`、`read_acquisition_preset`、`acquisition_postprocess_snapshot`、`translate_missing_english`、`AcquisitionPostprocessor`（含 `PostprocessContext` 与逐篇后处理）、`import_papers_worker` / `import_attachment_worker` | `test_scientific_naming.py:13`、`test_si_retry_preserves_name.py:10`、`test_ui_defaults.py:52` 改导新模块 |
| `workbench/file_delivery.py` | `ui_common.py:11-69`；`ui_folders.py:13-193`；`ui_import_folders.py:12-160` | `FileRegistry`、`split_tags`、`is_reparse_point`、`resolve_library_folder`、`create_library_subfolder`、`scan_library_folders`、`import_folder_locations`、`resolve_import_folder`、`initial_import_folder`、`list_import_folders` | `ui_cli` / FastAPI 文件端点共用 `FileRegistry`；补纯单测 |

---

## 4. 9 个混合测试文件与 3 个保留测试文件的逐行映射（Gate 1 重点审核）

处置原则：**所有纯后端测试函数逐字节不动**；仅更新 Phase 2 下沉函数的导入路径，并将末尾耦合旧 UI Widget/Mixin 的测试迁至 `tests/workbench/web/`。

### 4.1 3 个原地保留的边界 / 默认值 / 服务入口文件

1. **`tests/workbench/test_ui_boundary.py`**（50 行，2 测试）
   - `L21-43` `test_http_and_websocket_origin_boundary` — `[Backend/Security]` | **原地保留不动**（测 `LoopbackGuard`）。
   - `L46-50` `test_ui_help_keeps_existing_cli_lazy` — `[Backend/CLI]` | **原地保留不动**（测 `cli.entrypoint(["ui", "--help"])`）。
2. **`tests/workbench/test_ui_server.py`**（101 行，2 测试）
   - `L17-85` `test_local_server_renders_and_rejects_external_origin` — `[Backend/Server]` | **原地保留不动**（测 `ui_cli` 子进程、403/404 与 `"溯光"`/`"Aletheia Nexus"` 渲染）。
   - `L88-101` `test_old_page_lease_cannot_target_a_different_library` — `[Backend/Lease]` | **原地保留不动**（测 `ContextLease`）。
3. **`tests/workbench/test_ui_defaults.py`**（259 行，10 测试）
   - `L19-47` `test_new_ui_uses_public_first_visible_institution_fallback_without_api_consent` — `[Backend/Defaults]` | **原地保留不动**。
   - `L50-61` `test_new_workflow_parses_natively_without_enabling_ocr_or_paid_titles` — `[Service-Extracted]` | **原地保留函数，仅在 Phase 2 将 L52 `ui_acquisition` 改为 `acquisition_workflow`**。
   - `L64-79` `test_bootstrap_is_persistent_and_does_not_rewrite_existing_defaults_or_presets` — `[Backend]` | **原地保留不动**。
   - `L82-97` `test_any_explicit_saved_acquisition_section_is_preserved` — `[Backend]` | **原地保留不动**。
   - `L100-118` `test_context_initializes_ui_preferences_without_starting_browser_or_model` — `[Backend]` | **原地保留不动**。
   - `L121-181` `test_first_use_wait_is_unlimited_at_real_acquisition_adapter_boundary` — `[Backend]` | **原地保留不动**。
   - `L184-209` `test_readiness_distinguishes_dependency_detection_from_browser_and_rights` — `[Backend]` | **原地保留不动**。
   - `L212-219` `test_readiness_keeps_explicit_public_and_headless_preferences` — `[Backend]` | **原地保留不动**。
   - `L222-231` `test_ui_extra_includes_browser_python_dependency_but_core_stays_optional` — `[Backend]` | **原地保留不动**。
   - `L234-259` `test_core_cli_help_does_not_load_nicegui_or_playwright` — `[Backend]` | **原地保留不动**。

### 4.2 9 个混合测试文件逐函数明细

1. **`tests/workbench/test_research.py`**（720 行，16 测试）
   - `L62-88` `test_parse_search_paginate_and_snapshot` — `[Backend]` | 不动
   - `L91-99` `test_no_implicit_remote_request` — `[Backend]` | 不动
   - `L102-106` `test_parse_unknown_option_rejected` — `[Backend]` | 不动
   - `L109-141` `test_first_ai_prepare_uses_captured_parser_defaults_without_replacing_versions` — `[Backend]` | 不动
   - `L144-161` `test_metadata_planning_passes_parser_defaults_before_any_model_call` — `[Backend]` | 不动
   - `L165-224` `test_failed_planning_ledger_remains_in_persistent_workbench_task` — `[Backend]` | 不动
   - `L227-245` `test_legacy_parsed_artifact_discovered_without_reparse` — `[Backend]` | 不动
   - `L248-266` `test_selecting_old_version_changes_future_plans_only` — `[Backend]` | 不动
   - `L269-321` `test_same_pdf_bytes_with_distinct_source_declarations_keep_distinct_ids` — `[Backend]` | 不动
   - `L324-478` `test_human_revision_and_unicode_export_name` — `[Service-Extracted]` | **Phase 2 仅改 L333 导入至 `workbench.revisions`，函数逻辑零改动**
   - `L481-498` `test_extra_pages_require_fresh_execution_consent` — `[Backend]` | 不动
   - `L501-575` `test_material_request_adds_explicit_si_to_new_unapproved_plan` — `[Backend]` | 不动
   - `L578-601` `test_planning_preserves_user_limits_and_defaults_adaptive_pages_off` — `[Backend]` | 不动
   - `L604-622` `test_rules_and_material_selection_configure_a_valid_saved_plan` — `[Backend]` | 不动
   - `L625-647` `test_parse_source_failure_isolated_and_real_metadata_recorded` — `[Backend]` | 不动
   - `L650-720` `test_cancel_after_completed_paper_retains_native_diagnostics` — `[Backend]` | 不动

2. **`tests/workbench/test_scientific_naming.py`**（179 行，4 测试）
   - `L39-40` `test_known_markup_flattens_without_dropping_scientific_text_or_math` — `[Backend]` | 不动
   - `L79-110` `test_existing_rename_preview_and_transaction_share_plain_base_with_si` — `[Backend]` | 不动
   - `L113-133` `test_missing_translation_falls_back_to_rendered_original_and_math_is_not_lost` — `[Backend]` | 不动
   - `L136-179` `test_acquisition_per_item_automatic_naming_uses_same_rendering_without_translation` — `[Service-Extracted]` | **Phase 2 将 L13/L155/L167 改指 `acquisition_workflow.AcquisitionPostprocessor`**

3. **`tests/workbench/test_si_retry_preserves_name.py`**（58 行，1 测试）
   - `L13-58` `test_si_only_postprocess_keeps_existing_name_and_source_bytes` — `[Service-Extracted]` | **Phase 2 将 L10/L36/L52 改指 `acquisition_workflow.AcquisitionPostprocessor`**

4. **`tests/workbench/test_acquisition_recovery.py`**（487 行，12 测试）
   - `L93-121` `test_mixed_retry_scope_keeps_directory_tags_and_excludes_complete` — `[Backend]` | 不动
   - `L124-173` `test_si_retry_uses_actual_native_checkpoint_resume_without_main_fetch` — `[Backend]` | 不动
   - `L176-210` `test_failed_checkpoint_really_reenters_native_fetch_only_for_chosen_failure` — `[Backend]` | 不动
   - `L213-244` `test_moved_main_is_previewed_at_current_location_and_native_adapter_relocates` — `[Backend]` | 不动
   - `L247-266` `test_missing_checkpoint_never_trusts_old_verified_status` — `[Backend]` | 不动
   - `L269-284` `test_invalid_source_and_forged_hash_cannot_claim_resumable_main` — `[Backend]` | 不动
   - `L287-307` `test_completed_si_receipt_is_not_enough_when_attachment_bytes_are_missing` — `[Backend]` | 不动
   - `L310-317` `test_interrupted_task_without_result_uses_records_and_real_checkpoint` — `[Backend]` | 不动
   - `L320-332` `test_wrong_library_active_job_and_changed_checkpoint_are_rejected` — `[Backend]` | 不动
   - `L336-341` `test_malformed_history_checkpoint_is_actionable_and_never_used` — `[Backend]` | 不动
   - `L344-439` `test_frontend_retry_submits_only_selected_scope_and_resets_translation_consent` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_acquire_recovery.py`**（删除原文件末尾前确保迁移对等）
   - `L446-487` `test_new_retry_task_is_persisted_and_only_tracks_current_live_panel` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_acquire_recovery.py`**

5. **`tests/workbench/test_browser_connection_cards.py`**（276 行，9 测试）
   - `L67-93` `test_same_connection_is_one_card_with_main_and_si_counts_and_unchanged_receipt` — `[Backend]` | 不动
   - `L96-112` `test_distinct_connection_stages_are_separate_groups` — `[Backend]` | 不动
   - `L115-133` `test_running_task_uses_latest_native_records_and_current_paper_without_result` — `[Backend]` | 不动
   - `L139-140` `test_other_task_kinds_never_gain_browser_retry_or_paid_resend_controls` — `[Backend]` | 不动
   - `L143-150` `test_completed_task_keeps_historical_diagnostic_without_retry_hint` — `[Backend]` | 不动
   - `L163-167` `test_malformed_or_unknown_native_diagnostic_is_ignored` — `[Backend]` | 不动
   - `L170-191` `test_raw_fact_values_are_not_coerced_or_echoed_as_diagnostics` — `[Backend]` | 不动
   - `L233-266` `test_real_task_center_renders_one_safe_card_and_reuses_one_existing_preview` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_tasks_browser_cards.py`**
   - `L269-276` `test_real_completed_task_dialog_does_not_offer_retry_button` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_tasks_browser_cards.py`**

6. **`tests/workbench/test_research_strategy.py`**（258 行，8 测试）
   - `L21-39` `test_configure_strategy_saves_new_fingerprint_without_changing_old_plan_or_budget` — `[Backend]` | 不动
   - `L43-48` `test_configured_strategy_rejects_retired_and_unknown_values` — `[Backend]` | 不动
   - `L51-149` `test_workbench_source_first_runs_two_native_mock_stages_then_reuses_cache` — `[Backend]` | 不动
   - `L152-173` `test_ordinary_ui_strategy_selection_is_saved_and_old_plan_choice_is_loaded` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_research_strategy.py`**
   - `L176-198` `test_strategy_preset_roundtrip_and_retired_choice_rejection` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_research_strategy.py`**
   - `L208-228` `test_new_ordinary_ui_plans_default_to_source_first_without_raising_budget` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_research_strategy.py`**
   - `L231-241` `test_old_ui_task_without_strategy_keeps_legacy_direct_choice` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_research_strategy.py`**
   - `L244-258` `test_local_mode_with_default_strategy_does_not_construct_or_call_model` — `[Backend]` | 不动

7. **`tests/workbench/test_library_organization_gaps.py`**（172 行，6 测试 — 盘点新识别第 7 个混合文件）
   - `L27-59` `test_explicit_root_move_keeps_shared_si_and_can_restore_category` — `[Backend]` | 不动
   - `L62-84` `test_parse_status_filter_can_be_saved_reopened_and_keeps_bool_compatibility` — `[Backend]` | 不动
   - `L87-109` `test_scenario_ten_view_never_hides_selection_control` — `[Legacy-UI]` | **迁至 `tests/workbench/web/presenters/test_library_presenter.py` & `pages/test_library_views.py`**
   - `L112-122` `test_tag_selection_accepts_existing_and_new_values_without_breaking_text_import` — `[Service-Extracted]` | **Phase 2 改指 `file_delivery.split_tags`**
   - `L125-144` `test_file_operations_show_newest_creation_time_instead_of_random_id` — `[Backend]` | 不动
   - `L147-172` `test_named_views_restore_their_title_preference_independently` — `[Legacy-UI]` | **迁至 `tests/workbench/web/presenters/test_library_presenter.py`**

8. **`tests/workbench/test_ui_parse_versions.py`**（135 行，2 测试 — 盘点新识别混合文件）
   - `L15-29` `test_version_projection_has_gated_title_and_role_without_changing_identity` — `[Backend]` | **纯 `WorkbenchResearch` 测试：原地保留于 `test_research_parse_versions.py`（从旧文件拆出，零改动）**
   - `L32-135` `test_version_widgets_show_actual_title_role_date_status_but_switch_exact_ids` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_parse_dialog.py`**

9. **`tests/workbench/test_ui_title_translation.py`**（267 行，6 测试 — 盘点新识别混合文件）
   - `L77-115` `test_missing_scope_preserves_every_existing_and_manual_title` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_translation_dialog.py`**
   - `L117-150` `test_single_manual_title_save_preserves_original_pdf_and_source` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_translation_dialog.py`**
   - `L152-194` `test_batch_defaults_to_missing_only_and_reuses_actual_cache_without_consent` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_translation_dialog.py`**
   - `L196-220` `test_manual_title_save_does_not_depend_on_valid_model_budget` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_translation_dialog.py`**
   - `L222-240` `test_new_naming_default_prefers_saved_chinese_and_falls_back_without_charges` — `[Backend]` | **纯 `defaults`+`LibraryService`+`TranslationService` 测试：保留于非 UI 测试 `tests/workbench/test_naming_defaults.py`（逻辑零改动）**
   - `L243-267` `test_remote_title_requires_consent_and_queued_manual_edit_wins` — `[Legacy-UI]` | **迁至 `tests/workbench/web/pages/test_translation_dialog.py`**

---

## 5. 47 个纯旧 UI 测试文件 1 对 1 替换映射与跨文件依赖提示

### 5.1 30 个 `test_ui_*.py` 映射

| 旧测试文件 | 新测试落点（`tests/workbench/web/...`） |
|---|---|
| `test_ui_acquisition_groups.py` | `presenters/test_acquire_presenter.py` + `pages/test_acquire_placement.py` |
| `test_ui_acquisition_phases.py` | `pages/test_acquire_progress.py` |
| `test_ui_api_settings.py` | `pages/test_settings_api.py` |
| `test_ui_auto_resume_settings.py` | `pages/test_acquire_settings.py` |
| `test_ui_catalog_groups.py` | `presenters/test_library_presenter.py` + `presenters/test_home_presenter.py` + `pages/test_search_page.py` |
| `test_ui_catalog_sources.py` | `pages/test_catalog_sources.py` |
| `test_ui_catalog_submission.py` | `pages/test_catalog_sources.py` + `pages/test_research_page.py` |
| `test_ui_files.py` | `presenters/test_file_delivery.py` + `pages/test_file_endpoints.py` |
| `test_ui_final_workflow.py` | `pages/test_end_to_end_workbench.py` + `smoke/test_browser_workflows.py` |
| `test_ui_folders.py` | `presenters/test_file_delivery.py` + `pages/test_import_dialog.py` |
| `test_ui_grid_edits.py` | `pages/test_library_views.py` + `pages/test_research_planning.py` |
| `test_ui_import_paths.py` | `pages/test_import_dialog.py` |
| `test_ui_interaction_monitoring.py` | `pages/test_interaction_console.py` + `pages/test_tasks_page.py` |
| `test_ui_library_preview_background.py` | `pages/test_library_filters.py` |
| `test_ui_naming.py` | `presenters/test_rename_presenter.py` + `pages/test_rename_transaction.py` |
| `test_ui_organization.py` | `pages/test_organization.py` |
| `test_ui_organization_translation_guard.py` | `pages/test_rename_transaction.py` + `pages/test_translation_dialog.py` |
| `test_ui_reader.py` | `pages/test_source_reader.py` |
| `test_ui_research_submission.py` | `pages/test_research_planning.py` + `pages/test_research_execution.py` |
| `test_ui_result_delivery.py` | `presenters/test_results_presenter.py` + `pages/test_results_split.py` + `pages/test_results_export.py` |
| `test_ui_retry_selection.py` | `pages/test_acquire_recovery.py` |
| `test_ui_revisions.py` | `presenters/test_revisions_service.py` + `pages/test_revisions.py` |
| `test_ui_scientific_text.py` | `presenters/test_library_presenter.py` |
| `test_ui_selection_catalog.py` | `pages/test_selection_basket.py` |
| `test_ui_settings_wiring.py` | `pages/test_settings_defaults.py` |
| `test_ui_storage.py` | `pages/test_settings_storage.py` + `pages/test_storage_lock.py` |
| `test_ui_submission_lifecycle.py` | `pages/test_action_guard.py` + `pages/test_acquire_recovery.py` |
| `test_ui_supplements.py` | `pages/test_si_acquire.py` + `pages/test_si_bind.py` |
| `test_ui_task_controls.py` | `presenters/test_tasks_presenter.py` + `pages/test_tasks_page.py` |
| `test_ui_workflows.py` | `presenters/test_acquisition_workflow.py` |

### 5.2 17 个未带 `test_ui_` 前缀的纯 UI 测试映射

| 旧测试文件 | 新测试落点（`tests/workbench/web/...`） |
|---|---|
| `test_acquisition_editor.py` | `presenters/test_acquire_presenter.py` + `pages/test_acquire_disambiguation.py` |
| `test_acquisition_incremental_postprocess.py` | `presenters/test_acquisition_workflow.py` |
| `test_acquisition_live_progress.py` | `presenters/test_live_hub.py` + `pages/test_acquire_progress.py` |
| `test_acquisition_parse_options.py` | `presenters/test_acquisition_workflow.py` |
| `test_acquisition_placement_dialog.py` | `pages/test_acquire_placement.py` |
| `test_acquisition_preferences.py` | `presenters/test_acquisition_workflow.py` + `pages/test_acquire_settings.py` |
| `test_acquisition_ux_review.py` | `pages/test_acquire_page.py` |
| `test_home_first_steps.py` | `presenters/test_home_presenter.py` + `pages/test_home_page.py` + `pages/test_guide_page.py` |
| `test_home_live_tasks.py` | `presenters/test_live_hub.py` + `pages/test_home_page.py` |
| `test_import_controls.py` | `presenters/test_acquisition_workflow.py` + `pages/test_paper_details.py` |
| `test_import_folders.py` | `presenters/test_file_delivery.py` |
| `test_input_normalization_ui.py` | `pages/test_normalization.py` |
| `test_library_quick_actions.py` | `pages/test_library_page.py` + `pages/test_paper_details.py` |
| `test_normalization_dialog_recovery.py` | `pages/test_normalization.py` |
| `test_parameter_presets.py` | `pages/test_acquire_settings.py` |
| `test_parameter_sections.py` | `pages/test_settings_defaults.py` |
| `test_search_ui_inflight.py` | `pages/test_search_page.py` |

### 5.3 旧测试跨文件辅助导入清单（Phase 5 重写时需同步解耦）

- `test_acquisition_parse_options.py` 通过 `runpy.run_path` 调用 `test_ui_workflows.py`。
- `test_ui_acquisition_phases.py` 导入 `test_ui_interaction_monitoring.py` 的 `mount`。
- `test_ui_organization.py` 导入 `test_library_quick_actions.py` 的 `library_callback`。
- `test_ui_submission_lifecycle.py` 导入 `test_ui_retry_selection.py` 的 `retry_view`、`service`。
- `test_research_strategy.py` 导入 `test_ui_research_submission`、`test_ui_catalog_submission`。
- `test_ui_parse_versions.py`（`L7` 导入 `test_research.research`）与 `test_ui_retry_selection.py`（导入 `test_acquisition_recovery` 夹具）引用纯后端测试夹具——拆分出 `test_research_parse_versions.py` 后仍直接复用 `test_research.research` 夹具，无需修改 `test_research.py`。

---

## 6. 六维状态注册表覆盖检查表

`workbench/web/status_registry.py` 必须 100% 登记以下来源的全部状态/枚举码（由 `tests/workbench/web/presenters/test_status_registry.py` 自动断言全覆盖且维度色板不跨界混用）：

| 维度 (`dimension`) | 界面维度前缀 | 语义色板 Token | 覆盖状态码范围 |
|---|---|---|---|
| `source`（来源与身份） | `正文` / `来源` | `--an-dim-source-*` | `VERIFIED`, `RETRIEVED_UNVERIFIED`, `local_declared`, `acquisition_verified`, `ORIGINAL`, `REGISTERED`, `DECLARED`, `MATCH`, `MISMATCH`, `UNKNOWN`, `NO_MATCH`, `AMBIGUOUS`, `RESOLVED` |
| `acquisition`（获取与任务过程） | `获取` / `任务` | `--an-dim-acq-*`（失败/告警用 `--an-tone-warn/danger-*`） | `QUEUED`, `RUNNING`, `PAUSE_REQUESTED`, `PAUSED`, `CANCEL_REQUESTED`, `CANCELLED`, `INTERRUPTED`, `COMPLETED`, `PARTIAL`, `FAILED`, `RESTORED`, `EXHAUSTED`, `ERROR`, `RUNNER_ERROR`, `INVALID_DOI`, `BROWSER_UNAVAILABLE`, `UNSAFE_URL`, `ENTITLEMENT_REQUIRED`, `ACCESS_DENIED`, `ACCESS_BLOCKED`, `INVALID_PDF`, `TOO_LARGE`, `REDIRECT_ERROR`, `REQUEST_ERROR`, `NETWORK_ERROR`, `RATE_LIMITED`, `SERVICE_ERROR`, `DEFERRED`, `MOVED`, `STAGED`, `STAGING`, `PROMOTING`, `SAVED`, `REUSED`, `CACHED`, `SKIP`, `SKIPPED`, `ROLLED_BACK`, `ROLLBACK_REQUIRED`, `NOT_FOUND`, `PENDING`, `ALREADY_PRESENT`, `CNKI_TITLE`, `NOT_REQUESTED`, `NOT_ATTEMPTED`, `BUDGET_EXHAUSTED`, `started`, `completed`, `timeout`, `network_error`, `PREPARED` |
| `supplement`（补充材料 SI 与对账） | `SI` / `SI清单` | `--an-dim-si-*` | `DOI_ONLY`, `MAIN_LINKED`, `SI_NOT_FOUND`, `SKIPPED_TOO_LARGE`, `SUPPLEMENT_PAGE_LIMIT`, `SUPPLEMENT_PAGE_DEPTH_LIMIT`, `SUPPLEMENT_PAGE_FAILED`, `UNHANDLED_ATTACHMENT`, `EXCLUDED_ATTACHMENT`, `EMPTY_SUPPLEMENT_PLACEHOLDER`, `PEER_REVIEW_EXCLUDED`, `METADATA_UNAVAILABLE`, `PMC_LOOKUP_UNAVAILABLE`, 以及 `supplement_inventory.py` 全部状态（`DISCOVERED`, `NOT_CHECKED`, `NOT_SUPPORTED`, `DISCOVERY_INCOMPLETE`, `CHECKED`, `INCOMPLETE`, `UNCONFIRMED`, `CONFLICT`, `MATCHED`, `NOT_DELIVERED`, `EXCLUDED`） |
| `parse`（解析与翻译） | `解析` / `译名` | `--an-dim-parse-*` | `UNPARSED`, `PARSED`, `READY`, `TRANSLATED`, `PRESERVED_MANUAL`, `unchecked` |
| `human`（人工干预与确认） | `人工` | `--an-dim-human-*` | `INTERACTION_REQUIRED`, `AUTH_REQUIRED`, `BOT_CHALLENGE`, `CAPTCHA`, `AUTHENTICATION`, `SSO`, `MFA`, `ENTITLEMENT`, `human_confirmed`, `human_revised`, `ai_revised`, `review_required` |
| `science`（科学报告与证据） | `科学` | `--an-dim-science-*` | `FIELD_STATUS` 与 `NATURE` 全集（`reported`, `not_reported`, `uncertain`, `ambiguous`, `conflicting`, `inferred`, `derived`, `normalized`, `source_located`, `ai_synthesis`, `author_interpretation`） |
