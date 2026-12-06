---
name: ui-craft
description: Visual direction for this Kanban app — a cool, low-glare Nordic look in two themes (slate dark by default, frost light on request) meant for long sessions, English copy, and a checklist for making UI look hand-made rather than AI-template. Use before adding or restyling any screen, panel, card, modal or CSS in this project (index.html, styles.css, markup inside app.js).
---

# UI craft for Kanban

The app is a tool people stare at for hours. It should feel calm and cool, like a
Nordic interior: muted blue-greys, soft contrast, nothing that glares, one quiet accent.
Not a SaaS template.

Two themes share every variable name: **dark is the default** (`<html data-theme="dark">`,
deep slate), light "frost" is the alternative. The choice is stored in
`localStorage['kanban:theme']` and set before first paint by the inline script in `index.html`.
Every colour must work in both: never write a colour that only exists in one theme.
Low glare means: no pure white (`#fff`) and no pure black surfaces, and no large saturated areas.

## Palette (use the CSS variables in `styles.css`, never raw hex in app.js or new CSS rules)

| Role | Var | Dark | Light | Notes |
|---|---|---|---|---|
| Page | `--bg` | `#1e232b` | `#eceff3` | cool slate / frost, never pure black or white |
| Surface (cards, modals) | `--surface` | `#262c36` | `#f6f8fa` | |
| Sunken (columns, sidebar) | `--sunken` | `#191d24` | `#e2e6ec` | |
| Ink | `--text` | `#dfe5ec` | `#232a35` | softened, not white/black |
| Secondary text | `--muted` | `#9aa5b4` | `#566173` | |
| Tertiary / hints | `--dim` | `#6d7888` | `#8590a0` | |
| Hairlines | `--line` | `#353d4a` | `#cfd6df` | 1px only; `--line-strong` for hover borders |
| Accent | `--accent` | `#84b6c8` | `#3f6f86` | frost / fjord blue, used sparingly: primary button, active board, focus |
| Accent tint | `--accent-soft` | `#223440` | `#dce8ee` | |
| Warm signal | `--warn` | `#d6b07a` | `#93682b` | high priority, queued, waiting for answer |
| Danger | `--danger` | `#d4878e` | `#a5434d` | muted rose-red, not neon |
| Info | `--info` | `#a0b4d8` | `#4b6592` | PRs, medium priority |

Helper roles also exist (`--scrim`, `--toast-*`, `--log-*`, `--gh-*`, `--accent-ring`, `--selection`).
Add a new role to both theme blocks rather than hard-coding a colour.

The landing page (`#landing`, `.lp-*` in styles.css) follows the same rules: no hero gradients,
no stock illustrations; the product itself (a small board) is the picture.

Status/priority colours are muted tints (`--*-soft` background + full colour text),
never saturated fills or glows.

## Rules

- **One accent.** The accent blue appears on at most one or two things per screen.
- **No purple/indigo gradients, no glow `box-shadow`, no glassmorphism / backdrop blur.**
- **Shadows**: only `--shadow-1` (cards, 1–2px, low alpha) and `--shadow-2` (modals, menus).
- **Radius**: 6px controls, 8px cards, 12px modals. Don't round everything to pills.
- **Type**: system sans, 14px body. Headings use weight and size, not ALL CAPS.
  Uppercase + letter-spacing only for tiny section eyebrows, and sparingly.
  Numbers in metadata use `font-variant-numeric: tabular-nums`.
- **No emoji as UI icons** (🤖📅📎👤🌿📋). Use the small stroke SVGs from `ico()` in
  app.js (1.6px stroke, `currentColor`, 14px). Emoji are fine in user content.
- **Language**: everything in English — UI copy, code comments, docs, server messages, commit messages. Plain, short, no exclamation marks, no "✨ Magic". Say what happens ("Pick a repository first", "PR opened").
- **Remove before adding.** If a panel only explains or duplicates something the user
  can do elsewhere, delete it. Empty states are one quiet line, not a card.
- **Density**: comfortable but not airy — 8/12/16/20px spacing steps.
- **Contrast**: body text ≥ 7:1 on `--bg` in both themes; `--dim` only for non-essential hints.
- **Motion**: 120–160ms colour/opacity transitions only. No bouncing, no scale-on-hover.

## Checklist before shipping a UI change

1. Any raw colour in app.js inline styles? Move it to a class using the variables.
2. Any emoji used as an icon? Replace with `ico()`.
3. Does the screen have more than one strongly coloured element? Tone it down.
4. Is there a section that says "nothing here yet" for something the user can't act on? Delete it.
5. Look at it for 30 seconds: does anything glow, gradient, or shout? Remove it.
