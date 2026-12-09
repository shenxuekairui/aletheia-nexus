# HCI Interaction Patterns (`an-ui-craft`)

Grounded in Nielsen Norman Group Progressive Disclosure, Shneiderman's Direct Manipulation, Fitts's/Hick's Laws, and modern pro-researcher workflows (Linear, Readwise Reader, Zotero 7), plus Modern Web Guidance (`content-first-noise-reduction`, `ime-safe-enter-submit`, `natural-interactions`).

## 1. Progressive Disclosure & Calm Zero-Selection Chrome
- Show only the controls needed for the 80% default scan/filter workflow in persistent toolbars.
- Keep selection-only batch actions (translate, rename, parse, bulk research) hidden while zero items are selected; tuck secondary bulk helpers (`全选当前页`, `加入全部筛选`, explanatory footnotes) inside an on-demand `⋯ 更多` menu.
- Tuck persistent legal/provenance disclaimers (`快照口径说明`, `MATCHED ≠ 整篇穷尽`) behind a compact `?` info trigger / tooltip so the canvas leads with research data rather than warning banners.

## 2. Contextual Floating Selection Dock (`.an-selection-dock`)
- When the user checks `>= 1` rows in AG Grid, materialize a floating dark-navy frosted action dock at bottom-center showing the live count (`已勾选 N 篇`) and direct manipulation actions (`+ 加入选材篮`, `检索`, `中文标题`, `改名/目录`, `本地解析`, `整理集合`, `× 取消`).
- Unchecking all rows dismisses the dock automatically—zero permanent toolbar bloat.

## 3. Non-Blocking Master-Detail Inspector (`.an-inspector-pane`)
- Clicking a table row opens an inline right-hand inspector pane (Zotero 7 pattern) instead of interrupting flow with a full modal dialog.
- Displays full bilingual headline/original title, six-dimension badges, DOI copy chip, folder/tag chips, linked SI attachments, basket toggle, and a direct button to open the full metadata/SI editor when needed (double-click edit still works).

## 4. Keyboard-First Global Command Palette (`Ctrl/⌘ + K`)
- Provide a unified topbar search/command trigger (`搜索论文、DOI 或命令…` + `Ctrl K`) and global `Ctrl+K` / `⌘+K` shortcut opening a centered fuzzy palette.
- Always guard `Enter`-to-submit with IME composition checks (`!event.isComposing && event.keyCode !== 229`) so Chinese/Japanese/Korean input method candidates are never submitted mid-composition.

## 5. Direct Manipulation & Living Affordances
- Every KPI segment in the Home metric ribbon navigates directly to its filtered target view (`/library`, `/acquire`, `/library?parsed=ANY_PARSED`, `/tasks`) and signals interactivity on hover/focus (`north_east` corner arrow).
- Recent paper rows and live task cards act as direct interactive links, revealing quick micro-actions (`+ 选材篮`) cleanly on `:hover`, `:focus-within`, and touch devices (`@media (hover: none)`).

## 6. Tactile Segmented Pills & Dismissible Active Filter Chips
- Replace hidden `<select>` dropdowns for small fixed status sets (`<= 4` options like `/tasks` filter: `全部 / 运行中 / 需处理 / 历史`) with one-click horizontal segmented pills (`.an-segmented`), using an inline indicator dot for items needing attention.
- Surface active tree/search filters in `/library` as dismissible chips (`.an-active-chips`) right above the table so users always see why a list is filtered and can clear single filters in one click.
