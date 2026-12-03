---
name: an-ui-craft
description: >-
  Editorial Precision visual design system and UI craft audit guide for 溯光
  (Aletheia Nexus) NiceGUI/Quasar/AG Grid workbenches. Use this skill whenever
  styling pages, writing or modifying workbench/web/assets/theme.css, tuning
  component hierarchy, fixing stiff Quasar defaults, or auditing rendered
  1280x800 and 1920x1080 workbench screenshots.
---

# AN UI Craft — Editorial Precision (Deep Sea Academic v2)

Design philosophy: **Linear × Readwise Reader × Zotero 7** adapted for an offline-first scientific literature workbench. Calm editorial canvas, restrained brand accents, crisp bilingual typography, translucent hairline structure, and responsive hardware-composited micro-motion.

## Eight Anti-Stiffness Rules

1. **Tame Quasar Material Defaults**
   - Buttons use `9px` border radius, zero default Material elevation (`box-shadow: none !important`), crisp borders, and tactile press feedback (`transform: scale(0.98)` inside `@media (prefers-reduced-motion: no-preference)`).
   - Never allow `.q-btn--outline` to paint every secondary button with thick saturated blue outlines. Default outline buttons use a clean white surface, hairline slate border (`var(--an-border-strong)`), and dark ink text.
   - Reserve saturated primary fills (`color=primary` / `.bg-primary`) strictly for the single primary CTA per section/toolbar.

2. **Eliminate Card-in-Card Boxiness**
   - Page headers (`.an-page-header`) rest directly on the warm mist canvas (`--an-bg-canvas`), never wrapped inside a competing bordered white card.
   - Split views and toolbars use translucent hairline separators (`rgba(15, 35, 66, 0.08–0.11)`) and tonal surface contrast rather than stacking 3–5 uniform white boxes.

3. **90% Neutral / 10% Brand Discipline**
   - Toolbar clusters stay calm: 1 primary filled CTA, 0–1 soft-tinted emphasis button (`.an-btn-soft-primary`), neutral outline secondary controls, and slate-gray ghost utilities (`--an-text-secondary`).
   - Status chips preserve the six-dimension semantic separation (`source`, `acquisition`, `supplement`, `parse`, `human`, `science`) using soft low-saturation fills and legible borders—never uniform bright green.

4. **Academic Bilingual Typography Hierarchy**
   - Bilingual paper titles split visually: semibold Chinese headline (`13.5px`, `var(--an-text-primary)`) above a muted smaller English subtitle (`12px`, `var(--an-text-muted)`), with grouping badges rendered in subtle pills (`.an-title-cell-meta`).
   - Numeric KPIs, task counts, and table metrics use `font-variant-numeric: tabular-nums`.
   - Never surface raw internal IDs (`paper_...`) as primary human-facing headings when a paper title or journal exists.

5. **Full-Width Segmented 4-Stage Progress**
   - Every progress cell (`.an-stage-cell`) must explicitly fill its column (`width: 100%`), pairing a single-line stage label (`shrink-0 whitespace-nowrap`), status indicator dot (`.an-stage-dot`), and a `6px` rounded bar (`.an-stage-bar`) with smooth width transition.

6. **Atmospheric Depth & Modern Web Primitives**
   - Sticky frosted topbar (`backdrop-filter: blur(14px) saturate(150%)`) with translucent canvas fill.
   - Use `in oklab` gradient interpolation gated behind `@supports (background: linear-gradient(in oklab, white, black))` (`var(--in-oklab)`), keeping a valid gradient fallback.
   - Style scrollbars via `scrollbar-width: thin; scrollbar-color: ...` with `@supports not (scrollbar-color: auto)` WebKit fallbacks.

7. **Compositor Motion & Accessibility**
   - Animate only compositor properties (`transform`, `opacity`) on hover/press/nav feedback; respect `@media (prefers-reduced-motion: reduce)` / `@media (prefers-reduced-motion: no-preference)`.
   - Maintain crisp 3:1+ `:focus-visible` keyboard focus rings (`outline: 3px solid var(--an-focus-ring); outline-offset: 2px`).
   - Keep zero hardcoded `#hex` color literals inside `pages/*.py` and `shell.py`—all visual tokens live in `assets/theme.css` (and semantic palette exports in `tokens.py`).

8. **Real-Browser Dual-Viewport Audit Loop**
   - Every visual change must be rendered in headless Chromium/Edge at both `1280×800` and `1920×1080` with `0` console/page errors and audited against [references/aesthetic_rubric.md](./references/aesthetic_rubric.md) before completion.

## Interactive HCI Craft Rules

For direct manipulation, progressive disclosure, floating selection docks, Master-Detail inspectors, and keyboard-first `Ctrl/⌘ + K` command palettes, follow [references/hci_patterns.md](./references/hci_patterns.md).
