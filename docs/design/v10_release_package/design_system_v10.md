# 溯光（Aletheia Nexus）设计体系规范 · v10 最终收敛版「天光长廊」

> **阶段定位**：随着本轮专项精修收官，本文档确立的 v10 最终规范即作为 AN（溯光）后续所有功能开发（含实验管理、课题/项目、数据分析等新模块）的统一设计基础。

---

## 1. 整体空间与双材质建筑语法

- **艺术方向**：天光长廊（Clerestory Gallery）——外围导航与顶栏采用轻盈通透的漫射磨砂玻璃材质（`--an-bg-glass` / `backdrop-filter: blur(22px)`），承载文献账本、检索阅读纸页与核对表单的工作区严格保留纯正哑光白纸质感（`--an-bg-surface: #FFFFFF`）与细腻凹槽底色（`--an-bg-subtle: #F6F9FD`）。
- **独立 GPU 合成背景层**：通过 `body::before { position: fixed; inset: 0; z-index: -1; pointer-events: none; }` 渲染冷暖天光径向光场，避免滚动大表格或长手稿时触发重绘；在 `.an-ag-grid` 与 `.an-handbook-manuscript` 上保持 `contain: layout style;` 布局样式隔离。
- **品牌原语克制表达**：
  - 侧栏品牌徽标：天光方窗与折射焦点几何符号（`shell.py` `.an-brand-mark`），仅一处全局锚点；
  - 首页右上角罗盘：无边界科研溯源坐标轨迹（`home.py` `.an-hero-compass`），集成 `获取 · 整理 · 检索 · 核对` 轻导览；其他工作页不机械重复棱镜或光学装饰。

---

## 2. 全面统一的「四声部」字体与排版契约

严格依据内容语义区分字体，禁止错配（如用等宽体渲染中文句段，或用衬线体装饰常规后台按钮/弹窗标题）：

| 声部 | CSS 类 / 令牌 | 字体栈 | 适用场景（严格边界） | 禁忌 |
| :--- | :--- | :--- | :--- | :--- |
| **UI Sans（界面主力）** | `--an-font-sans` | `Inter, -apple-system, 'Segoe UI', 'Noto Sans SC', 'PingFang SC', 'Microsoft YaHei', sans-serif` | 全局导航、页面标题（`21px / 660`）、小节标题（`15px / 640`）、表单标签、按钮、状态胶囊、弹窗标题、任务队列卡 | 不承载长篇原文引文与手册章节大标题 |
| **Scholar Serif（学术衬线）** | `.an-serif` / `--an-font-serif` | `'Newsreader', 'Source Serif 4', 'Noto Serif SC', 'Songti SC', serif` | 文献库与速览中的**论文双语标题**、阅读器论文题名与**引文摘录块 `.an-quote-block`**、成果页面**科学主张句子**、操作指南**章节题名** | **禁止**用于“选材篮”抽屉标题、空状态提示语、任务名称、上传表单标题 |
| **Technical Mono（技术等宽）** | `.an-mono` / `--an-font-mono` | `'JetBrains Mono', ui-monospace, 'Cascadia Mono', Consolas, monospace` | DOI 字符串、任务 `#id`、物理页码徽标（`P.1 / 2`）、磁盘绝对路径、键盘快捷键 `.an-kbd`、AG Grid 年份列、核心大字指标数字 | **禁止**用于中文句子（如“已选 3 篇”、“命中 21 段”、“共 3 份来源”） |
| **Tabular UI（等宽数字中文）** | `.an-tabular` | 继承 `--an-font-sans` + `font-variant-numeric: tabular-nums` | 含数字与中文混排的状态统计、选材篮篇数提示、引文跳转按钮（`文献1 P.1`）、队列计数 | 纯技术编码串应使用 `.an-mono` |

> **工程化编号清理约定**：全站禁用所有无意义的全大写英文工程化眉标（如 `LITERATURE LEDGER`、`PROCESS LOG & CONTINUATION`、`VERIFICATION MONOGRAPH`、`LOCKED SOURCES`、`CHAPTER 01` 等）。页面分组统一使用 `.an-tree-heading`（中文 `11.5px / 640`）或 `.an-section-kicker`（非大写简洁中文索引）。

---

## 3. 基础组件设计规范（`src/aletheia_nexus/workbench/web/assets/theme.css`）

### 3.1 按钮与交互层次

- **主操作按钮（`.q-btn.bg-primary`）**：`linear-gradient(180deg, #1E5FB3 0%, #16529E 100%)` 垂直微渐变 + 顶部内高光 `inset 0 1px 0 rgba(255,255,255,0.22)` + 底座阴影 `0 1px 2px rgba(17,34,62,0.16)`；悬停加深、按下微沉 `translateY(0.5px) scale(0.988)`。
- **描边按钮（`.q-btn--outline`）**：纯白表面 `#FFFFFF`、`1px solid rgba(17, 34, 62, 0.17)` 边界线及 `0 1px 2px rgba(17, 34, 62, 0.04)` 轻量悬浮感；悬停切换 `#F4F8FD` 并强化钴蓝边框。
- **分段选择器（`.an-mode-pills` / `.an-segmented`）**：内凹浅灰蓝轨道（`rgba(17, 34, 62, 0.048)` + `inset 0 1px 2px`）承载纯白高亮选中胶囊，主次层次远优于扁平边框 tabs。

### 3.2 输入控件、菜单与模态窗

- **轮廓输入框与下拉框（`.q-field--outlined .q-field__control`）**：默认 `#C3D0E0` 边线 + `inset 0 1px 2px rgba(17, 34, 62, 0.025)`；聚焦呈 `1.5px solid var(--an-primary)` 伴 `3px` 柔和蓝晕焦环。
- **下拉菜单与复选框**：`.q-menu` 统一 `12px` 圆角、`5px` 内边距与 `8px` 悬停圆角条目；复选框 `.q-checkbox__bg` 圆角 `5px`。
- **统一弹窗（`.an-modal-card` + `.an-inset-panel`）**：背景 `.q-dialog__backdrop` 附轻度 `4px` 毛玻璃虚化；弹窗内部区块使用无阴影 `.an-inset-panel` 或可折叠 `.an-advanced-panel`，严禁盒套盒阴影。

### 3.3 科学状态徽章（`.an-status-chip`）与表格

- 所有六维状态徽章（`source`、`acquisition`、`supplement`、`parse`、`human`、`science`、`neutral`）统一附带 `1px solid` 同色系发丝描边，视觉如精密仪器指示刻度；
- AG Grid（`.an-ag-grid`）表头底分界清晰（`1px solid #E2EBF5`），选中行左侧带 `3px` 钴蓝指示线（`.ag-row-selected`），表格单元格内自动省略重复列前缀、悬停仍保留完整语义解释。

---

## 4. 无障碍与响应式规则（供新模块延续）

1. **语义地标**：唯一 `<main class="an-main-viewport">` + `aside.an-sidebar[aria-label="主导航"]` + `header.an-topbar`，装饰性 SVG/图标统一标记 `aria-hidden="true"`。
2. **紧凑屏自适应（`<= 1100px`）**：双栏筛选页如 `/library` 自动将左筛选树收敛为约 `46px` 单行横向滚动胶囊带，保障 `125%` 浏览器缩放（`1024×640`）下主数据列表首屏直出。
3. **可复用模块原语**：新模块可直接调用 `.an-storage-card`、`.an-context-block` + `.an-context-page-divider`、`.an-step-badge` + `.an-inset-panel`、`.an-queue-card` + `.an-queue-mini-bar`、`.an-reading-sheet` + `.an-evidence-stream`。
