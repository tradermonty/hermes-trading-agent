---
name: Monty Trading Research
description: A personal US-equity research desk on the phone: chat, today's market, a library of reports, and a review notebook.
colors:
  night-ink: "#0f1b2d"
  desk-card: "#16243a"
  composer-glass: "#1a2740"
  hairline: "#2a3c55"
  paper-white: "#e8eef7"
  slate-note: "#9fb1c9"
  signal-blue: "#4f8cff"
  signal-blue-deep: "#2563d4"
  calm-green: "#7ee0a1"
  amber-caution: "#ffc56b"
  coral-alert: "#ff7b72"
  hero-navy: "#0b1f4b"
  chart-well: "#0f1626"
typography:
  title:
    fontFamily: "-apple-system, Hiragino Sans, Noto Sans JP, sans-serif"
    fontSize: "18px"
    fontWeight: 700
    lineHeight: 1.6
  headline:
    fontFamily: "-apple-system, Hiragino Sans, Noto Sans JP, sans-serif"
    fontSize: "16px"
    fontWeight: 700
    lineHeight: 1.6
  body:
    fontFamily: "-apple-system, Hiragino Sans, Noto Sans JP, sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: "-apple-system, Hiragino Sans, Noto Sans JP, sans-serif"
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.5
  caption:
    fontFamily: "-apple-system, Hiragino Sans, Noto Sans JP, sans-serif"
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.4
  kpi:
    fontFamily: "-apple-system, Hiragino Sans, Noto Sans JP, sans-serif"
    fontSize: "24px"
    fontWeight: 700
    lineHeight: 1.2
    fontFeature: "tnum"
rounded:
  sm: "8px"
  md: "12px"
  lg: "16px"
  bubble: "18px"
  composer: "28px"
  pill: "999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
components:
  card:
    backgroundColor: "{colors.desk-card}"
    rounded: "{rounded.lg}"
    padding: "14px"
  button-primary:
    backgroundColor: "{colors.signal-blue}"
    textColor: "#ffffff"
    rounded: "14px"
    padding: "12px"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.paper-white}"
    rounded: "14px"
    padding: "12px"
  chip:
    backgroundColor: "transparent"
    textColor: "{colors.paper-white}"
    rounded: "{rounded.pill}"
    padding: "6px 12px"
  chip-selected:
    backgroundColor: "{colors.signal-blue-deep}"
    textColor: "#ffffff"
    rounded: "{rounded.pill}"
  bubble-user:
    backgroundColor: "{colors.signal-blue}"
    textColor: "#ffffff"
    rounded: "{rounded.bubble}"
    padding: "10px 13px"
  bubble-agent:
    backgroundColor: "{colors.desk-card}"
    textColor: "{colors.paper-white}"
    rounded: "{rounded.bubble}"
    padding: "10px 13px"
  composer:
    backgroundColor: "{colors.composer-glass}"
    rounded: "{rounded.composer}"
    padding: "5px 6px"
  nav-tab:
    textColor: "{colors.slate-note}"
    rounded: "25px"
    height: "50px"
    width: "76px"
  nav-tab-selected:
    backgroundColor: "#1e2c44"
    textColor: "{colors.paper-white}"
---

# Design System: Monty Trading Research

Captured from the shipped UI in `web-demo/static/index.html` (2026-12-16). Tokens above are what the code uses today; the prose says where and why.

## Overview

**Creative North Star: "The Night Research Desk"**

A dark navy desk under a single lamp. Cards and notes lie side by side, and nothing on the desk shouts. The owner comes here to think, look things up, and write down why they made a decision, usually on an iPhone, often before the US open or after the close. The interface stays quiet so that the research, not the chrome, holds the attention.

The product is a research and process assistant, never a signal service. The look must never resemble a trading terminal that urges action: no flashing tickers, no red/green as decoration, no buy/sell buttons. Color appears where it carries meaning: an action, a selection, or a state the owner must notice.

**Key Characteristics:**
- Calm and restrained; one blue accent, used only for actions and selection.
- Dark, layered navy surfaces separated by thin hairlines rather than shadows.
- Chat first: the conversation is the start screen, with a floating pill composer.
- Rounded, soft forms (12–18px corners, full pills for chips and the composer).
- System Japanese sans at product sizes; numbers set in tabular figures.

## Colors

A restrained night palette: one cool accent over three navy layers, with green, amber and coral reserved for meaning.

### Primary
- **Signal Blue** (#4f8cff): primary buttons, the send button, the user's chat bubbles, links and the current-item outline in the library.
- **Signal Blue Deep** (#2563d4): the filled background of a selected chip or sub-tab, where white text sits on it and needs the contrast.

### Neutral
- **Night Ink** (#0f1b2d): page background, header, bottom nav, inputs.
- **Desk Card** (#16243a): cards, agent bubbles, library items.
- **Composer Glass** (#1a2740): the floating composer, one step lighter so it reads above the conversation.
- **Chart Well** (#0f1626): the inset behind charts and explainers inside a bubble.
- **Hero Navy** (#0b1f4b): only the market-environment hero card on Today.
- **Hairline** (#2a3c55): every 1px border and list divider.
- **Paper White** (#e8eef7): body text and headings.
- **Slate Note** (#9fb1c9): secondary text, captions, inactive icons and chips.

### Semantic
- **Calm Green** (#7ee0a1): conditions met, positive change, success messages.
- **Amber Caution** (#ffc56b): the human decision gate, pass/wait states, medium-importance events.
- **Coral Alert** (#ff7b72): errors, unmet conditions, negative change, the recording mic, high-importance events.

### Named Rules
**The One Lamp Rule.** Signal Blue is the only accent. If something blue is not an action, a link or a current selection, it is wrong.

**The Meaning-Only Color Rule.** Green, amber and coral appear only to state a condition. Never use them to decorate or to make a ticker feel exciting.

## Typography

**One family:** the system Japanese sans (`-apple-system, "Hiragino Sans", "Noto Sans JP", sans-serif`) carries everything: title, headings, body, labels and numbers. It disappears into the task and renders Japanese well on iOS.

### Hierarchy
- **Title** (700, 18px, 1.6): the app name in the header only.
- **Headline** (700, 16px): card headings and report section headings.
- **Body** (400, 15–16px, 1.6): chat bubbles (15px), report text (15px), the page default (16px, which also keeps iOS from zooming inputs).
- **Label** (400, 13–14px): chips, sub-tabs, form labels, muted notes.
- **Caption** (400, 12px): timestamps, kinds, legends. Nothing smaller than 11px.
- **KPI** (700, 24px, tabular figures): the big numbers on Today.

**The Tabular Numbers Rule.** Any column or figure that is compared (prices, percentages, counts) uses `font-variant-numeric: tabular-nums`.

## Layout

- Single column, max 720px, centered; side padding 14px on the main column, 16px in the header.
- Fixed bottom nav (4 icon-only tabs, 76×50px each) and, on all tabs except Review, a floating composer 64px above the safe-area bottom; the main column reserves 150px at the bottom for both.
- Sticky header with the title, the language toggle and, when something runs in the background, a small pill hanging from its bottom-left.
- Review has a sticky sub-nav of four equal pills under the header.
- Spacing rhythm is 4 / 8 / 12 / 16px; cards are 12px apart with 14px padding.
- Safe areas are honored with `env(safe-area-inset-*)` at the top and bottom.

## Elevation & Depth

Mostly flat with tonal layering: Night Ink → Desk Card → Composer Glass, with Hairline borders doing the separation. Shadows exist only on things that float above the content.

**Shadow Vocabulary**
- `0 6px 24px rgba(0,0,0,.35)`: the floating composer.
- `0 8px 24px rgba(0,0,0,.4)`: the background-run details popover.

**The Float-Only Shadow Rule.** A shadow means "this floats over the page". Cards and list items never get one.

## Shapes

Soft and rounded throughout. Corners: 8px for small insets and code, 12px for inputs, segmented controls and drafts, 14px for buttons and library items, 16px for cards, 18px for chat bubbles (with the tail corner cut to 6px), 28px for the composer, full pills for chips, sub-tabs and the language toggle. Borders are always 1px Hairline; a 3–4px colored left border marks a state (today's event, an explainer step, the decision gate).

## Components

**Chat bubbles.** The heart of the app. Agent bubbles sit left on Desk Card with a hairline; user bubbles sit right in Signal Blue with white text. Max width 86%; explainers and charts widen the bubble to the full 86%. AI-initiated messages carry a small Slate Note tag above the text.

**Composer.** A floating pill: a + attach button on the left, a growing textarea, and on the right a mic that turns into a blue round send button once there is text. 42px round icon buttons. Hidden on Review.

**Bottom navigation.** Four icon-only tabs: chat (the owner's avatar), today (house), library (four circles), review (document). The selected tab gets a soft #1e2c44 pill and full-opacity icon; inactive icons are Slate Note.

**Cards.** Desk Card, 16px corners, 14px padding, 16px bold heading. The Today hero card uses Hero Navy.

**Buttons.** Primary: Signal Blue fill, white bold text, 14px corners, full width. Ghost: transparent with a hairline. Disabled: 50% opacity.

**Chips and sub-tabs.** Transparent pills with a hairline and 13–14px text; selected chips fill with Signal Blue Deep and white text.

**Library items.** Full-width Desk Card rows with a caption line for kind and date; the opened item expands below with a Signal Blue border and PDF / Markdown download buttons outlined in blue.

**Background-run pill.** A tiny hairline pill with a spinning blue ring and "N件 実行中"; tapping it opens a popover with each run's skill, start time, elapsed minutes and latest progress line.

**Decision gate.** An Amber Caution left border on a slightly lighter panel, used wherever a human decision is required.

## Do's and Don'ts

### Do:
- **Do** keep Signal Blue (#4f8cff) for actions, links and selection only.
- **Do** use Signal Blue Deep (#2563d4) behind white text on selected chips and sub-tabs.
- **Do** separate surfaces with 1px Hairline (#2a3c55) borders and tonal steps, not shadows.
- **Do** use tabular figures for any number that is compared.
- **Do** keep the composer and bottom nav clear of the safe area, and leave 150px at the bottom of the main column for them.
- **Do** show long work as a quiet status (the background-run pill), never as a block in the conversation.

### Don't:
- **Don't** add buy/sell-styled buttons, flashing prices or urgency colors; this is a research desk, not a terminal.
- **Don't** use green, amber or coral as decoration.
- **Don't** put shadows on cards or list items.
- **Don't** set text below 11px, or secondary text on #2a3c55-level backgrounds where it loses contrast.
- **Don't** introduce a second accent color or a display font.
