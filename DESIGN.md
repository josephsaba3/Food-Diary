---
name: Fuel & Form
description: A calm, phone-first diary of meals, symptoms, training and watch data, in light and dark, built for sharing with a dietitian.
colors:
  light: {base: "#F3F5F9", card: "#FFFFFF", sub: "#F6F8FB", ink: "#0F172A", muted: "#5A687C", border: "#E9EDF2", action: "#0B7D58", primary: "#0F172A", green: "#0D9468", blue: "#2563EB", sky: "#0284C7", amber: "#F59E0B", high-stress: "#E11D48"}
  dark: {base: "#090C10", card: "#11161D", sub: "#161D26", ink: "#EEF2F6", muted: "#94A3B8", border: "#1E2733", action: "#2EE59D", primary: "#2EE59D", green: "#19AE79", blue: "#3FA6E6", sky: "#38BDF8", amber: "#D48A12", high-stress: "#F43F5E"}
typography:
  family: '"Inter", system-ui, sans-serif'
  page-title: {size: "27px, 34px from 821px", weight: 700, tracking: "-.028em"}
  section-title: {size: "17px", weight: 700}
  body: {size: "15px", weight: 400, lineHeight: 1.5}
  label: {size: "13px", weight: 600}
rounded: {card: "24px (22px on phones)", tile: "18px", control: "14px", pill: "99px"}
spacing: {gutter: "24px (14px on phones)", gap: "20px (14px on phones)"}
---

# Design System: Fuel & Form

**North star: "a calm notebook that's honest about gaps."** Soft rounded cards on a quiet page, one green for actions, and tints instead of blocks of colour. The source of truth is `app/static/app.css` and `app/templates/`; shared pieces (rings, tiles, chart parts, the sync button) are macros in `app/templates/_ui.html`.

## Light and dark

- Every rule is shared; only the variables in `:root` change. `app/static/theme.js` sets `data-theme` on `<html>` before the page is drawn: the choice made with the sun and moon button, or else the device's own setting.
- Dark variables sit inside `@media screen`, so nothing prints dark.
- Use a variable for every colour. A plain hex value belongs only where it looks the same in both (the green header of a workout, the brand mark).

## Logo

A bowl (fuel) under two lanes of a running track (form), white and pale mint on the green gradient. `app/static/icon.svg` is the master; `logo()` in `_icons.html` is the same drawing for the header and sign-in page, and the PNGs are renders of it. The maskable icon is drawn smaller so Android can crop it, and the notification badge is all white. After changing a PNG, raise its `?v=` in the manifest and `sw.js`.

## The printed report

`app/static/report-print.css` is a frozen copy of the styles the PDF was made with. The report page loads it for print and `app.css` for the screen. **Don't edit it, the `.report-doc` markup or the report's page title unless the PDF itself should change.** To check, print `/report` to PDF before and after a change and compare the pages.

## What colours mean

- **Green:** actions, food logged, fitness, steps, Body Battery.
- **Amber:** symptoms, including those not yet recorded; also form and stress above rest. "Not recorded" is amber, never green, so a blank never reads as "fine".
- **Blue:** heart rate and fatigue. Heart rate zones are five steps of blue, light to dark (dark to light in dark mode).
- **Sky:** water and speed. **Red:** high stress only, except on a route, whose speed runs from red (`--v1`, slowest) through yellow to green (`--v5`, fastest). Red and green can look alike to colour-blind readers, so the key and the readout always give the numbers. **Sleep:** deep and light are two blues, REM violet, awake orange.
- Tiles use a tint, a border and an ink of the same colour (`--gt`, `--gb`, `--gi`, and so on for `b`, `s` and `a`). Never colour alone: every state also has text or a label.

## Layout

- **From 821px:** a floating bar with the brand, Day / Vitals / Report / Settings, sync, the theme button and **Log meal**. Pages are up to 1256px wide (Settings and Week 760px), with a 340px side column from 1001px.
- **Phones:** the bar loses its frame, and a dock at the bottom holds the four sections around a round **+**. Pages leave 96px plus the safe area for it. Check 320px and 390px.
- **Sheets:** the log sheet, notes and Body's day popup are native dialogs that rise from the bottom on phones and centre at up to 560px on wider screens.

## Charts

- Lanes share one time axis, never two scales on one plot. Scale labels sit in the left margin (`--axis`), outside the plot, so they never cross a line.
- Geometry goes in `data-pos` or SVG attributes, because the CSP forbids inline styles.
- A lane section with `data-read` (one line of text per step) gets a pointer, touch and arrow-key readout for free; add `data-times` when steps are uneven.
- Every chart's figures are also in text or a table.

## Do's and Don'ts

- **Do** keep 44px touch targets, visible focus rings and 16px input text.
- **Do** say "not recorded" for blanks, "estimated" for estimates, and show watch readings as measured, never as a cause.
- **Don't** use saturated blocks of blue or yellow, very heavy type or decorative imagery.
- **Don't** keep motion when reduced motion is requested.
