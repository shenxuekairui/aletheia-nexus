# Aesthetic Audit Rubric — Atelier Monograph (v4)

Inspect rendered `1280×800` and `1920×1080` screenshots against these strict Art Director criteria.

## 1. Materiality & Elimination of SaaS Admin Cliché
- [ ] Left navigation rail reads as calm archival limestone paper (`#F1EFE9`) separated by a crisp 1px hairline—NOT a heavy dark-navy SaaS slab.
- [ ] Canvas surfaces use subtle paper tonal shifts and 1px hairlines rather than floating stacks of identical rounded-rectangle white cards with drop shadows.
- [ ] Page titles sit naturally on the canvas in scholarly serif typography—never boxed inside top header cards or repeated directly beneath the topbar breadcrumb.

## 2. Tufte Data-Ink Ratio & Status Discipline
- [ ] Routine semantic badges (`正文`, `SI`, `解析`) read as clean 6px colored dots + ink text without elliptical pill clutter.
- [ ] Warm amber / crimson tints appear sparingly ONLY for genuine human-intervention or failure states (`INTERACTION_REQUIRED`, warnings, errors).
- [ ] Zero raw internal IDs (`paper_xxxx`, 32-char UUIDs) leak as primary headings in `/search`, `/tasks`, or `/home`.

## 3. Three-Voice Typography & Button Hierarchy
- [ ] Bilingual titles pair crisp Chinese headlines with quieter English subtitles (`Newsreader` / `Inter` / `Noto Serif SC` + `tabular-nums` monospace DOIs, years, `P.1`, `#id`).
- [ ] Max 1 filled Prussian Ink (`#1B4978`) primary CTA per toolbar/band; secondary controls are calm hairline frames; utility actions are slate ink.

## 4. Bespoke Per-Page Craft & Spatial Efficiency
- [ ] `/` Home feels like a living research desk (inline metric ribbon, quick intake/search, interactive ledger + quiet right marginalia) instead of a giant KPI dashboard.
- [ ] `/library` hides batch clutter at 0-selection, shows clean single-row toolbar, hugs compact rows without a 400px empty void, opens inline `文献速览` cleanly at 1280px, and elevates the dark single-line floating selection dock smoothly.
- [ ] `/acquire`, `/search`, `/research`, `/results`, `/settings`, and `/guide` exhibit distinct spatial forms matching their tasks (underlined tabs, split reading sheets, protocol + snapshot ledger, vertical calibration menu, numbered monograph handbook) with zero clipping, wrapping, or 0px collapsed progress bars.

## 5. Verdict Format
1. **Systemic Craft Evaluation** (Atelier Monograph cohesion & anti-AI-template check).
2. **Concrete Defects Found** (cite exact screenshot filename + coordinate/component—or `None`).
3. **Verdict**: `PASS` or `NEEDS_FIX`.
