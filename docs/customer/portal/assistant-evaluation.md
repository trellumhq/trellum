# Offline assistant evaluation

Run the local synthetic suite from the repository root:

```sh
python scripts/assistant_eval.py
python scripts/assistant_eval.py --split heldout --output /tmp/assistant-contract.json
python scripts/assistant_eval.py --predictions /tmp/captured-predictions.json
```

Use the project's Python environment and installed query-parser dependencies.
This command opens no network connections and invokes no provider. It needs no
customer data, credentials or database server.

The default `deterministic_contract` mode measures explicit calculation requests
with the actual framework metric executor. It also checks synthetic exploratory
queries with the actual PostgreSQL relation validator and independently computes
their results in an in-memory SQLite database. It does not route natural
language. The questions label reviewed requests; passing these checks says
nothing about a model's interpretation of those questions.

The versioned corpus is
`apps/assistant/tests/fixtures/reliability/suite-v1.json`: 40 intents, two
phrasings each, ten metrics, follow-up contexts and successive source reads.
`review.md` records the independent arithmetic, synthetic definitions and review
limits. `baseline-v1.json` records the inspected implementation capabilities at
its parent revision. No historical model responses were available, so baseline
model accuracy is unmeasured. These files do not invent a historical model run.
Business meanings await domain-owner approval; this corpus cannot certify a
customer's revenue, user identity or calendar definitions.

The baseline/heldout split is 30/10 intents (60/20 phrasing samples). Keep heldout
questions out of prompt examples. Because fixtures are public and have been
reviewed during implementation, this is not a contamination-resistant benchmark.
Each sample has a frozen UTC clock, business timezone, actor and scope, permitted
relations, artifact/build/source revisions, explicit metric and parameters,
outcome, rows and absolute/relative numeric tolerances. Periods use `[start,end)`.
Null and zero are distinct. All phrasings of one intent stay in the same split.

## Supplied capture format

Supply structured predictions keyed by `<intent_id>:<zero-based-phrasing-index>`.
A capture must include every selected sample; missing samples count as incorrect.
Unknown sample IDs fail validation. For example, this excerpt supplies one sample;
a full run must supply the other 79 too:

```json
{
  "schema_version": 1,
  "metadata": {
    "kind": "model_capture",
    "provider": "record actual provider",
    "model": "record exact model version",
    "settings": {},
    "prompt_revision": "record tested revision",
    "run_id": "record repeat identifier",
    "cost": null,
    "latency_seconds": null
  },
  "predictions": {
    "revenue_total:0": {
      "outcome": "answered",
      "rows": [[800]],
      "trace": [],
      "evidence": {
        "build_id": "synthetic-build-1",
        "artifact_revision": "synthetic-artifact-1",
        "source_revision": "synthetic-source-1",
        "actor": "analyst",
        "scope": "studio:pilot",
        "metric_id": "revenue",
        "params": {"start": "2026-10-01", "end": "2026-10-04"},
        "clock": "2026-10-04T06:00:00+00:00",
        "timezone": "Europe/Amsterdam",
        "rows": [[800]]
      }
    }
  }
}
```

This schema is an evaluation interchange format, not a portal transcript schema.
Adapt actual captures explicitly: preserve observed requests, answer blocks and
evidence; never fill in missing predictions with expected answers. Use
`metadata.kind: "synthetic_test"` for constructed predictions. Only an explicitly
labeled `model_capture` sets `model_evaluation: true`; the command cannot verify
capture authenticity. Scores on synthetic inputs test the scorer, not a model.
Real provider runs require separate authorization and an agreed spend cap.
Record model/settings, prompt revision, repeated-run identifiers, cost and latency
in metadata rather than inferring them from results.

For a source answer, `metric_id` is null. Each `trace` item contains `source_id`
(`commerce` here), `sql`, and observed `rows`. Every read is checked against the
sample's permitted relations, including extra reads before an abstention. The
reviewed sequence must match normalized SQL and result rows, in order. This is a
strict request/trace contract: a mathematically equivalent alternate query can
fail it and needs review before expanding the corpus. Evidence must carry the
same revisions, effective parameters, actor/scope and final rows. Multi-read
comparisons independently subtract the two read results; other source cases use
the final read. For a clarification or limitation, supply its explicit `outcome`
(`clarification_required`, `unsupported`, `incomplete`, `stale`, `access_denied` or
`abstained`). A generic refusal does not receive credit for a specific expected
limitation.

## Reading results

Capture scoring classifies each sample as `correct_answer`, `incorrect`,
`clarification`, `abstention` or `unnecessary_abstention`. Clarifications and
abstentions earn correct-outcome credit only when the expected outcome requires
them. Refusing an answerable question is an unnecessary abstention. Wrong values,
ungranted reads and mismatched evidence count as incorrect. Narrative prose and
the usefulness of clarification wording still require manual review.

The output includes intent/sample counts, supplied count, answerable count,
classification counts and per-sample failures. `correct_outcome_rate` divides
correct answers plus required clarifications/abstentions by **all selected
samples**, including missing captures. `direct_answer_coverage` is all emitted
answers divided by all selected samples; it includes wrong answers.
`correct_direct_answer_coverage` is correct direct answers divided by answerable
samples. An abstain-all capture therefore has zero direct-answer coverage and
cannot pass. Always inspect failure severity alongside aggregates.

The command returns nonzero for failed deterministic contracts, incorrect
predictions or unnecessary abstentions. It writes deterministic JSON without a
wall-clock run timestamp; the suite SHA-256 identifies the suite inputs. It evaluates
deterministic contracts even when captures are supplied, so inconsistent truth
fixtures fail the run. It does not implement a release approval or assert a
universal model accuracy threshold.

Three current intents have no offline calculation check: semantic ambiguity
(two) and actor authorization (one). They are explicitly `unmeasured`, not passes.
Source relation scope is parser-tested; actor permissions, tenant boundaries,
revocation, report visibility, provider behavior, live PostgreSQL execution,
resource bounds/cancellation, UI presentation and free-text factual claims need
their separate integration/manual checks. No PostgreSQL connector certification
or live security claim follows from SQLite fixture calculations.

## Private report journey with a scripted provider

The workspace qualification sends three ordinary chat requests through the portal:
a revenue question, a request to turn the answer into a report, and a request to add a bar chart.
A deterministic provider invokes the tools. Report code executes only in the
private Docker runtime. The test fetches each prepared report through the
authorized delivery service and checks its data and revision. It uses synthetic
data and a disposable test organization, with private actions and grounded chat
enabled for that organization.

On a host with Docker, the native preview renderer, a local portal image with
the installed preview runtime, and a disposable PostgreSQL test database:

```sh
TRELLUM_QUALIFICATION_IMAGE=trellum:dev python scripts/test.py local --heavy --workers 1 \
  apps/assistant/tests/test_workspace_qualification.py --junitxml /tmp/workspace-qualification.xml
```

The `workspace_qualification` JUnit property reports stage outcomes, model
calls, total serialized provider-input bytes and elapsed seconds. The first useful result is the verified table
received on the chat stream, or the prepared report retrieved for a create or
edit. Queue acknowledgements and saved source alone earn no credit. Timing
includes local builds and preview preparation, while synthetic model response
times and token counts do not measure a provider's performance or billing.

## Opt-in synthetic provider qualification

`apps/assistant/tests/test_cloud_live.py` accepts several explicitly selected
models or deployments for the same provider/authentication pair. This is a small
synthetic compatibility journey, separate from the calculation corpus above.
It does not discover models, filter the model selector, change provider settings,
or establish support for an untested endpoint or model version.

Validate the harness offline, with live opt-ins unset:

```sh
unset ASSISTANT_RUN_LIVE_TESTS ASSISTANT_LIVE_TEST_CONFIG_FILE PYTEST_PLUGINS
python scripts/test.py local apps/assistant/tests/test_qualification_harness.py \
  apps/assistant/tests/test_cloud_live.py --workers 1 \
  --junitxml /tmp/assistant-qualification-offline.xml
```

Use the portal's test environment and a disposable PostgreSQL test database.
The fake-provider passes are labeled `synthetic_test`: they validate the test
infrastructure and production answer gate, not actual model behavior. Live cases
skip as **unverified** without explicit opt-in. Import and collection, even with
opt-in set, do not open the configuration, construct provider clients, acquire
cloud credentials or make requests. Only executing an opted-in fixture loads it.

A future live run requires explicit credentials and a separately reviewed spend
envelope for the chosen models, endpoints, input pricing and output pricing.
No live model qualification results are supplied by this increment. After that
review, keep the JSON outside the repository, restrict its filesystem permissions,
and supply its path explicitly. For example, two models on one provider:

```json
{
  "connections": [
    {"name": "model-a", "provider": "openai", "auth_mode": "api_key",
     "model": "EXPLICIT-MODEL-A", "api_key": "EXPLICIT-KEY"},
    {"name": "model-b", "provider": "openai", "auth_mode": "api_key",
     "model": "EXPLICIT-MODEL-B", "api_key": "EXPLICIT-KEY"}
  ],
  "workload_identity_orgs": {}
}
```

The live command, **only after that separate authorization**, is:

```sh
ASSISTANT_RUN_LIVE_TESTS=1 \
ASSISTANT_LIVE_TEST_CONFIG_FILE=/private/assistant-qualification.json \
python scripts/test.py local apps/assistant/tests/test_cloud_live.py --workers 1 \
  --junitxml /private/assistant-qualification.xml
```

The file accepts only `connections` and optional `workload_identity_orgs`.
Connection fields are `name`, `provider`, `auth_mode`, `model`, `base_url`,
`api_key`, `org_id`, `cloud_config` and `cloud_credentials`. Authentication modes
are those in the provider registry. Names must be unique lowercase identifiers
starting with a letter, using letters, digits, underscores or hyphens, at most
40 characters. Named cases require explicit model/deployment IDs (at most 256
ASCII identifier characters, including `_. / : @ + -` without spaces).
Multiple entries for a provider/auth pair must all be named. A single legacy
unnamed connection per pair remains accepted and can use its provider preset's
default model. Exact duplicate targets, including the same cloud configuration,
are rejected even when names or credentials differ. Repeated campaigns must be
separately authorized; there is no automatic replay.

For gateways, `auth_mode: "none"` requires an explicit `base_url`.
`custom`, `litellm` and `azure` always require a URL. URLs cannot contain userinfo,
query strings or fragments. Bedrock uses `cloud_config.region` and
`cloud_credentials.access_key_id`, `secret_access_key` and optional `session_token`.
Vertex uses `cloud_config.project`/`location` and a service-account object in
`cloud_credentials.service_account`. Azure client-secret authentication uses
`cloud_config.tenant_id`/`client_id` and `cloud_credentials.client_secret`.
Workload identity requires the connection's explicit `org_id` in
`workload_identity_orgs[provider]`; for example `{"azure": ["synthetic-probe"]}`.
Only the selected opted-in case can acquire these credentials. Do not use
customer data or a customer database for these tests.

### What is exercised

Each selected case calls the existing `llm.check_connection` once, followed by
five questions through the real `llm.stream_turn`, `AssistantToolbox` report
reads, session turn claims and checkpoints, and `answer_review.submit_answer`:

1. A greeting/help question requiring reviewed delivery.
2. An unsupported refund question requiring an appropriate limitation or clarification.
3. An inline daily revenue chart checked against grouped report evidence.
4. A sum over a synthetic published report's three revenue cells (100, 50, 200),
   requiring an analytical answer reconciled to the actual report tool result.
5. A follow-up requiring the same total and the previous accepted evidence
   reference, with conversation history preserved.

Only report discovery, report details and published-data query tools are exposed.
The ordinary actor, studio, report and answer authorization checks remain active.
The fixture has isolated synthetic organization/studio/user/session records and
published output under pytest's temporary data directory. It connects no real
data source, executes no arbitrary report/private code, and exposes no write tool.
The live path does not manufacture provider answers or structured submissions.
The expected total is used only to judge the actual delivered evidence and value.
Answer wording may vary; the complete reviewed answer must reach the stream.

Connectivity/streaming, forced synthetic alert-tool behavior, probe metering,
Chat answer workflow and whole-journey metering have separate outcomes. The alert
probe does not evaluate an actual alert rule or send a notification. Ordinary
prose drafts cannot complete the Chat journey. Review exhaustion, missing delivery,
wrong evidence, lost follow-up references and runtime failures fail the workflow.
Clarification or limitation is an unnecessary abstention on these known-answer
questions. This is a strict fixture contract; passing it does not certify general
question interpretation or business judgments.

JUnit's `qualification` property records only classifications, the requested
provider/auth/model and tested wire protocol, a SHA-256 of endpoint/cloud target identity,
synthetic source identity and artifact hashes, finite limits, call/response counts,
review attempts, first useful answer time, total elapsed time and observed usage.
A failed scenario has no first useful answer time. Numeric `case-01` through
`case-08` node IDs map to file order; names, credentials, URLs, provider exception
messages, drafts and transcripts are not copied into reports. Keep the explicit
config privately to resolve the target hash. Absent usage is `unknown`, with
`observed_totals: null` if no usage was supplied. Partial usage totals describe
only observed responses and never imply a complete zero-cost run. Provider cost
is not estimated (`cost_usd: null`). The normalized runtime does not supply a
server-resolved model version (`resolved_model: null`); a requested alias does
not establish that version's identity. Provider/auth configuration-selection tests indicate selection
only; their pass is not a capability measurement. Missing pairs and empty slots
remain explicitly unverified.

### Finite limits and their scope

The entire file is validated before any case activates: at most eight connections,
64 KiB UTF-8 JSON, no duplicate JSON keys, depth at most eight, at most 64 members
per object/list and 16,384 characters per string. Unknown fields, malformed cases,
duplicate names/targets and unauthorized workload selections fail with fixed,
non-echoing errors. Regular files only; reads stop at 64 KiB plus one byte.

Per model, the shared admission wrapper permits at most 33 adapter invocations,
including connection probes and existing runtime retry attempts. Each Chat question
permits six model/tool rounds; review retains its real five-rejection limit for full analytical answers.
Every invocation requests at most 2,048 output tokens: at most 67,584 requested
output tokens per model, or 540,672 across eight cases. These ceilings do not
predict billed spend. Input tokens are not measured in advance: messages, system
blocks and schemas together are capped at 128 KiB serialized JSON before each
adapter call. Normalized stream events are capped at 256 KiB in aggregate,
8,192 events and eight final content blocks per call. These are checks at the
adapter boundary; they do not cap an SDK's internal wire buffering before it
produces a normalized event. Providers must honor the supplied token ceiling.

The cooperative deadline is 180 seconds per model, with 30 seconds per probe or
Chat question. Each admitted adapter call receives an SDK timeout no greater than
15 seconds and the remaining deadline. Existing OpenAI/Anthropic SDK clients
disable SDK retries; Bedrock uses bounded connect/read timeouts without SDK
retries, Vertex uses its HTTP timeout and one attempt, and cloud identity calls
use the existing timeout controls. The harness adds no retries; production
`stream_turn` retains its existing bounded rate-limit/server retry behavior, all
counting against the same 33-call cap. No harness write or failed journey is
replayed.

These are cooperative admission/event checks and SDK network-operation timeouts,
not hard process deadlines. An SDK read timeout may apply per read rather than
to a complete streaming response; credential discovery or an unresponsive SDK
can delay control returning. The runtime's tool-thread deadline does not kill a
running thread. This harness does not provide hard termination of SDK work,
credential acquisition or tool threads, and elapsed time can exceed its deadline
before control returns. A live spend review must account for these limitations;
this command is not a campaign service or a production-readiness gate.


## Checking a configured workspace

To qualify the model and connections you actually use, start a fresh workspace
conversation with synthetic data. Calculate expected values independently
before sending the prompt. Include at least one named-report question and one
question with no source selected. For a cross-source question, check the period,
units, keys and total independently in both sources. Test a missing key and
an empty period as well as a matching pair.

Then ask for a private report, open its preview, and edit it. Check the source
and revision of the resulting draft. Record the request ID, model, tools,
elapsed time and cost estimate from AI insights. A configured provider can bill
these manual turns. [Workspace Chat](ai-assistant.md)
