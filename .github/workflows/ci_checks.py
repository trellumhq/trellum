"""Dependency-free change classification, migration risk analysis, and fail-closed aggregate checks."""

import argparse
import ast
import json
import os
import subprocess
from pathlib import Path


PORTAL_JOBS = (
    "django-tests", "sandbox", "sandbox-compatibility", "migration-safety", "django-e2e",
)
# Jobs gated by a specific change output key (defaults to `portal`).
PORTAL_JOB_GATES = {
    "django-tests": "portal",
    "sandbox": "sandbox",
    "sandbox-compatibility": "sandbox",
    "migration-safety": "portal",
    "django-e2e": "portal",
}
# Opt-in (workflow_dispatch `heavy` input or the `heavy-tests` PR label): being
# skipped never blocks, but a run that was requested must pass.
OPTIONAL_JOBS = ("django-heavy-tests",)
CI_HELPERS = {
    ".github/workflows/ci_checks.py", ".github/workflows/test_ci_checks.py",
    ".github/workflows/test_summary.py", ".github/workflows/test_test_summary.py",
}
# Pages tests and exports these independently of the portal and runner.
PAGES_ONLY_FILES = {
    ".github/workflows/pages.yml", "website/static/site.css", "website/tests/test_site.py",
}
BENCHMARK_PREFIXES = (
    "trellum/components/", "trellum/rendering/", "trellum/static/", "trellum/data/",
    "trellum/reporting/", "trellum/runner/", "trellum/themes/",
    "trellum/demo/reports/player-overview/", "trellum/demo/reports/cart-funnel/",
)
BENCHMARK_FILES = {
    "trellum/report.py", "trellum/assets.py", "trellum/datasets.py",
    "trellum/requirements.txt", "trellum/testing/test_performance.py", "trellum/testing/mock_data.py",
    "trellum/testing/runner.py", "trellum/testing/conftest.py",
    ".github/workflows/benchmarks.yml", ".github/workflows/benchmark_metrics.py",
    ".github/workflows/test_benchmark_metrics.py",
}
SANDBOX_PREFIXES = (
    "apps/runner/", "trellum/", "docker/", "runtime/opencode/",
)
SANDBOX_FILES = {
    "Dockerfile", "Dockerfile.runner", "requirements-django.txt", "requirements-test.txt",
    "constraints.txt", "apps/core/tests/test_docker_compatibility.py",
    ".github/workflows/portal.yml",
}
# Leaf apps whose isolated changes do not affect other apps' backend models/views.
LEAF_PORTAL_APPS = frozenset({
    "alerts", "assistant", "datasources", "operator", "reports", "runner",
})
# Foundational apps whose schema changes affect foreign keys across the whole portal.
FOUNDATIONAL_SCHEMA_APPS = frozenset({
    "accounts", "orgs", "studios", "core",
})
# Migration operations that are provably backward-compatible for the previous release's ORM.
SAFE_ADDITIVE_OPS = frozenset({
    "CreateModel", "AddIndex", "AlterModelOptions", "AlterModelTableComment",
})


def _is_non_portal_only(path: str) -> bool:
    return (
        path.startswith("docs/")
        or path.endswith(".md")
        or path in PAGES_ONLY_FILES
        or (path.startswith("website/templates/") and path.endswith(".html"))
        or (path.startswith("website/static/media/") and path.endswith((".jpg", ".mp4", ".png", ".vtt")))
    )


def portal_test_scope(paths, *, event="pull_request"):
    """Return space-separated pytest target paths for django-tests.

    Push, manual dispatch, or any touch outside isolated leaf apps runs all of
    ``apps``. PRs touching only leaf app(s) scope ``django-tests`` to those
    apps so PR feedback stays fast.
    """
    if event != "pull_request" or paths is None:
        return "apps"
    relevant = [p for p in paths if not _is_non_portal_only(p)]
    if not relevant:
        return "apps"
    touched_apps = set()
    for p in relevant:
        parts = p.split("/")
        if len(parts) >= 3 and parts[0] == "apps" and parts[1] in LEAF_PORTAL_APPS:
            touched_apps.add(parts[1])
        else:
            return "apps"
    return " ".join(f"apps/{app}" for app in sorted(touched_apps))


def touched_browser_tests(paths, *, repo_root=None):
    """Return existing *_browser.py test files directly modified in ``paths``."""
    if not paths:
        return ""
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    selected = []
    for p in sorted(set(paths)):
        if p.startswith("apps/") and p.endswith("_browser.py"):
            if (root / p).is_file():
                selected.append(p)
    return " ".join(selected)


def classify(paths):
    """Docs and known Pages inputs skip portal jobs; unknown paths run them."""
    paths = set(paths)
    portal = any(not _is_non_portal_only(p) for p in paths)
    sandbox = portal and any(
        p.startswith(SANDBOX_PREFIXES) or p in SANDBOX_FILES or p in CI_HELPERS
        for p in paths
    )
    framework_paths = {
        p for p in paths if p.startswith("trellum/")
        or p == ".github/workflows/framework.yml" or p in CI_HELPERS or p in BENCHMARK_FILES
    }
    code = any(not (p.startswith("trellum/docs/") or p.endswith(".md"))
               for p in framework_paths)
    data = any(p.startswith(("trellum/data/", "trellum/itest/", "trellum/requirements"))
               or p == ".github/workflows/framework.yml" or p in CI_HELPERS
               for p in framework_paths)
    benchmark = any(not p.endswith(".md") and (p.startswith(BENCHMARK_PREFIXES) or p in BENCHMARK_FILES)
                    for p in paths)
    return {
        "portal": "yes" if portal else "no",
        "sandbox": "yes" if sandbox else "no",
        "code": "yes" if code else "no",
        "data": "yes" if data else "no",
        "benchmark": "yes" if benchmark else "no",
    }


def _call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_safe_add_field(call: ast.Call) -> bool:
    """An AddField is safe for old INSERTs iff the column is nullable or has a DB-level default."""
    field_call = None
    for kw in call.keywords:
        if kw.arg == "field" and isinstance(kw.value, ast.Call):
            field_call = kw.value
            break
    if field_call is None and len(call.args) >= 3 and isinstance(call.args[2], ast.Call):
        field_call = call.args[2]
    if field_call is None:
        return False
    for kw in field_call.keywords:
        if kw.arg == "null" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
        if kw.arg == "db_default" and not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
            return True
    return False


def classify_migration_source(source: str) -> tuple[bool, list[str]]:
    """Return ``(is_risky, reasons)`` for a single Django migration file's source.

    Fail-closed: unparseable files, missing ``Migration.operations`` lists, or
    any operation that modifies/drops/renames existing tables/columns, adds a
    NOT NULL column without ``db_default``, runs custom SQL/Python, or adds a
    constraint is classified as risky.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return True, [f"syntax error: {exc.msg}"]
    migration_cls = next(
        (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Migration"),
        None,
    )
    if migration_cls is None:
        return True, ["no Migration class found"]
    ops_node = None
    for stmt in migration_cls.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "operations":
                    ops_node = stmt.value
    if not isinstance(ops_node, (ast.List, ast.Tuple)):
        return True, ["operations is not a static list/tuple"]
    reasons = []
    for elem in ops_node.elts:
        if not isinstance(elem, ast.Call):
            reasons.append("dynamic operation")
            continue
        op_name = _call_name(elem.func)
        if op_name in SAFE_ADDITIVE_OPS:
            continue
        if op_name == "AddField":
            if _is_safe_add_field(elem):
                continue
            reasons.append("AddField without null=True or db_default")
            continue
        reasons.append(op_name or "unknown operation")
    return bool(reasons), reasons


def assess_schema_risk(repo_root, previous_tag: str) -> dict[str, str]:
    """Classify schema risk between ``previous_tag`` and HEAD.

    Returns ``{"mode": "skip"|"additive"|"risky", "suites": ..., "reason": ...}``.
    - ``skip``: zero migration files changed since ``previous_tag``.
    - ``additive``: only newly added migrations with provably safe expand ops
      (new tables, nullable/db_default columns, indexes, metadata options).
      CI still runs forward ``migrate`` on top of ``previous_tag``, skipping the
      frozen pytest suite.
    - ``risky``: existing table/column modification, removal, rename, constraint,
      NOT NULL add without ``db_default``, ``RunSQL``/``RunPython``, or edited
      historical migration. CI runs the frozen schema suite scoped to the
      affected app(s) (or all ``apps`` for foundational apps).
    """
    root = Path(repo_root)
    result = subprocess.run(
        ["git", "diff", "--name-status", "--no-renames", f"{previous_tag}..HEAD", "--", "apps/*/migrations/*.py"],
        cwd=root, check=True, stdout=subprocess.PIPE, text=True,
    )
    changed = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        status, rel_path = parts
        if Path(rel_path).name == "__init__.py":
            continue
        changed.append((status, rel_path))
    if not changed:
        return {
            "mode": "skip",
            "suites": "",
            "reason": f"No migration files changed since {previous_tag}.",
        }
    risky_apps = set()
    risky_details = []
    for status, rel_path in changed:
        parts = rel_path.split("/")
        app = parts[1] if len(parts) >= 3 and parts[0] == "apps" else ""
        if status != "A":
            risky_apps.add(app)
            risky_details.append(f"{rel_path} ({status}: existing migration modified/deleted)")
            continue
        full_path = root / rel_path
        if not full_path.is_file():
            risky_apps.add(app)
            risky_details.append(f"{rel_path} (missing on disk)")
            continue
        is_risky, reasons = classify_migration_source(full_path.read_text(encoding="utf-8"))
        if is_risky:
            risky_apps.add(app)
            risky_details.append(f"{rel_path} ({', '.join(reasons)})")
    if not risky_details:
        return {
            "mode": "additive",
            "suites": "",
            "reason": (
                f"{len(changed)} additive migration(s) since {previous_tag} "
                "(only CreateModel, nullable/db_default AddField, AddIndex, or metadata options)."
            ),
        }
    if not risky_apps or (risky_apps & FOUNDATIONAL_SCHEMA_APPS) or "" in risky_apps:
        suites = "apps"
    else:
        suites = " ".join(f"apps/{app}" for app in sorted(risky_apps))
    return {
        "mode": "risky",
        "suites": suites,
        "reason": "; ".join(risky_details),
    }


def changed_paths(event, base):
    if event not in {"pull_request", "push"} or not base or set(base) == {"0"}:
        return None  # Dispatch/new branch: validate everything.
    revision = f"{base}...HEAD" if event == "pull_request" else base
    command = ["git", "diff", "--name-only", "--no-renames", "-z", revision]
    if event == "push":
        command.append("HEAD")
    result = subprocess.run(command, check=True, stdout=subprocess.PIPE)
    return result.stdout.decode().rstrip("\0").split("\0") if result.stdout else []


def portal_failures(needs):
    """Required jobs may skip only after a matching no-run classification."""
    failures = []
    for job in ("changes", "fast-checks"):
        if needs.get(job, {}).get("result") != "success":
            failures.append(f"{job}: expected success")
    outputs = needs.get("changes", {}).get("outputs", {})
    for key in ("portal", "sandbox"):
        if outputs.get(key) not in {"yes", "no"}:
            failures.append(f"changes: missing or invalid {key} classification")
    for job in PORTAL_JOBS:
        gate_key = PORTAL_JOB_GATES[job]
        expected = "success" if outputs.get(gate_key) == "yes" else "skipped"
        result = needs.get(job, {}).get("result", "missing")
        if result != expected:
            failures.append(f"{job}: {result} (expected {expected})")
    for job in OPTIONAL_JOBS:
        result = needs.get(job, {}).get("result", "missing")
        if result not in {"success", "skipped"}:
            failures.append(f"{job}: {result} (expected success or skipped)")
    return failures


def framework_failures(needs):
    failures = []
    for job in ("changes", "lint"):
        if needs.get(job, {}).get("result") != "success":
            failures.append(f"{job}: expected success")
    outputs = needs.get("changes", {}).get("outputs", {})
    for key in ("code", "data", "benchmark"):
        if outputs.get(key) not in {"yes", "no"}:
            failures.append(f"changes: missing or invalid {key} classification")
    for job, key in (("tests", "code"), ("windows-context", "code"), ("package", "code"), ("integration", "data"), ("benchmarks", "benchmark")):
        expected = "success" if outputs.get(key) == "yes" else "skipped"
        result = needs.get(job, {}).get("result", "missing")
        if result != expected:
            failures.append(f"{job}: {result} (expected {expected})")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    changes = sub.add_parser("changes")
    changes.add_argument("--event", required=True)
    changes.add_argument("--base", default="")
    risk = sub.add_parser("schema-risk")
    risk.add_argument("--tag", required=True)
    sub.add_parser("portal-gate")
    sub.add_parser("framework-gate")
    args = parser.parse_args()
    if args.command == "changes":
        paths = changed_paths(args.event, args.base)
        if paths is not None:
            outputs = classify(paths)
            outputs["portal_test_paths"] = portal_test_scope(paths, event=args.event)
            outputs["touched_browser_tests"] = touched_browser_tests(paths) if args.event == "pull_request" else ""
        else:
            outputs = {
                "portal": "yes",
                "sandbox": "yes",
                "code": "yes",
                "data": "yes",
                "benchmark": "yes",
                "portal_test_paths": "apps",
                "touched_browser_tests": "",
            }
        lines = "".join(f"{name}={value}\n" for name, value in outputs.items())
        print(lines, end="")
        if os.environ.get("GITHUB_OUTPUT"):
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                output.write(lines)
    elif args.command == "schema-risk":
        result = assess_schema_risk(Path.cwd(), args.tag)
        lines = "".join(f"{name}={value}\n" for name, value in result.items())
        print(lines, end="")
        if os.environ.get("GITHUB_OUTPUT"):
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                output.write(lines)
    else:
        needs = json.loads(os.environ["CI_NEEDS"])
        portal = args.command == "portal-gate"
        failures = portal_failures(needs) if portal else framework_failures(needs)
        jobs = ("changes", "fast-checks", *PORTAL_JOBS, *OPTIONAL_JOBS) if portal else ("changes", "lint", "tests", "windows-context", "package", "integration", "benchmarks")
        lines = [f"## {'Portal' if portal else 'Framework'} checks", "", "| Job | Result |", "|---|---|"]
        lines.extend(f"| {job} | {needs.get(job, {}).get('result', 'missing')} |"
                     for job in jobs)
        lines.append("\n" + ("Failed: " + "; ".join(failures) if failures else "All applicable checks passed."))
        summary = "\n".join(lines) + "\n"
        print(summary)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as output:
                output.write(summary)
        if failures:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
