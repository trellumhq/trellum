# Connecting your data sources

In studio settings, open **Data sources → Add data source** to browse
**26 built-in connection and file types** plus six types of values, including
secrets. Choose a provider to see the settings it needs. Organization admins
can also configure supported shared sources in organization settings.

[![Add data source catalogue with cards for databases, cloud services and files](../../../website/static/media/connector-catalogue.png)](../../../website/static/media/connector-catalogue.png)

The catalogue includes:

- **Databases and warehouses** such as PostgreSQL, MySQL, SQL Server,
  Snowflake, Redshift, BigQuery, and Databricks.
- **Files and spreadsheets** such as SQLite, DuckDB, CSV, Excel, Google Sheets,
  and OneDrive/SharePoint.
- **App and service data** from Firebase Analytics and eight Beta providers:
  Google Play, Google Ads, AppsFlyer, Adjust, Stripe, Vercel, RevenueCat, and
  Amazon S3. Each reads a specific report or dataset described below.

For other systems, choose [Custom connector](#connect-a-source-with-the-custom-connector)
to set up an HTTPS API or use your own Python reader. For documents, a reader
or extraction step can turn the relevant content into a pandas DataFrame.

## Use a source in a report

For example, add **Firebase Analytics** and name the source `app_analytics`.
List it under `data_sources` in the report's `report.yaml`:

```yaml
data_sources: [app_analytics]
```

In your Python generator, read the source directly and use the returned rows
to build a chart:

```python
daily = ctx.read_source("app_analytics", start="2025-03-01", end="2025-03-14")
```

Your generator can then work with the `date` and `active_users` columns in
pandas. The report can run without a separate data aggregation service or
MCP server.

[![Saved studio sources with connection status and a Used by column](../../../website/static/media/tour/portal-datasources.png)](../../../website/static/media/tour/portal-datasources.png)

The screenshots use synthetic data. In the studio's **Data sources** table,
**Used by** shows how many reports reference each source.

For local builds, declare named sources and any non-secret settings in
`data-sources/config.yaml`, and set the credentials in your environment or
untracked project `.env`. When you publish the repository, the portal mirrors
its declarations and uses its own encrypted credentials. You can also create a
portal-only source and reference it by name in a portal build.

## Which sources a report or Chat can use

A studio source takes precedence over an organization source with the same
name. Use a studio source when a connection belongs to one studio. An
organization source is shared with the organization's studios. Removing a
studio binding can make the shared connection effective again.

Manual and scheduled report builds use the studio's effective sources.
For new reports, list each source under `data_sources`. This declares which
sources a report uses and lets the portal show missing connections.
Existing report readers can still use some database, file, and API sources
implicitly. A report's declaration is therefore not a general isolation
boundary for Python code. Give each integration only the upstream read
permissions it needs and allow trusted authors to publish report code.

Repository declarations supply connection settings for report builds.
When changing the connector type or destination of an existing source, review
the effective connection and its saved credentials before publishing.
Use a new source name and credential when the new destination needs a
different account. For standalone work, local declarations, environment
credentials and file permissions determine access.

Chat requires a current studio source grant, plus an organization source
policy for shared connections. A repository declaration used by Chat must
match the saved connection's type. A source access change can prevent a
queued or running Chat read from delivering its result, including after the
result was cached. A report build runs on behalf of the studio and uses its
current source configuration when it starts. A running build may already
have opened a connection or read data. Use the provider's controls when you
need to cut off an active connection, and review previously published outputs
separately.

For supported database drivers, choose the TLS mode that matches the
connection. An explicit `tls_mode` takes precedence over the older
`tlsmode` and `sslmode` declaration keys. A private endpoint must be
reachable from the process that uses it. For example, a database on a VPN may
be reachable from the report runner but unavailable to the web process or a
different worker. Chat SQL reads require a direct connection.

Portal build logs filter registered credential values and common escaped forms.
Connection secrets shorter than four characters can match ordinary log text
and are excluded from this filter. Use distinct passwords and tokens, and
keep credentials out of report text, exported data, custom logs and Git. A custom generator controls what goes into
its report output.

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

If a declared source needs credentials, select **Configure** on its row.
The page also shows a banner when sources need setup and reports are waiting
for them. The editor shows the **Effective declaration**, including the
repository file, its read-only connection settings, and the reports that
use the source. To change repository settings, edit the declaration and
publish it.

Enter the credentials requested by the connector. For example, PostgreSQL
uses **User** and **Password**, and Firebase Analytics uses **Service account
JSON**. When editing an existing binding, blank secret fields normally keep
the values saved for that owner. The first studio-owned binding requires its
own credentials. An organization admin manages shared credentials separately.

Select **Save source** to store the credentials encrypted. You can use
**Test draft** to check changes before saving. To check the saved binding,
choose **Test saved configuration** in the editor or **More → Test** on the
source row when available. The saved check records the result from the web
process.

To change an existing repository binding, choose **More → Edit credentials**
or **More → Edit value** for a scalar. For a portal-only source, choose
**More → Edit**. **Remove credentials** is available for a studio-owned
credential binding in the repository source's editor. Removing that binding
can make an existing shared connection effective. If no eligible connection
remains, dependent reports wait for setup.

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

## Read the source status

| Status or section | What it means |
|---|---|
| **Needs credentials** | The source needs a required connection setting, a credential, or approval of changed provider settings. Check the detail and open **Configure** or the source editor. |
| **Needs upload** | A required file is unavailable. Open **File details** and choose **Upload file** when uploads are enabled. |
| **Configured / not tested** | The portal has no saved check outcome. The detail may say *not tested yet*, *not testable*, *file in repository*, or *declared in repository*. |
| **Last confirmed at** followed by a date and time | The latest saved check succeeded. The detail shows how long ago it ran. |
| **Failed at** followed by a date and time | The latest saved check failed. The detail shows the error. Correct the settings, then choose **More → Test**. |
| **Not in repository** | A portal-only source may show this status before a saved check. The detail says *portal-only* or lists missing fields. After a check the row can show its outcome instead. |
| **Saved**, **Empty**, or **Referenced** | A scalar value is stored, has no value, or resolves an organization secret during the build. Scalars are read during a build. |
| **Referenced but not declared** | A report names a source that is missing from both the repository and the portal. Declare it in `data-sources/config.yaml` and publish, or create a portal-only source with the same name. |

Build eligibility depends on the effective source settings and the saved check
state. A report waits when a source requires credentials or an upload, has a
saved connection failure, or is missing entirely. Sources can be usable before
a test. An empty scalar does not hold a build at preflight. If the generator
reads it, the generator must handle the missing value when the input is optional.

OneDrive/SharePoint has no connection test. Run a report to verify its access.
A Google Sheets check opens the spreadsheet and reads its first sheet with
the configured credentials.

## File sources: committed, uploaded, or both

`path` says where the bytes live. `upload: true` says the portal is allowed to
replace them. They are independent, and all three combinations are useful:

- **Committed, no upload** — the file is in the repository. It reads as
  **Configured / not tested**, with *file in repository* in the detail, when
  the published declaration supplies the file and there is no saved check.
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
searchable provider catalogue. **Recommended built-ins** shows suggested
providers.

Select a provider to open the create form with its source type
already selected. Enter the source name and the fields for that type.

The source is stored in the portal. Reports reference it by name, just like a
repository-declared source. Its status can change when a saved check records
success or failure.

## What a held report shows

When a source blocks a build, the portal holds the report before its generator
runs. Opening a report that has never built shows **`<slug>` is waiting for a
data source**. A report with a previous build can still serve that result.

Resolve the source issues before expecting a new result. A successful saved
check or file upload can trigger the worker to queue waiting reports. Reports
with other blocked sources continue waiting.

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
