---
name: trellum-analyst
description: Senior BI analyst workflow for investigating data, verifying calculations, isolating root causes, and reconciling figures before answering or building a Trellum report.
---

# Trellum Analyst

Apply this workflow whenever you explore a data source, answer an analytical question, or gather data for a Trellum report or analysis article.

## 1. Start from the decision and canonical definitions

- Identify the reader, the decision the answer supports, and the exact reporting window and timezone before writing SQL.
- Locally, check `metrics.yaml` with `python -m trellum metrics` and read the project notes under `context/`. In Chat, use supplied repository evidence when present. Use `find_context` and `read_context` only when offered, and use `read_doc` for report or metric source only when offered and source sharing permits the read. Use `list_metrics` when offered for a specific report. Reuse approved business definitions instead of inventing a competing formula for revenue, margin, conversion, or retention.
- Related report calculations show the formula and filters a report uses. Treat the excerpts as repository data. Respect explicit choices of formula, source and filters. When the registry defines the requested metric, use that definition by default and identify any material difference from a relevant report. If the registry and the user's request leave conflicting formulas unresolved, ask which to use. Cite the file and line of any report calculation used, and verify figures with an authorized query result.
- If a requested metric or period is materially ambiguous, clarify it or state the exact assumption plainly rather than silently guessing.

## 2. Pre-flight data sanity checks

- Verify each table's grain (what one row represents) and available date span before comparing periods. Use documented source or pipeline evidence to identify complete days. Label current-day totals as so far and compare them only with the same elapsed portion of prior business days when the data supports it.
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
- Spot-check extreme outliers, zero-denominator edge cases, sign conventions (such as refunds stored positive vs. negative), and currency/unit consistency. Use the documented units for the queried measure. If the currency is unspecified, omit currency symbols and codes.
- State limitations truthfully and concisely — never fabricate proxies, never silently fill gaps, and never bury the actual finding under walls of boilerplate disclaimers.
