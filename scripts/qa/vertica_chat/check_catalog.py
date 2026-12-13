"""Probe governed Vertica discovery and reads against the local retail QA fixture."""

import argparse
import json
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

TARGET = "zz_commerce.daily_sales"
DENIED = "retail_private.restricted_sales"
MULTIPLE = "zz_commerce.fulfillment_batches"
COLUMNS = ["business_date", "gross_revenue_gbp", "net_revenue_gbp", "transaction_lines"]


def check_day_lookup(engine, info, oracle, day, bounds):
    """Check all three cardinalities through the governed Vertica executor."""
    from apps.assistant.source_day_lookup import lookup_sql

    observed = sorted(date.fromisoformat(value) for value in oracle["daily"])
    absent = next(
        prior + timedelta(days=1)
        for prior, following in zip(observed, observed[1:])
        if (following - prior).days > 1
    ).isoformat()

    def read(relation, column, selected_day):
        sql = lookup_sql({
            "relation": relation, "date_column": "business_date",
            "measure_column": column, "day": selected_day,
        })
        result = engine.execute_query(info, sql, [relation], **{**bounds, "max_rows": 2})
        if result["columns"] != ["business_date", column] or result["truncated"]:
            raise ValueError("Unexpected bounded day lookup evidence.")
        return result["rows"]

    expected = oracle["daily"][day]
    count_zero = read(MULTIPLE, "day_amount_gbp", absent)
    count_one = read(TARGET, "net_revenue_gbp", day)
    count_two = read(MULTIPLE, "day_amount_gbp", day)
    gross = Decimal(expected["gross_revenue_gbp"])
    net = Decimal(expected["net_revenue_gbp"])
    return {
        "day_lookup_zero": count_zero == [],
        "day_lookup_one": [(value_day, Decimal(amount)) for value_day, amount in count_one] == [(day, net)],
        "day_lookup_multiple": len(count_two) == 2 and all(value_day == day for value_day, _ in count_two)
        and sorted(Decimal(amount) for _, amount in count_two) == sorted([gross, gross - net]),
    }


def check(args, report):
    # Load the selected checkout before importing the framework. Its executor
    # then launches its own isolated client from the same package.
    sys.path.insert(0, str(args.checkout.resolve()))
    from trellum.data.assistant_sql import QueryRejected, executor_for

    info = json.loads((args.state / "connection.json").read_text())
    if (info["host"], info["database"], info["user"]) != ("127.0.0.1", "trellumqa", "qa_reader"):
        raise ValueError("Expected the loopback Trellum QA reader.")
    oracle = json.loads((args.state / "oracle.json").read_text())
    day = date.fromisoformat(oracle["as_of"]).isoformat()
    expected = oracle["daily"][day]

    engine = executor_for("vertica")
    bounds = {"timeout_seconds": 25, "max_rows": 20, "max_bytes": 65536}
    results = report["checks"]

    # Give the unfiltered read room to reach its internal catalog cap.
    unfiltered = engine.describe_source(
        info, ["*"], **{**bounds, "max_rows": 2500, "max_bytes": 4 * 1024 * 1024},
    )
    results["unfiltered"] = {
        "truncated": unfiltered["truncated"],
        "rows": len(unfiltered["rows"]),
        "later_view_visible": any(".".join(row[:2]) == TARGET for row in unfiltered["rows"]),
    }

    def lookup(term, grants=None):
        return engine.describe_source(info, grants or ["*"], search=term, **bounds)

    if args.baseline:
        try:
            lookup(TARGET)
        except TypeError as exc:
            if "unexpected keyword argument 'search'" not in str(exc):
                raise
            results["catalog_search"] = "unsupported"
        else:
            results["catalog_search"] = "unexpectedly_supported"
    else:
        def hits(result):
            return [(f"{schema}.{name}", column) for schema, name, column, _, _ in result["rows"]]

        by_relation = lookup(TARGET.upper())
        by_column = lookup(f"{TARGET}.NET_REVENUE_GBP")
        exact_grant = lookup("revenue", [TARGET])
        by_words = lookup("gross revenue")
        results["qualified_relation"] = hits(by_relation) == [(TARGET, column) for column in COLUMNS] and not by_relation["truncated"]
        results["qualified_column"] = hits(by_column) == [(TARGET, "net_revenue_gbp")] and not by_column["truncated"]
        results["natural_terms"] = hits(by_words) == [
            (TARGET, "gross_revenue_gbp"),
            ("zz_commerce.sales_across_all_days", "gross_revenue_gbp"),
        ] and not by_words["truncated"]
        results["exact_grant"] = hits(exact_grant) == [(TARGET, col) for col in COLUMNS[1:3]] and not exact_grant["truncated"]
        for label, term, grants in (
            ("no_match", "missing_catalog_term", None),
            ("not_visible_to_reader", DENIED, None),
            ("literal_percent_underscore", "%_", None),
            ("outside_exact_grant", TARGET, ["zz_commerce.sales_across_all_days"]),
        ):
            result = lookup(term, grants)
            results[label] = result["rows"] == [] and not result["truncated"]

    sql = f"SELECT {', '.join(COLUMNS)} FROM {TARGET} WHERE business_date = DATE '{day}'"
    result = engine.execute_query(info, sql, [TARGET], **bounds)
    results["oracle_match"] = False
    if result["columns"] == COLUMNS and len(result["rows"]) == 1 and not result["truncated"]:
        actual_day, gross, net, count = result["rows"][0]
        results["oracle_match"] = (
            actual_day == day and Decimal(gross) == Decimal(expected["gross_revenue_gbp"])
            and Decimal(net) == Decimal(expected["net_revenue_gbp"])
            and count == expected["transaction_lines"]
        )

    for label, query, grants in (
        ("outside_exact_grant_query", sql, ["zz_commerce.sales_across_all_days"]),
        ("denied_relation_query", f"SELECT * FROM {DENIED}", [DENIED]),
    ):
        try:
            engine.execute_query(info, query, grants, **bounds)
        except QueryRejected:
            results[label] = True
        else:
            results[label] = False

    if not args.baseline:
        results.update(check_day_lookup(engine, info, oracle, day, bounds))

    browsed = results["unfiltered"]
    return (
        browsed["truncated"] and browsed["rows"] == 2000 and not browsed["later_view_visible"]
        and all(value is True for key, value in results.items() if key not in {"unfiltered", "catalog_search"})
        and (not args.baseline or results["catalog_search"] == "unsupported")
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path, help="Local Vertica QA state directory")
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--baseline", action="store_true", help="Expect the released executor to lack catalog search")
    args = parser.parse_args()
    report = {"mode": "baseline" if args.baseline else "candidate", "checks": {}}
    try:
        report["passed"] = check(args, report)
    except Exception as exc:
        # Driver exceptions can carry sensitive request details.
        report.update(passed=False, error=type(exc).__name__)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
