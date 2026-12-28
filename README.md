---
title: Estate Release Heatmap
emoji: "🗺️"
colorFrom: indigo
colorTo: purple
sdk: static
pinned: false
license: apache-2.0
short_description: SZL Holdings model release heatmap, live from the Hub
---

# Estate Release Heatmap

A GitHub-contribution-style heatmap of observed public SZLHOLDINGS model creation dates, per family and UTC month, rendered in the browser from a bounded Hugging Face Hub API listing. Pattern credit: model-release-heatmap lineage (cfahlgren1), rebuilt estate-native: fail-closed (visible error state, never fabricated cells), no fake numbers.

- Data source: live public `/api/models?author=SZLHOLDINGS&full=true&limit=1000` on huggingface.co (client-side, no server, no credentials or stale cache)
- Rows: model families (first two name tokens), top 24 by known creation dates inside the last 18 UTC calendar months, including the current month
- Select a cell with the pointer or keyboard to list those observed model records; select a model to open its card.
- The summary partitions returned records into shown releases, earlier releases, unknown dates (missing, malformed or after observation), and releases in other families. The browser refuses a listing at the cap or with visible Link pagination. A CORS-hidden continuation cannot be independently ruled out, so the UI labels counts as observations of returned records.

A parallel standard-library Python backend and server-rendered heatmap is available for local verification. See [Python heatmap](docs/python-heatmap.md). The static Space remains unchanged in its deployment configuration.

## Verify offline

Use Node 24.

```sh
TZ=UTC node --test tests/heatmap.test.cjs
TZ=America/New_York node --test tests/heatmap.test.cjs
TZ=Pacific/Kiritimati node --test tests/heatmap.test.cjs
```

Doctrine: receipts-first, fail-closed. Display only; authoritative records live in the estate wave-logs. Built LAP149 (2026-12-08), Fahlgren deep-study lap. Source mirrored to GitHub szl-holdings/szl-brand.


---
Governance: SZLHOLDINGS estate asset, provenance-governed (measured truth doctrine).

## Scope and data boundary

The repository renders model release data from the live Hugging Face Hub API for author SZLHOLDINGS. It is display only; authoritative records live in the estate wave-logs. No non-clinical, no PHI, no patient data, or synthetic-only boundary is stated; these properties are UNKNOWN.

## What this is NOT

- It is not an authoritative record; authoritative records live in the estate wave-logs.
- It does not fabricate cells or numbers; failures produce a visible error state.
- It does not use a server or stale cache; data is fetched client-side from the live Hugging Face Hub API.
- It is not a full-history view; columns cover the last 18 months, and rows are limited to the top 24 model families by release count.
