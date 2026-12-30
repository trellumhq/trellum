# Hosted repository sign-in

Open **Studio settings → Repository** as a studio administrator. Choose **Yes**, select a provider,
authorize the portal and inspect an existing repository. Enter the repository's
reports directory when you inspect it. For example, enter `sales/reports` when
the Trellum project lives in `sales/` inside a larger repository. You can also
enter the exact repository path if it is outside the provider's discovery list.

Select **Connect repository** to schedule the first sync. Existing Trellum files
and legacy report folders can be used as they are. If the provider allows
initialization, you can separately review a diff that adds `trellum.yaml` next
to the reports directory. Confirming the proposal creates a new branch and
opens a pull or merge request. Complete the provider's normal review and merge
to apply it. The studio's publish settings still control what becomes available
to its viewers.

Choose **No** to create a private repository. A provider with creation enabled
opens the private repository form after sign-in. Enter a name and confirm creation. GitHub and GitLab create it in your personal namespace with an
initial README. Check that the GitHub App has access to a newly created
repository in GitHub before inspecting it. Bitbucket creates the repository
in the workspace you enter, and you add its first commit in Bitbucket before
selecting it in Trellum.

## Configure provider sign-in

Set `TRELLUM_REPO_PROVIDER_ORIGIN` to the external HTTPS origin of the portal.
Register `https://your-portal.example/repository-provider/callback` as the
callback URL for each provider. Omit callback query strings from reverse-proxy
access logs because providers return a one-time authorization code there.

Configure `TRELLUM_REPO_<PROVIDER>_CLIENT_ID` and
`TRELLUM_REPO_<PROVIDER>_CLIENT_SECRET` on both web and runner processes,
substituting `GITHUB`, `GITLAB` or `BITBUCKET`. Each provider can be enabled
independently. The manual HTTPS connection is available without a provider
application, including for self-hosted Git services.

- **GitHub.** Register a GitHub App. Also set `TRELLUM_REPO_GITHUB_APP_ID`,
  `TRELLUM_REPO_GITHUB_APP_SLUG`, and `TRELLUM_REPO_GITHUB_PRIVATE_KEY`.
  Grant Contents read access and install the app only on the repositories you
  want the studio to use. For initialization, enable
  `TRELLUM_REPO_GITHUB_WRITE` and grant Contents and Pull requests write
  permissions. Repository creation additionally requires the GitHub
  Repository creation write permission (or Administration write if required
  by your app registration). To let the assistant propose report changes on
  GitHub, also grant that action when connecting the repository. Trellum uses
  repository-scoped installation tokens for background sync and authorized
  publishing.
- **GitLab.com.** Register a confidential OAuth application with `read_api` and
  `read_repository`. Enable `TRELLUM_REPO_GITLAB_WRITE` and permit the `api`
  scope if your instance should offer repository creation and initialization.
  The broader scope grants access to the signed-in GitLab user's projects.
- **Bitbucket Cloud.** Configure an OAuth consumer with Account read and
  Repositories read. Enable `TRELLUM_REPO_BITBUCKET_WRITE` and configure the
  consumer's Repositories and Pull requests write scopes for initialization.
  Creation requires Repositories admin. OAuth consumers grant the scopes
  configured in Bitbucket to the signed-in user's accessible repositories.
  Supply only the grants you intend to use.

GitLab and Bitbucket hosted connections support sync and setup proposals.
Report publication from an assistant session requires a supported GitHub
connection. To revoke access, disconnect the repository in Trellum and revoke
the authorization or installation in the provider as appropriate.
