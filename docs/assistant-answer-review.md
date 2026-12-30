# Assistant answer delivery contract

Portal chat uses a direct agent harness: the model calls authorized tools
(reports, metrics, connected data sources, private authoring, actions, and
optional inline charts and clarification pickers) and replies directly in Markdown. Alert `force_tool`
execution and the public MCP toolbox retain their existing contracts.

## Direct Markdown replies and evidence provenance

The model writes natural Markdown responses—including tables, comparisons,
clarifying questions, and limitations—directly from tool results observed in
the turn. There is no intermediate `submit_answer` submission gate or lexical
word filter on assistant prose.

Tool executions in the current turn remain bounded and auditable:
- Every successful data read (`query_report_data`, `query_metric`,
  `query_source`, `compare_source_periods`, `fetch_api_source`,
  `read_tabular_source`) records provenance references (`_answer_evidence`) on
  the final assistant transcript entry and `done` SSE event so the evidence
  drawer and downstream report authoring continue to link back to exact reads.
- Assistant output is held until turn completion and final permission rechecks
  (`check_workspace_access` and `check_history`) pass, so mid-stream access
  revocation still withholds unconfirmed replies.
- Existing multi-tenant boundaries—organization/studio RBAC, explicit
  `SourceReadGrant` scopes, server-side read-only SQL sessions, AST validation,
  timeouts, row/byte caps, audit logging, metering, and durable worker
  execution—are unchanged.

## Inline charts (`render_chart`)

Portal chat sessions expose an optional `render_chart` tool (not exposed over
MCP) that builds an inline chart (`line`, `bar`, `area`, `pie`, or `donut`)
from a recent authorized tool result in the current turn. Up to four charts may
be attached to a single reply; each chart is validated and rendered
server-side by `trellum.preview.build_inline_chart` from the recorded result
rows.

## Interactive clarification widgets (`ask_clarification`)

Portal chat sessions expose an `ask_clarification` tool (not
exposed over MCP) that attaches interactive clarification choice cards and, in
studio-wide conversations, an optional `"Choose a report"` picker above the chat
composer. The prompt directs the model to call it before offering selectable
options. Plain Markdown replies remain supported:
- Accepts 1–4 short questions (up to 4 clickable options each) within an 8 KiB
  structural payload cap, allowing natural business labels with numbers, dates,
  percentages, and currencies (such as `"Last 30 days"` or `"Gross revenue (EUR)"`).
- When `choose_report=true` is requested in a studio-wide conversation
  (`workspace` or `portal`), includes `"report"` in the clarification payload so
  the existing report chooser opens directly; report-scoped sessions disallow
  studio-wide report switching.
- Invalid arguments or omitted calls never block the turn or trigger hidden
  retry loops—the assistant's streamed Markdown reply always delivers cleanly.

## Actionable SQL error hints

When a read-only SQL query fails on a connected warehouse, the SQL executor
classifies the exception into a fixed, safe error hint (such as missing column
or table, SQL syntax error, `GROUP BY` error, ambiguous column, division by
zero, type/function mismatch, permission denied, or timeout) without returning
raw database error text, row values, or connection details. This lets the model
self-correct query syntax or column names in one step without risking data
leakage.
