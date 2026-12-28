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
| Clarity | Readable at a glance from across a desk. One large figure per panel. Text is never smaller than 18 px. |
| Deference | Show the value and little else. No decoration that carries no information. |
| Depth | One translucent panel layer over the gradient. Never stack panels. |
| Hierarchy | Size and position rank information before colour does. |
| Harmony | Every page shares the same margins, panel shape, and gradient. |
| Consistency | Reuse `canvas`, `header`, `text`, and `gauge` in [screen.py](screen.py). |

## Rules

- **Canvas:** 480 × 320. Panels sit 18 px from the edges, 12 px apart, with a 25 px corner radius and 20 px side padding.
- **Colours:** use the named constants in [screen.py](screen.py), chosen by meaning, not appearance. White is for values and names; `SECONDARY` is for supporting text.
- **Contrast:** at least 4.5:1 for all text, measured against the brightest part of the panel behind it.
- **Gauges:** always fill with the amount used. Blue is normal, amber starts at 80%, red at 90%. If the main figure is the amount free, label the amount used as well, so the bar and the figure never seem to disagree.
- **Status:** never rely on colour alone. Pool health is always written as a word.
- **Missing data:** show a dash or say it is unavailable. Never show zero in its place. If old data stays up, say when it was last updated.
- **Lists:** at most three items in one panel, split by a hairline. Wrap text before shortening it.
- **Third-party content:** credit the source by name in plain text. Do not use its logo.
- **Motion:** none. The panel redraws slowly, so pages switch with a single full frame.

## Deliberate exceptions

The catalogue covers interactive apps on Apple platforms. These parts are left out on purpose:

- **Light appearance:** dark only. The display is always on, often in a dim room, and has no system appearance setting to follow.
- **Dynamic Type, VoiceOver, and Reduce Motion:** the output is a fixed image on a USB panel, with no settings or assistive technology to respond to. The minimum text size, contrast rule, and lack of animation serve the same needs.
- **Liquid Glass:** panels are plain translucency. The idea is borrowed; the material is Apple's.
- **SF Symbols and San Francisco:** not licensed for this use. Inter and drawn glyphs replace them.
- **Controls, navigation, and inputs:** the display has none.
