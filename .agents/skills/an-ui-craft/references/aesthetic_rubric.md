# Aesthetic Audit Rubric (`an-ui-craft`)

Use this checklist when inspecting rendered `1280×800` and `1920×1080` screenshots.

## 1. Anti-Stiffness & Material De-Cluttering
- [ ] Primary CTA stands out clearly (at most 1 saturated blue button per toolbar/panel).
- [ ] Secondary buttons read as calm neutral white + hairline border, NOT bright blue outlined boxes everywhere.
- [ ] Utility buttons read as quiet slate text/icon controls with generous spacing and clear separators (`.an-toolbar-sep`).
- [ ] Inputs and dropdowns have refined `9px` corners and lightweight borders without clunky Material box chrome.

## 2. Structural Calm & Spacing
- [ ] Page headers (e.g., `/library`, `/tasks`) sit naturally on the canvas rather than inside nested white boxes.
- [ ] Hero band on `/` feels editorial and purposeful without excessive height or harsh drop-shadows.
- [ ] Left Deep Sea sidebar (`228px`) shows clear glass-pill active state with luminous indicator dot rather than a rigid blocky rectangle.
- [ ] Frosted topbar separates cleanly via a subtle hairline and aligns workspace pills/buttons evenly.
- [ ] AG Grid rows show generous breathing room, crisp header contrast, and clean alignment with zero clipped checkboxes or overlapping text.

## 3. Typography & Bilingual Hierarchy
- [ ] Bilingual titles inside `/library` clearly separate Chinese title (bold, primary ink) from English title (smaller, muted ink) and source-group metadata pill.
- [ ] Zero single-character column wraps (`正文`, `SI`, `翻译命名`, `解析` stay on one line).
- [ ] Tabular numbers align cleanly in KPI cards, SI metric strips, and filter counts.

## 4. Progress & Status Clarity
- [ ] 4-stage segmented progress tracks visibly render full-width 6px bars (never collapsed to 0px width) with distinct dots (`done` / `active` / `warn` / `idle`).
- [ ] Six-dimension status chips keep balanced padding, readable icons, and soft desaturated borders without ellipsis truncation (`...`).
- [ ] Human verification console (`.an-console-card`) stands out warmly and clearly without harsh brick-red/orange banner weight.

## 5. Verdict Format for Visual Reviewer
Report concretely:
1. **Before vs After Assessment** (specific improvements observed).
2. **Defects Found** (exact viewport, component, pixel/alignment/clipping/contrast issue—or state `None`).
3. **Verdict**: `PASS` or `NEEDS_FIX`.
