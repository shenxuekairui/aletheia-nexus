# 溯光（Aletheia Nexus）v10 最终定向精修修改清单（Before vs After）

本清单汇总本轮面向“成熟商业产品完成度”开展的全站定向精修改动（接手时共涉及 31 个受控前端文件，范围包含页面、共享组件、表现器及 `theme.css`；不变更后端业务文件与数据契约）。

---

## 一、全局视觉质感与基础组件（`assets/theme.css`）

| 改进类别 | 修改前（Baseline v10） | 最终收敛版（Final v10） |
| :--- | :--- | :--- |
| **主操作按钮** | 纯平色块填充，略显普通管理后台质感 | 增加垂直微渐变 `1E5FB3 → 16529E`、顶部 1px 内高光与微弱投影反馈 |
| **描边与二次按钮** | 单层边框透明底 | 纯白纸面配 `rgba(17,34,62,0.17)` 精细描边与悬停钴蓝柔化，统一 `min-block-size: 34px` |
| **输入框 / 下拉 / 弹窗** | 基础轮廓线，下拉菜单与蒙层细节偏硬 | 内嵌微暗影 `inset 0 1px 2px`、聚焦 `3px` 柔蓝焦环、`.q-menu` `12px` 圆角条目、`.q-dialog__backdrop` 4px 虚化 |
| **分割胶囊与状态徽章** | 扁平白底轨道；状态胶囊无边线（中性态近乎无底色） | 内凹浅灰蓝轨道托起纯白激活滑块；全部六维与中性状态徽章补全 `1px` 语义发丝边 |
| **表格（AG Grid）** | 默认纯平分割；1280px 宽度下期刊列右端被裁 | `#E2EBF5` 清晰表头底线、`.ag-row-selected` 左侧 3px 钴蓝选中条、配合精简状态列后 `1280px` 下全字段完整显示 |

---

## 二、字体排版体系与去工程化编号（全站 9 页面 + 3 共享组件）

| 文件 | 具体改动 |
| :--- | :--- |
| `assets/theme.css` | 新增 `.an-tabular` 用于含数字中文；将 `.an-section-kicker` 与 `.an-tree-heading` 取消全大写 `uppercase` 与工程感宽字距，回归清爽中文层级 |
| `pages/acquire.py` | 移除 `01 · ACQUISITION & INTAKE`；子标签页大标题改用规范 Sans 标题 `.an-section-title` |
| `pages/library.py` | 移除 `02 · LITERATURE LEDGER`；“文献速览”与“索引目录”统一采用 `.an-tree-heading pt-0` |
| `pages/tasks.py` | 移除 `03 · PROCESS LOG & CONTINUATION` 与 `任务队列 · QUEUE` 后缀；队列项与详情标题去掉多余 `an-serif` |
| `pages/search.py` | 移除 `04 · EVIDENCE SEARCH & READER`；命中计数改用 `.an-tabular`，空状态标题回归 UI Sans |
| `pages/research.py` | 移除 `05 · RESEARCH ORCHESTRATION`；来源计数改为 `.an-tabular`，右侧文献清单移除多余 `an-serif` |
| `pages/results.py` | 移除 `06 · VERIFICATION MONOGRAPH`；将 `LOCKED SOURCES` / `RECORD` / `核验原页 · VERIFICATION MONOGRAPH` 全面中文化为“已锁定溯源材料”、“结构化记录”、“原文核验”；引文跳页按钮改为 `.an-tabular` |
| `pages/settings.py` | 移除 `07 · PREFERENCES & DIAGNOSTICS` |
| `pages/guide.py` | 移除 `08 · SCHOLAR HANDBOOK` 与 `CHAPTERS`；章节眉标 `CHAPTER 01` → `第 01 章` |
| `shell.py` & `command_palette.py` | “选材篮”抽屉标题、`BRAND_SHORT` 回归干净 Sans；选中计数改 `.an-tabular`；快捷面板底部说明去掉多余 `an-mono` |

---

## 三、品牌表达、阅读体与页面效率专项精修

1. **品牌图形（`shell.py` & `home.py`）**：
   - `shell.py` `.an-brand-mark` 升级为原创“溯光天光方窗与折光焦点”品牌符号；
   - `home.py` 移除了与 4 项 KPI 重复的带框小卡片，改为无缝融入 Hero 右上角的**无边界科研溯源罗盘**与 `• 获取 · • 整理 · • 检索 · • 核对` 导航轨迹；空库按钮“查看文献库示例”实事求是更名为“浏览文献库”。
2. **文献库效率与 125% 缩放（`library_presenter.py`, `ag_table.py`, `theme.css`）**：
   - `ag_table.py` 在表格单元格展示中去掉 `正文 ·` / `SI ·` / `解析 ·` 冗余前缀（悬停 tooltip 仍保留完整维度解释）；优化列宽与 `flex` 分配使 `1280×800` 下期刊与分类列清晰可见；
   - `@media (max-width: 1100px)` 将 `.an-filter-tree` 收束为 `~46px` 单行可横滑筛选带，实测在 `1024×640`（125% 缩放）下无需下翻即直出 **4 行论文记录**。
3. **长时间阅读与狭窄分屏阅读器（`source_reader.py`, `theme.css`）**：
   - 新增 `.an-reader-tabs` 紧致三联页签（确保 `/results` `380px` 右栏下三页签完整无滚动箭头）；
   - 上下文阅读区行高提升至 `1.78`（`14px`）并注入跨页 `第 N 页` 清晰分界胶囊。
4. **任务中心多任务组织（`pages/tasks.py`, `theme.css`）**：
   - 左侧任务列表升级为按 `需人工处理` / `运行中` / `已完成` 三层分组的多任务队列卡（`.an-queue-card`），每张卡内置任务类型小标签（`获取` / `解析` / `规划` 等）、状态徽章与细粒度底部进度条（`.an-queue-mini-bar`）。
