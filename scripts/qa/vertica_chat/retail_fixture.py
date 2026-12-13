"""Write a privacy-filtered UCI Online Retail load file and independent oracle."""

import argparse
import csv
import hashlib
import io
import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

ARCHIVE_SHA256 = "f5385cbb54bbebf7196389109c6b0621faab0c304e3702548165e71c84aede8b"
FIRST_SOURCE_DATE = date(2010, 12, 1)
LAST_SOURCE_DATE = date(2010, 12, 7)


def build(archive, output, as_of):
    raw = archive.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("Unexpected UCI Online Retail archive digest")
    with ZipFile(io.BytesIO(raw)) as zipped:
        workbook = load_workbook(
            io.BytesIO(zipped.read("Online Retail.xlsx")), read_only=True, data_only=True
        )
    rows = iter(workbook.active.values)
    if next(rows) != (
        "InvoiceNo", "StockCode", "Description", "Quantity",
        "InvoiceDate", "UnitPrice", "CustomerID", "Country",
    ):
        raise ValueError("Unexpected UCI Online Retail workbook columns")

    gross = defaultdict(Decimal)
    net = defaultdict(Decimal)
    counts = defaultdict(int)
    shift = as_of - LAST_SOURCE_DATE
    with (output / "retail.tsv").open("w", newline="") as file:
        writer = csv.writer(file, delimiter="|", lineterminator="\n")
        for invoice, _, _, quantity, timestamp, price, _, _ in rows:
            if not isinstance(timestamp, datetime):
                continue
            source_date = timestamp.date()
            if not FIRST_SOURCE_DATE <= source_date <= LAST_SOURCE_DATE:
                continue
            if not quantity or price is None or price <= 0:
                continue
            unit_price = Decimal(str(price))
            if unit_price != unit_price.quantize(Decimal("0.000001")):
                raise ValueError("Unit price has more fractional digits than the SQL fixture")
            cancellation = str(invoice).upper().startswith("C") or quantity < 0
            day = source_date + shift
            amount = unit_price * abs(quantity)
            if not cancellation:
                gross[day] += amount
            net[day] += -amount if cancellation else amount
            counts[day] += 1
            writer.writerow((day, abs(quantity), unit_price, int(cancellation)))
    if not (gross[as_of] > net[as_of] > 0 and min(counts) == FIRST_SOURCE_DATE + shift and max(counts) == as_of):
        raise ValueError("Fixture must distinguish gross, net and other days")
    daily = {
        str(day): {
            "source_date": str(day - shift),
            "gross_revenue_gbp": str(gross[day]),
            "net_revenue_gbp": str(net[day]),
            "transaction_lines": counts[day],
        }
        for day in sorted(counts)
    }
    oracle = {"as_of": str(as_of), "currency": "GBP", "daily": daily}
    (output / "oracle.json").write_text(json.dumps(oracle, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("as_of", type=date.fromisoformat)
    args = parser.parse_args()
    build(args.archive, args.output, args.as_of)
