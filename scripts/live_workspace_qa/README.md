# Live workspace acceptance

Run this opt-in driver against a disposable, activated Trellum QA studio. It
uses Chromium with the normal portal UI and the configured OpenAI Responses
model. It creates fresh workspace chats, retains them for inspection, and
guards outgoing writes so it can only send into conversations created by the
run. It never approves a shared publication. The scenario expectations are
in [scenarios.tsv](scenarios.tsv).

## Local Vertica chat profile

For the six real-data Vertica chat cases, start the dedicated demo,
warehouse and local Ollama model using the [fixture setup](../qa/vertica_chat/README.md).
Then run `scripts/qa/vertica_chat/run.sh "$lab_state"`. This wrapper selects
`--profile vertica`, compares the browser answers against the workbook
oracle, and records the reviewed source evidence. Use the existing workspace
profile below for deployment-equivalent qualification. For a runtime comparison,
pass `--runtime trellum` and `--runtime opencode` to the wrapper in separate
runs against the same source and model. Use `--handoff trellum` or
`--handoff opencode` to change the runtime between clarification and the
follow-up in one local conversation. The fixture guide includes a combined
check for the two complete runs and the two switch directions.
V05 and V06 submit the same explicit-date gross revenue question in fresh
administrator and developer conversations. Both must match the independent
workbook and the dated query receipt. Use fresh artifact directories for each
repeat and retain failed runs.
The Vertica profile can also exercise
an explicitly funded provider in the dedicated demo. See the fixture guide
for the model, usage and runtime assertions.

### Longer investigations and a report edit

Use the same Vertica runner arguments with `--investigations` to select the
longer scenarios. Inspect the cases offline before authorizing any model calls.

```bash
python scripts/live_workspace_qa/run.py --profile vertica --investigations --plan
python scripts/live_workspace_qa/run.py --profile vertica --investigations --collect
python scripts/live_workspace_qa/test_investigations.py
```

Use `--cases I01,I02` for a read-only comparison. Run each runtime against
the same saved model and fixture with a fresh private artifact directory and
the normal cost, token, message and time bounds. The questions follow the
fixture dates. The driver checks the visible table and briefing, authorized
query receipts, amounts, percentages, percentage point changes, transaction
line counts and missing dates. It also checks the daily figures against
their date and measure labels and rejects a zero entered for a missing
observation. Inspect the recorded responses for direction of changes, attribution, conclusions
and recommendations. Numeric coverage alone cannot establish those judgments.

For private report checks, use a disposable authoring-enabled retail lab with
actions, the isolated execution worker and the native renderer available.
`--cases I03 --with-deps` runs the weekly briefing, selects **Draft report**,
adds a request for a weighted gap KPI and changes a chart title. The driver
compares the percentage displayed on the KPI in both versions with the ratio
of totals from the workbook. It also checks the query binding, chart values,
version navigation and absence of publication. A successful build alone
cannot pass this case. Supply the demo's Compose web service container via
`--audit-container`. Before any sends, I03 checks the paired web and worker
images, rejects privileged or unconfined services and runs the installation
check on web and the full readiness probe on the worker. If that reports an
unavailable profile, preserve the failure and see the
[worker requirements](../../docs/private-report-previews.md).
No switch, account, budget or execution setting is changed by this scenario.
The standard read-only lab has actions disabled.

### Native Chat reliability benchmark

The separate `reliability_run.py` driver uses 50 retail scenarios in three
fresh conversations each. A follow-up stays in its original conversation.
The cases include dates with no data, a viewer without a grant, changes of
measure, clarification, weighted metrics, investigations and private report
edits. The independent input is the UK retail workbook oracle from
`scripts/qa/vertica_chat/retail_fixture.py`. The two relative date questions
require a fixture ending today in UTC.

Use the Playwright Python environment. Generate and inspect the plan offline
before enabling paid execution.

```bash
python scripts/live_workspace_qa/reliability_run.py --oracle "$oracle" --output "$private_directory" --plan
python -m pytest scripts/live_workspace_qa/test_reliability_*.py
```

Use an isolated, protected loopback demo with DEBUG role sign-ins, no
production access, and a private gateway requiring the `X-Trellum-QA`
header. Give the runner only the gateway value via
`TRELLUM_QA_HEADER_VALUE`. The OpenAI key stays in the server's own
encrypted configuration. The demo needs a verified direct Responses
connection with prices and a positive organization cap up to USD 35.
Point the separate read-only retail connection at `catalog-warehouse`,
database `trellumqa`, with the name `retail_warehouse`. Grant only the
demo administrator and developer read access. Verify the source matches
the oracle before running. The pilot setting and the build fingerprint
are recorded for reproducibility. Use one worker process per concurrent
source continuation. Private report trials require organization actions.
Source creation and editing can be checked separately when preparation
is unavailable. A missing rendered version blocks a report pass.

```bash
driver=(python scripts/live_workspace_qa/reliability_run.py --oracle "$oracle"
        --output "$private_directory" --web "$web_container" --origin "$loopback_origin"
        --model "$model" --parallel 4 --limit 30)
"${driver[@]}"                                      # No messages
"${driver[@]}" --live --only R01-1 R03-1 R35-1 R45-1  # Funded initial sample
"${driver[@]}" --live                               # Remaining attempts
python scripts/live_workspace_qa/reliability_results.py "$private_directory"
```

The limit stops new admissions using the application ledger. Concurrent
work may finish after the threshold. Allow headroom below the organization
cap. Reuse the same private directory after interruptions. Confirmed and
uncertain writes are never automatically sent again. Use a new directory
for an explicitly authorized new campaign. Keep the results private since
they include SQL, returned values, browser text and draft source.

`attempts.csv` lists all 150 outcomes. `scored.json` retains per-turn
questions, replies, evidence issues and review digests. When recovering a
sent turn the browser reads the original session. The `resumed` flag marks
that attempt and excludes its partial clock from latency statistics. Its
outcome still counts towards the completion threshold. `summary.json`
includes completion and the number of cases that passed all three times.
Check every flagged number against the workbook, the associated query
and its units. Also check reasoning, missing values and the requested
business decision. A reviewer can record a decision under its turn key
in `decisions.json` using the exact `digest` from `scored.json`, a
`verdict` of `pass`, `incomplete`, `wrong_number` or `review`, and a specific
`reason`. Recompute the offline results. A decision cannot replace a
missing read receipt or make an unavailable report pass. The acceptance
threshold requires at least 143 successful conversations, no unreviewed
attempts and no silently incorrect figures. These data cover the tested
warehouse and configuration only.

## Setup

Use the repository's Python environment with Playwright and Chromium. Provide
an authenticated state file per role with `LIVE_QA_SUPERUSER_STATE`,
`LIVE_QA_DEVELOPER_STATE`, and `LIVE_QA_VIEWER_STATE`. On a private DEBUG
instance, use `--dev-login` instead to select the built-in personas. The
developer needs the published Store Health report and private authoring access.
The admin needs the governed PostgreSQL and CSV sources.

Provide a QA origin and independent read-only reference commands. Both commands
are JSON argument arrays. The Django command runs in the portal's environment
and uses the standard `manage.py shell`. Set `LIVE_QA_AUDIT_CONTAINER` if it
runs in Docker. The warehouse command invokes `psql`; use an existing connection
or container and keep credentials in its normal environment or credential
file. The reference query opens an explicitly read-only PostgreSQL transaction.

```bash
export LIVE_QA_ORIGIN=https://qa.example.test
export LIVE_QA_DJANGO='["python","manage.py"]'
export LIVE_QA_PSQL='["psql","--dbname=qa_warehouse"]'
# Optional if Playwright's own Chromium is not installed.
export LIVE_QA_CHROME=/usr/bin/google-chrome
```

The seeded fixture defaults are `demo/demo`, `store-health`, 8,678 report
rows, `sample_sales` on `analytics.sales`, `sample_channel_targets`, and
`gpt-6.2-sol`. See `--help` for fixture overrides. The target CSV must have
`period_start,period_end,channel,net_sales_target_usd` for one complete week.
The harness checks the active model before making any submissions.

For a private HTTPS reverse proxy with Basic Auth, use
`LIVE_QA_PROXY_USER` and `LIVE_QA_PROXY_PASSWORD_FILE` or
`LIVE_QA_PROXY_PASSWORD`. For a known private TLS certificate, supply its
Chromium SHA-256 SPKI pin through `LIVE_QA_TLS_SPKI`. Keep the proxy
unbuffered with client aborts propagated upstream for disconnect cases.
Alternatively, `LIVE_QA_LOOPBACK=http://127.0.0.1:PORT` reproduces the basic
loopback relay while keeping the browser's canonical Origin, Host and CSRF.
That mode buffers responses, so it blocks the scenarios that need a real
disconnect, pending read reload, or pending private-build navigation.

### Optional Nginx evidence for L01 and L08

Chromium may omit a request failure event when navigation destroys a document
that already received SSE headers. On a private Nginx QA proxy on the same
host clock as the runner, a matching downstream-close diagnostic and an
incomplete access record can establish the interruption. Log both to the same
private file without access-log buffering. Add the `map` and `log_format` in
`http` and the two log directives to the existing proxy location.

```nginx
map $uri $live_qa_stream {
    default 0;
    ~^/s/[^/]+/[^/]+/api/assistant/sessions/[0-9]+/message$ 1;
}
log_format live_qa_stream escape=json
    '{"request_id":"$upstream_http_x_request_id","uri":"$uri","method":"$request_method",'
    '"status":$status,"completion":"$request_completion","end":$msec,'
    '"duration":$request_time,"pid":$pid,"connection":$connection}';

# In the existing proxy location, alongside existing error log destinations.
access_log /tmp/live-qa-stream.log live_qa_stream if=$live_qa_stream;
error_log /tmp/live-qa-stream.log info;
```

Set `LIVE_QA_PROXY_LOG` to a JSON command argument array that reads a recent
bounded tail of this log, for example `["tail", "-n", "1000", "/tmp/live-qa-stream.log"]`.
Keep the source log private since Nginx diagnostics can include request URLs.
The harness stores only the matched access fields and action times. It checks
the original browser response's request ID and POST path, a client close on the
same Nginx worker and connection, and an incomplete response within the
browser action window. The existing durable turn and restored answer checks
still apply.

## Run and inspect

```bash
python scripts/live_workspace_qa/run.py --plan
python scripts/live_workspace_qa/run.py --collect
run_dir="$(mktemp -d)"
python scripts/live_workspace_qa/run.py --preflight --dev-login --artifacts "$run_dir"
python scripts/live_workspace_qa/run.py --live --dev-login --artifacts "$run_dir" \
  --max-cost-usd 10 --max-tokens 2000000 --max-messages 40 --max-seconds 5400
```

Omit `--dev-login` when supplying stored authentication states. `--preflight`
reads the source fixtures and opens the published report as each actor without
sending a message. The live example is an allowance, not a quote. Limits gate
new browser submissions and continuation requests against recorded usage. A
server turn may make several provider requests and can cross the threshold
before final usage is visible. Use a provider-side/account budget for a hard
spending limit. Unknown pricing blocks live execution unless explicitly allowed
with `--allow-unknown-pricing`, and is reported as null. The report counts
portal turn logs separately from submitted messages. Provider retries or
calls whose usage was never recorded may differ from both counts.

An artifact directory is an individual run and must be private and outside
Git. It contains `results.json` with pass, fail, blocked, and setup status,
`state.json` with original artifact hashes, admission receipts, messages,
backend observations and report/revision IDs, a source reference snapshot,
and numbered case directories with screenshots, network and console events,
chart observations, and Playwright traces. Traces can include session data and
report content. The harness stops the local browser at the end of the run and
retains the chat and its evidence. A successful subset sets `status: passed`
for that subset. Only evidence from every catalog case sets
`full_suite_passed: true`.

To resume, run the same command with the **same artifact directory**. Passed
cases are carried forward. Use `--cases A03,F01` to select cases and
`--with-deps` to include their prerequisites. Use `--recheck` to repeat
browser checks on selected cases. A submitted message with a durable guard
is inspected and never resent. To retain the original summary as well as the
numbered evidence, stop the runner and copy the private artifact directory
before resuming the copy. A timing case can resume from its saved checkpoint.
For a real stream interruption, the harness requires evidence of the original
SSE request aborting during the action. Pending reads and builds require a
real wait frame, an accepted or running status, and a still-pending UI before
the browser action. If the window was missed, a separately budgeted run in a
new directory can reproduce the transition. Use
`--cases N01,N05,N06,N08,P01,P03` for navigation and permission checks with
zero model submissions.

Use `--cases P09 --max-messages 2` for the focused Viewer path. This opens a
fresh workspace chat, asks for a table from the seeded published report, and
then asks to save and publish the same result. The driver checks the visible
result against the built report's exact order count, checks the role
explanation, and audits private work and publication records. The browser
guard rejects publication requests. The other context and role regression
cases are listed in [Chat report context cases](../../docs/qualification/chat-report-context.md).

After fixing a failed copy operation, `--cases F08 --repair-snapshot-copy`
asks Chat once to repair the existing recorded copy in place. It keeps the
original request and failed evidence, records the additional message separately,
and checks that no extra work is created and the original source is unchanged.
This verifies recovery after a fix, rather than a clean first-attempt copy.
