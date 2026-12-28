# Design

Read this before adding or changing a page.

## Grounding

The design is grounded in the [Apple Design System Catalog](https://github.com/mjmirza/apple-design-system), reviewed at commit [`136dee4`](https://github.com/mjmirza/apple-design-system/tree/136dee403678ef7e82201d7e29ddfbed2efa0334). The most relevant parts are:

- [Design language and governance](https://github.com/mjmirza/apple-design-system/blob/136dee403678ef7e82201d7e29ddfbed2efa0334/governance/apple-design-language-rule.md): the principles, and how to apply them outside Apple platforms
- [Foundations](https://github.com/mjmirza/apple-design-system/blob/136dee403678ef7e82201d7e29ddfbed2efa0334/catalog/02-foundations.md): colour, layout, materials, typography, and writing
- [Components](https://github.com/mjmirza/apple-design-system/blob/136dee403678ef7e82201d7e29ddfbed2efa0334/catalog/01-components.md): gauges and widgets

We apply the principles only. This is not an Apple platform, so do not add San Francisco fonts, SF Symbols, or UI kit files. Type is Inter and glyphs are drawn in code.

## How the principles apply here

| Principle | On this display |
|---|---|
| Clarity | Readable at a glance from across a desk. One dominant figure per metric or pool, with its label and context. Text is never smaller than 18 px. |
| Deference | Show the value and its context. Group related readings on one surface, and separate rows with a quiet hairline. |
| Depth | One low-opacity satin surface over the restrained midnight gradient, with a soft shadow and subtle edge. Never stack panels. |
| Hierarchy | Size and position rank information before colour does. |
| Harmony | Every page shares the same margins, panel shape, and gradient. |
| Consistency | Reuse `canvas`, `header`, `text`, and `gauge` in [screen.py](screen.py). |

## Rules

- **Canvas:** 480 × 320. Panels sit 18 px from the edges, 12 px apart, with a 24 px corner radius and 20 px side padding. The content ends at y=294 to leave room for the carousel indicator.
- **Type:** use the page title at 25 px and weight 650, supporting labels at 18–22 px, and prominent numeric readings at 45 px. Align related readings to a shared baseline and keep the clock as the largest value.
- **Colours:** use the named constants in [screen.py](screen.py), chosen by meaning, not appearance. White is for values and names; `SECONDARY` is for supporting text.
- **Contrast:** at least 4.5:1 for all text, measured against the brightest part of the panel behind it.
- **Gauges:** fill in proportion to the amount used, including small values. Blue is normal, amber starts at 80%, red at 90%. When the main figure is the amount free, label the amount used beside the bar. Hide the gauge when the measurement is unavailable.
- **Status:** never rely on colour alone. Pool health is always written as a word.
- **Missing data:** show a dash or say it is unavailable. Never show zero in its place. If old data stays up, say when it was last updated.
- **Lists:** at most three items in one panel, split by a hairline. Wrap text before shortening it.
- **Carousel:** one mark per enabled page indicates the current page, compressed to fit any count within the margins. The active mark changes both shape and brightness, so position remains legible without depending on colour.
- **Third-party content:** credit the source by name in plain text. Do not use its logo.
- **Motion:** none. The panel redraws slowly, so pages switch with a single full frame.

## Catalog mapping

Every surface names the component it translates, so reviews check intent as well as pixels. Rows are added as features land.

| Surface | Catalog component | Translation here |
|---|---|---|
| Carousel marks | Page controls | One mark per enabled page; the active mark changes shape and brightness |
| Clock weather context | Widgets and complications spirit | Glanceable surroundings for the dominant clock figure |
| CPU, memory, VRAM and pool fills | Gauges | Fill proportional to usage, thresholds chosen by meaning (80 %, 90 %) |
| Trend sparklines | Charts | Static polylines, newest reading at the right edge, current value dominant beside the chart |
| Market quotes | Charts and Lists-and-tables | One row per instrument: label, static closing polyline, dominant price with signed change beside it |
| Headlines, services, backups, jobs | Lists and tables | At most three rows per panel, split by a hairline |
| Webhook alerts | Alerts — translated | Persistent card above the headlines with plain-text source credit; a passive display cannot dismiss a modal |
| Night blackout | *(device state, not UI)* | Recorded in the deviations register |

## Feature checklist

Before a page or feature ships, confirm each item:

- [ ] A catalog mapping row above exists, or the change adds one.
- [ ] Every text run measures at least 4.5:1 against the brightest panel pixels behind it (`--check-contrast`).
- [ ] Type never drops below 18 px and the page's dominant figure stays largest.
- [ ] Status is written as a word; colour never carries meaning alone.
- [ ] Missing data shows a dash or says unavailable, never a substituted zero; stale data says when it was last updated.
- [ ] Lists hold at most three items per panel; text wraps before it shortens.
- [ ] The frame is static: no motion, no animation, a single full-frame switch.
- [ ] Shared margins, panel geometry and type tokens are reused rather than reinvented.
- [ ] Third-party content is credited by name in plain text, without logos.
- [ ] `--selftest` passes and the contact sheet has been eyeballed.

## Deviations register

Exceptions to the catalog, recorded with their reasoning. The register grows as features land.

| Deviation | Reasoning | Date |
|---|---|---|
| Quiet hours turn the panel fully off instead of dimming | The display has no appearance setting and lives in often-dim rooms; while dark, legibility and material rules do not apply, and restoration is immediate on wake | 2026-12-28 |
| Alert webhook messages render as a persistent card above headlines instead of a dismissible modal | The display has no inputs, so an alert could never be dismissed; dominant position plus plain-text source credit keeps it prominent without interaction | 2026-12-28 |

## Deliberate exceptions

The catalogue covers interactive apps on Apple platforms. These parts are left out on purpose:

- **Light appearance:** dark only. The display is always on, often in a dim room, and has no system appearance setting to follow.
- **Dynamic Type, VoiceOver, and Reduce Motion:** the output is a fixed image on a USB panel, with no settings or assistive technology to respond to. The minimum text size, contrast rule, and lack of animation serve the same needs.
- **Materials:** the display uses its own static translucent surfaces and shadows, with contrast checked against the rendered background.
- **SF Symbols and San Francisco:** not licensed for this use. Inter and drawn glyphs replace them.
- **Controls, navigation, and inputs:** the display has none.
