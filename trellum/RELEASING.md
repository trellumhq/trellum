# Releasing Trellum

Trellum ships from one monorepo under one version. The control plane and the
standalone reporting framework are released from the same commit, while the
framework can also be installed independently from its wheel.

## Release contract

- `trellum_portal/__init__.py` and `trellum/__init__.py` carry the same
  `__version__`.
- The release tag is `vX.Y.Z`, matching both versions exactly.
- One stable tag starts `.github/workflows/release.yml`, which builds the
  standalone wheel and proves, publishes and signs the portal and runner
  images. The release then publishes that exact wheel to GitHub and PyPI.
- The PyPI upload uses the existing Trusted Publisher in `framework.yml` and
  requires approval in the `pypi` environment. The release confirms the wheel's
  SHA-256 on PyPI before it dispatches Pages.
- Published tags and releases are immutable. Fix a bad release with a new
  patch version; never move or delete a published tag.

Semantic versioning has one project rule: any change under `trellum/` that
changes report-build behavior is at least a MINOR release. Documentation and
packaging-metadata-only fixes may use a PATCH release. A breaking component,
`ctx`, `report.yaml`, validator, configuration, or migration contract is a
MAJOR release and must include concrete upgrade steps in `CHANGELOG.md`.

## Writing release notes

Treat `[Unreleased]` in `CHANGELOG.md` as a development scratchpad, not finished
release copy. Because `.github/workflows/release.yml` publishes the `## [X.Y.Z]`
section directly as the GitHub Release body, rewrite and consolidate that
section before tagging so readers see clear outcomes instead of per-PR history:

- **Highlights first (ceiling of 5–7 bullets; 0 is fine).** Include a bullet
  only when it lets users do something new, removes a real limitation they hit
  in normal use, or cuts meaningful steps or wait time. Stop when qualifying
  changes run out rather than padding.
- **Short, plain-language bullets.** Format each highlight as
  `**Short feature name.** One sentence (at most 25 words)` describing the final
  shipped behavior at the end of the range. Use UI and product names people see
  in Trellum — never CSS selectors, file paths, internal function or tool names,
  PR numbers, or hype.
- **Call out setup or opt-in requirements honestly.** If a capability only
  appears after operator configuration (environment variables, HTTPS, external
  app registration) or explicit opt-in, say so plainly (for example,
  `*(optional, requires operator setup)*`) and describe only verified behavior.
- **Fold routine fixes and maintenance.** Give a bug fix its own highlight only
  when it prevented lost work or unblocked a core workflow. Group smaller fixes,
  polish, documentation, tests, CI, and dependency updates into a concise
  summary line (for example, `Plus N bug fixes and maintenance updates.`) or
  place the full technical list inside a folded
  `<details><summary>Full changelog</summary>...</details>` block below the
  highlights.
- **Upgrade notes when action is required.** Add an **Upgrade notes** section
  only when operators or report authors must take a step (migrations, version
  pins, config changes, or breaking contracts).
- **Review before tagging.** Present the exact final release notes to the
  maintainer and get explicit approval before creating or pushing the `vX.Y.Z`
  tag.

## Prepare the release

1. Merge every intended change to `main`. The pull requests must have their
   applicable `portal.yml` and `framework.yml` checks green.
2. Consolidate `[Unreleased]` into one dated `[X.Y.Z]` section in `CHANGELOG.md`
   following **Writing release notes** above, and keep `[Unreleased]` above it
   for future work. Include every manual upgrade step under **Upgrade notes**,
   and confirm the final release notes with the maintainer before tagging.
3. Set the same version in both package files.
4. Update the exact `TRELLUM_VERSION` pins in the current installation and
   image-verification guides to the new tag. Keep each Cosign certificate
   identity on the same tag as its image, then run
   `python3 scripts/check_install_version_pins.py`.
5. Run the full framework workflow on the exact `main` revision. This dispatch
   runs the test/demo, data-source integration, and standalone-wheel jobs even
   when the release preparation itself changed only documentation:

   ```bash
   gh workflow run framework.yml --ref main -f publish=false
   gh run list --workflow framework.yml --branch main --event workflow_dispatch --limit 1
   gh run watch <run-id> --exit-status
   ```

6. Confirm the latest `portal.yml` run on `main` passed. That workflow runs on
   every non-documentation push to `main` and covers version agreement, Django,
   sandbox, migration-safety, and both end-to-end topologies:

   ```bash
   gh run list --workflow portal.yml --branch main --limit 1
   gh run watch <run-id> --exit-status
   ```

7. Run the on-demand lanes when their protected surface changed. Browser
   benchmarks cover rendering performance; the Vertica lane requires its
   registry credentials and covers Vertica/data-driver changes:

   ```bash
   gh workflow run benchmarks.yml --ref main
   gh workflow run vertica.yml --ref main
   gh run list --workflow benchmarks.yml --branch main --limit 1
   gh run list --workflow vertica.yml --branch main --limit 1
   ```

   Watch each applicable run with `gh run watch <run-id> --exit-status`. Record
   why a conditional lane was not applicable rather than treating it as an
   automatic release gate.

## Tag and publish the release

Start from a clean, current `main`, then verify the versions and preview the
release notes with the same extraction used by `release.yml`:

```bash
git switch main
git pull --ff-only origin main
test -z "$(git status --porcelain)"

# Use the new, unreleased version prepared above.
VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' trellum_portal/__init__.py)
PORTAL=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' trellum_portal/__init__.py)
FRAMEWORK=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' trellum/__init__.py)
test "$PORTAL" = "$VERSION"
test "$FRAMEWORK" = "$VERSION"

awk -v v="$VERSION" \
  '/^## \[/ { on = index($0, "## [" v "]") == 1; next } on' \
  CHANGELOG.md > /tmp/trellum-release-notes.md
test -s /tmp/trellum-release-notes.md
cat /tmp/trellum-release-notes.md
```

Create and push one annotated tag:

```bash
git tag -a "v$VERSION" -m "Trellum v$VERSION"
git push origin "v$VERSION"
```

The tag starts `.github/workflows/release.yml`. It checks both versions,
smoke-tests the exact release wheel, builds and scans the portal and runner
images, and publishes them to `ghcr.io/trellumhq/trellum` and
`ghcr.io/trellumhq/trellum-runner`. It signs both digests with keyless Cosign,
attaches SBOM attestations, verifies the signatures and saves the SBOMs and
wheel as workflow artifacts.

The release automatically starts `framework.yml` at the tag with the original
release run ID. Approve its `pypi` environment request using the link in the
release run summary. The protected publisher uploads the saved wheel. As soon
as the release verifies the PyPI digest, it publishes the changelog section
and the same wheel to GitHub Releases. Pages is dispatched on `main` after
both publications succeed.

Keep the PyPI Trusted Publisher configured for `trellumhq/trellum`, workflow
`framework.yml`, and environment `pypi`. Keep required reviewers and the stable
tag restrictions on that environment. No PyPI API token is required.

Watch the release to completion:

```bash
gh run list --workflow release.yml --branch "v$VERSION" --limit 1
gh run watch <release-run-id> --exit-status
gh release view "v$VERSION"
```

## Recover a partial release

If the workflow fails before publishing either image, keep the tag fixed,
repair the workflow on `main`, and dispatch it against the existing tag:

```bash
gh workflow run release.yml --ref main -f tag="v$VERSION"
```

The workflow refuses to replace an existing portal or runner image tag. If an
image was only partially published or the tagged product itself is wrong,
release a new version. After the image job succeeds, use its original wheel
artifact to recover either publication job. Rerun failed jobs on that release
run to finish an interrupted GitHub publication or to verify a completed PyPI
upload. The GitHub job checks an existing wheel byte for byte before accepting
it. It resumes a draft only if the original release run created it.

The parent release waits about an hour for PyPI. The publisher can continue
waiting for approval after that limit. Use the exact publisher run link in the
release summary to check its state. If the dispatch response was lost, look for
**Publish to PyPI from release &lt;release-run-id&gt;** in the Framework workflow
at the same tag. Let a pending run finish and rerun a failed publisher only
after confirming its outcome. An already published wheel with the exact digest
satisfies a retry. If several runs match, inspect them before retrying.

If no publisher run was created, recover by dispatching it against the same tag
and setting `RELEASE_RUN_ID` to the original `release.yml` run ID:

```bash
gh workflow run framework.yml --ref "v$VERSION" -f publish=true -f release_run_id="$RELEASE_RUN_ID"
```

Approve the `pypi` job and watch it finish, then rerun the failed release jobs
so the parent workflow verifies both publications and dispatches Pages. If the
original wheel is unavailable or either destination holds different wheel
bytes, prepare a new version. Keep published artifacts and tags fixed.

The wheel's full PyPI description comes from `trellum/README.md`; its short
summary comes from the `description` field in `trellum/pyproject.toml`. Before
the first upload of a version, inspect the built wheel's `METADATA` to confirm
both fields and its rendered README are correct. PyPI retains the metadata from
the first upload for that version, so a correction requires a new patch release;
GitHub changes cannot refresh metadata already published to PyPI.

Deleted PyPI filenames also remain reserved permanently. If an upload is
rejected because that filename was previously used, prepare a new patch
release; do not retry the same version or delete existing release artifacts.

## Documentation and demo Pages

The public website and documentation ship from this repository as one Pages
site: website source lives under `website/`, canonical customer documentation
under `docs/`, and the synthetic demo gallery under `/demo/`. The combined
site is published at `https://trellum.dev/`, with the gallery at
`https://trellum.dev/demo/`. `pages.yml` owns the deployment. The release workflow dispatches it after
GitHub and PyPI publication have both succeeded.

`scripts/sync-docs.sh` reads `docs/customer/` from stable release tags and copies
the newest version to `/docs/latest/`. It does not publish uncommitted or
unreleased documentation changes when stable tags exist. A documentation-only
correction can ship in a patch release; existing tags remain unchanged. Website
templates and blog content, in contrast, deploy from `main` on a Pages run.

After publishing a release, `.github/workflows/release.yml` dispatches
`.github/workflows/pages.yml` on `main` with deployment enabled. The Pages
workflow selects the latest published stable release, builds every demo report
from that tag, and publishes the combined trusted-repository site. Stable tag
pushes do not deploy Pages. Check the dispatched workflow independently:

```bash
gh run list --workflow pages.yml --branch main --event workflow_dispatch --limit 1
gh run watch <run-id> --exit-status
```

Scheduled Pages runs rebuild the latest published stable release. Manual runs
are previews unless deployment is explicitly requested on `main` and a
published stable release exists. If the automatic dispatch fails after the
release has been published to GitHub and PyPI, recover with:

```bash
gh workflow run pages.yml --ref main -f deploy=true
```

Verify both the documentation and `/demo/` paths after the deployment
completes.

## Hotfixes

Branch from the published tag, make the smallest fix, update both versions and
the changelog to the next patch, and open a pull request to `main`. After the
same checks pass and the change is merged, tag the resulting `main` commit by
following the normal process above. Do not release from a side branch or
maintain a moving `release` branch.
