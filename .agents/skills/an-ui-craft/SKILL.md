---
name: an-ui-craft
description: >-
  Atelier Monograph (v4) design system and UI/UX craft guide for 溯光
  (Aletheia Nexus) NiceGUI/Quasar/AG Grid workbenches. Activate whenever styling
  pages, writing workbench/web/assets/theme.css, designing scientific workbench
  flows, removing SaaS-admin card clutter, or auditing 1280x800 and 1920x1080
  screenshots.
---

# AN UI Craft — Atelier Monograph (纸页与光束 · v4)

Design philosophy: **A Scholar's Atelier** synthesizing Dieter Rams (*less, but better*), Josef Müller-Brockmann (*modular grid discipline*), Kenya Hara (*Yohaku* white-paper calm), Edward Tufte (*high data-ink ratio*), Ellen Lupton (*three-voice typography*), and Don Norman (*honest mental models & direct manipulation*).

## Core Architectural Rules

1. **Warm Archival Paper Shell (Zero Dark-Navy Admin Chrome)**
   - Left Index Rail uses warm limestone paper (`#F1EFE9`) with a 1px hairline separator (`rgba(23, 27, 33, 0.09)`), alabaster main canvas (`#FAF8F4`), and pure white active reading sheets (`#FFFFFF`).
   - Resting surfaces have **zero drop shadows**; reserve `--an-shadow-float` strictly for true elevated overlays (Command Palette, menus, dialogs, floating selection dock).

2. **Three-Voice Bilingual Typography**
   - `--an-font-serif` (`Newsreader` / `Noto Serif SC` / `Songti SC`): brand lockup `溯光`, page titles, handbook/monograph headers, primary paper headlines.
   - `--an-font-sans` (`Inter` / `Noto Sans SC`): interactive controls, form inputs, UI copy.
   - `--an-font-mono` (`JetBrains Mono`, `tabular-nums`): DOIs, years, page locators (`P.1`), metric counts, copyable `#id` tags.

3. **Tufte Dot-and-Ink Status Semantics (No Pill Walls)**
   - Default semantic dimensions (`source`, `acquisition`, `supplement`, `parse`, `science`, `neutral`) render as a crisp `6px` semantic dot + clean obsidian/slate ink text—never noisy bordered ovals everywhere.
   - Reserve soft tinted pill washes (`--an-dim-human-bg`, `--an-tone-warn-bg`, `--an-tone-danger-bg`) exclusively for states requiring researcher action or failure diagnostics (`human`, `warn`, `danger`).

4. **Strict < 8% Prussian Ink Accent & Per-Page Architecture**
   - Prussian Ink Blue (`#1B4978`) is reserved for primary CTAs and active navigation/focus indicators. Secondary buttons use crisp white hairline frames (`6px` radius); utilities use quiet slate ink.
   - Never force all 9 pages into identical stacked boxes. Match layout form to task: Desk Spread (`/`), Full-Bleed Ledger + Sliding Reading Sheet (`/library`), Quiet Process Log (`/tasks`), Numbered Intake Protocol (`/acquire`), Split Evidence Monograph (`/search`, `/results`), Authoring + Snapshot Ledger (`/research`), Vertical Instrument Calibration (`/settings`), Scholar's Handbook (`/guide`).

5. **Direct Manipulation, Progressive Disclosure & Accessibility**
   - Follow [references/hci_patterns.md](./references/hci_patterns.md) (`Ctrl/⌘ + K` IME-safe Command Palette, floating selection dock on `>= 1` rows, non-blocking Master-Detail inspector, `?` provenance disclosure, `:focus-visible`, `prefers-reduced-motion`).
   - Keep zero hardcoded `#hex` color literals inside `pages/*.py`, `shell.py`, and `components/command_palette.py`.

6. **Real-Browser Dual-Viewport Audit Loop**
   - Render all views at `1280×800` and `1920×1080` with `0` console/page errors and verify against [references/aesthetic_rubric.md](./references/aesthetic_rubric.md).
