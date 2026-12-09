"""Verify known failures from an untouched previous release against the original schema."""
import argparse
import sys
import xml.etree.ElementTree as ET


def release_cases():
    native = "apps/core/tests/test_native_page_feedback.py"
    navigation = "apps/core/tests/test_navigation_foundation.py"
    cases = {
        f"{native}::test_local_page_links_show_recoverable_feedback[0-webkit-390]": (
            101, "Locator expected to have count '0'", "Actual value: 1", '[data-console-native-pending]',
        )
    }
    # Import cost only: the frozen subprocess has already passed Django and
    # worker system checks by the time it reports these two loaded packages.
    cases["apps/core/tests/test_startup_imports.py::test_web_and_worker_startup_do_not_load_pandas"] = (
        43, "loaded at startup: pandas,numpy", "assert 'pandas,numpy' == ''",
    )
    for width in (390, 1440):
        for engine in ("chromium", "webkit"):
            cases[f"{navigation}::test_rendered_navigation_delay_guard_history_and_native_feedback[{width}-{engine}]"] = (
                116, "assert False", "'/s/demo/casino/metrics/comparison'", "'http://navigation.test/s/demo/casino/metrics'.endswith",
            )
    cases[f"{navigation}::test_real_delayed_django_metrics_destination"] = (
        327, "assert '/s/demo/casino/metrics' ==", "- /s/demo/casino/metrics/comparison", "+ /s/demo/casino/metrics",
    )
    for width in (1024, 1280, 1440, 1700):
        cases[f"apps/reports/tests/test_report_expiry_browser.py::"
              f"test_discovery_keeps_controls_in_place_with_category_overflow[{width}]"] = (
            267, "playwright._impl._errors.TimeoutError: Page.wait_for_function: Timeout 30000ms exceeded.",
        )
    return cases


KNOWN = {"v0.13.0": release_cases()}
RENEWAL_PATH = "apps/assistant/tests/test_source_confirmation_browser.py"
RENEWAL_NODE = f"{RENEWAL_PATH}::test_renewal_recovery_waits_for_matching_new_review"
REVIEW_BUSY = "apps.assistant.source_review.ReviewBusy: Private review storage is busy; retry later."
UPLOAD_PATH = "apps/reports/tests/test_registry_browser.py"
UPLOAD_NODE = f"{UPLOAD_PATH}::test_developer_can_upload_and_replace_studio_file"
FILE_CHOOSER_TIMEOUT = (
    'playwright._impl._errors.TimeoutError: Timeout 30000ms exceeded while waiting for event "filechooser"\n'
    '=========================== logs ===========================\n'
    'waiting for event "filechooser"\n'
    '============================================================'
)
DELIVERY_PATH = "apps/reports/tests/test_delivery_drawer_browser.py"
DELIVERY_NODE = f"{DELIVERY_PATH}::test_close_reopen_invalidates_old_recipient_read_and_closes_popovers[webkit]"
DELIVERY_ASSERTION = (
    'AssertionError: Locator expected to be enabled\n'
    'Actual value: None\n'
    'Error: element(s) not found \n'
    'Call log:\n'
    '  - Expect "to_be_enabled" with timeout 5000ms\n'
    '  - waiting for locator("#rdwFormWrap button[type=submit]")\n\n'
    'Aria snapshot:\n'
)


def upload_chooser_race(case):
    failure = case.find("failure")
    if failure is None or case.find("skipped") is not None or failure.get("message") != FILE_CHOOSER_TIMEOUT:
        return False
    trace = failure.text or ""
    # This frozen test launches Chromium. The chooser wait occurs after the
    # focus call and before the test checks the upload response.
    return (
        '\n                    upload = budget.get_by_label("Upload", exact=False)\n'
        '                    upload.focus()\n'
        '>                   with page.expect_file_chooser() as chooser:\n\n'
        f'{UPLOAD_PATH}:160:' in trace
        and 'playwright/_impl/_sync_base.py:85: in __exit__\n    self._event.value\n' in trace
        and trace.rstrip().endswith("playwright/_impl/_sync_base.py:59: TimeoutError")
    )


def delivery_drawer_race(case):
    failure = case.find("failure")
    if failure is None or case.find("skipped") is not None:
        return False
    # Pytest truncates long JUnit message attributes. The full traceback still
    # shows the saved schedule and Edit button in the reopened drawer.
    message = failure.get("message", "")
    trace = failure.text or ""
    return (
        message.startswith(DELIVERY_ASSERTION)
        and "browser = <Browser type=<BrowserType name=webkit " in trace
        and "        page.evaluate('ReportDelivery.close()')\n"
        "        behavior['hold_members'].clear()\n"
        ">       edit(page)\n\n"
        f"{DELIVERY_PATH}:301:" in trace
        and '>       expect(page.locator("#rdwFormWrap button[type=submit]")).to_be_enabled()\n'
        'E       AssertionError: Locator expected to be enabled\n'
        'E       Actual value: None\n'
        'E       Error: element(s) not found \n' in trace
        and '\nE         - heading "Scheduled delivery" [level=3]\n'
        'E         - text: Daily at 09:37 America/New_York On Saved recipients\n'
        'E         - button "Edit"\n' in trace
        and trace.rstrip().endswith(f"{DELIVERY_PATH}:97: AssertionError")
    )


def renewal_lock_race(case):
    failure = case.find("failure")
    if failure is None or case.find("skipped") is not None or failure.get("message") != REVIEW_BUSY:
        return False
    trace = failure.text or ""
    return (
        "\n>       unrelated = private_review()  # Another browser's different-audience review.\n" in trace
        and f"\n{RENEWAL_PATH}:296:" in trace
        and f"\n{RENEWAL_PATH}:289: in private_review\n" in trace
        and "\napps/assistant/source_review.py:189: in create_review\n" in trace
        and "\napps/assistant/source_review.py:195: in _create_review\n    _lock_scope()\n" in trace
        and "cursor.execute('SELECT pg_try_advisory_xact_lock(%s, 0)', [work.LOCK_NAMESPACE])" in trace
        and trace.rstrip().endswith(f"{REVIEW_BUSY}\n\napps/assistant/source_review.py:47: ReviewBusy")
    )


RETRY_RACES = {
    "v0.13.0": {
        RENEWAL_NODE: renewal_lock_race,
        UPLOAD_NODE: upload_chooser_race,
        DELIVERY_NODE: delivery_drawer_race,
    }
}


def retry_nodes(release, failures):
    return sorted(
        node for node, matches in RETRY_RACES.get(release, {}).items()
        if node in failures and matches(failures[node])
    )


def cases(report):
    result = {}
    for case in ET.parse(report).iter("testcase"):
        parts = case.get("classname", "").split(".")
        # python_files=test_*.py; JUnit appends nested classes to that module.
        module_end = max((i + 1 for i, part in enumerate(parts) if part.startswith("test_")), default=len(parts))
        path = "/".join(parts[:module_end]) + ".py"
        node = "::".join([path, *parts[module_end:], case.get("name", "")])
        if node in result or case.find("error") is not None:
            raise ValueError(f"Unexpected duplicate case or test error: {node}")
        result[node] = case
    return result


def failed_cases(report):
    failures = {node: case for node, case in cases(report).items() if case.find("failure") is not None}
    if not failures:
        raise ValueError("No failed tests were reported")
    return failures


def confirmed(release, upgraded, original, upgraded_retry=None):
    known = KNOWN.get(release, {})
    failures = failed_cases(upgraded)
    baseline = cases(original)
    if set(failures) != set(baseline):
        raise ValueError("Original-schema run must contain exactly the failing upgraded-schema tests")
    retries = retry_nodes(release, failures)
    if retries:
        if upgraded_retry is None or not passed_cases(retries, upgraded_retry):
            raise ValueError(f"Every upgraded-schema retry must pass: {', '.join(retries)}")
    elif upgraded_retry is not None:
        raise ValueError("Unexpected upgraded-schema retry report")

    for node in failures:
        if node in retries:
            original_case = baseline[node]
            original_failed = original_case.find("failure") is not None
            if (original_case.find("skipped") is not None
                    or (original_failed and not RETRY_RACES[release][node](original_case))):
                raise ValueError(f"Unexpected original-schema race result: {node}")
            original_result = "hit the same race" if original_failed else "passed"
            print(f"Frozen race {node}: upgraded retry passed, original run {original_result}.", file=sys.stderr)
            continue
        if node not in known:
            raise ValueError(f"Unknown frozen failure: {node}")
        line, *messages = known[node]
        location = f"{node.split('::')[0]}:{line}:"

        for case in (failures[node], baseline[node]):
            failure = case.find("failure")
            trace = "" if failure is None else failure.text or ""
            if messages[0].startswith("playwright."):
                # The timeout must come from the old sidebar geometry check
                # after the browser has already verified the report rows.
                geometry = "page.wait_for_function('(padding) => getComputedStyle(document.body).paddingLeft === padding', arg=padding)"
                at_location = (f"{geometry}\n\n{location}" in trace
                               and trace.rstrip().endswith("playwright/_impl/_connection.py:632: TimeoutError"))
            else:
                at_location = trace.rstrip().endswith(f"{location} AssertionError")
            if (not at_location or failure is None
                    or not all(message in failure.get("message", "") for message in messages)):
                raise ValueError(f"Frozen assertion did not reproduce on both schemas: {node}")
    return sorted(failures)


def passed_cases(nodes, report):
    results = cases(report)
    return set(results) == set(nodes) and all(
        case.find("failure") is None and case.find("skipped") is None for case in results.values()
    )


def require_current(nodes, report):
    if not passed_cases(nodes, report):
        raise ValueError("Every corresponding current-branch test must pass")


if __name__ == "__main__":
    if sys.argv[1] == "--failed":
        print("\n".join(sorted(failed_cases(sys.argv[2]))))
        sys.exit(0)
    if sys.argv[1] == "--retry-nodes":
        release, upgraded = sys.argv[2:]
        nodes = retry_nodes(release, failed_cases(upgraded))
        if nodes:
            print("\n".join(nodes))
        sys.exit(0)

    parser = argparse.ArgumentParser()
    parser.add_argument("release")
    parser.add_argument("upgraded")
    parser.add_argument("original")
    parser.add_argument("current", nargs="?")
    parser.add_argument("--upgraded-retry")
    args = parser.parse_args()
    nodes = confirmed(args.release, args.upgraded, args.original, args.upgraded_retry)
    if args.current:
        require_current(nodes, args.current)
    else:
        print("\n".join(nodes))
