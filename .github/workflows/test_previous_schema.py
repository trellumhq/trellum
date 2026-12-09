"""Safety checks for the explicitly loaded previous-schema CI plugin."""
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import previous_schema
import pytest


@pytest.fixture
def flush_connection(monkeypatch):
    import django.db

    def original(style, tables, **options):
        return options

    connection = SimpleNamespace(
        vendor="postgresql",
        settings_dict={"NAME": "test_trellum_portal"},
        ops=SimpleNamespace(sql_flush=original),
    )
    monkeypatch.setattr(django.db, "connection", connection)
    monkeypatch.setenv("TRELLUM_PREVIOUS_SCHEMA_TEST_DB", "test_trellum_portal")
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "trellum_portal.settings.test")
    return connection, original


@pytest.mark.parametrize("unsafe", ["missing_database", "wrong_database", "non_test_database", "wrong_settings", "wrong_backend"])
def test_cleanup_refuses_unsafe_configuration(flush_connection, monkeypatch, unsafe):
    connection, original = flush_connection
    if unsafe == "missing_database":
        monkeypatch.delenv("TRELLUM_PREVIOUS_SCHEMA_TEST_DB")
    elif unsafe == "wrong_database":
        connection.settings_dict["NAME"] = "test_another_database"
    elif unsafe == "non_test_database":
        monkeypatch.setenv("TRELLUM_PREVIOUS_SCHEMA_TEST_DB", "trellum_portal")
        connection.settings_dict["NAME"] = "trellum_portal"
    elif unsafe == "wrong_settings":
        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "trellum_portal.settings.dev")
    else:
        connection.vendor = "sqlite"
    cleanup = previous_schema.cascade_previous_schema_flush.__wrapped__(None)
    with pytest.raises(pytest.UsageError):
        next(cleanup)
    assert connection.ops.sql_flush is original


def test_cleanup_cascades_only_on_configured_database_and_restores(flush_connection):
    connection, original = flush_connection
    cleanup = previous_schema.cascade_previous_schema_flush.__wrapped__(None)
    next(cleanup)
    assert connection.ops.sql_flush(None, ["accounts_user"], reset_sequences=True) == {
        "reset_sequences": True, "allow_cascade": True,
    }
    connection.settings_dict["NAME"] = "trellum_portal"
    with pytest.raises(pytest.UsageError):
        connection.ops.sql_flush(None, ["accounts_user"])
    cleanup.close()
    assert connection.ops.sql_flush is original


def test_frozen_fake_groups_are_isolated_and_restored(monkeypatch):
    calls = []

    def original(group, sig):
        calls.append((group, sig))
        return "real group"

    monkeypatch.setattr(previous_schema.os, "killpg", original, raising=False)
    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", "v0.14.0")
    holder = {}
    requested = []
    with pytest.MonkeyPatch.context() as patch:
        def getfixturevalue(name):
            requested.append(name)
            return patch

        request = SimpleNamespace(getfixturevalue=getfixturevalue)
        hook = previous_schema.pytest_fixture_setup(SimpleNamespace(argname="fake_popen"), request)
        next(hook)
        assert requested == []  # Real fixture setup has not completed.
        assert previous_schema.os.killpg is original
        with pytest.raises(StopIteration) as finished:
            hook.send(holder)
        assert finished.value.value is holder
        assert requested == ["monkeypatch"]
        assert previous_schema.os.killpg(4242, 0) == "real group"
        holder["procs"] = [SimpleNamespace(pid=4242)]
        for sig in (0, 15, 9):
            with pytest.raises(ProcessLookupError):
                previous_schema.os.killpg(4242, sig)
        assert previous_schema.os.killpg(4243, 0) == "real group"
        assert calls == [(4242, 0), (4243, 0)]
        patch.setattr(previous_schema.os, "killpg", original)
        assert previous_schema.os.killpg(4242, 15) == "real group"
    assert previous_schema.os.killpg is original


@pytest.mark.parametrize("release, fixture", [
    ("v0.13.0", "fake_popen"), ("v0.15.0", "fake_popen"),
    ("", "fake_popen"), ("v0.14.0", "monkeypatch"), ("v0.14.0", "_django_db_helper"),
])
def test_frozen_fake_group_isolation_only_changes_target_fixture(monkeypatch, release, fixture):
    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", release)
    original = getattr(previous_schema.os, "killpg", None)

    def unexpected_fixture(name):
        pytest.fail(f"Unexpected fixture setup: {name}")

    request = SimpleNamespace(getfixturevalue=unexpected_fixture)
    hook = previous_schema.pytest_fixture_setup(SimpleNamespace(argname=fixture), request)
    next(hook)
    holder = object()
    with pytest.raises(StopIteration) as finished:
        hook.send(holder)
    assert finished.value.value is holder
    assert getattr(previous_schema.os, "killpg", None) is original


def _collection(nodeids, lane="all"):
    deselected = []
    config = SimpleNamespace(
        getoption=lambda name: lane,
        hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items)),
        pluginmanager=SimpleNamespace(get_plugin=lambda name: None),
    )
    items = [SimpleNamespace(nodeid=nodeid) for nodeid in nodeids]
    return config, items, deselected


def test_frozen_flakes_are_deselected_only_for_their_release(monkeypatch):
    monkeypatch.setitem(previous_schema.FROZEN_RELEASE_FLAKES, "v9.9.9", {"apps/test_x.py::test_flaky[webkit]": "timing"})
    nodeids = ["apps/test_x.py::test_flaky[webkit]", "apps/test_x.py::test_flaky[chromium]"]

    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", "v9.9.9")
    config, items, deselected = _collection(nodeids)
    previous_schema.pytest_collection_modifyitems(config, items)
    assert [item.nodeid for item in items] == ["apps/test_x.py::test_flaky[chromium]"]
    assert [item.nodeid for item in deselected] == ["apps/test_x.py::test_flaky[webkit]"]

    for release in ("v9.9.8", ""):
        monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", release)
        config, items, deselected = _collection(nodeids)
        previous_schema.pytest_collection_modifyitems(config, items)
        assert [item.nodeid for item in items] == nodeids
        assert deselected == []


def test_runtime_lanes_partition_every_case_without_dropping_heavy_or_schema_tests(monkeypatch):
    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", "v0.10.0")
    docker = [
        "apps/core/tests/test_deployment_helpers.py::test_real_postgres_restore_and_failed_swap",
        "apps/datasources/tests/test_materialize_live.py::test_materialized_source_queries_itest_database[postgres]",
        "apps/datasources/tests/test_materialize_live.py::test_materialized_source_queries_itest_database[mysql]",
        "apps/assistant/tests/test_document_preview.py::test_real_bwrap_sandbox_renders_analysis_document",
        "apps/assistant/tests/test_private_preview_browser.py::test_mobile_real_installed_renderer_drafts_and_discard",
        "apps/assistant/tests/test_preview_process.py::test_real_fixed_entrypoint_native_data_and_safe_rejection",
        "apps/assistant/tests/test_preview_process.py::test_known_spawn_failure_does_not_claim_a_live_process[FileNotFoundError]",
    ]
    browser = [
        "apps/core/tests/test_deployment_helpers.py::test_upgrade_preflight",
        "apps/datasources/tests/test_materialize_live.py::test_other_case",
        "apps/reports/tests/test_metrics_detail_browser.py::test_retained_dates[webkit]",
        "apps/reports/tests/test_large_query.py::test_heavy_query_bound",
        "apps/core/tests/test_schema.py::test_previous_model_writes",
        "apps/assistant/tests/test_document_preview.py::test_other_document_case",
        "apps/assistant/tests/test_private_preview_browser.py::test_other_browser_case",
    ]
    nodeids = docker + browser
    for lane, expected in (("all", nodeids), ("docker", docker), ("browser", browser)):
        config, items, deselected = _collection(nodeids, lane)
        previous_schema.pytest_collection_modifyitems(config, items)
        assert [item.nodeid for item in items] == expected
        assert {item.nodeid for item in deselected} == set(nodeids) - set(expected)


def test_browser_shards_partition_frozen_cases_and_explicit_retries(monkeypatch, tmp_path):
    from frozen_assertions import DELIVERY_NODE, KNOWN, RENEWAL_NODE, UPLOAD_NODE

    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", "v0.13.0")

    expected = {
        "browser-1": [
            RENEWAL_NODE,
            "apps/alerts/tests/test_forms_browser.py::test_edit[webkit]",
        ],
        "browser-2": [
            *KNOWN["v0.13.0"],
            UPLOAD_NODE,
            DELIVERY_NODE,
            "apps/future_app/tests/test_schema.py::test_db[heavy]",
        ],
        "docker": [*sorted(previous_schema.DOCKER_HOST_TESTS),
                   "apps/assistant/tests/test_preview_process.py::test_real_fixed_entrypoint_native_data_and_safe_rejection"],
    }
    nodeids = expected["docker"] + expected["browser-2"] + expected["browser-1"]

    def selected(lane, nodes):
        config, items, deselected = _collection(nodes, lane)
        config.rootpath = tmp_path
        previous_schema.pytest_collection_modifyitems(config, items)
        routed = [item.nodeid for item in items]
        assert {item.nodeid for item in deselected} == set(nodes) - set(routed)
        for node in nodes:
            app = node.split("/")[1]
            ignored = previous_schema.pytest_ignore_collect(tmp_path / "apps" / app, config)
            if node in routed:
                assert ignored is None
            if lane in previous_schema.BROWSER_SHARDS and node not in expected["docker"]:
                assert bool(ignored) == (node not in routed)
        return routed

    first, second, docker = (selected(lane, nodeids) for lane in expected)
    assert (first, second, docker) == tuple(expected.values())
    assert set(first).isdisjoint(second)
    assert set(first + second) == set(selected("browser", nodeids))
    assert set(first + second).isdisjoint(docker)
    assert set(first + second + docker) == set(selected("all", nodeids))
    # Explicit retry/baseline node arguments must obey the same routing even
    # when pytest does not call pytest_ignore_collect for their parent paths.
    assert selected("browser-1", [RENEWAL_NODE]) == [RENEWAL_NODE]
    assert selected("browser-2", [RENEWAL_NODE]) == []
    assert selected("browser-2", [UPLOAD_NODE, DELIVERY_NODE]) == [UPLOAD_NODE, DELIVERY_NODE]
    assert selected("browser-2", list(KNOWN["v0.13.0"])) == list(KNOWN["v0.13.0"])


@pytest.mark.parametrize("lane", ["browser", *previous_schema.BROWSER_SHARDS, "docker"])
def test_frozen_flakes_still_apply_with_runtime_routing(monkeypatch, lane):
    docker = "apps/core/tests/test_deployment_helpers.py::test_real_postgres_restore_and_failed_swap"
    flaky = "apps/test_x.py::test_flaky[webkit]"
    healthy = "apps/test_x.py::test_flaky[chromium]"
    monkeypatch.setitem(previous_schema.FROZEN_RELEASE_FLAKES, "v9.9.9", {flaky: "timing"})
    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", "v9.9.9")
    config, items, deselected = _collection([docker, flaky, healthy], lane)
    previous_schema.pytest_collection_modifyitems(config, items)
    expected = {"docker": [docker], "browser": [healthy], "browser-2": [healthy]}
    assert [item.nodeid for item in items] == expected.get(lane, [])
    assert flaky in [item.nodeid for item in deselected]


def test_frozen_ui_exception_requires_same_failure_and_passing_current_case(tmp_path):
    import frozen_assertions as ui

    node = next(iter(ui.KNOWN["v0.13.0"]))
    path, name = node.split("::")
    line, *messages = ui.KNOWN["v0.13.0"][node]
    location = f"{path}:{line}: AssertionError"

    def report(filename, outcome, text=location, message=" ".join(messages)):
        root = ET.Element("testsuite")
        case = ET.SubElement(root, "testcase", classname=path[:-3].replace("/", "."), name=name)
        if outcome:
            ET.SubElement(case, outcome, message=message).text = text
        target = tmp_path / filename
        ET.ElementTree(root).write(target)
        return target

    upgraded = report("upgraded", "failure")
    original = report("original", "failure")
    assert ui.confirmed("v0.13.0", upgraded, original) == [node]
    with pytest.raises(ValueError):
        ui.confirmed("v0.13.1", upgraded, original)
    for result in (report("clean", None), report("different", "failure", message="different assertion"),
                   report("sql", "failure", text="ProgrammingError"), report("teardown", "error")):
        with pytest.raises(ValueError):
            ui.confirmed("v0.13.0", upgraded, result)
        with pytest.raises(ValueError):
            ui.confirmed("v0.13.0", result, original)
    ui.require_current([node], report("current", None))
    for outcome in ("failure", "error", "skipped"):
        with pytest.raises(ValueError):
            ui.require_current([node], report("current", outcome))


RENEWAL = ("apps/assistant/tests/test_source_confirmation_browser.py::"
           "test_renewal_recovery_waits_for_matching_new_review")
BUSY = "apps.assistant.source_review.ReviewBusy: Private review storage is busy; retry later."
LOCK_TRACE = f"""    expect(page.locator('#publicationFiles li')).to_have_count(2)
>       unrelated = private_review()  # Another browser's different-audience review.
                    ^^^^^^^^^^^^^^^^

apps/assistant/tests/test_source_confirmation_browser.py:296:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
apps/assistant/tests/test_source_confirmation_browser.py:289: in private_review
    return source_review.create_review(w, r, selected_paths=[f['path'] for f in FILES],
apps/assistant/source_review.py:189: in create_review
    return _create_review(source, revision, selected_paths=selected_paths, slug=slug, audience=audience,
/usr/lib/python3.12/contextlib.py:81: in inner
    return func(*args, **kwds)
apps/assistant/source_review.py:195: in _create_review
    _lock_scope()
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

    def _lock_scope():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_xact_lock(%s, 0)', [work.LOCK_NAMESPACE])
            if not cursor.fetchone()[0]:
>               raise ReviewBusy('Private review storage is busy; retry later.')
E               {BUSY}

apps/assistant/source_review.py:47: ReviewBusy"""


@pytest.fixture
def frozen_report(tmp_path):
    def report(filename, *rows):
        root = ET.Element("testsuite")
        for node, outcome, message, trace in rows:
            path, name = node.split("::")
            case = ET.SubElement(root, "testcase", classname=path[:-3].replace("/", "."), name=name)
            if outcome:
                ET.SubElement(case, outcome, message=message).text = trace
        target = tmp_path / filename
        ET.ElementTree(root).write(target)
        return target

    return report


@pytest.mark.parametrize("classname, name, node", [
    ("apps.runner.tests.test_executor", "test_completion",
     "apps/runner/tests/test_executor.py::test_completion"),
    ("apps.runner.tests.test_executor.TestCompletionAndTimeouts",
     "test_broker_cleanup_exception_does_not_prevent_stop",
     "apps/runner/tests/test_executor.py::TestCompletionAndTimeouts::"
     "test_broker_cleanup_exception_does_not_prevent_stop"),
    ("apps.runner.tests.test_executor.TestCompletionAndTimeouts.TestNested",
     "test_completion[value.with.dots/path::part]",
     "apps/runner/tests/test_executor.py::TestCompletionAndTimeouts::TestNested::"
     "test_completion[value.with.dots/path::part]"),
])
def test_frozen_junit_preserves_class_and_parameter_selectors(tmp_path, classname, name, node):
    import frozen_assertions as verifier

    root = ET.Element("testsuite")
    case = ET.SubElement(root, "testcase", classname=classname, name=name)
    report = tmp_path / "upgraded.xml"
    ET.SubElement(case, "failure", message="unexpected failure").text = "AssertionError"
    ET.ElementTree(root).write(report)
    assert list(verifier.failed_cases(report)) == [node]
    # Correcting a selector must not make an unknown failure acceptable.
    with pytest.raises(ValueError, match="Unknown frozen failure"):
        verifier.confirmed("v0.14.0", report, report)
    case.remove(case.find("failure"))
    ET.ElementTree(root).write(report)
    verifier.require_current([node], report)
    with pytest.raises(ValueError, match="current-branch"):
        verifier.require_current([node.replace("test_executor.py", "test_other.py")], report)


@pytest.mark.parametrize("original_hit_race", [False, True])
def test_frozen_renewal_requires_upgraded_retry_and_current_pass(frozen_report, original_hit_race):
    import frozen_assertions as verifier

    release = "v0.13.0"
    busy = (RENEWAL, "failure", BUSY, LOCK_TRACE)
    passed = (RENEWAL, None, "", "")
    known_node = "apps/core/tests/test_startup_imports.py::test_web_and_worker_startup_do_not_load_pandas"
    known_failure = (
        known_node, "failure", "loaded at startup: pandas,numpy; assert 'pandas,numpy' == ''",
        "apps/core/tests/test_startup_imports.py:43: AssertionError",
    )
    upgraded = frozen_report("upgraded", busy, known_failure)
    original = frozen_report("original", busy if original_hit_race else passed, known_failure)
    retry = frozen_report("retry", passed)
    assert verifier.retry_nodes(release, verifier.failed_cases(upgraded)) == [RENEWAL]
    nodes = verifier.confirmed(release, upgraded, original, retry)
    assert nodes == [RENEWAL, known_node]
    known_passed = (known_node, None, "", "")
    verifier.require_current(nodes, frozen_report("current", passed, known_passed))
    for current in (frozen_report("current-missing", known_passed),
                    frozen_report("current-failed", busy, known_passed)):
        with pytest.raises(ValueError, match="current-branch"):
            verifier.require_current(nodes, current)

    for bad_retry in (None, frozen_report("retry-failed", busy),
                      frozen_report("retry-skipped", (RENEWAL, "skipped", "", "")),
                      frozen_report("retry-extra", passed, known_passed),
                      frozen_report("retry-missing")):
        with pytest.raises(ValueError, match="upgraded-schema retry must pass"):
            verifier.confirmed(release, upgraded, original, bad_retry)

    with pytest.raises(ValueError, match="did not reproduce"):
        verifier.confirmed(release, upgraded, frozen_report("original-mismatch", passed, known_passed), retry)


@pytest.mark.parametrize(("release", "node", "message", "trace"), [
    ("v0.13.1", RENEWAL, BUSY, LOCK_TRACE),
    ("v0.13.0", RENEWAL + "_other", BUSY, LOCK_TRACE),
    ("v0.13.0", RENEWAL, "TimeoutError: Page.wait_for_function", LOCK_TRACE),
    ("v0.13.0", RENEWAL, BUSY, LOCK_TRACE.replace(":296:", ":300:")),
    ("v0.13.0", RENEWAL, BUSY, LOCK_TRACE.replace("pg_try_advisory_xact_lock", "pg_advisory_xact_lock")),
    ("v0.13.0", RENEWAL, BUSY, LOCK_TRACE.replace(":47: ReviewBusy", ":48: ReviewBusy")),
])
def test_frozen_renewal_retry_is_limited_to_exact_release_node_and_trace(frozen_report, release, node, message, trace):
    import frozen_assertions as verifier

    upgraded = frozen_report("upgraded", (node, "failure", message, trace))
    assert verifier.retry_nodes(release, verifier.failed_cases(upgraded)) == []
    with pytest.raises(ValueError, match="Unknown frozen failure"):
        verifier.confirmed(release, upgraded, upgraded)


@pytest.mark.parametrize("outcome", ["failure", "skipped", "error"])
def test_frozen_renewal_rejects_other_original_schema_outcomes(frozen_report, outcome):
    import frozen_assertions as verifier

    upgraded = frozen_report("upgraded", (RENEWAL, "failure", BUSY, LOCK_TRACE))
    original = frozen_report("original", (RENEWAL, outcome, "ProgrammingError", "column does not exist"))
    retry = frozen_report("retry", (RENEWAL, None, "", ""))
    with pytest.raises(ValueError, match="original-schema race result|test error"):
        verifier.confirmed("v0.13.0", upgraded, original, retry)


UPLOAD = (
    "apps/reports/tests/test_registry_browser.py::test_developer_can_upload_and_replace_studio_file",
    "failure",
    'playwright._impl._errors.TimeoutError: Timeout 30000ms exceeded while waiting for event "filechooser"\n'
    '=========================== logs ===========================\n'
    'waiting for event "filechooser"\n'
    '============================================================',
    """
                    upload = budget.get_by_label("Upload", exact=False)
                    upload.focus()
>                   with page.expect_file_chooser() as chooser:

apps/reports/tests/test_registry_browser.py:160:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
/tmp/previous-venv/lib/python3.12/site-packages/playwright/_impl/_sync_base.py:85: in __exit__
    self._event.value
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
>           raise exception
E           playwright._impl._errors.TimeoutError: Timeout 30000ms exceeded while waiting for event "filechooser"

/tmp/previous-venv/lib/python3.12/site-packages/playwright/_impl/_sync_base.py:59: TimeoutError""",
)
DELIVERY = (
    "apps/reports/tests/test_delivery_drawer_browser.py::"
    "test_close_reopen_invalidates_old_recipient_read_and_closes_popovers[webkit]",
    "failure",
    'AssertionError: Locator expected to be enabled\nActual value: None\nError: element(s) not found \n'
    'Call log:\n  - Expect "to_be_enabled" with timeout 5000ms\n'
    '  - waiting for locator("#rdwFormWrap button[type=submit]")\n\nAria snapshot:\n'
    '- button "First report"\n- button "Second report"\n- dialog "Deliveries":\n'
    '  - heading "Deliveries" [level=2]\n  - text: first\n  - button "Close": ×\n'
    '  - heading "Scheduled delivery" [level=3]\n'
    '  - text: Daily at 09:37 America/New_York On Saved recipients\n  - button "Edit"\n'
    '[+4 more lines; full report in element text]',
    """
browser = <Browser type=<BrowserType name=webkit executable_path=/ms-playwright/webkit-2336/pw_run.sh> version=26.5>

        page.evaluate('ReportDelivery.close()')
        behavior['hold_members'].clear()
>       edit(page)

apps/reports/tests/test_delivery_drawer_browser.py:301:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
>       expect(page.locator("#rdwFormWrap button[type=submit]")).to_be_enabled()
E       AssertionError: Locator expected to be enabled
E       Actual value: None
E       Error: element(s) not found\x20
E       Call log:
E         - Expect "to_be_enabled" with timeout 5000ms
E         - waiting for locator("#rdwFormWrap button[type=submit]")
E
E       Aria snapshot:
E       - dialog "Deliveries":
E         - heading "Scheduled delivery" [level=3]
E         - text: Daily at 09:37 America/New_York On Saved recipients
E         - button "Edit"

apps/reports/tests/test_delivery_drawer_browser.py:97: AssertionError""",
)


@pytest.mark.parametrize("race", [UPLOAD, DELIVERY], ids=["upload", "delivery"])
@pytest.mark.parametrize("same_baseline_failure", [True, False])
def test_frozen_browser_race_qualifies_with_exact_retry_and_baseline(frozen_report, race, same_baseline_failure):
    import frozen_assertions as verifier

    node = race[0]
    passed = (node, None, "", "")
    upgraded = frozen_report("upgraded", race)
    original = frozen_report("original", race if same_baseline_failure else passed)
    retry = frozen_report("retry", passed)
    assert verifier.retry_nodes("v0.13.0", verifier.failed_cases(upgraded)) == [node]
    assert verifier.confirmed("v0.13.0", upgraded, original, retry) == [node]
    verifier.require_current([node], frozen_report("current", passed))


@pytest.mark.parametrize(("race", "field", "old", "new"), [
    (UPLOAD, 0, "studio_file", "studio_file_other"),
    (UPLOAD, 2, '"filechooser"', '"response"'),
    (UPLOAD, 2, "playwright._impl._errors.TimeoutError:", "ProgrammingError: column does not exist:"),
    (UPLOAD, 3, ":160:", ":162:"),
    (UPLOAD, 3, ":59: TimeoutError", ":60: TimeoutError"),
    (UPLOAD, 3, "expect_file_chooser()", "expect_response()"),
    (DELIVERY, 0, "[webkit]", "[chromium]"),
    (DELIVERY, 3, "name=webkit", "name=chromium"),
    (DELIVERY, 2, "Actual value: None", "Actual value: disabled"),
    (DELIVERY, 2, "Error: element(s) not found", "Error: permission denied"),
    (DELIVERY, 2, "#rdwFormWrap", "#otherForm"),
    (DELIVERY, 3, ":301:", ":311:"),
    (DELIVERY, 3, ":97: AssertionError", ":98: AssertionError"),
    (DELIVERY, 3, "hold_members'].clear()", "hold_members'].add('first')"),
    (DELIVERY, 3, "heading \"Scheduled delivery\"", "heading \"Permission denied\""),
], ids=[
    "upload-other-node", "upload-response-timeout", "upload-schema-error", "upload-call-site",
    "upload-playwright-line", "upload-other-phase", "delivery-chromium-node", "delivery-chromium-trace", "delivery-disabled",
    "delivery-permission", "delivery-other-form", "delivery-call-site", "delivery-helper-line",
    "delivery-other-phase", "delivery-no-schedule",
])
def test_frozen_browser_race_rejects_mismatched_fingerprints(frozen_report, race, field, old, new):
    import frozen_assertions as verifier

    wrong = list(race)
    assert old in wrong[field]
    wrong[field] = wrong[field].replace(old, new)
    node = race[0]
    upgraded = frozen_report("upgraded", race)
    mismatch = frozen_report("mismatch", wrong)
    retry = frozen_report("retry", (node, None, "", ""))
    assert verifier.retry_nodes("v0.13.0", verifier.failed_cases(mismatch)) == []
    assert verifier.retry_nodes("v0.13.1", verifier.failed_cases(upgraded)) == []
    with pytest.raises(ValueError, match="Unknown frozen failure"):
        verifier.confirmed("v0.13.0", mismatch, mismatch)
    with pytest.raises(ValueError, match="original-schema race result|exactly the failing"):
        verifier.confirmed("v0.13.0", upgraded, mismatch, retry)


def test_frozen_races_require_exact_junit_coverage_when_combined(frozen_report):
    import frozen_assertions as verifier

    release = "v0.13.0"
    known = (
        "apps/core/tests/test_startup_imports.py::test_web_and_worker_startup_do_not_load_pandas",
        "failure", "loaded at startup: pandas,numpy; assert 'pandas,numpy' == ''",
        "apps/core/tests/test_startup_imports.py:43: AssertionError",
    )
    races = ((RENEWAL, "failure", BUSY, LOCK_TRACE), UPLOAD, DELIVERY)
    passes = [(row[0], None, "", "") for row in races]
    known_passed = (known[0], None, "", "")
    upgraded = frozen_report("upgraded", *races, known)
    retry = frozen_report("retry", *passes)
    original = frozen_report("original", races[0], passes[1], DELIVERY, known)
    assert verifier.retry_nodes(release, verifier.failed_cases(upgraded)) == sorted(row[0] for row in races)
    nodes = verifier.confirmed(release, upgraded, original, retry)
    assert nodes == sorted([*(row[0] for row in races), known[0]])
    verifier.require_current(nodes, frozen_report("current", *passes, known_passed))

    extra = ("apps/tests/test_extra.py::test_extra", None, "", "")
    for rows in ([passes[0], passes[1]], [*passes, extra], [*passes, passes[2]]):
        with pytest.raises(ValueError):
            verifier.confirmed(release, upgraded, original, frozen_report("wrong-retry", *rows))
        with pytest.raises(ValueError):
            verifier.confirmed(release, upgraded, frozen_report("wrong-original", known, *rows), retry)
        with pytest.raises(ValueError):
            verifier.require_current(nodes, frozen_report("wrong-current", known_passed, *rows))

    for outcome in ("failure", "skipped", "error"):
        bad = (DELIVERY[0], outcome, "ProgrammingError: column does not exist", "")
        with pytest.raises(ValueError):
            verifier.confirmed(release, upgraded, original, frozen_report("bad-retry", *passes[:2], bad))
        with pytest.raises(ValueError):
            verifier.confirmed(release, upgraded, frozen_report("bad-original", known, *passes[:2], bad), retry)
        with pytest.raises(ValueError):
            verifier.require_current(nodes, frozen_report("bad-current", known_passed, *passes[:2], bad))


def test_frozen_http_fixture_runs_before_its_collection_time_deadline(monkeypatch):
    nodes = ["apps/other.py::first", "apps/assistant/tests/test_remote_verify_http.py::test_reject",
             "apps/other.py::second", "apps/assistant/tests/test_remote_verify_http.py::test_accept"]
    for release, order in (("v0.13.0", [1, 3, 0, 2]), ("v0.13.1", [0, 1, 2, 3])):
        monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", release)
        config, items, deselected = _collection(nodes, "browser")
        previous_schema.pytest_collection_modifyitems(config, items)
        assert [item.nodeid for item in items] == [nodes[i] for i in order]
        assert not deselected


def test_schema_lane_keeps_orm_and_api_tests_while_excluding_browser_and_host_suites(monkeypatch, tmp_path):
    monkeypatch.setenv("TRELLUM_PREVIOUS_RELEASE", "v0.15.1")
    schema_nodes = [
        "apps/core/tests/test_schema.py::test_previous_model_writes",
        "apps/reports/tests/test_audiences.py::test_legacy_insert",
        "apps/assistant/tests/test_source_access.py::test_tenant_isolation",
    ]
    excluded_nodes = [
        "apps/reports/tests/test_delivery_drawer_browser.py::test_close_reopen[webkit]",
        "apps/reports/tests/test_portal_mobile_runtime.py::test_mobile_picker[chromium]",
        "apps/core/tests/test_startup_imports.py::test_web_and_worker_startup_do_not_load_pandas",
        "apps/assistant/tests/test_preview_process.py::test_real_fixed_entrypoint",
        "apps/core/tests/test_deployment_helpers.py::test_real_postgres_restore_and_failed_swap",
        "apps/core/tests/portal_e2e/test_login.py::test_login",
    ]
    config, items, deselected = _collection(schema_nodes + excluded_nodes, "schema")
    config.rootpath = tmp_path
    previous_schema.pytest_collection_modifyitems(config, items)
    assert [item.nodeid for item in items] == schema_nodes
    assert [item.nodeid for item in deselected] == excluded_nodes
    assert previous_schema.pytest_ignore_collect(tmp_path / "apps/reports/tests/test_delivery_drawer_browser.py", config) is True
    assert previous_schema.pytest_ignore_collect(tmp_path / "apps/core/tests/portal_e2e", config) is True
    assert previous_schema.pytest_ignore_collect(tmp_path / "apps/reports/tests/test_audiences.py", config) is None
