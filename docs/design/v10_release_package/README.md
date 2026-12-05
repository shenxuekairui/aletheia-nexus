# 溯光（Aletheia Nexus）v10「天光长廊 · Clerestory Gallery」最终交付包

> 本仓库按确认范围仅收录本目录的 **5 份 Markdown 文档**。`index.html`、`screenshots/` 与 `screenshots_before/`（共 48 张 PNG）仅保留在本地完整离线归档中，不随 Git 提交；下文中的图库和截图路径是本地归档索引。Markdown 文档之间的相对链接可直接使用。

---

## 目录导航

| 文件 | 内容与用途 | 快速打开 |
| :--- | :--- | :--- |
| **修改前后交互对比视觉画廊** | ./index.html（本地归档：`./index.html`） | 零外部 CDN 依赖；支持“**单图浏览 / 修改前后对比（Before vs After）**”模式切换、分类筛选与灯箱放大（`Esc` / `←` / `→`） |
| **最终全站精修修改清单** | [./changelog_v10_final.md](./changelog_v10_final.md) | 逐项列出基础组件质感、四声部字体排版、品牌图形表达与全部 9 个页面的修改前后差异 |
| **最终设计体系与组件规范** | [./design_system_v10.md](./design_system_v10.md) | 收敛版四声部排版法则（Sans / Serif / Mono + Tabular）、精细化组件令牌、GPU 合成光场及未来模块扩展指南 |
| **路由、页面与业务绑定清单** | [./routes_and_pages_inventory.md](./routes_and_pages_inventory.md) | 全部 11 条 SPA 路由、9 个主页面、12+ 个弹窗/抽屉、存储迁移锁屏及真实 Presenter/Service 绑定核查 |
| **真实性核查、验收与回归报告** | [./qa_and_regression_report.md](./qa_and_regression_report.md) | 样本真实性边界声明、引文逐字一致性检查、全站效率指标、7 组多倍率缩放矩阵及接手前 `125 / 125` pytest 验收记录与本轮合并回归说明 |
| **修改前后双版本截图（各 24 张）** | `./screenshots/` 与 `./screenshots_before/` | `1280×800`、`1920×1080`、`DPR=2.0`、`OS 150%`、`1024×768` 与 `Browser Zoom 125%` 实机渲染对比 |

---

## 最终收敛亮点速览

### 1. 基础组件商业级精修与四声部字体落地（01（本地归档：`./screenshots/01_home_populated.png`） / 06（本地归档：`./screenshots/06_library_calm.png`））

| 修改前（v10 初版） | 最终收敛版（v10 Final） |
| :---: | :---: |
| 主页修改前：`./screenshots_before/01_home_populated.png`（仅本地归档） | 主页最终版：`./screenshots/01_home_populated.png`（仅本地归档） |

- **去重且融入建筑感天光的品牌罗盘**：移除首页右上角带框数字复制盒，转为无边界科研溯源罗盘与 `获取 · 整理 · 检索 · 核对` 阶段直达链；侧边导览图标同步升级为“溯光天光方窗与折光焦点”原生品牌徽记。
- **全面清除工程化全大写编号**：彻底删除全站 11 处残留英文工程化标签（`LITERATURE LEDGER`、`PROCESS LOG & CONTINUATION`、`VERIFICATION MONOGRAPH`、`LOCKED SOURCES`、`CHAPTER 01` 等），确立 **UI Sans / 学术 Serif / 标识符 Mono / 数值 Tabular** 的统一排版法则。
- **基础组件质感精修**：为主按钮注入光学微渐变与内高光，收紧输入框焦点外环、下拉浮层圆角项、分割控件内嵌槽与状态徽章发丝边框。

### 2. 文献库与高倍缩放空间效率跃升（06（本地归档：`./screenshots/06_library_calm.png`） / 24（本地归档：`./screenshots/24_browser_zoom_125_library.png`））

| 修改前（125% 缩放） | 最终收敛版（125% 缩放） |
| :---: | :---: |
| 125% 缩放文献库修改前：`./screenshots_before/24_browser_zoom_125_library.png`（仅本地归档） | 125% 缩放文献库最终版：`./screenshots/24_browser_zoom_125_library.png`（仅本地归档） |

- **紧凑无冗余的状态列与完整期刊列**：AG Grid 单元格内自动剥离“正文 · / SI · / 解析 · ”重复前缀（保留完整悬停解释），释放水平宽度后在 `1280×800` 下可完整显示 **标题 + 正文状态 + SI + 解析 + 年份 + 期刊 + 分类目录**。
- **125% 缩放单行横向筛选带**：低于 `1100px` 时目录树自动收束为约 `46px` 单行可横滑筛选胶囊带，实测在 `1024×640` 下首屏直接露出 **4 篇文献**，零水平溢出。

### 3. 长时科研阅读与多任务分组队列（10（本地归档：`./screenshots/10_search_context_reader.png`） / 12（本地归档：`./screenshots/12_results_verification.png`） / 14（本地归档：`./screenshots/14_tasks_center.png`））

- **检索与成果双栏阅读提升**：`SourceReader` 三联页签改为单行紧凑图标布局（在 `/results` 狭窄右栏无滚动箭头），并加入 `第 N 页` 页码分隔胶囊与 `14px / 1.78` 行高。
- **任务中心分组队列**：左栏按 `需人工处理` / `运行中` / `已完成` 分组组织，并附带类型标签与底部细粒度进度条。
