---
name: an-ui-craft
description: >-
  Swiss Editorial Lab (v6) design system and UI/UX craft guide for 溯光
  (Aletheia Nexus) NiceGUI/Quasar/AG Grid workbenches. Activate whenever styling
  pages, writing workbench/web/assets/theme.css, designing scientific workbench
  flows, or auditing 1280x800 and 1920x1080 screenshots.
---

# AN UI Craft — Swiss Editorial Lab (瑞士精研 · v6)

Design philosophy: **Swiss Editorial Lab** combining crisp optical hierarchy with Dieter Rams (*less, but better*), Josef Müller-Brockmann (*modular grid precision*), Edward Tufte (*high data-ink ratio*), Ellen Lupton (*restrained typographic contrast*), and Don Norman (*honest mental models & direct manipulation*).

## Core Architectural Rules

1. **Three-Layer Optical Contrast Architecture (Zero Flat Monotone Wash)**
   - **Left Obsidian-Navy Navigation Rail (`#0C1829`)**: Deep matte instrument rail with a subtle top-left cool cyan optical sheen (`rgba(56, 189, 248, 0.14)`), crisp hairline border, and a custom inline geometric prism `<svg>` mark (`stroke="currentColor"`).
   - **Frosted Translucent Topbar (`.an-topbar`)**: Frosted glass navigation bar topped by a `2px` prismatic light-beam hairline (`::before`) signaling active research focus.
   - **Drafting Micro-Dot Canvas (`#EDF1F6`) & Floating Focal Stages (`#FFFFFF`)**: Primary canvas renders a `20px` subtle micro-dot engineering grid. Secondary chrome (page headers, `32px` KPI ribbon, left filter tree / task queue / settings nav / guide TOC) sits open on the canvas, while active items lift to pure `#FFFFFF` with a `2.5px–3px` cobalt left accent and primary focal stages float cleanly in `#FFFFFF`.

2. **Modern Sans + Tabular Monospace Typography**
   - `--an-font-serif: var(--an-font-sans)`: Unified modern sans (`Inter` / `Noto Sans SC`) across page titles, headings, controls, and UI copy for razor-sharp CJK + Latin optical alignment.
   - `--an-font-mono` (`JetBrains Mono`, `tabular-nums`): Numbered `00`–`08` section kickers (`.an-section-kicker`), `01`–`04` Swiss pipeline step numbers (`.an-stage-step-num`), DOIs, years, page locators (`P.1`), metric counts, and copyable `#id` tags.

3. **Tiered Micro-Tags & Tufte Data-Ink Discipline**
   - Neutral status dimensions (`source`, `neutral`) render as clean semantic dots + slate ink text without boxy pill walls.
   - Key active progress dimensions (`acquisition`, `supplement`, `parse`, `science`) use compact flat `4px`-radius washes + dot indicator.
   - Alert / intervention states (`human`, `warn`, `danger`) use higher-contrast tinted washes + icon exclusively when researcher action or error diagnosis is needed.
   - Zero raw internal IDs (`paper_xxxx`, 32-char UUIDs) leak as primary headings in `/search`, `/tasks`, or `/`.

4. **Crisp Cobalt Accent (`#1D4E89`) & Per-Page Spatial Diversity**
   - Cobalt Blue (`#1D4E89`) with `#2563EB` active accent anchors primary CTAs, active nav/tree highlights, and SVG coverage rings (`.an-stat-ratio-bar`, 30×30 SVG progress ring on `03 · 已解析`).
   - Match layout form to each scientific task across all 9 routes: Open Desk Canvas + Elevated Command Slot (`/` `00`), Numbered Intake Protocol (`/acquire` `01`), Full-Bleed Ledger + Lifted Tree + Sliding Reading Sheet (`/library` `02`), Process Queue + `01–04` Swiss Pipeline (`/tasks` `03`), Split Evidence Search + Lifted Active Hit (`/search` `04`), Protocol Authoring + Snapshot Ledger (`/research` `05`), Verification Monograph + Dual-Role `SourceReader` (`/results` `06`), Vertical Calibration Menu (`/settings` `07`), and Scholar Handbook (`/guide` `08`).

5. **Direct Manipulation, Progressive Disclosure & Engineering Discipline**
   - Follow [references/hci_patterns.md](./references/hci_patterns.md) (`Ctrl/⌘ + K` IME-safe Command Palette, floating selection dock on `>= 1` rows, non-blocking Master-Detail inspector, `?` provenance disclosure, `:focus-visible`, `prefers-reduced-motion`).
   - Keep zero hardcoded `#hex` color literals inside `pages/*.py`, `shell.py`, `components/command_palette.py`, and `components/stat_card.py`—use `var(--an-*)` CSS custom properties or `currentColor`.

6. **Real-Browser Dual-Viewport Audit Loop**
   - Render all 9 routes + key interactive states at `1280×800` and `1920×1080` with `0` console/page errors and verify against [references/aesthetic_rubric.md](./references/aesthetic_rubric.md).
