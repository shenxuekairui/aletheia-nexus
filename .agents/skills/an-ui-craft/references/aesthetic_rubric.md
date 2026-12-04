# Aesthetic Audit Rubric — Swiss Editorial Lab (v6)

Inspect rendered `1280×800` and `1920×1080` screenshots against these strict Art Director criteria.

## 1. Three-Layer Contrast & Materiality
- [ ] Left navigation rail reads as matte obsidian-navy (`#0C1829`) with subtle top-left cyan optical sheen and bespoke geometric SVG prism logo—never cheap neon gradients.
- [ ] Topbar is frosted translucent white crowned by a `2px` prismatic light-beam hairline, cleanly separating global search/library context from the canvas below.
- [ ] Workspace background renders the `#EDF1F6` `20px` micro-dot drafting canvas; secondary chrome (page headers, KPI strip, left filter tree, task list, settings nav, guide TOC) sits open on the canvas while primary focal sheets float in `#FFFFFF`.

## 2. Typographic Precision & Section Numbering
- [ ] Modern crisp sans (`Inter` / `Noto Sans SC`) unifies CJK + Latin titles without awkward serif mismatch; `JetBrains Mono` (`tabular-nums`) anchors `00`–`08` mono section kickers, `01`–`04` pipeline indices, DOIs, years, and metrics.
- [ ] KPI strip renders bold `32px` figures with muted `/ denominator` ratio, a clean `3px` progress bar + 30×30 SVG coverage ring (`03 · 已解析`), and zero giant hollow dashboard boxes.
- [ ] Lifted active items in `/library` filter tree, `/search` hit stream, `/tasks` queue, `/settings` nav, and `/guide` TOC switch crisply to `#FFFFFF` with a cobalt left accent bar.

## 3. Tiered Micro-Tags & Tufte Data-Ink Discipline
- [ ] Neutral dimensions render cleanly as dot + slate ink; key progress stages use flat `4px` tinted micro-tags; amber/crimson pill washes appear ONLY for genuine human-intervention or failure states (`INTERACTION_REQUIRED`, warnings, errors).
- [ ] Zero raw internal IDs (`paper_xxxx`, 32-char UUIDs) leak as primary headings in `/search`, `/tasks`, or `/`.
- [ ] Max 1 filled Cobalt Blue (`#1D4E89`) primary CTA per toolbar/band; secondary buttons keep crisp pure-white `#FFFFFF` hairline frames; utility actions stay quiet slate ink.

## 4. Per-Page Bespoke Craft & Spatial Integrity
- [ ] `/` Home pairs an open `00 · WORKSPACE OVERVIEW` header and elevated `.an-command-bar-slot` with an open `32px` KPI ribbon, single-row action strip, and floating white research deck + quiet right task pipeline (`01–04`).
- [ ] `/library` hides batch clutter at 0-selection, hugs compact rows cleanly, opens inline `文献速览` cleanly at `1280×800`, and elevates the floating selection dock smoothly.
- [ ] `/acquire` (`01`), `/tasks` (`03`), `/search` (`04`), `/research` (`05`), `/results` (`06`), `/settings` (`07`), and `/guide` (`08`) each display their matching mono kicker, crisp `#FFFFFF` toolbar inputs, bespoke layout geometry, and zero overlapping text, clipping, or collapsed `0px` bars at `1280×800` and `1920×1080`.

## 5. Verdict Format
1. **Systemic Craft Evaluation** (Swiss Editorial Lab cohesion & anti-SaaS-cliché check).
2. **Concrete Defects Found** (cite exact screenshot filename + coordinate/component—or `None`).
3. **Verdict**: `PASS` or `NEEDS_FIX`.
