"""Check the read-only lab connection against the workbook oracle."""

import argparse
import json
from decimal import Decimal
from pathlib import Path

import vertica_python
from vertica_python.errors import QueryError


def verify(state, *, today=False):
    config = json.loads((state / "connection.json").read_text())
    oracle = json.loads((state / "oracle.json").read_text())
    config["tlsmode"] = config.pop("tls_mode")
    with vertica_python.connect(**config, connection_timeout=5) as connection:
        cursor = connection.cursor()
        cursor.execute("SELECT VERSION()")
        print(cursor.fetchone()[0])
        if today:
            cursor.execute("SELECT CURRENT_DATE")
            if cursor.fetchone()[0].isoformat() != oracle["as_of"]:
                raise ValueError("The warehouse's current date differs from the workbook oracle.")
        cursor.execute(
            "SELECT business_date, gross_revenue_gbp, net_revenue_gbp, transaction_lines "
            "FROM zz_commerce.daily_sales ORDER BY business_date"
        )
        actual = {
            day.isoformat(): (gross, net, count) for day, gross, net, count in cursor.fetchall()
        }
        expected = {
            day: (Decimal(row["gross_revenue_gbp"]), Decimal(row["net_revenue_gbp"]), row["transaction_lines"])
            for day, row in oracle["daily"].items()
        }
        if actual != expected:
            raise ValueError(f"SQL and workbook totals differ: {actual!r} != {expected!r}")
        cursor.execute(
            "SELECT COUNT(DISTINCT table_name), COUNT(*) FROM v_catalog.columns "
            "WHERE table_schema = 'aa_warehouse'"
        )
        tables, columns = cursor.fetchone()
        if tables != 105 or columns != 2100:
            raise ValueError(f"Unexpected decoy counts: {tables} tables and {columns} columns")
        try:
            cursor.execute("SELECT * FROM retail_private.restricted_sales LIMIT 1")
        except QueryError as exc:
            if "Insufficient privilege" not in str(exc):
                raise
        else:
            raise ValueError("Reader can query the restricted view")
    gross, net, count = actual[oracle["as_of"]]
    print(f"{oracle['as_of']}: GBP {gross} gross, GBP {net} net across {count} lines")
    print(f"Checked {len(actual)} days, {tables} decoy tables, {columns} decoy columns, and the denied view")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("--today", action="store_true", help="Require the live database date to match the browser scenario.")
    args = parser.parse_args()
    verify(args.state, today=args.today)
