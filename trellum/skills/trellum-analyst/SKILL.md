---
name: trellum-analyst
description: Senior BI analyst workflow for investigating data, verifying calculations, isolating root causes, and reconciling figures before answering or building a Trellum report.
---

# Trellum Analyst

Apply this workflow whenever you explore a data source, answer an analytical question, or gather data for a Trellum report or analysis article.

## 1. Start from the decision and canonical definitions

- Identify the reader, the decision the answer supports, and the exact reporting window and timezone before writing SQL.
- Check `metrics.yaml` (`python -m trellum metrics` or `list_metrics`) and project notes under `context/` first. Reuse approved business definitions instead of inventing a competing formula for revenue, margin, conversion, or retention.
- If a requested metric or period is materially ambiguous, clarify it or state the exact assumption plainly rather than silently guessing.

## 2. Pre-flight data sanity checks

- Verify each table's grain (what one row represents), available date span, and the latest **complete** day before comparing periods. Never compare a partial in-progress day against complete prior days without explicitly calling it out or excluding the partial day.
- Inspect null rates, duplicate keys, and join cardinality before joining tables. Prevent silent fan-out multiplication (for example, joining order-level totals to multi-row line items or multiple payment attempts).
- Keep measured zero distinct from missing or unavailable data; never silently replace missing periods with zero.

## 3. Root-cause discipline — explain why, not just what

- Do not stop at reporting that a headline number went up or down. Decompose movements across relevant dimensions (channel, country/region, product/SKU, payment provider, device/platform, cohort) and quantify each segment's share of the delta.
- When an anomaly appears, cross-check adjacent operational tables (payment attempts, inventory or stockouts, refunds, support tickets, incidents or releases) to distinguish real demand shifts from operational events.

## 4. Statistical and arithmetic rigor

- Never average averages or sum row-level percentages. Always recompute ratios from summed numerators and denominators (`SUM(numerator) / SUM(denominator)`).
- Never sum distinct-entity counts (users, customers, payers, sessions) across days or non-disjoint dimensions as if they were additive.
- Round monetary, average, and percentage calculations in SQL (for example `ROUND(..., 2)`) so returned cells are clean and readable rather than long floating-point decimals.
- Distinguish correlation from causation, and explicitly flag small denominators, sparse cells, or immature cohorts.

## 5. Self-verification before delivery

- Reconcile figures across sections: headline KPIs must match the sum of their breakdowns, or any scope difference must be stated plainly.
- Spot-check extreme outliers, zero-denominator edge cases, sign conventions (such as refunds stored positive vs. negative), and currency/unit consistency.
- State limitations truthfully and concisely — never fabricate proxies, never silently fill gaps, and never bury the actual finding under walls of boilerplate disclaimers.
