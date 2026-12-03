# Disposable live-model Chat review

This separate, explicit opt-in profile uses real OpenAI transport, the product's
Chat/answer-review loop, and authorized read-only tools over fixed fabricated
report data. It starts with AI **disabled**, a blank key, Responses selected,
`gpt-4o` as an editable inherited default, and small organization/user budgets.
No real endpoint or model has been qualified by the offline tests.

Prepare after integrating the changes; do not reuse the synthetic project's env
file, containers, database, volume or port:

```sh
TRELLUM_DEMO_PROJECT=trellum-chat315-live-review \
TRELLUM_PORT=8158 TRELLUM_BIND_ADDRESS=127.0.0.1 \
./scripts/demo.sh --chat-live-review --dev-login
```

The existing `--chat-review` project on port 8157 remains a separate deterministic
simulation, with no live provider access. Neither startup nor seeding of the new
profile makes a provider call. It contains no general worker or runner.

The script prints the supported administrator, developer and viewer instant-login
links. Open the admin link, then **Organization → AI settings**. Enter a key only
through that protected, write-only password field or an independently authorized
secure-secret workflow. Keys use the existing encrypted `OrgAssistantConfig`
field; never pass a model key through a command, environment file, transcript,
HTML, log or report. Choose the model/API deliberately; no model is chosen from
its ID prefix. Update both manual prices if the selected model has no built-in
rate and budgets are enabled. Saving settings does not test the connection.
**Test connection**, **Discover models** and sending a Chat message are explicit
external requests; Test connection and Chat can incur provider charges. Enable
AI only when ready. Connection qualification checks a synthetic streaming/tool
roundtrip, forced alert tool and usage on the exact saved model/API; it does not
establish general model, answer-quality or execution readiness.

Suggested hands-on prompts after the user's opt-in:

- “List my available reports and explain the synthetic dataset.”
- “Compare revenue and late orders by region in synthetic-sales.”
- “Now compare North by channel using the same report.”

The model chooses actual tool calls and filters. `list_reports`,
`get_report_details`, and `query_report_data` execute their normal authorized,
read-only implementations over the seeded report's real `data.json`. The
fabricated warehouse has 3,600 orders, EUR 864,420 revenue and 400 late orders.
The known artifact is rendered from fixed trusted native components during
seeding. No model-authored source is executed. Structured answer assessment,
claim reconciliation, metering, tool authorization and the turn deadline remain
active. Business meaning and data-quality claims remain model judgments.

Report creation, arbitrary Python/SQL, external sources, email, Git/repository
publication, builds, refreshes, exports and automated actions are outside this
profile. There are no simulated execution/publication responses in live mode;
use the clearly labelled synthetic profile separately for those scenes.

## Access and isolation

The web port is **127.0.0.1 only**, and startup rejects LAN, wildcard and public
bindings. This deliberately retains debug-only instant login for local review.
Anyone who can reach that loopback port can obtain administrator access and
spend the configured key: use only on a machine with trusted local accounts.
For a remote browser, use a private SSH **local** loopback forward, for example:

```sh
ssh -N -L 127.0.0.1:8158:127.0.0.1:8158 haarbal@your-server
```

Then open `http://127.0.0.1:8158/dev-login/?as=superuser` locally. Do not create a
LAN/public forward, unauthenticated reverse proxy, tunnel share or internet listener. Normal
production authentication/access policy is unchanged. For untrusted local
accounts, do not use this development profile with a funded key.

### Protected browser access on a private network

For browser access from another device, an operator can put an authenticated
HTTPS gateway in front of this profile. Keep the existing web port on loopback;
do not expose development login directly. Require gateway authentication for
**every** path, including static assets and development login. Use a certificate
trusted by the client, replace forwarded headers, remove gateway credentials
before forwarding, and keep request bodies and credentials out of logs.

Set `TRELLUM_CHAT_LIVE_REVIEW_HTTPS_ORIGIN` in the dedicated, private environment
file to that exact HTTPS origin, then restart this profile through its normal
launcher. This selects secure cookies, the exact allowed host and CSRF origin,
and HTTPS redirects; the health check remains local. It does not install a
gateway, create a password, change production authentication or relax the
loopback listener. The launcher prints the configured browser address.

After authenticating to the gateway, the same administrator/developer/viewer
review links work. A localhost URL in a remote browser otherwise refers to that
device, not the server. Verify the real browser address and an unauthenticated
denial before handing over a key-enabled review. Do not use this optional setup
for public internet access.

The standalone Compose topology has dedicated named DB/data volumes; seeding
refuses an existing unmarked store. No real tenant data, Git token, Docker
socket, host mount, privileged container or general executor is inherited.
Web/database use an internal service network. Web ingress has masquerading
disabled. The sole externally connected service is a bounded CONNECT proxy,
which accepts only `api.openai.com:443`, forwards opaque TLS without inspection,
and has no model key, host port or volume. The SDK ignores inherited proxy
variables, verifies official-endpoint TLS, disables redirects and retries, and
uses only that tunnel. A process-local audit guard denies other outbound sockets
and subprocesses. This changes no host policy or production runtime policy.
The profile disables email delivery, generated analysis, action proposals and
all model tools except the three reads. It has no worker to execute queued work.

Stop owned services while preserving data:

```sh
TRELLUM_DEMO_ENV_FILE="$PWD/.env.demo.trellum-chat315-live-review" \
TRELLUM_PORT=8158 \
docker compose --env-file .env.demo.trellum-chat315-live-review \
-p trellum-chat315-live-review -f scripts/demo/compose.chat-live-review.yml stop
```

Destroy only this disposable profile (including its encrypted saved key):

```sh
TRELLUM_DEMO_PROJECT=trellum-chat315-live-review \
./scripts/demo.sh --down --chat-live-review --dev-login
```

The ignored mode-0600 `.env.demo.trellum-chat315-live-review` contains only
throwaway application/encryption/DB secrets; it contains no model key. Delete it
separately if rotating those secrets. It can decrypt the saved key in its paired
DB volume; protect both. Resources are prefixed `trellum-chat315-live-review`,
with separate `live-data`/`live-db` volumes and `review`/`ingress`/`model-outbound`
networks. Proxy image: `trellum-chat315-openai-egress:dev`.
