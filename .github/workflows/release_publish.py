"""Hand the stable release wheel to its protected PyPI publisher."""

import argparse
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPOSITORY = "trellumhq/trellum"
API = f"https://api.github.com/repos/{REPOSITORY}"
PUBLISHER = ".github/workflows/framework.yml"
RELEASE = ".github/workflows/release.yml"
STABLE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def github(path, payload=None):
    request = Request(
        f"{API}/{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2026-03-10",
        },
    )
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def artifact_name(tag, sha):
    return f"trellum-wheel-{tag}-{sha}"


def require_stable_tag(tag):
    if not STABLE_TAG.fullmatch(tag):
        raise ValueError("Select a stable vX.Y.Z tag")


def resolve_source(run_id, tag, sha):
    require_stable_tag(tag)
    if os.environ["GITHUB_REF"] != f"refs/tags/{tag}":
        raise ValueError("PyPI publication requires the stable tag ref")
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("Supply the original release workflow run ID")

    run = github(f"actions/runs/{run_id}")
    tag_push = run["event"] == "push" and run["head_branch"] == tag and run["head_sha"] == sha
    main_dispatch = run["event"] == "workflow_dispatch" and run["head_branch"] == "main"
    if (
        run["path"] != RELEASE
        or run["head_repository"]["full_name"] != REPOSITORY
        or not (tag_push or main_dispatch)
    ):
        raise ValueError("The source run must be the release workflow for this tag or a recovery from main")
    if main_dispatch:
        # The Actions API reports a short head_branch for tags as well as
        # branches. A distinct tag named main cannot supply release artifacts.
        main_sha = github("git/ref/heads/main")["object"]["sha"]
        history = github(f"compare/{run['head_sha']}...{main_sha}?per_page=1")
        if history["merge_base_commit"]["sha"] != run["head_sha"]:
            raise ValueError("The source recovery run is outside main's history")

    # The release workflow seals this artifact after both images have passed
    # their publication checks. The SHA in its name also binds main recovery
    # runs to the checked-out tag, independently of the workflow's own ref.
    name = artifact_name(tag, sha)
    result = github(f"actions/runs/{run_id}/artifacts?{urlencode({'name': name})}")
    artifacts = result["artifacts"]
    if len(artifacts) != 1 or artifacts[0]["name"] != name or artifacts[0]["expired"]:
        raise ValueError(f"The source run has no usable release artifact for {tag} at {sha}")
    return artifacts[0]["id"]


def pypi_matches(tag, digest):
    version = tag[1:]
    wheel = f"trellum-{version}-py3-none-any.whl"
    try:
        with urlopen(f"https://pypi.org/pypi/trellum/{version}/json", timeout=20) as response:
            release = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return False
        raise

    matching_file = any(
        item["filename"] == wheel and item["digests"]["sha256"] == digest and not item["yanked"]
        for item in release["urls"]
    )
    if release["info"]["version"] != version or not matching_file:
        raise ValueError(f"PyPI already has {tag} without the matching active release wheel")
    return True


def verify_pypi(tag, digest):
    for _ in range(12):
        if pypi_matches(tag, digest):
            print(f"Verified {tag} on PyPI (SHA-256 {digest})")
            return
        time.sleep(10)
    raise ValueError(f"PyPI has not exposed {tag}; check the upload status before retrying")


def find_publisher(tag, sha, release_run_id):
    query = urlencode({"event": "workflow_dispatch", "head_sha": sha, "branch": tag, "per_page": 100})
    runs = github(f"actions/workflows/framework.yml/runs?{query}")["workflow_runs"]
    title = f"Publish to PyPI from release {release_run_id}"
    matches = [run["id"] for run in runs if run["display_title"] == title]
    if len(matches) > 1:
        raise ValueError("Multiple PyPI runs match this release; inspect them before retrying")
    return next(iter(matches), None)


def watch_publisher(tag, sha, run_id):
    url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    output = f"PyPI publication run: {url}"
    print(output, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(output, file=summary)

    for _ in range(240):
        run = github(f"actions/runs/{run_id}")
        if (
            run["path"] != PUBLISHER
            or run["event"] != "workflow_dispatch"
            or run["head_branch"] != tag
            or run["head_sha"] != sha
        ):
            raise ValueError(f"PyPI run does not match the release tag and commit: {url}")
        if run["status"] == "completed":
            if run["conclusion"] == "success":
                return
            raise ValueError(f"PyPI run finished with {run['conclusion']}: {url}")
        time.sleep(15)
    raise ValueError(f"PyPI run is still pending. Follow its status before retrying: {url}")


def dispatch_and_verify(tag, sha, digest, release_run_id):
    require_stable_tag(tag)
    if pypi_matches(tag, digest):
        print(f"Verified existing {tag} on PyPI (SHA-256 {digest})")
        return

    run_id = find_publisher(tag, sha, release_run_id)
    if run_id is None:
        # The 2026-03-10 API returns the dispatched run's ID in the response.
        try:
            result = github(
                "actions/workflows/framework.yml/dispatches",
                {"ref": tag, "inputs": {"publish": "true", "release_run_id": release_run_id}},
            )
            run_id = result["workflow_run_id"]
        except (URLError, TimeoutError, ValueError, KeyError) as error:
            raise ValueError(
                f"PyPI dispatch could not be confirmed ({error}). Check Framework runs before retrying."
            ) from error
    watch_publisher(tag, sha, run_id)
    verify_pypi(tag, digest)


def wheel_digest(tag, directory):
    require_stable_tag(tag)
    wheel = directory / f"trellum-{tag[1:]}-py3-none-any.whl"
    if list(directory.iterdir()) != [wheel] or not wheel.is_file():
        raise ValueError(f"Expected only {wheel} in the release artifact")
    with wheel.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for key, value in values.items():
            print(f"{key}={value}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    source = commands.add_parser("source")
    source.add_argument("run_id")
    source.add_argument("tag")
    source.add_argument("sha")
    preflight = commands.add_parser("preflight")
    preflight.add_argument("tag")
    preflight.add_argument("directory", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("tag")
    verify.add_argument("digest")
    dispatch = commands.add_parser("dispatch")
    dispatch.add_argument("tag")
    dispatch.add_argument("sha")
    dispatch.add_argument("digest")
    dispatch.add_argument("run_id")
    args = parser.parse_args()

    if args.command == "source":
        output(artifact_id=resolve_source(args.run_id, args.tag, args.sha))
    elif args.command == "preflight":
        digest = wheel_digest(args.tag, args.directory)
        output(digest=digest, matches=str(pypi_matches(args.tag, digest)).lower())
    elif args.command == "verify":
        require_stable_tag(args.tag)
        verify_pypi(args.tag, args.digest)
    else:
        dispatch_and_verify(args.tag, args.sha, args.digest, args.run_id)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
