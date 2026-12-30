# Connecting your data sources

For repository-declared sources, the repository defines the source and the
portal holds its credentials. A warehouse password never lands in a clone, a
fork, or your Git history, and you can change where a report connects without
editing the report. You can also create a portal-only source that stores its
configuration and credentials in the portal.

- **The repository declares.** `data-sources/config.yaml` (or an inline entry
  in a `report.yaml`) names each source and its non-secret connection details
  — type, host, port, database, file path.
- **The portal connects.** Studio settings → **Data sources** asks only for
  the credentials and stores them encrypted. Portal builds use these saved
  credentials. Builds on your own machine use your local environment instead.

Every sync mirrors the declarations from the published commit. The portal
also lists sources configured directly in the portal.

Choose **Add data source** in studio or organization settings to browse
built-in connectors. They include PostgreSQL, MySQL, Vertica, ClickHouse,
SQL Server, Redshift, Trino, Databricks, Snowflake, BigQuery, Firebase Analytics, Google Sheets,
SQLite, DuckDB, CSV/Excel files, image assets, and OneDrive/SharePoint. The
form shows the credential fields for the selected source type. Search the
catalogue for eight Beta providers: Google Play, Google Ads, AppsFlyer,
Adjust, Stripe, Vercel, RevenueCat, and Amazon S3.

These built-in readers expose supported tabular sources to report code. Other
formats, including document files, need a Python reader or extraction step in
your project code that turns the relevant content into a pandas DataFrame;
declaring a file source alone does not parse arbitrary documents.

## Connect Firebase Analytics

A studio or organization administrator can open **Settings → Data sources →
Add data source**, search for **Firebase Analytics**, and select its card to open
the setup form. The connector reads daily active users for one Firebase app
stream linked to a GA4 property.

1. In Google Cloud, enable the Google Analytics Data API for your project and
   create a dedicated service account under **IAM & Admin → Service Accounts**
   in that project.
2. In Google Analytics, open the linked GA4 property. Under **Admin → Property
   access management**, give the service account email the **Viewer** role.
3. Find the numeric **GA4 property ID** under **Admin → Property details** and
   the numeric **GA4 app stream ID** under **Admin → Data streams → your Firebase
   app**. Enter both IDs in Trellum.
4. In Google Cloud, open the service account and select **Keys → Add key →
   Create new key → JSON**. Paste the downloaded file's contents into **Service
   account JSON**. Create the source, then choose **More → Test** on its row.
   When editing, leave the field blank to keep the saved key and use **Test
   draft** to check changes before saving.

For a repository declaration, set `type: firebase_analytics`, `property_id`,
and `stream_id`. Add the JSON key through the source editor in Trellum. Keep
the key out of Git and YAML. List the source name under `data_sources` in
`report.yaml` and use `ctx.read_source("your_source_name")` from trusted report
code. Trellum supplies the key to builds for reports that list the source.
The stream ID selects the report's data. The GA4 Viewer grant applies to the
property, so trusted report code can use the key within that wider grant.

For a local build, use `credentials: {local: APP_ANALYTICS}` and set
`APP_ANALYTICS_CREDENTIALS_JSON` in your environment or untracked project
`.env`. Install `google-auth` in the same Python environment as Trellum. See
[Firebase Analytics daily active users](../../../trellum/README.md#firebase-analytics-daily-active-users)
for date options and how missing days are represented.

The web process running the tests and the report runner each need HTTPS access
to `oauth2.googleapis.com` and `analyticsdata.googleapis.com`. A successful
test confirms access and at least one recent GA4 row from the configured
stream. Sandboxed report runners may have outbound access restricted
independently.

## Connect a Beta report source

Open **Settings → Data sources → Add data source** in your studio or
organization, search for the provider, and select its **Beta** card. Enter the
name and identifiers for the source, then add a dedicated credential with
read access to the data the report needs.

| Provider | Enter in Trellum | Provider access and data |
|---|---|---|
| Google Play | Cloud Storage bucket URI from the Play Console Store performance downloads, Android package name, and **Service account JSON** | Grant the service account **View app information and download bulk reports (global)** in Play Console. Trellum reads the monthly Store performance country export for that package. [Play Console bulk reports](https://support.google.com/googleplay/android-developer/answer/6135870) |
| Google Ads | Customer ID, manager login customer ID if needed, and **Service account JSON** | Enable the Google Ads API with production access for the Cloud project and give the service account read access in Google Ads. Trellum reads daily cost, clicks, and impressions by campaign. [Google Ads service accounts](https://developers.google.com/google-ads/api/docs/oauth/service-accounts) |
| AppsFlyer | App ID and AppsFlyer API V2 token in **Access token** | Use the token for the app's aggregate Partners by Date Pull API report. Trellum totals installs by attribution date and media source. [AppsFlyer aggregate Pull API](https://dev.appsflyer.com/hc/reference/overview-11) |
| Adjust | App token and Adjust API token in **Access token** | Give the token's account access to the app through Report Service. Trellum reads daily installs by network. [Adjust Report Service](https://dev.adjust.com/en/api/rs-api/reports/) |
| Stripe | Restricted API key in **Access token** | Give the key invoice read permission. Trellum returns invoice IDs, creation dates, status, currency, and amount paid in minor currency units. [Stripe API keys](https://docs.stripe.com/keys) |
| Vercel | Project ID, team ID if needed, and Vercel token in **Access token** | Give the token access to the project. Trellum lists production deployment IDs, creation dates, and status. [Vercel access tokens](https://vercel.com/docs/accounts/access-tokens) |
| RevenueCat | Project ID and RevenueCat v2 secret API key in **Access token** | Give the key `charts_metrics:charts:read` permission. Trellum reads daily, unsegmented Active Subscriptions chart points and rejects points marked incomplete. [RevenueCat Charts API](https://www.revenuecat.com/docs/api-v2/charts-and-metrics) |
| Amazon S3 | General-purpose bucket, region, exact CSV object key, **AWS access key ID**, **AWS secret access key**, and **AWS session token** for temporary credentials | Grant `s3:GetObject` for the CSV object. Trellum reads the object's UTF-8 header and string cells. [Amazon S3 GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) |

Create the source and choose **More → Test** on its row. When editing an
existing source, use **Test draft** to check changes before saving. Both tests
use the provider's default read window from the web process. A successful
Beta test can return no rows. Blank secret fields keep saved values when the
provider and resource identifiers are the same. If identifiers change in
Trellum or in a repository declaration, review the new settings and re-enter
credentials. The portal holds builds and saved connection tests that use the
changed source until you save the new binding. For S3 temporary credentials,
enter the new session token when replacing the access key pair.

List the source name under `data_sources` in the report's `report.yaml` and
use `ctx.read_source("your_source_name")` in its generator. The report runner
needs its own outbound HTTPS access. Firebase Analytics and the Beta providers
are available as build-time report readers. Chat source access is configured
separately for [supported Chat sources](ai-assistant.md). The portal injects
these provider credentials only into builds that declare the source. Keep
credential values out of the report and repository.

For repository declarations, local environment variables, read options,
result columns, and limits, see the
[Beta report sources guide](../../../trellum/README.md#beta-report-sources)
or run `python -m trellum guide data-sources`.

## Connect a source with the Custom connector

Choose **Custom connector** from **Data sources** or the catalogue.
For a publicly reachable HTTPS API that returns JSON, choose **Set up
HTTP API** and configure its base URL and authentication. The form supports
public access, bearer tokens, API keys in a header or query parameter, and
HTTP Basic authentication. Keep the default GET-only mode unless the API
requires a read-only JSON POST. In that case enable POST queries and enter the
allowed endpoint prefixes. List the
source under `data_sources` in your `report.yaml`. For an API source named
`orders`, call `ctx.read_source("orders", path="/orders")` from your report.

For other sources, use a Python client in your report project and make the
client library available in the report runner's environment. To add a custom
database driver, implement `ConnectionDriver` with a `default_port` property and
a `connect(conn_info)` method. Register an instance of your driver with
`trellum.data.register_driver(type_name, driver)` before opening a connection.

If your code needs credentials, choose **Add a Secret value**. List the
secret's name under `data_sources` in your `report.yaml` and read it during
the build with `ctx.read_text("your_secret_name")`. See
[Scalar values and text files](#scalar-values-and-text-files).

## Declare a source in the repository

The central file is `data-sources/config.yaml`, at the top of your project:

```yaml
# data-sources/config.yaml
sources:
  warehouse:
    type: postgres
    description: "Analytics warehouse"
    host: warehouse.internal
    port: 5432
    database: analytics
    credentials:
      local: BI_WAREHOUSE     # only used when you run locally

  snapshots:
    type: sqlite
    description: "Nightly snapshot extract"
    path: data-sources/files/snapshots.db
    upload: true              # the portal may replace this file
```

A report opts into the sources it reads:

```yaml
# reports/weekly-revenue/report.yaml
name: Weekly revenue
data_sources:
  - warehouse
  - snapshots
```

That is all the repository needs. The `credentials:` block is for running the
report on your own machine — the portal ignores it and uses what you enter in
the UI instead. Nothing in this file is secret, so committing it is safe and
useful: a colleague who clones the repository can see which sources exist.

!!! note
    A `report.yaml` may also declare a source inline, as a mapping with its own
    `name:`, instead of referencing one from the central file. That works and is
    mirrored the same way — the portal shows it as *declared in
    `<slug>/report.yaml`*. If both files declare the same name,
    `data-sources/config.yaml` wins.

Push the change, then [publish it](/docs/latest/portal/publishing-from-git/).
The source appears in the portal on the next sync.

## Connect it in the portal

**Studio settings → Data sources** lists every source your repository
declares, every source configured in the portal, and every source a report
references. Studio admins can open this page.

A newly declared source arrives as **Needs credentials**, and a banner at the
top of the page counts what is outstanding:

> **2 data sources still need credentials** — 5 reports are waiting for them.

Press **Configure** on the row. The form has two halves:

- **From repository** — read-only: type, host, port, database (or path),
  which file declared it, and which reports use it. These come from the
  commit; to change them, change the repository and publish.
- The credential fields for that type. Postgres asks for
  **User** and **Password**. BigQuery asks for **Credentials JSON**.
  Databricks asks for **Access token**. OneDrive/SharePoint asks for
  **Client secret**. Google Sheets asks for **Credentials JSON** too — the
  service account key, pasted as-is, so no key file has to be placed on the
  worker; leave it blank to keep using a declared `credentials_path` or the
  worker's default credentials. On a source you have already configured,
  leaving a secret field blank keeps the stored value for that same owner.
  The first studio-owned binding requires its own credentials; blank fields
  never copy an organization's shared secret into the studio.

**Save source** stores the credentials encrypted. The editor tests the saved
connection and shows the result. If the check fails, correct the settings or
credentials and test again. When a check succeeds, the worker can queue
reports that were waiting on this source.

Choose **More → Test** on the source row to rerun the saved check. Use
**Remove credentials** in the editor to clear a repository source's saved
credentials. Reports that depend on the binding wait until it is configured
again.

## Use a new connection for every query

For remote SQL sources, **Use a new connection for every query** is available
in the source's settings or Configure form. It is off by default. Enable it
when a source has unreliable persistent sessions and your report's queries
can run independently.

Each uncached framework query opens a connection, fetches the complete result,
and closes that connection. The next query uses another connection, even if the
previous one succeeded. Recognized transient failures still get bounded retries
on fresh connections. Cache hits do not open a connection. The setting does not
change Vertica's existing TLS-disabled, autocommit-enabled defaults.

Connection setup adds overhead. Queries cannot share temporary tables, session
settings or transactions in this mode. Report code must use `query_df` or `query`;
direct cursor methods and connection attribute access are rejected. Local
SQLite/DuckDB and file sources are unaffected.

A repository may declare `new_connection_per_query: true` in its datasource
entry. An explicit portal setting overrides that value for its binding, including
turning it off. Standalone runs can override it with
`<CREDENTIAL_PREFIX>_NEW_CONNECTION_PER_QUERY=true` or `false`.

Saving affects subsequent report runs. **More → Test** checks whether the
source can be reached. Individual report queries still depend on their SQL
and the database permissions.

Under the table, one line states the rule that catches people out:

> Repo-declared fields (type, host, port, database, path) are read-only here.
> Change them in the repository and publish.

## Reaching a database through an SSH bastion

A database that is only reachable from a bastion host declares the tunnel next
to its connection details:

```yaml
sources:
  warehouse:
    type: postgres
    host: 10.0.1.5                        # the database as the bastion sees it
    port: 5432
    database: analytics
    ssh_host: bastion.example.com
    ssh_user: analytics
    ssh_host_key: "ssh-ed25519 AAAA..."   # from `ssh-keyscan bastion.example.com`
```

`ssh_host`, `ssh_port` (default 22), `ssh_user` and `ssh_host_key` are
connection details like `host` and `port`: not secret, declared in the
repository, read-only in the portal. The Configure form then asks for the
bastion's credential as well as the database's -- an **SSH private key**
(paste the key file's contents) or an **SSH password** -- and stores it
encrypted with the rest. Every build, connection test and live query of that
source opens the tunnel itself and closes it with the connection; nothing on
the worker has to be set up.

`ssh_host_key` is the bastion's public host key, as `ssh-keyscan <host>`
prints it. With it set, a bastion presenting any other key is refused before
the credential is sent. Without it, any bastion is accepted -- acceptable on a
private network, not across the internet.

A portal-only source has the same fields in its own form, under **SSH tunnel
(optional)**.

## The states a source can be in

| State | What it means | What to do |
|---|---|---|
| **Needs credentials** | Declared in the repository, but the portal has no credentials for it — or a required field is still blank. Reports that use it are held. | Press **Configure** and enter the credentials. |
| **Needs upload** | A file source declared with `upload: true` that has no file yet. Reports that use it are held. | Open **File details** on the row, then choose **Upload file**. |
| **Connected** | The portal can reach it. The detail says when it was last checked, or *file in repository* for a file committed to git. | Nothing. |
| **Failing** | The last connection check failed. The detail carries the error and how long it has been failing. Reports that use it are held. | Fix the credentials or the source itself, then choose **More → Test**. |
| **Not in repository** | A portal-only source: it exists here but your repository does not declare it. Not an error. | Nothing, unless you meant to declare it. |
| **Referenced but not declared** | A report's `data_sources` names something that neither the repository declares nor the portal has. Listed in its own section below the table. Reports that use it are held. | Declare it in `data-sources/config.yaml` and publish, or add a portal-only source with the same name. |

**Connected** and **Not in repository** are the only two states that let a
report build. Everything else holds it — see *What a held report shows* below.

A OneDrive/SharePoint source reads *not testable*: there is no connection
test for it yet, so run a report to verify it. A Google Sheets check opens the
spreadsheet and reads its first sheet with the stored credentials.

## File sources: committed, uploaded, or both

`path` says where the bytes live. `upload: true` says the portal is allowed to
replace them. They are independent, and all three combinations are useful:

- **Committed, no upload** — the file is in the repository. It reads as
  **Connected** (*file in repository*) as soon as it is published.
- **Uploaded** — the file is declared with `upload: true` but not committed.
  The source reads **Needs upload** until someone uploads it, then the portal
  owns the bytes. Nothing has to go through git to refresh it.
- **Both** — a file committed as a baseline that an analyst also refreshes by
  hand between pushes.

Open **File details** to see the current filename and use **Replace** or
**Remove**. Open **More** to download the current file. Source descriptions
are available under **Details** or **File details**. Replacing accepts a different file type
(for example, CSV instead of Excel), updates the stored path's extension and
deletes the previous file. **Remove** deletes the bytes and clears the
path, keeping the source and its empty upload slot. Both actions take effect
on the next build and require no Git commit. A declared source returns to
**Needs upload**, and reports requiring it wait for a new upload. Code reading
an absent source must handle the missing file or source error.

A progress bar tracks large uploads. Uploads are bounded by a per-file cap and
your organization's storage quota.

!!! warning
    Do not point an uploadable file at a path under `reports/`. Git sync
    rewrites that directory on every publish, so an upload there survives only
    until the next change to that report. Keep uploaded files somewhere else —
    `data-sources/files/…` is never touched by git. The form warns you if you
    try.

## Sharing credentials across studios

The same source name can be configured once for the whole organization.

On the Configure form, an org admin sees a checkbox:

> Store at organization level so every studio declaring `<name>` can use it

Ticking it saves the credentials under **Organization settings → Data
sources** instead of on this studio. Every studio in the organization that
declares a source with that name then connects with them, and the studio's row
is marked **organization**. Org admins can also add shared credentials there
directly; the *Used by* column tells them how many studios declare each name.

**A studio-level source shadows an organization-level one of the same name.**
That is the escape valve: one team can point at its own replica without
renaming anything in any report. Configure the source at studio level and it
takes precedence from the next build, with the shared credentials left intact
for everyone else.

Shared *files* work the same way — upload once at organization level and every
studio's reports read the same file by name.

### Organization and studio administration

Organization admins manage shared organization resources and every studio in
their organization, including new studios. Studio admins manage the sources
and credentials owned by their assigned studios. Studio administration does
not grant organization settings access or permission to change shared secrets.

Continue using the shared binding when no independent studio credentials are
needed. Creating a local override requires locally supplied credentials;
subsequent blank secret fields retain only that local binding's stored values.
An organization admin can explicitly save shared credentials from a studio's
repository-declared Configure form, including its first shared binding. Other
shared-source creation happens in Organization settings. A request to change
shared credentials never silently saves a studio-owned copy instead.

The Members screen distinguishes editable direct assignments from effective
roles inherited through organization administration or permission groups.
Removing a direct assignment does not remove another source of access.
Developer upload, saved-connection testing and authorized downloads retain
their existing permissions; credential editing and draft tests require admins.

AI reads need separate source approval. Creating a local override disables the
shared source's AI grant in that studio. Removing that override restores the
shared connection for normal source resolution, but AI access must be enabled
again explicitly. Neither the old grant nor an old pending access request
transfers permission to the local source.

### Reviewing existing local overrides

Older local bindings may contain independent copies of shared credentials.
Their per-field origin was not recorded: a matching name does not prove that
a secret was copied. Rotating an organization credential does not revoke an
independent local binding. Existing local secrets are not automatically
deleted or rewritten.

Operators can list overlaps and bounded audit pointers without loading
credentials or changing access:

```bash
python manage.py source_ownership_inventory --org acme --limit 25
```

The JSON response includes `next_after` when another page is available. Pass
that value with `--after` to continue. Review credential replacements, removal
of local bindings and previously shadowed enabled AI grants with their owners
before making changes. The inventory never applies a cleanup.

When deploying these stricter ownership rules, drain incompatible old web and
worker processes before reopening source mutations. Complete the approved
review of historical shadowed grants; a mixed-version rollout does not provide
the new write-side guarantees.

## Portal-only sources

Studio admins can add sources in **Studio settings → Data sources**.
Organization admins can add shared sources in **Organization settings →
Data sources**. Select **Add data source** or **Explore all** to open the
searchable provider catalogue. **Recommended** shows suggested providers.

Select a provider to open the create form with its source type
already selected. Enter the source name and the fields for that type.

The source is stored in the portal and appears as **Not in repository** with
the detail *portal-only*. Reports reference it by name, just like a
repository-declared source.

## What a held report shows

A report whose sources are not ready is **not started**. Nothing runs, nothing
fails halfway, and no partial output is published. Instead:

- On the dashboard, its card carries an amber **Needs setup** dot.
- Opening a report that has never built shows a page headed **`<slug>` is
  waiting for a data source**, naming the source and saying whether your
  repository declares it or the report references something undeclared.
- The **Operations** page counts held reports under *Waiting for data source*.

The moment a source's check passes — you configure it, upload its file, or
choose **More → Test** and it succeeds — every report that was waiting on it is queued
automatically. There is nothing to re-run by hand.

A report that has already built keeps serving its last build even if its source
starts failing; the dashboard marks it **Source failing** so you know the page
is older than it looks.

## What a viewer sees

The held-report page is written for whoever is looking at it:

- A **studio admin** sees the source's name and a **Configure `<name>`** button
  straight to the form.
- A **developer** sees the source's name and a link to **Operations**.
- A **viewer** is told *Ask a studio admin to configure it* and nothing more.
  Connection errors can carry a host name or a user name, so they are never
  shown to someone who cannot act on them.

Uploading a file and testing a connection need the developer role; the Data
sources page itself, and configuring credentials, need studio admin.

## Next

- [Publishing from git](/docs/latest/portal/publishing-from-git/) — how a
  declaration reaches the portal
- [Organizations & studios](/docs/latest/portal/organizations-and-studios/) —
  where shared credentials live
- [Build failures](/docs/latest/troubleshooting/build-failures/)

## Scalar values and text files

Create a source in **Studio settings → Data sources**, choose **Secret**, name
it `litellm_key`, enter its value and save. There is no file upload. The portal
stores scalar values encrypted, using the same storage as database credentials.
Values may contain up to 16 KiB of UTF-8 text.
Plain **String** values stay visible; **Secret** values and strings marked secret
are write-only after saving. Blank secret input preserves the saved value; use
**Clear value** to remove it. Replacements take effect on the next build without
a repository commit.

A report must list the source:

```yaml
data_sources:
  - litellm_key
```

```python
try:
    key = ctx.read_text("litellm_key")  # original text, only available in this build
except ValueError:
    key = None  # optional input; the report can still publish
```

Missing, empty and undeclared sources raise a catchable error when read. They
do not block build admission. Secret values are redacted from framework logs,
native and child-process build output, validator output and report artifacts,
including paginated Metrics workspaces; do not deliberately transform secrets
into report content. Values are never stored in project config or uploads.
For short or common values, redaction targets report content: coincidental
characters in generated HTML, JavaScript or navigation identifiers remain intact
so the report can still run.

For local runs, declare a credential prefix in `data-sources/config.yaml`:

```yaml
sources:
  litellm_key:
    type: secret
    credentials:
      local: LITELLM_KEY
```

Set `LITELLM_KEY_VALUE` in the project's untracked `.env`. Production resolves
the portal binding instead. No file is needed in `data-sources/uploads/`.

The same editor supports **Text** (multiline), **Number**, **Boolean** (JSON
`true` or `false`) and **JSON** (an object). Use `ctx.read_text(name)` for string,
secret and text; use `ctx.read_value(name)` for a parsed number, boolean or dict.
An organization admin can reference the organization's existing assistant key
instead of entering a second copy. Rotation is picked up at build time.

For an uploaded text document, declare `type: file`, `mode: text`, and
`upload: true`. The portal accepts `.txt`, `.json`, `.yaml` and `.yml`; read it
with `ctx.read_text(name)`. Default table mode and `ctx.read_source(name)` remain
for Excel, CSV and Parquet dataframes.

The same reference is available through `python3 -m trellum guide data-sources`.
