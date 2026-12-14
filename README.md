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

A GitHub-contribution-style heatmap of every SZLHOLDINGS model release, per family and month, rendered in the browser from the live Hugging Face Hub API. Pattern credit: model-release-heatmap lineage (cfahlgren1), rebuilt estate-native: fail-closed (visible error state, never fabricated cells), no fake numbers.

- Data source: live https://huggingface.co/api/models?author=SZLHOLDINGS (client-side, no server, no stale cache)
- Rows: model families (first two name tokens), top 24 by release count; columns: last 18 months
- Click a cell to list that month's releases; click a model to open its card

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
