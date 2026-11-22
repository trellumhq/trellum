# Disposable Chat review

This explicit local/LAN profile uses the actual portal Chat, private work,
native report pane, Keep, exact-file review and activation interfaces. It is a
fixed **simulation**, not a model or execution qualification. Ordinary demo and
production settings do not load its adapters.

Start from the checkout to review (Docker and Python 3 required):

```sh
TRELLUM_DEMO_PROJECT=trellum-chat314-review \
TRELLUM_PORT=8157 TRELLUM_BIND_ADDRESS=192.168.2.55 \
./scripts/demo.sh --chat-review --dev-login
```

Use `127.0.0.1` instead of the private LAN address for loopback access. Wildcard
and public addresses are refused. Only explicit disposable project names are allowed. The
first run creates a private `.env.demo.trellum-chat314-review` with throwaway
secrets; rerunning preserves the database, chats, kept revisions and reports.
Use the same address and port on subsequent runs.

To review a newer build alongside that instance, select the separate
`trellum-chat315-review` project and port 8159 with the same flags. It has its own
image, environment file, database, networks and volumes; starting it leaves the
first instance untouched. Both profiles retain the same fixed simulation and
refuse ordinary installation databases. Port 8158 is reserved for the separate
loopback-only live-model review.

The script prints supported instant-login links for admin, studio developer and
viewer. Append `&next=/s/demo/demo/chat` to land directly in Chat. Open a separate
browser profile for the viewer so signing in does not replace the author's
session. The studio and welcome chat visibly identify the simulation.

Suggested review:

1. As developer or admin, open Chat and start **New chat**. Ask **Compare regional
   sales and channels**. Two inline tables describe 3,600 fabricated orders,
   EUR 864,420 revenue and 400 late orders, dated 1 August–29 October 2026.
2. Ask **Why is North different?** for the North-only tables: 900 orders,
   EUR 189,120 revenue and 100 late orders. Explanations are fixed observations,
   not inferred causality.
3. Ask **Create a sales report**, then **Adjust the sales report to North only**.
   The native pane uses shared filters, KPIs, chart and table components.
4. Ask **Create an operations report**. Switch the distinctly named **Regional
   sales · North** and **Operations pulse** tabs. Click **Keep**, reload, switch
   chats and reopen the kept report from private work.
5. Open **Review publication**, select the **Studio** audience and **Review
   current source**. Inspect each exact file, acknowledge and confirm. Publish,
   then separately **Make available in portal**. These real admission, consent,
   persistence and authorization flows consume synthetic publisher responses.
6. Sign in as viewer in another browser profile. Only the activated report
   enters the shared report catalog; the author's chats and other private
   reports remain inaccessible.

Unsupported requests explain the finite scenario rather than executing code,
querying an arbitrary source or pretending to reason. Asking to create another
report makes a new source directory; adjustment appends a revision. Each review
must publish a fresh directory; replacement/conflict simulation is out of scope.

These authoring scenarios require an explicit Workspace conversation. New
welcome chats use that purpose; rerunning the seed preserves older chats
without relabeling them. Report questions and Portal assistance remain separate
and return fixed explanatory messages in this simulator. Use the separate
OpenAI review for actual model answers over the fabricated published report.

Organization **Data retention** prepares its real, bounded read-only impact
estimate in the synthetic worker. You can inspect it, schedule the future
policy and cancel it. This worker never activates that policy or deletes report
data, even after the scheduled time. It does not run the general retention
coordinator. End-to-end expiry and regeneration remain separate test coverage;
this profile does not simulate native replacement.

## Isolation and boundaries

Only this Compose project's `web`, `migrate`, `db` and `review-worker` services
run. The DB and worker use an internal network; a separate web ingress bridge
has outbound masquerading disabled. A process-only socket guard rejects Python
connections except the dedicated DB port. No Docker socket, host mount,
privileged mode, runtime installation, general runner, external provider or real
GitHub write is part of this profile. No host policy is changed.

The settings module requires the exact opt-in/project, private binding, database
name/host and `/data` volume. Seeding refuses an unmarked existing installation;
adapters also require matching database and volume markers. Synthetic receipts
carry an extra envelope field rejected by the ordinary receipt decoder. The
renderer fingerprint is profile-specific. Repository identities and tokens are
synthetic. Normal transport, selectors and qualification defaults are unchanged.

The warehouse is deterministic fabricated order data, also stored as
`/data/synthetic-orders.csv`. Fixed aggregations and trusted native composition
supply the results. Report source and its fabricated-data/layout helpers are reviewable, but **no
user/generated report Python is executed**. Rendering invokes only the immutable
installed package's native JSON renderer, with a fixed command and deadline;
this is not the production namespace/runtime readiness check.

## Stop, reset and inspect

Run these from this checkout. Stop only the owned services, retaining data:

```sh
TRELLUM_DEMO_ENV_FILE="$PWD/.env.demo.trellum-chat314-review" \
TRELLUM_BIND_ADDRESS=192.168.2.55 TRELLUM_PORT=8157 \
docker compose -p trellum-chat314-review \
-f scripts/demo/compose.chat-review.yml stop
```

Destroy only this review's containers, networks and volumes:

```sh
TRELLUM_DEMO_PROJECT=trellum-chat314-review \
./scripts/demo.sh --down --chat-review --dev-login
```

Rerun startup after destroy to reset the sample installation. The private env
file is retained; remove it explicitly only when rotating throwaway secrets.
Owned image: `trellum-chat314-review:dev`; volumes:
`trellum-chat314-review_review-db`, `trellum-chat314-review_review-data`.
Never print the full resolved Compose environment because it contains secrets.
