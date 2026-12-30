"""Verify release provenance and publication recovery without external writes."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import release_publish as release

TAG = "v1.2.3"
SHA = "a" * 40
DIGEST = "b" * 64
RUN_ID = "101"
WHEEL = "trellum-1.2.3-py3-none-any.whl"
SOURCE = {
    "path": release.RELEASE,
    "event": "push",
    "head_branch": TAG,
    "head_sha": SHA,
    "head_repository": {"full_name": release.REPOSITORY},
}
ARTIFACT = {"artifacts": [{"id": 303, "name": f"trellum-wheel-{TAG}-{SHA}", "expired": False}]}
PUBLISHER = {**SOURCE, "path": release.PUBLISHER, "event": "workflow_dispatch"}


class WorkflowGateTests(unittest.TestCase):
    def test_github_and_pages_wait_for_verified_pypi(self):
        workflow = Path(__file__).with_name("release.yml").read_text()
        pypi_job, rest = workflow.split("\n  pypi-release:\n", 1)[1].split("\n  github-release:\n", 1)
        github_job, pages_job = rest.split("\n  pages:\n", 1)
        self.assertIn("needs: release", pypi_job)
        self.assertIn("needs: [release, pypi-release]", github_job)
        self.assertIn("needs: [github-release, pypi-release]", pages_job)

    def test_only_publication_dispatch_can_reach_protected_publisher(self):
        workflow = Path(__file__).with_name("framework.yml").read_text()
        source_job, publish_job = workflow.split("\n  publication-source:\n", 1)[1].split("\n  publish:\n", 1)
        self.assertIn("if: github.event_name == 'workflow_dispatch' && inputs.publish", source_job)
        self.assertIn("needs: publication-source", publish_job)
        self.assertIn("environment: pypi", publish_job)
        self.assertIn("id-token: write", publish_job)


class GitHubReleaseTests(unittest.TestCase):
    def run_release(self, *, draft=None, attached=None, related=True):
        workflow = Path(__file__).with_name("release.yml").read_text()
        step = workflow.split("      - name: Publish the Release with its standalone wheel\n", 1)[1]
        step = step.split("\n  pages:\n", 1)[0].split("        run: |\n", 1)[1]
        script = textwrap.dedent(step)
        contents = b"release wheel bytes"
        digest = hashlib.sha256(contents).hexdigest()
        marker = f"<!-- Release run {RUN_ID} commit {SHA} wheel {digest} -->"
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "dist").mkdir()
            (directory / "dist" / WHEEL).write_bytes(contents)
            (directory / "CHANGELOG.md").write_text("## [1.2.3] — 2026-12-30\n\n- Release notes.\n")
            mock = directory / "gh"
            calls = directory / "calls.jsonl"
            mock.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''                import json
                import os
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                with Path(os.environ["MOCK_CALLS"]).open("a") as stream:
                    print(json.dumps(args), file=stream)
                state = json.loads(os.environ["MOCK_RELEASE"])
                if args[:2] == ["release", "view"]:
                    if state["draft"] is None:
                        sys.exit(1)
                    field = args[4] if len(args) > 3 else None
                    if field == "isDraft":
                        print(json.dumps(state["draft"]))
                    elif field == "body":
                        print(state["body"])
                    elif field == "assets" and state["attached"] is not None:
                        print(state["wheel"])
                elif args[:2] == ["release", "download"]:
                    directory = Path(args[args.index("--dir") + 1])
                    (directory / state["wheel"]).write_text(state["attached"])
                elif args[:2] not in (["release", "create"], ["release", "upload"], ["release", "edit"]):
                    sys.exit(99)
                '''))
            mock.chmod(0o755)
            result = subprocess.run(
                ["bash", "-e", "-c", script], cwd=directory, text=True, capture_output=True, timeout=10,
                env={
                    **os.environ,
                    "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
                    "MOCK_CALLS": str(calls),
                    "MOCK_RELEASE": json.dumps({
                        "draft": draft, "attached": attached, "wheel": WHEEL,
                        "body": marker if related else "Unrelated draft",
                    }),
                    "TAG": TAG,
                    "SOURCE_SHA": SHA,
                    "WHEEL_DIGEST": digest,
                    "GITHUB_RUN_ID": RUN_ID,
                },
                check=False,
            )
            invoked = [json.loads(line) for line in calls.read_text().splitlines()]
            return result, invoked

    def test_new_release_includes_the_wheel_in_its_creation(self):
        result, calls = self.run_release()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1][:5], ["release", "create", TAG, f"dist/{WHEEL}", "--verify-tag"])

    def test_retries_accept_exact_existing_public_wheel_or_resume_own_draft(self):
        for draft, expected in ((False, "download"), (True, "edit")):
            with self.subTest(draft=draft):
                result, calls = self.run_release(draft=draft, attached="release wheel bytes")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls[-1][1], expected)
                self.assertFalse(any(call[1] in ("create", "upload") for call in calls))

    def test_different_wheel_or_unrelated_draft_prevents_any_github_write(self):
        for draft, related, message in (
            (False, True, "already exists with different bytes"),
            (True, False, "draft was not created by this release run"),
        ):
            with self.subTest(draft=draft):
                result, calls = self.run_release(draft=draft, attached="different bytes", related=related)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stdout)
                self.assertFalse(any(call[1] in ("create", "upload", "edit") for call in calls))


class ReleaseSourceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(release.os.environ, {"GITHUB_REF": f"refs/tags/{TAG}"}))

    def test_artifact_is_bound_to_the_tag_and_source_run(self):
        with patch.object(release, "github", side_effect=[SOURCE, ARTIFACT]) as api:
            self.assertEqual(release.resolve_source(RUN_ID, TAG, SHA), 303)
        self.assertEqual(api.call_args_list[0].args, (f"actions/runs/{RUN_ID}",))
        self.assertEqual(api.call_args_list[1].args, (f"actions/runs/{RUN_ID}/artifacts?name=trellum-wheel-{TAG}-{SHA}",))

    def test_recovery_main_run_uses_the_tagged_commit_artifact(self):
        recovery_sha = "c" * 40
        run = {**SOURCE, "event": "workflow_dispatch", "head_branch": "main", "head_sha": recovery_sha}
        main = {"object": {"sha": "d" * 40}}
        history = {"merge_base_commit": {"sha": recovery_sha}}
        with patch.object(release, "github", side_effect=[run, main, history, ARTIFACT]):
            self.assertEqual(release.resolve_source(RUN_ID, TAG, SHA), 303)

    def test_same_name_tag_outside_main_history_cannot_supply_recovery_artifact(self):
        run = {**SOURCE, "event": "workflow_dispatch", "head_branch": "main"}
        main = {"object": {"sha": "c" * 40}}
        history = {"merge_base_commit": {"sha": "d" * 40}}
        with patch.object(release, "github", side_effect=[run, main, history]):
            with self.assertRaisesRegex(ValueError, "outside main's history"):
                release.resolve_source(RUN_ID, TAG, SHA)

    def test_rejects_another_workflow_or_untrusted_source(self):
        for changes in (
            {"path": release.PUBLISHER},
            {"head_sha": "d" * 40},
            {"head_branch": "v1.2.4"},
            {"head_repository": {"full_name": "someone/trellum"}},
            {"event": "pull_request"},
        ):
            with self.subTest(changes=changes), patch.object(release, "github", return_value={**SOURCE, **changes}):
                with self.assertRaisesRegex(ValueError, "source run must be the release workflow"):
                    release.resolve_source(RUN_ID, TAG, SHA)

    def test_branch_and_missing_artifact_fail_closed(self):
        with patch.dict(release.os.environ, {"GITHUB_REF": f"refs/heads/{TAG}"}):
            with self.assertRaisesRegex(ValueError, "stable tag ref"):
                release.resolve_source(RUN_ID, TAG, SHA)
        with patch.object(release, "github", side_effect=[SOURCE, {"artifacts": []}]):
            with self.assertRaisesRegex(ValueError, "no usable release artifact"):
                release.resolve_source(RUN_ID, TAG, SHA)


class PyPIStateTests(unittest.TestCase):
    def test_absence_uses_the_version_endpoint_and_handles_only_404(self):
        with patch.object(release, "urlopen", side_effect=HTTPError(None, 404, "Missing", None, None)) as get:
            self.assertFalse(release.pypi_matches(TAG, DIGEST))
        get.assert_called_once_with("https://pypi.org/pypi/trellum/1.2.3/json", timeout=20)
        with patch.object(release, "urlopen", side_effect=HTTPError(None, 503, "Unavailable", None, None)):
            with self.assertRaises(HTTPError):
                release.pypi_matches(TAG, DIGEST)

    def test_existing_version_requires_matching_wheel_and_digest(self):
        wheel = {"filename": WHEEL, "digests": {"sha256": DIGEST}, "yanked": False}
        info = {"version": TAG[1:]}
        with patch.object(release, "urlopen", return_value=io.BytesIO(json.dumps({"info": info, "urls": [wheel]}).encode())):
            self.assertTrue(release.pypi_matches(TAG, DIGEST))
        for different in ({"filename": "another-wheel.whl"}, {"digests": {"sha256": "0" * 64}}, {"yanked": True}):
            response = {"info": info, "urls": [{**wheel, **different}]}
            with self.subTest(different=different), patch.object(release, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                with self.assertRaisesRegex(ValueError, "without the matching active release wheel"):
                    release.pypi_matches(TAG, DIGEST)

    def test_artifact_allows_only_the_expected_wheel(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / WHEEL).write_bytes(b"abc")
            self.assertEqual(release.wheel_digest(TAG, directory), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
            (directory / "another.whl").touch()
            with self.assertRaisesRegex(ValueError, "Expected only"):
                release.wheel_digest(TAG, directory)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(release.time, "sleep"))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(release.os.environ, {"GITHUB_STEP_SUMMARY": str(directory / "summary")}))

    def test_automatic_dispatch_targets_the_tag_and_waits_for_matching_wheel(self):
        completed = {**PUBLISHER, "status": "completed", "conclusion": "success"}
        replies = [{"workflow_runs": []}, {"workflow_run_id": 202}, completed]
        with patch.object(release, "github", side_effect=replies) as api:
            with patch.object(release, "pypi_matches", side_effect=[False, False, True]) as pypi:
                release.dispatch_and_verify(TAG, SHA, DIGEST, RUN_ID)
        self.assertEqual(
            api.call_args_list[1].args,
            ("actions/workflows/framework.yml/dispatches", {"ref": TAG, "inputs": {"publish": "true", "release_run_id": RUN_ID}}),
        )
        self.assertEqual(api.call_args_list[2].args, ("actions/runs/202",))
        self.assertEqual(pypi.call_count, 3)

    def test_rerun_waits_for_original_child_instead_of_dispatching_again(self):
        runs = {"workflow_runs": [{"id": 202, "display_title": f"Publish to PyPI from release {RUN_ID}"}]}
        waiting = {**PUBLISHER, "status": "waiting"}
        completed = {**PUBLISHER, "status": "completed", "conclusion": "success"}
        with patch.object(release, "github", side_effect=[runs, waiting, completed]) as api:
            with patch.object(release, "pypi_matches", side_effect=[False, True]):
                release.dispatch_and_verify(TAG, SHA, DIGEST, RUN_ID)
        self.assertEqual([call.args for call in api.call_args_list[1:]], [("actions/runs/202",)] * 2)

    def test_already_published_does_not_dispatch(self):
        with patch.object(release, "pypi_matches", return_value=True), patch.object(release, "github") as api:
            release.dispatch_and_verify(TAG, SHA, DIGEST, RUN_ID)
        api.assert_not_called()

    def test_failed_or_wrong_commit_publisher_fails_before_verifying_pypi(self):
        for result, message in (
            ({**PUBLISHER, "status": "completed", "conclusion": "failure"}, "finished with failure"),
            ({**PUBLISHER, "head_sha": "d" * 40}, "does not match the release tag and commit"),
        ):
            with self.subTest(result=result), patch.object(release, "github", return_value=result):
                with self.assertRaisesRegex(ValueError, message):
                    release.watch_publisher(TAG, SHA, 202)

    def test_approval_wait_is_bounded(self):
        with patch.object(release, "github", return_value={**PUBLISHER, "status": "waiting"}) as api:
            with self.assertRaisesRegex(ValueError, "still pending"):
                release.watch_publisher(TAG, SHA, 202)
        self.assertEqual(api.call_count, 240)

    def test_dispatch_with_unknown_outcome_is_not_retried(self):
        replies = [{"workflow_runs": []}, URLError("disconnected")]
        with patch.object(release, "github", side_effect=replies) as api:
            with patch.object(release, "pypi_matches", return_value=False):
                with self.assertRaisesRegex(ValueError, "could not be confirmed"):
                    release.dispatch_and_verify(TAG, SHA, DIGEST, RUN_ID)
        self.assertEqual(api.call_count, 2)


if __name__ == "__main__":
    unittest.main()
