"""CI-only cleanup for a previous app registry testing an expanded schema."""
import os

import pytest

# Tests known to be flaky in a published release. Its test source is frozen,
# so a fix on main never reaches the copy this job runs. Keyed by tag, so an
# entry stops applying once the next release (which carries the fix) becomes
# the previous release. Only timing flakes belong here, never a failure that
# could be a schema incompatibility.
FROZEN_RELEASE_FLAKES = {
    "v0.7.0": {
        "apps/reports/tests/test_metrics_detail_browser.py::"
        "test_resize_reopen_disconnects_observer_and_restores_chart[webkit]":
            "measured mid-refit while Chart.js was still resizing its canvas",
        "apps/reports/tests/test_portal_mobile_runtime.py::"
        "test_operations_state_filters_follow_live_state_and_scope[webkit]":
            "the background status poll could overwrite a hand-applied state",
    },
}


# Keep host-dependent tests in the schema gate with Docker and native namespaces.
# The process-profile module shares its real installed renderer fixtures.
DOCKER_HOST_TESTS = frozenset({
    "apps/core/tests/test_deployment_helpers.py::test_real_postgres_restore_and_failed_swap",
    "apps/datasources/tests/test_materialize_live.py::test_materialized_source_queries_itest_database",
    "apps/assistant/tests/test_document_preview.py::test_real_bwrap_sandbox_renders_analysis_document",
    "apps/assistant/tests/test_private_preview_browser.py::test_mobile_real_installed_renderer_drafts_and_discard",
})
DOCKER_HOST_MODULES = frozenset({"apps/assistant/tests/test_preview_process.py"})

# Non-schema modules excluded from the fast `schema` lane: browser UI suites,
# Playwright/e2e suites, startup import-cost checks, and AI orchestration/eval/
# preview suites do not validate database schema backward compatibility.
NON_SCHEMA_MODULES = frozenset({
    "apps/core/tests/test_startup_imports.py",
    "apps/core/tests/test_native_page_feedback.py",
    "apps/core/tests/test_navigation_foundation.py",
    "apps/reports/tests/test_portal_mobile_runtime.py",
    "apps/reports/tests/test_report_display_runtime.py",
    "apps/assistant/tests/test_qualification_harness.py",
    "apps/assistant/tests/test_private_preview.py",
    "apps/assistant/tests/test_private_authoring.py",
    "apps/assistant/tests/test_message_sse.py",
    "apps/assistant/tests/test_source_tools.py",
    "apps/assistant/tests/test_source_continuations.py",
    "apps/assistant/tests/test_private_runs.py",
    "apps/assistant/tests/test_actions.py",
    "apps/assistant/tests/test_actions_alerts.py",
    "apps/assistant/tests/test_remote_verify_http.py",
})

# Individual Playwright browser tests that live alongside non-browser DB tests
# in modules whose filename does not end in `_browser.py`. The browserless
# `schema` lane skips them while keeping the rest of each module running.
NON_SCHEMA_TESTS = frozenset({
    "apps/datasources/tests/test_editor.py::test_rendered_editor_draft_failure_layout",
    "apps/datasources/tests/test_scalar_editor.py::test_scalar_browser_switches_fields_and_masks",
    "apps/datasources/tests/test_scalar_editor.py::test_real_scalar_editor_multiline_types_and_reference",
    "apps/datasources/tests/test_scalar_editor.py::test_real_scalar_clear_response_preserves_newer_draft",
    "apps/reports/tests/test_report_access_unavailable.py::test_html_report_block_has_console_shell_and_admin_actions",
    "apps/studios/tests/test_files_status.py::test_missing_files_notice_rendered_on_open",
    "apps/assistant/tests/test_report_chat_entry.py::test_repository_report_options_opens_chat",
    "apps/assistant/tests/test_source_audience_editor.py::test_everyone_editor_hides_picker_saves_and_reopens",
    "apps/reports/tests/test_report_mobile_header.py::test_docked_assistant_close_stays_above_mounted_console_header",
})


def _is_non_schema_module(path: str) -> bool:
    return (
        path.endswith("_browser.py")
        or path in NON_SCHEMA_MODULES
        or path in DOCKER_HOST_MODULES
        or "/portal_e2e/" in path
    )


# Keep apps and their shared fixtures together. The v0.13.0 JUnit timings put
# Assistant and Alerts at 33.6 minutes and the remaining browser apps at 35.0.
BROWSER_1_APPS = frozenset({"assistant", "alerts"})
BROWSER_SHARDS = ("browser-1", "browser-2")


def _browser_shard(app):
    return "browser-1" if app in BROWSER_1_APPS else "browser-2"


def pytest_addoption(parser):
    parser.addoption(
        "--previous-schema-lane", choices=("all", "schema", "browser", *BROWSER_SHARDS, "docker"), default="all",
        help="Partition frozen-release tests between schema-only, pinned browser shards and the Docker host",
    )


def pytest_ignore_collect(collection_path, config):
    lane = config.getoption("--previous-schema-lane")
    if lane == "schema":
        try:
            rel = collection_path.relative_to(config.rootpath).as_posix()
        except ValueError:
            rel = collection_path.as_posix()
        if rel == "apps/core/tests/portal_e2e" or _is_non_schema_module(rel):
            return True
    if lane in BROWSER_SHARDS and collection_path.parent == config.rootpath / "apps":
        # Collection-level skips and errors belong to one shard as well.
        if _browser_shard(collection_path.name) != lane:
            return True
    return None


def pytest_collection_modifyitems(config, items):
    lane = config.getoption("--previous-schema-lane")
    flakes = FROZEN_RELEASE_FLAKES.get(os.environ.get("TRELLUM_PREVIOUS_RELEASE", ""), {})
    deselected = []
    selected = []
    for item in items:
        node = item.nodeid.split("[", 1)[0]
        module_path = node.split("::", 1)[0]
        docker = node in DOCKER_HOST_TESTS or module_path in DOCKER_HOST_MODULES
        non_schema = docker or node in NON_SCHEMA_TESTS or _is_non_schema_module(module_path)
        path = item.nodeid.split("/", 2)
        shard = _browser_shard(path[1] if path[0] == "apps" and len(path) == 3 else "")
        lanes = ("docker",) if docker else ("browser", shard)
        if not non_schema:
            lanes = (*lanes, "schema")
        if item.nodeid in flakes or (lane != "all" and lane not in lanes):
            deselected.append(item)
        else:
            selected.append(item)
    if os.environ.get("TRELLUM_PREVIOUS_RELEASE") == "v0.13.0":
        # The frozen fixture creates a one-hour request deadline at import.
        # Execute all its checks near collection, before lengthy browser work.
        selected.sort(key=lambda item: not item.nodeid.startswith("apps/assistant/tests/test_remote_verify_http.py::"))
    items[:] = selected
    if not deselected:
        return
    config.hook.pytest_deselected(items=deselected)
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter and lane != "all":
        reporter.write_line(f"Previous-schema {lane} lane: {len(selected)} selected, {len(deselected)} routed out")
    for item in deselected:
        if reporter and item.nodeid in flakes:
            reporter.write_line(f"deselected frozen-release flake {item.nodeid}: {flakes[item.nodeid]}")


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    holder = yield
    if (fixturedef.argname != "fake_popen" or os.environ.get("TRELLUM_PREVIOUS_RELEASE") != "v0.14.0"
            or not hasattr(os, "killpg")):
        return holder
    killpg = os.killpg

    def fake_killpg(group, sig):
        # The frozen fixture's PID 4242 may belong to a real host group.
        if any(proc.pid == group for proc in holder.get("procs", [])):
            raise ProcessLookupError(group)
        return killpg(group, sig)

    # fake_popen has already requested this dependency; preserve its teardown order.
    patch = request.getfixturevalue("monkeypatch")
    patch.setattr(os, "killpg", fake_killpg)
    return holder


@pytest.fixture(scope="session", autouse=True)
def cascade_previous_schema_flush(django_db_setup):
    from django.db import connection

    expected = os.environ.get("TRELLUM_PREVIOUS_SCHEMA_TEST_DB", "")
    if (
        not expected.startswith("test_")
        or connection.vendor != "postgresql"
        or os.environ.get("DJANGO_SETTINGS_MODULE") != "trellum_portal.settings.test"
        or connection.settings_dict["NAME"] != expected
    ):
        raise pytest.UsageError("Previous-schema cleanup requires an explicit PostgreSQL test database")
    original = connection.ops.sql_flush

    def sql_flush(style, tables, *, reset_sequences=False, allow_cascade=False):
        if connection.settings_dict["NAME"] != expected:
            raise pytest.UsageError("Refusing previous-schema cleanup outside its configured test database")
        return original(style, tables, reset_sequences=reset_sequences, allow_cascade=True)

    connection.ops.sql_flush = sql_flush
    try:
        yield
    finally:
        connection.ops.sql_flush = original
