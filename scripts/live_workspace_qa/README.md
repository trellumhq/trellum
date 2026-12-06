# Live workspace acceptance

Run this opt-in driver against a disposable, activated Trellum QA studio. It
uses Chromium with the normal portal UI and the configured OpenAI Responses
model. It creates fresh workspace chats, retains them for inspection, and
guards outgoing writes so it can only send into conversations created by the
run. It never approves a shared publication. The scenario expectations are
in [scenarios.tsv](scenarios.tsv).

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
