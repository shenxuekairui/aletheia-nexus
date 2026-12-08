# 溯光（Aletheia Nexus）全站路由、页面与真实业务绑定清单（终版）

本清单核查全站 11 条 SPA 路由、9 个主页面、12+ 个弹窗/抽屉与存储锁定屏，确认所有交互操作均直接驱动对应 Presenter 与底层安全服务，无任何模拟按钮或虚假展示交互。

---

## 1. 全局外壳（`shell.py` & `router.py`）

| 模块 / 区域 | 实现位置 | 真实绑定功能 |
| :--- | :--- | :--- |
| 侧边导览栏 `aside.an-sidebar` | `src/aletheia_nexus/workbench/web/shell.py` | 唯一天光方窗品牌徽记、`aria-label="主导航"`、SPA 无刷新路由切换、`app_ctx.tasks.pending_count()` 实时任务徽标 |
| 顶栏状态与选材篮抽屉 `header.an-topbar` | `src/aletheia_nexus/workbench/web/shell.py` | 当前文库标识、需确认任务快捷芯片、选材篮篇数提示、跨页同步 `SelectionBasket` 抽屉与 `save_collection()`（已收敛 Sans + Tabular 排版） |
| 全局快捷命令面板 (`Ctrl+K`) | `src/aletheia_nexus/workbench/web/components/command_palette.py` | 实时过滤全部文库标题/DOI 与快捷命令，输入法安全回车处理（IME-safe） |
| 跨盘存储迁移等待重启锁屏 | `src/aletheia_nexus/workbench/web/shell.py` | 检测 `ctx.storage_lock_state()` 存在迁移锁时安全阻塞并发操作并提示当前数据目录与重启说明 |

---

## 2. 全量 11 条 SPA 路由清单（`router.py`）

| 序号 | 路由 | 标题 | 密度区 | 渲染入口与 Presenter | 最终收敛核心特性 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | `/` | 主页 | `COMFORTABLE` | `render_home_page` / `HomePresenter` | 无边界科研溯源罗盘 + 4 阶段直达链、真实统计 KPI 卡、置顶人工验证提醒、继续研究与实时进度、空库五步引导（“浏览文献库”准确命名） |
| 2 | `/acquire` | 获取论文 | `COMFORTABLE` | `render_acquire_page` / `AcquirePresenter`、`SIInventoryPresenter` | 论文获取 / 独立 SI 获取池 / 本地 PDF 导入 3 模式槽、解析预览、AI 整理授权门控、标题歧义消歧与实时控制台 |
| 3 | `/library` | 文献库 | `COMPACT` | `render_library_page` / `LibraryPresenter` | 192px 目录树（`<1100px` 自动收束为单行横向筛选带）、AG Grid 精简状态徽章（`1280px` 完整显示期刊与目录）、右侧文献速览与底部批操作浮条 |
| 4 | `/search` | 科研检索 | `COMPACT` | `render_search_page` / `SearchPresenter` | 本地零费用检索、左侧命中证据流 + 右侧 `SourceReader`（无 `pdftoppm` 且已解析时默认展开“前后段上下文”并标出页码分隔） |
| 5 | `/research` | 研究任务 | `COMPACT` | `render_research_page` / `ResearchPresenter` | 自然语言科研目标、关联 SI 勾选、本地零费用计划与远程规划内容授权门控、右侧 sticky 选材范围边界栏 |
| 6 | `/research/{task_id}` | 研究任务详情 | `COMPACT` | `render_research_page` / `ResearchPresenter` | 按 `task_id` 加载指定研究计划或执行历史 |
| 7 | `/results` | 成果与核对 | `COMPACT` | `render_results_page` / `ResultsPresenter` | 多版本结果切换、已锁定溯源材料快跳、4 标签核对面板、右栏三联紧凑阅读器（无折叠箭头）与 MD/CSV/JSONL 导出 |
| 8 | `/results/{artifact_id}` | 成果核对详情 | `COMPACT` | `render_results_page` / `ResultsPresenter` | 精准加载指定不可变 `.result.json` 与原页上下文对照 |
| 9 | `/tasks` | 任务中心 | `COMPACT` | `render_tasks_page` / `TasksPresenter` | 按 `需人工处理` / `运行中` / `已完成` 分组的多任务队列卡（含类型徽章与迷你进度条）、4 视图筛选、机构单点登录控制台、SI 对账台 |
| 10 | `/settings` | 设置 | `COMFORTABLE` | `render_settings_page` / `SettingsPresenter` | 本地运行环境只读检测、习惯默认值配置、API 密钥隔离管理、三类物理目录独立标题+等宽路径迁移校验、界面密度与标题模式设置 |
| 11 | `/guide` | 操作指南 | `COMFORTABLE` | `render_guide_page` | 中文 `第 01–08 章` 出版物手稿版式 + 六维语义图例 + 关键词即时筛选 |

---

## 3. 共享组件与弹窗清单（全量已统一 `.an-modal-card` + `.an-inset-panel`）

- `action_guard.py`（异常安全守卫与专家堆栈诊断弹窗）
- `ag_table.py`（AG Grid 中文表格包装器，优化状态前缀剥离与双语标题呈现）
- `catalog_source_picker.py`（同 PDF 字节多目录来源消歧选择器）
- `folder_picker.py`（物理分类目录浏览与安全新建窗）
- `normalization_dialog.py`（AI 清单整理预算与内容授权窗）
- `organization_drawer.py`（批量标签与固定研究集合管理窗）
- `parse_dialog.py`（全文本地解析、OCR 与不可变版本切换窗）
- `placement_dialog.py`（获取前分类与标签预配窗）
- `recovery_dialog.py`（草稿安全恢复与授权重置确认窗）
- `rename_drawer.py`（科研命名模板预览与原子事务重命名/迁移窗）
- `revision_dialog.py`（不可变派生修订版本 `v2+` 创建窗）
- `source_reader.py`（紧凑三联页签 + 分页符上下文阅读与原页图像放大器）
- `translation_dialog.py`（中文译名人工精修与 AI 翻译授权窗）
- 页面内嵌弹窗：`open_details_drawer`（`pages/library.py`，含中英文 `reading_status` 兼容归一化与 SI 上传）、导出对话框（`pages/search.py`、`pages/results.py`）
