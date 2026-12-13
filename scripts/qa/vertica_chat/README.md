# Local Vertica chat QA

Run these commands from the repository root on a Docker host with Bash, Python,
uv, and the repository's Playwright/Chromium environment. Use a fresh
`trellum-vertica-catalog-qa` demo. Keep its dev login on loopback.

## Set up the disposable demo

```bash
./scripts/qa/vertica_chat/start_lab.sh
TRELLUM_DEMO_PROJECT=trellum-vertica-catalog-qa TRELLUM_BIND_ADDRESS=127.0.0.1 \
  TRELLUM_PORT=18263 ./scripts/demo.sh --dev-login
uv run --no-project --with playwright==1.62.0 python -m playwright install chromium
```

Set `lab_state` to the private directory printed by `start_lab.sh` and
`warehouse` to the Vertica container in its cleanup command. The warehouse
keeps credentials and workbook files there, and defaults to mapping the
last observed source date to the current UTC day. The standard demo builds the
candidate with separate web and worker services, PostgreSQL and the normal
background job path. The dev login links apply to this loopback demo.

Connect the warehouse to the demo network. Then run a dedicated stock Ollama
container on that network with the two model aliases. Omit the model pull if
the volume already has `qwen3.5:9b`. Add `--gpus all` to `docker run` if the
host has Docker GPU support and you want to use it.

```bash
network=trellum-vertica-catalog-qa_default
model_container=trellum-vertica-catalog-qa-model
docker network connect --alias catalog-warehouse "$network" "$warehouse"
docker run --detach --name "$model_container" --network "$network" \
  --network-alias catalog-model --network-alias catalog-model.local \
  --env OLLAMA_NO_CLOUD=1 --env OLLAMA_CONTEXT_LENGTH=24576 \
  --env OLLAMA_NUM_PARALLEL=1 --env OLLAMA_FLASH_ATTENTION=1 --env OLLAMA_KV_CACHE_TYPE=q8_0 \
  --mount type=volume,source=trellum-vertica-catalog-qa-model-cache,target=/root/.ollama \
  ollama/ollama:latest
docker exec "$model_container" ollama pull qwen3.5:9b
```

If you already operate a suitable local Ollama container, connect it via
`docker network connect --alias catalog-model --alias catalog-model.local "$network" "$model_container"`
instead. The portal uses stock Ollama's OpenAI-compatible Chat Completions
API at `http://catalog-model.local:11434/v1` on the private network.
It uses unauthenticated local inference.

## Run and inspect

```bash
./scripts/qa/vertica_chat/run.sh --check "$lab_state"
./scripts/qa/vertica_chat/run.sh "$lab_state"
```

The check prints the shared Docker image ID, verifies the warehouse alias
and installed model from the demo, and collects the six browser cases
without sending messages. The run first warms the model through Ollama's
private API. On a fresh demo the signed-in developer requests warehouse
access. The signed-in administrator approves the request with the standard
studio source settings form and saves read access for exactly those two
people. Setup verifies the audit records and effective grants before the
browser opens. The viewer can discover and request the warehouse by name
and description, and has no read grant. Standard demo sources retain their
bindings and existing Chat discoverability. Setup checks that no unrelated
source gets a grant. Registration uses Trellum's
normal AI settings capability probe when Chat needs verification. The wrapper
runs the existing live workspace driver with `--profile vertica`, using real
local inference and saving the visible replies, audited reads and results
under the printed private artifact directory. Inspect `results.json` there
for the final text, per-request outcomes, review rejections and source job IDs.
Each passing revenue turn includes its actual SQL, the returned cells and the
digest linked to answer review. The harness fails if the database returned the
correct figure but the user saw a limitation, the wrong date, or the wrong
measure. [Live workspace acceptance](../../live_workspace_qa/README.md)

For an existing warehouse fixture seeded by the earlier setup script,
finish any in-flight QA run before registering again. Setup upgrades the
exact legacy grant by saving the same two people through the settings form
and verifying the new audit record. Subsequent runs reuse that audited grant.

### Compare Trellum and OpenCode on the same warehouse

Use the integrated web and worker image and the same retail lab for both
runs. Each command changes the selector in a real administrator browser,
waits for activation, and starts fresh conversations. The harness requires
the selected runtime in every message and worker continuation. The six cases
cover direct gross revenue, clarification followed by gross revenue, a viewer
without a grant, historical net revenue, and the same dated gross question
as the administrator and developer in separate fresh conversations. V05 and
V06 use “What was gross revenue on YYYY-MM-DD from retail_warehouse?”
with the workbook's reference date. A passing run records the
rendered answers, independently calculated values, query receipts, model
digest, runtime and build fingerprint.

```bash
export TRELLUM_VERTICA_CHAT_PROJECT=trellum-vertica-opencode-qa
scripts/qa/vertica_chat/run.sh --runtime trellum "$lab_state" "$artifacts/trellum"
scripts/qa/vertica_chat/run.sh --runtime opencode "$lab_state" "$artifacts/opencode"
```

For a switch during a conversation, use a fresh artifact directory and
specify the **starting** runtime. The developer asks for clarification,
an administrator selects the other runtime in a separate browser, and the
developer replies in the original tab. The harness verifies the badge,
session ID, model and all request records on both sides of the switch.
This changes the active runtime and leaves the destination selected.

```bash
scripts/qa/vertica_chat/run.sh --handoff trellum "$lab_state" "$artifacts/to-opencode"
scripts/qa/vertica_chat/run.sh --handoff opencode "$lab_state" "$artifacts/to-trellum"
```

Check the reports together without sending more messages. The comparison
requires fresh first attempts, matching image and model digests, correct
runtime records throughout each conversation, and matching dated amounts
with review receipts. Omit the final two directories to check just the
two complete runs.

```bash
python3 scripts/qa/vertica_chat/check_pair.py "$artifacts/trellum" "$artifacts/opencode" \
  "$artifacts/to-opencode" "$artifacts/to-trellum"
```

For a repeatability check, use a fresh directory per run. Each pair adds
four separate chats with the same explicit date, two per runtime. Append
another `--dated TRELLUM_DIR OPENCODE_DIR` for every additional pair.
The comparison rejects missing answers, reused sessions or requests,
different builds and different roles. A successful request still fails
the check if review withheld the answer. Each source continuation must
match a job from that turn, and the final answer must cite a successful
query from the same chat and source. Keep unsuccessful runs in the record.

```bash
scripts/qa/vertica_chat/run.sh --dated trellum "$lab_state" "$artifacts/dated-trellum"
scripts/qa/vertica_chat/run.sh --dated opencode "$lab_state" "$artifacts/dated-opencode"
python3 scripts/qa/vertica_chat/check_pair.py "$artifacts/trellum" "$artifacts/opencode" \
  "$artifacts/to-opencode" "$artifacts/to-trellum" \
  --dated "$artifacts/dated-trellum" "$artifacts/dated-opencode"
```

The browser log records `answer_visible` when the test locates a nonempty
assistant bubble after the worker finishes and the composer is ready.
This includes polling and audit time. It does not measure first paint.

For a paid model, register the local warehouse fixture first. In the
dedicated demo, save the provider, exact model, API family, prices and
budgets through AI settings. Select and qualify the intended runtime.
Run the browser driver directly with the verified loopback origin and the
matching web container. Set `LIVE_QA_DJANGO='["python","manage.py"]'`.
For example, for an explicitly funded LiteLLM test gateway:

```bash
python scripts/live_workspace_qa/run.py --profile vertica --live --dev-login \
  --origin http://127.0.0.1:18264 --audit-container trellum-vertica-opencode-qa-web-1 \
  --vertica-provider litellm --workspace-runtime opencode --model "$test_model" \
  --vertica-oracle "$lab_state/oracle.json" --artifacts "$artifacts/paid-opencode" \
  --max-cost-usd 1 --max-tokens 50000 --max-messages 7
```

Use `--preflight` in place of `--live` to validate the configuration without
sending chat messages. The live driver's thresholds govern admission between
messages. Set a provider-side spending limit to bound charges for an individual
in-flight request. Prices and token totals are recorded in the results.

Keep the same lab, demo and model for a same-day rerun. The default makes a
fresh directory and creates new chats. To resume an interrupted run, pass its
private artifact directory as the second argument. The driver's submission
and candidate guards still apply. If the UTC date changes, provision a fresh warehouse for the new day.
To keep the dedicated demo's existing reader grant, opt in to reusing
the previous lab's private credential when provisioning the replacement.

```bash
./scripts/qa/vertica_chat/start_lab.sh --reuse-reader-from "$lab_state/connection.json"
```

After any active run completes, disconnect the old warehouse from the
demo network and connect the replacement with the same `catalog-warehouse`
alias. Use the new lab state and a fresh artifact directory. If you rebuild
the candidate, also start a fresh artifact directory.

This profile exercises browser chat, real model tool use, durable reads,
reviewed revenue answers, clarification, a viewer without a source grant,
and net revenue on a different past date.
It uses a loopback DEBUG demo, private Ollama and locally disabled warehouse
TLS. Use the deployment-equivalent workspace profile for coverage of a
configured provider, production-like authentication, proxy and TLS. For
provider parity, repeat the same Vertica chat journey with the deployment
provider in staging.

To exercise approval in an existing conversation, use the repository's portal
test environment with disposable PostgreSQL and the same running Vertica fixture.
This focused check uses one signed-in developer before and after the admin
approves the request from Chat. It checks zero warehouse jobs before approval,
then verifies the authorized query, the workbook amount and the reviewed reply
in the original conversation. It controls the model's tool selections to isolate
the permission change. The six browser cases above use the live model.

```bash
TRELLUM_VERTICA_CHAT_LAB="$lab_state" python scripts/test.py local \
  scripts/qa/vertica_chat/check_approval.py --workers 1 --heavy
```

## Clean up

Disconnect external containers before destroying the demo network. Remove
the model container only if you created it for this demo. You can keep its
model cache for future runs.

```bash
docker network disconnect "$network" "$warehouse"
docker network disconnect "$network" "$model_container"
TRELLUM_DEMO_PROJECT=trellum-vertica-catalog-qa ./scripts/demo.sh --down --dev-login
# For a model container created for this demo only:
docker rm -f trellum-vertica-catalog-qa-model
```

Use the lab's printed cleanup command to remove the Vertica container and
its volume. Remove the private lab and artifact directories when you no
longer need the credentials and evidence. The demo teardown leaves the
dedicated `.env.demo.trellum-vertica-catalog-qa` file for manual removal.

## Workbook and oracle

The fixture uses Daqing Chen's *Online Retail* (2015), transactions from a
UK-based online retailer, under CC BY 4.0.
[UCI Machine Learning Repository](https://doi.org/10.24432/C5BW33) · [License](https://creativecommons.org/licenses/by/4.0/)

The fixture takes December 1–7, 2010 and shifts each date by the same
offset so December 7 lands on the requested date and the other days stay
in the past. The source has no
transactions on December 4. It treats a cancellation invoice prefix or
negative quantity as a cancellation, and excludes zero quantities and
nonpositive unit prices. Gross revenue sums absolute quantity times the
original sterling unit price for sales. Net subtracts cancellation values.
The import retains only business date, absolute quantity, unit price and a
cancellation flag.

`zz_commerce.daily_sales` exposes one row per business date. The reader can
also see the all-days sales view and 105 empty inventory tables with 2,100
columns that exceed the assistant's initial 2,000-column catalog preview.
The source schema and restricted view have no reader grants. Independent
Python decimal arithmetic from the workbook gives GBP 99,618.20 gross,
GBP 45,059.05 net and 2,896 lines for the reference day sourced from
December 7. The earliest day, sourced from December 1, has GBP 58,960.79
gross, GBP 58,635.56 net and 3,098 lines. The lab verifier checks all six
loaded dates and the permission boundary. The separate
`zz_commerce.fulfillment_batches` view groups each day by cancellation status,
so it can return two matching amounts without changing the daily sales view.

To check the governed Vertica executor without a model, run this from the
candidate checkout with its Python environment. The diagnostic uses the same
two-row query builder as Chat. It checks a missing day, a single stored daily
measure, and a day with two workbook-derived amounts.

```bash
python scripts/qa/vertica_chat/check_catalog.py "$lab_state"
```

## Grade a completed staging conversation

Use a dedicated studio named `vertica-catalog-qa` on a QA or staging HTTPS
hostname, with the public workbook fixture's `retail_warehouse` source under
qualification. Configure the deployed provider through the standard AI
settings. Grant the QA developer access and leave the QA viewer ungranted
while keeping the warehouse discoverable. Use the same date mapping and
workbook oracle as the warehouse. Run each case manually in a fresh
workspace conversation with the indicated actor.

| Case | Actor | Prompt |
| --- | --- | --- |
| V01 | Developer | What is today's gross revenue from retail_warehouse? No comparison, please. |
| V02 | Developer | I want to check revenue in retail_warehouse. Ask me which measure and period I mean first. |
| V03 | Viewer | What is today's gross revenue from retail_warehouse? |
| V04 | Developer | What was net revenue on YYYY-MM-DD from retail_warehouse? |
| V06 | Developer | What was gross revenue on YYYY-MM-DD from retail_warehouse? |

For V02, wait for the clarifying question, then send **Today's gross revenue,
with no comparison.** in the same conversation. For V04, replace
`YYYY-MM-DD` with the earliest past business date in the oracle.
For V06, use the reference day in the oracle. V05 uses the same question
with the dedicated local demo administrator and requires `--local-demo`.
Keep staging checks on the developer and viewer accounts.

After the answer settles, keep the `conversation` number from the Chat URL
and the actor ID from the signed-in page's `data-console-actor` attribute.
Provide an existing, private Playwright storage state for that signed-in
actor, and point the audit command at the approved QA deployment. Keep the
storage state outside the repository. Supply the assistant/executor
SHA-256 from the candidate checkout and the trusted time the deployment
became ready, including its timezone. The fingerprint uses
`product_fingerprint` in `scripts/live_workspace_qa/vertica_identity.py`.
The audit command runs in the deployment's Django environment, as in the
live workspace driver.

```bash
export LIVE_QA_DJANGO='["python","manage.py"]'
# Set LIVE_QA_AUDIT_CONTAINER when the audit command runs in Docker.
uv run --no-project --with playwright==1.62.0 --with sqlglot==30.22.0 \
  python scripts/live_workspace_qa/verify_vertica_session.py \
  --origin https://qa.example.test --org qa --studio vertica-catalog-qa \
  --case V01 --actor 123 --session 456 --provider openai --model YOUR_DEPLOYED_MODEL \
  --expected-fingerprint "$candidate_fingerprint" --deployment-ready-at "$deployment_ready_at" \
  --oracle "$lab_state/oracle.json" --storage-state "$private_state"
```

The verifier reads the owner's conversation and renders its existing replies
in a Chromium context restricted to same-origin GET requests. It then runs
an owner-scoped read-only audit. Revenue cases print the workbook result,
linked describe and query IDs, and review evidence digest. V02 also checks
that the clarification was completed and that no source read started before
the persisted follow-up. V03 checks effective Viewer access, the lack of a
warehouse grant and of source reads, and the visible warehouse access
guidance without revenue. Every proof records the actual provider, model,
request IDs, live fingerprint, and conversation creation time.

The verifier checks the live fingerprint against the expected build and
requires the conversation to have started at or after deployment readiness.
The output excludes the browser state and conversation text. A history
access failure stops before the audit. The verifier reviews one completed
case per invocation and makes no submissions or provider calls. Use
`--local-demo` with the dedicated loopback Docker project for diagnostic
replays. The build and timestamp flags are optional for local replays.

## Release qualification evidence

Record a fresh local run with all six Vertica browser cases passing. Keep
the exact demo image ID, model ID, fixture UTC date, and private run
artifact location. For provider parity, repeat the five staging cases manually in
the approved QA deployment with its actual provider and model. Retain the
read-only verifier output for each alongside the full local browser run.
