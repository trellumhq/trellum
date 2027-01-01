"""Check or sample one country and day in a Google Play Store Performance report."""

import argparse
import os
import re
import signal
import stat
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from trellum.data.firebase_analytics import MAX_INPUT, TIMEOUT
from trellum.data.google_play import (
    BUCKET_LOCATION,
    COUNT,
    COUNTRY,
    DAY,
    MAX_REPORT,
    PACKAGE,
    GooglePlayError as ProofError,
    download_report,
    report_rows,
)


class ProofArguments(argparse.ArgumentParser):
    def error(self, message):
        super().error("invalid arguments; see --help")


def read_private(path, label, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError
            result = source.read(limit + 1)
        if len(result) <= limit:
            return result
    except (OSError, ValueError):
        pass
    raise ProofError(f"Invalid {label} file. Use a private, owner-only regular file within the size limit.")


def report_row(payload, package, day, country):
    """Return (visitors, acquisitions), or None for an absent matching row."""
    result = None
    for row_day, region, visitors, acquisitions in report_rows(payload, package, day):
        if (row_day, region) == (day, country):
            result = visitors, acquisitions
    return result


def report_sample(payload, package, month):
    populated_rows = (row for row in report_rows(payload, package, month) if row[2] > 0)
    return min(populated_rows, key=lambda row: (-row[2], row[0], row[1]), default=None)


def deadline_expired(signum, frame):
    raise ProofError("The Google HTTPS request exceeded its deadline.")


def main(argv=None):
    parser = ProofArguments(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", type=Path, help="Local monthly country CSV")
    source.add_argument("--bucket-file", type=Path, help="Private file containing the Play Console report bucket name")
    parser.add_argument("--credentials-file", type=Path, help="Private service account JSON for the bucket")
    app = parser.add_mutually_exclusive_group(required=True)
    app.add_argument("--package", help="Published app package name")
    app.add_argument("--package-file", type=Path, help="Private file containing the published app package name")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--day", help="Day to check (YYYY-MM-DD), which also selects the report month")
    selection.add_argument("--sample-month", help="Month to sample (YYYY-MM) for manual comparison")
    parser.add_argument("--country", help="Two-letter uppercase country code for --day")
    parser.add_argument("--expected-visitors")
    parser.add_argument("--expected-acquisitions")
    args = parser.parse_args(argv)
    expected = args.expected_visitors, args.expected_acquisitions
    if (bool(args.bucket_file) != bool(args.credentials_file)
            or (args.day is not None and not re.fullmatch(COUNTRY, args.country or ""))
            or (args.sample_month is not None and (args.country is not None or any(
                count is not None for count in expected
            )))
            or any(count is not None and not re.fullmatch(COUNT, count) for count in expected)):
        parser.error("invalid input combination")
    try:
        day_input = args.day if args.day is not None else f"{args.sample_month}-01"
        if not re.fullmatch(DAY, day_input):
            raise ValueError
        day = date.fromisoformat(day_input)
    except ValueError:
        parser.error("invalid day or month")

    try:
        package = args.package
        if args.package_file:
            try:
                package = read_private(args.package_file, "app package", 256).decode("ascii").strip()
            except UnicodeError:
                raise ProofError("Invalid app package file.") from None
        if len(package) > 255 or not re.fullmatch(PACKAGE, package):
            parser.error("invalid app package")
        if args.csv:
            payload = read_private(args.csv, "report CSV", MAX_REPORT)
        else:
            bucket_bytes = read_private(args.bucket_file, "report bucket", 4096)
            key_bytes = read_private(args.credentials_file, "service account credentials", MAX_INPUT)
            try:
                bucket_location = bucket_bytes.decode("ascii").strip()
                credentials_json = key_bytes.decode("utf-8")
            except UnicodeError:
                raise ProofError("Invalid report bucket or service account credentials file.") from None
            match = re.fullmatch(BUCKET_LOCATION, bucket_location)
            if not match:
                raise ProofError("Use the Play Console report bucket name or gs:// location in the bucket file.")
            bucket = match["bucket"] or match["gs_bucket"]
            handler = signal.signal(signal.SIGALRM, deadline_expired)
            signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
            try:
                payload = download_report(credentials_json, bucket, package, day)
            except ImportError:
                raise ProofError("Install google-auth for the opt-in live proof.") from None
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, handler)
        if args.sample_month is not None:
            sample = report_sample(payload, package, day)
            if sample is None:
                raise ProofError("No country and day with positive visitors in the report.")
            sample_day, country, visitors, acquisitions = sample
            print(f"Date: {sample_day}, Country: {country}, Visitors: {visitors}, Acquisitions: {acquisitions}")
            return 0
        counts = report_row(payload, package, day, args.country)
        if counts is None:
            raise ProofError("No matching country and day in the report.")
        if any(value is not None and int(value) != count for value, count in zip(expected, counts)):
            raise ProofError("The row differs from the expected counts.")
    except ProofError as error:
        print(error, file=sys.stderr)
        return 1

    checks = [name for name, value in zip(("visitors", "acquisitions"), expected) if value is not None]
    if checks:
        print(f"Matching row verified against expected {' and '.join(checks)}.")
    else:
        print("Matching report row found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
