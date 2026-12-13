"""Protect change selection, migration risk analysis, and aggregate behavior without CI dependencies."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from ci_checks import (
    OPTIONAL_JOBS,
    PORTAL_JOBS,
    assess_schema_risk,
    changed_paths,
    classify,
    classify_migration_source,
    framework_failures,
    portal_failures,
    portal_test_scope,
    touched_browser_tests,
)


class ClassificationTests(unittest.TestCase):
    def test_docs_only_and_empty(self):
        for paths in ([], ["docs/install.md", "README.md", "trellum/docs/guide.md"]):
            self.assertEqual(
                classify(paths),
                {"portal": "no", "sandbox": "no", "code": "no", "data": "no", "benchmark": "no"},
            )

    def test_portal_and_unknown_paths_do_not_trigger_framework(self):
        self.assertEqual(
            classify(["apps/core/views.py"]),
            {"portal": "yes", "sandbox": "no", "code": "no", "data": "no", "benchmark": "no"},
        )
        for path in ("requirements-test.txt", "Dockerfile", "apps/runner/executor.py",
                     "runtime/opencode/workspace.mjs", "runtime/opencode/package-lock.json"):
            self.assertEqual(
                classify([path]),
                {"portal": "yes", "sandbox": "yes", "code": "no", "data": "no", "benchmark": "no"},
            )
        self.assertEqual(
            classify(["new-runtime.cfg"]),
            {"portal": "yes", "sandbox": "no", "code": "no", "data": "no", "benchmark": "no"},
        )

    def test_nine_chapter_website_film_and_pages_workflow_skip_portal(self):
        film_paths = [
            "website/static/media/report-review-after.png",
            "website/static/media/report-review-before.png",
            "website/static/media/report-walkthrough-1600.mp4",
            "website/static/media/report-walkthrough-1920.mp4",
            "website/static/media/report-walkthrough-2560.mp4",
            "website/static/media/report-walkthrough-poster-2560.png",
            "website/static/media/report-walkthrough-poster.png",
            "website/static/media/report-walkthrough.mp4",
            "website/static/site.css",
            "website/templates/_footer.html",
            "website/templates/_shell.html",
            "website/templates/base.html",
            "website/templates/pages/landing.html",
            "website/tests/test_site.py",
        ]
        for paths in (film_paths, [".github/workflows/pages.yml"], film_paths + ["README.md"]):
            self.assertEqual(
                classify(paths),
                {"portal": "no", "sandbox": "no", "code": "no", "data": "no", "benchmark": "no"},
            )

    def test_mixed_website_changes_keep_runtime_and_shared_checks(self):
        website = "website/static/site.css"
        for path in (
            "apps/core/views.py", "templates/base.html", "static/css/site.css",
            "scripts/sync-docs.sh", "pytest.ini", ".github/workflows/portal.yml",
            "website/requirements.txt", "website/static/fonts/inter-700.ttf",
            "website/templates/new_helper.py", "website/static/media/new-script.js",
            "website/tests/new-config.ini",
        ):
            with self.subTest(path=path):
                self.assertEqual(classify([website, path])["portal"], "yes")
        self.assertEqual(
            classify([website, "trellum/data/query.py"]),
            {"portal": "yes", "sandbox": "yes", "code": "yes", "data": "yes", "benchmark": "yes"},
        )

    def test_rendering_preserves_normal_tests_without_container_matrix(self):
        self.assertEqual(
            classify(["trellum/components/filterable.py"]),
            {"portal": "yes", "sandbox": "yes", "code": "yes", "data": "no", "benchmark": "yes"},
        )

    def test_drivers_workflow_and_helpers_validate_all_lanes(self):
        for path in ("trellum/data/query.py", "trellum/itest/run.py", "trellum/requirements.txt",
                     ".github/workflows/framework.yml", ".github/workflows/ci_checks.py"):
            self.assertEqual(
                {key: value for key, value in classify([path]).items() if key not in {"benchmark", "sandbox"}},
                {"portal": "yes", "code": "yes", "data": "yes"},
            )

    def test_manual_and_new_branch_validate_everything(self):
        self.assertIsNone(changed_paths("workflow_dispatch", ""))
        self.assertIsNone(changed_paths("push", "0" * 40))

    def test_benchmarks_only_for_runtime_performance_changes(self):
        for path in ("trellum/components/filterable.py", "trellum/rendering/renderer.py",
                     "trellum/static/js/filter-engine.js", "trellum/data/query.py",
                     "trellum/testing/test_performance.py", "trellum/testing/runner.py",
                     "trellum/testing/conftest.py", ".github/workflows/benchmarks.yml"):
            self.assertEqual(classify([path])["benchmark"], "yes", path)
        for path in ("apps/core/views.py", "README.md", "trellum/components/README.md",
                     "trellum/cli/help.py", "trellum/testing/test_components.py",
                     ".github/workflows/ci_checks.py", ".github/workflows/framework.yml"):
            self.assertEqual(classify([path])["benchmark"], "no", path)

    def test_portal_test_scope_narrows_leaf_app_prs_and_keeps_full_on_shared_or_push(self):
        self.assertEqual(portal_test_scope(["apps/alerts/evaluator.py", "README.md"]), "apps/alerts")
        self.assertEqual(
            portal_test_scope(["apps/reports/views.py", "apps/alerts/models.py"]),
            "apps/alerts apps/reports",
        )
        self.assertEqual(portal_test_scope(["apps/alerts/evaluator.py", "apps/core/views.py"]), "apps")
        self.assertEqual(portal_test_scope(["apps/alerts/evaluator.py"], event="push"), "apps")
        self.assertEqual(portal_test_scope(None), "apps")

    def test_touched_browser_tests_only_returns_existing_portal_browser_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            keep = root / "apps/reports/tests/test_sample_browser.py"
            keep.parent.mkdir(parents=True)
            keep.write_text("# test\n")
            result = touched_browser_tests(
                [
                    "apps/reports/tests/test_sample_browser.py",
                    "apps/reports/tests/test_deleted_browser.py",
                    "apps/reports/views.py",
                    "trellum/testing/test_other_browser.py",
                ],
                repo_root=root,
            )
            self.assertEqual(result, "apps/reports/tests/test_sample_browser.py")

    def test_deletions_renames_and_newline_names_remain_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.check_output(["git", "-C", directory, *args], stderr=subprocess.DEVNULL).decode().strip()
            git("init")
            git("config", "user.name", "CI test")
            git("config", "user.email", "ci@example.invalid")
            Path(directory, "portal.html").write_text("original")
            Path(directory, "obsolete.py").write_text("obsolete")
            git("add", ".")
            git("commit", "-m", "base")
            base = git("rev-parse", "HEAD")
            Path(directory, "website/templates").mkdir(parents=True)
            git("mv", "portal.html", "website/templates/portal.html")
            git("commit", "-m", "move to website")
            renamed = git("rev-parse", "HEAD")
            from unittest.mock import patch
            import ci_checks
            original_run = subprocess.run

            def run_local(command, **kwargs):
                return original_run(command, cwd=directory, **kwargs)

            with patch.object(ci_checks.subprocess, "run", side_effect=run_local):
                moved_to_website = changed_paths("pull_request", base)
            git("mv", "website/templates/portal.html", "portal.html")
            git("rm", "obsolete.py")
            Path(directory, "new\nmodule.py").write_text("new")
            git("add", ".")
            git("commit", "-m", "move back to portal")
            with patch.object(ci_checks.subprocess, "run", side_effect=run_local):
                moved_to_portal = changed_paths("push", renamed)
            rename_paths = {"portal.html", "website/templates/portal.html"}
            self.assertEqual(set(moved_to_website), rename_paths)
            self.assertEqual(set(moved_to_portal), rename_paths | {"obsolete.py", "new\nmodule.py"})
            self.assertEqual(classify(moved_to_website)["portal"], "yes")
            self.assertEqual(classify(moved_to_portal)["portal"], "yes")


class SchemaRiskTests(unittest.TestCase):
    def test_additive_operations_are_classified_safe(self):
        src = """
from django.db import migrations, models
class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel(name="NewTable", fields=[]),
        migrations.AddField(model_name="Report", name="note", field=models.TextField(null=True, blank=True)),
        migrations.AddField(model_name="Report", name="flag", field=models.BooleanField(db_default=False)),
        migrations.AddIndex(model_name="Report", index=models.Index(fields=["note"], name="idx_note")),
        migrations.AlterModelOptions(name="Report", options={"ordering": ["id"]}),
    ]
"""
        risky, reasons = classify_migration_source(src)
        self.assertFalse(risky)
        self.assertEqual(reasons, [])

    def test_risky_operations_fail_closed(self):
        cases = {
            "not_null_add": "migrations.AddField(model_name='Report', name='x', field=models.CharField(max_length=10, default=''))",
            "remove_field": "migrations.RemoveField(model_name='Report', name='x')",
            "delete_model": "migrations.DeleteModel(name='Legacy')",
            "rename_field": "migrations.RenameField(model_name='Report', old_name='a', new_name='b')",
            "alter_field": "migrations.AlterField(model_name='Report', name='x', field=models.TextField())",
            "run_sql": "migrations.RunSQL('UPDATE x SET y=1')",
            "run_python": "migrations.RunPython(lambda a, s: None)",
            "add_constraint": "migrations.AddConstraint(model_name='Report', constraint=models.UniqueConstraint(fields=['x'], name='u'))",
        }
        for label, op in cases.items():
            src = f"from django.db import migrations, models\nclass Migration(migrations.Migration):\n    operations = [{op}]\n"
            with self.subTest(case=label):
                risky, reasons = classify_migration_source(src)
                self.assertTrue(risky)
                self.assertTrue(reasons)

    def test_assess_schema_risk_skip_additive_and_scoped_risky(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", "-C", directory, *args], stderr=subprocess.DEVNULL).decode().strip()

            git("init")
            git("config", "user.name", "CI test")
            git("config", "user.email", "ci@example.invalid")
            (root / "apps/reports/migrations").mkdir(parents=True)
            (root / "apps/reports/migrations/__init__.py").write_text("")
            (root / "apps/reports/migrations/0001_initial.py").write_text(
                "from django.db import migrations\nclass Migration(migrations.Migration):\n    operations = []\n"
            )
            git("add", ".")
            git("commit", "-m", "v1")
            git("tag", "v1.0.0")

            # No migration changes -> skip
            (root / "apps/reports/views.py").write_text("# change\n")
            git("add", ".")
            git("commit", "-m", "view only")
            self.assertEqual(assess_schema_risk(root, "v1.0.0")["mode"], "skip")

            # Additive migration -> additive
            (root / "apps/reports/migrations/0002_add_table.py").write_text(
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    operations = [\n"
                "        migrations.CreateModel(name='Extra', fields=[]),\n"
                "        migrations.AddField(model_name='Report', name='hint', field=models.TextField(null=True)),\n"
                "    ]\n"
            )
            git("add", ".")
            git("commit", "-m", "additive")
            self.assertEqual(assess_schema_risk(root, "v1.0.0")["mode"], "additive")

            # Risky leaf-app migration -> risky scoped to apps/reports
            (root / "apps/reports/migrations/0003_drop_col.py").write_text(
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    operations = [migrations.RemoveField(model_name='Report', name='old')]\n"
            )
            git("add", ".")
            git("commit", "-m", "drop col")
            res = assess_schema_risk(root, "v1.0.0")
            self.assertEqual(res["mode"], "risky")
            self.assertEqual(res["suites"], "apps/reports")

            # Risky foundational-app migration -> risky across all apps
            (root / "apps/orgs/migrations").mkdir(parents=True)
            (root / "apps/orgs/migrations/0002_alter.py").write_text(
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    operations = [migrations.AlterField(model_name='Org', name='slug', field=models.TextField())]\n"
            )
            git("add", ".")
            git("commit", "-m", "org alter")
            res = assess_schema_risk(root, "v1.0.0")
            self.assertEqual(res["mode"], "risky")
            self.assertEqual(res["suites"], "apps")


class AggregateTests(unittest.TestCase):
    def needs(self, docs=False, sandbox=None):
        if sandbox is None:
            sandbox = not docs
        return {
            "changes": {"result": "success", "outputs": {"portal": "no" if docs else "yes", "sandbox": "yes" if sandbox else "no"}},
            "fast-checks": {"result": "success"},
            "django-tests": {"result": "skipped" if docs else "success"},
            "migration-safety": {"result": "skipped" if docs else "success"},
            "django-e2e": {"result": "skipped" if docs else "success"},
            "sandbox": {"result": "success" if sandbox else "skipped"},
            "sandbox-compatibility": {"result": "success" if sandbox else "skipped"},
            "django-heavy-tests": {"result": "skipped"},
        }

    def test_success_docs_only_and_portal_without_sandbox(self):
        self.assertEqual(portal_failures(self.needs()), [])
        self.assertEqual(portal_failures(self.needs(docs=True)), [])
        self.assertEqual(portal_failures(self.needs(docs=False, sandbox=False)), [])

    def test_every_required_job_fails_closed(self):
        for job in ("changes", "fast-checks", *PORTAL_JOBS):
            for result in ("failure", "cancelled", "skipped", "missing"):
                needs = self.needs()
                if result == "missing":
                    del needs[job]
                else:
                    needs[job]["result"] = result
                with self.subTest(job=job, result=result):
                    self.assertTrue(portal_failures(needs))

    def test_heavy_job_is_optional_but_must_pass_when_it_ran(self):
        for result in ("skipped", "success"):
            needs = self.needs()
            needs["django-heavy-tests"]["result"] = result
            with self.subTest(result=result):
                self.assertEqual(portal_failures(needs), [])
        for result in ("failure", "cancelled", "missing"):
            needs = self.needs()
            if result == "missing":
                del needs["django-heavy-tests"]
            else:
                needs["django-heavy-tests"]["result"] = result
            with self.subTest(result=result):
                self.assertTrue(portal_failures(needs))
        self.assertEqual(OPTIONAL_JOBS, ("django-heavy-tests",))

    def test_docs_failure_and_unclassified_skip_are_not_success(self):
        needs = self.needs(docs=True)
        needs["sandbox"]["result"] = "failure"
        self.assertTrue(portal_failures(needs))
        needs = self.needs(docs=True)
        needs["changes"]["outputs"] = {}
        self.assertTrue(portal_failures(needs))


class FrameworkAggregateTests(unittest.TestCase):
    def needs(self, code="yes", data="yes", benchmark="yes"):
        return {"changes": {"result": "success", "outputs": {"code": code, "data": data, "benchmark": benchmark}},
                "lint": {"result": "success"},
                "tests": {"result": "success" if code == "yes" else "skipped"},
                "windows-context": {"result": "success" if code == "yes" else "skipped"},
                "package": {"result": "success" if code == "yes" else "skipped"},
                "integration": {"result": "success" if data == "yes" else "skipped"},
                "benchmarks": {"result": "success" if benchmark == "yes" else "skipped"}}

    def test_all_applicable_lanes(self):
        for code, data, benchmark in (("yes", "yes", "yes"), ("yes", "no", "yes"),
                                      ("yes", "no", "no"), ("no", "no", "no")):
            self.assertEqual(framework_failures(self.needs(code, data, benchmark)), [])

    def test_failures_cancellations_and_missing_outputs_fail_closed(self):
        for job in ("changes", "lint", "tests", "windows-context", "package", "integration", "benchmarks"):
            for result in ("failure", "cancelled", "skipped", "missing"):
                needs = self.needs()
                if result == "missing":
                    del needs[job]
                else:
                    needs[job]["result"] = result
                self.assertTrue(framework_failures(needs), (job, result))
        needs = self.needs("no", "no")
        del needs["changes"]["outputs"]["data"]
        self.assertTrue(framework_failures(needs))


if __name__ == "__main__":
    unittest.main()
