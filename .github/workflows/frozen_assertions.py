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


def retry_node(release, failures):
    case = failures.get(RENEWAL_NODE)
    if release == "v0.13.0" and case is not None and renewal_lock_race(case):
        return RENEWAL_NODE
    return None


def cases(report):
    result = {}
    for case in ET.parse(report).iter("testcase"):
        node = case.get("classname", "").replace(".", "/") + ".py::" + case.get("name", "")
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
    renewal_retry = retry_node(release, failures)
    if renewal_retry:
        if upgraded_retry is None or not passed_cases([renewal_retry], upgraded_retry):
            raise ValueError(f"The single upgraded-schema renewal retry must pass: {renewal_retry}")
        original_case = baseline[renewal_retry]
        if (original_case.find("skipped") is not None
                or (original_case.find("failure") is not None and not renewal_lock_race(original_case))):
            raise ValueError(f"Unexpected original-schema renewal result: {renewal_retry}")
        original_result = "passed" if original_case.find("failure") is None else "hit the same ReviewBusy race"
        print(f"Frozen renewal: initial upgraded run hit ReviewBusy, upgraded retry passed, "
              f"original run {original_result}.", file=sys.stderr)
    elif upgraded_retry is not None:
        raise ValueError("Unexpected upgraded-schema retry report")

    for node in failures:
        if node == renewal_retry:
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
    if sys.argv[1] == "--retry-node":
        release, upgraded = sys.argv[2:]
        node = retry_node(release, failed_cases(upgraded))
        if node:
            print(node)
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
