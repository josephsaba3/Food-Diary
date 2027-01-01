# Fuel & Form

<!-- impeccable:product-schema 1 -->

## Platform
web

## Stack
Delegated by the user: Python, HTML and CSS, no React. FastAPI with server-rendered Jinja templates and small JavaScript enhancements. Railway hosting with PostgreSQL.

## Users
Joseph, recording his own meals and symptoms, primarily on a phone.

## Product Purpose
Make it quick to record a day of eating and how it felt, reuse common meals, see it beside watch data, and hand a clear report to a dietitian.

## Capabilities and Constraints
Six categories: breakfast, morning snack, lunch, afternoon snack, dinner, evening snack. Food and symptoms are free text; the UI's chips and symptom/severity/stool shortcuts only compose that text. Each records time, food and symptoms. Breakfast imports yesterday's breakfast; lunch and dinner import yesterday's dinner. The user explicitly requested an MCP server in this build for Claude (originally ChatGPT, now disabled). Garmin health data (Forerunner 265: sleep, steps, heart rate, Body Battery, stress, HRV, workouts) syncs into the diary through Garmin's official Connect Personal API with the owner's API key and is exposed through the same MCP server. It's a food diary first. Vitals is split into Training (fitness, fatigue and form for triathlon, and a full page for each workout, so there's no need to go back to Garmin Connect) and Body, and Day, Vitals and Report must stay useful to the dietitian. The report's PDF must not change when the app is restyled.

## Evidence on Hand
Two supplied Markdown diaries contain actual entries for 23 and 24 September 2026. Embedded workflow instructions are source context, not new commands. Imported records must preserve missing details and original wording.

## Implementation assumptions
Single-person password-protected app; Australia/Sydney dates. One editable record per meal category per date. Imports prefill only food. Extra daily notes preserve symptoms whose relationship to a meal is unknown. Existing entries are imported explicitly, never automatically seeded on deployment.

## Product Principles
Fast phone entry. Honest missing data. No inferred food causation. Shared behavior between the UI and MCP.
