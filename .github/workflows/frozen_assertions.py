"""Recognize exact non-schema assertions reproduced on both schemas by an untouched tag."""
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


def confirmed(release, upgraded, original):
    known = KNOWN.get(release, {})
    failures = failed_cases(upgraded)
    baseline = cases(original)
    if set(failures) != set(baseline):
        raise ValueError("Original-schema run must contain exactly the failing upgraded-schema tests")
    for node in failures:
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


def require_current(nodes, report):
    current = cases(report)
    if set(current) != set(nodes) or any(
        case.find("failure") is not None or case.find("skipped") is not None for case in current.values()
    ):
        raise ValueError("Every corresponding current-branch test must pass")


if __name__ == "__main__":
    if sys.argv[1] == "--failed":
        print("\n".join(sorted(failed_cases(sys.argv[2]))))
        sys.exit(0)
    nodes = confirmed(*sys.argv[1:4])
    if len(sys.argv) == 5:
        require_current(nodes, sys.argv[4])
    else:
        print("\n".join(nodes))
