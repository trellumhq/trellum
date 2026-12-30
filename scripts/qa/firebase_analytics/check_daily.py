"""Read one week's daily active users for one GA4 app stream."""

import argparse
import csv
import io
import os
import re
import signal
import stat
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from trellum.data.firebase_analytics import (
    DAYS, ID_PATTERN, MAX_INPUT, TIMEOUT, date_window,
    request_report, validate_report,
)
from trellum.data.firebase_analytics import GA4Error as ProofError

MAX_REFERENCE = 1024


class ProofArguments(argparse.ArgumentParser):
    def error(self, message):
        super().error("invalid arguments; see --help")


def read_private(path, label, pattern=None):
    message = f"Invalid {label} file. Use a private, owner-only regular file."
    try:
        # Validate permissions on the same descriptor used to read the value.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ProofError(message)
            value = source.read(MAX_INPUT + 1)
        if len(value) > MAX_INPUT:
            raise ProofError(message)
        content = value.decode("utf-8").strip()
        if pattern is not None and not re.fullmatch(pattern, content):
            raise ProofError(message)
        return content
    except (OSError, ValueError):
        raise ProofError(message) from None


def requested_dates(start, end):
    try:
        start, end, days = date_window(start, end)
        if days != DAYS:
            raise ValueError
    except (ValueError, ProofError):
        raise ProofError("Provide both dates as YYYY-MM-DD for seven consecutive days.") from None
    return start, end


def read_reference(path, start):
    if start == "9daysAgo":
        raise ProofError("Reference comparison requires explicit --start and --end dates.")
    first = date.fromisoformat(start)
    expected = {first + timedelta(days=offset) for offset in range(DAYS)}
    reference = {}
    try:
        # Open without waiting for a writer if the path names a FIFO.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError
            data = source.read(MAX_REFERENCE + 1)
        if len(data) > MAX_REFERENCE:
            raise ValueError
        rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        if next(rows, []) != ["Date", "Active users"]:
            raise ValueError
        for raw_day, count in rows:
            if re.fullmatch(r"[0-9]{8}", raw_day):
                raw_day = f"{raw_day[:4]}-{raw_day[4:6]}-{raw_day[6:]}"
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw_day):
                raise ValueError
            day = date.fromisoformat(raw_day)
            if day not in expected or day in reference or not re.fullmatch(r"[0-9]{1,19}", count):
                raise ValueError
            reference[day] = int(count)
        if reference.keys() != expected:
            raise ValueError
    except (OSError, ValueError, csv.Error):
        raise ProofError("Invalid reference CSV. Supply one count for each requested date.") from None
    if not any(reference.values()):
        raise ProofError("Reference comparison requires at least one day with active users.")
    return reference


def deadline_expired(signum, frame):
    raise ProofError("The GA4 HTTPS request exceeded its deadline.")


def main(argv=None):
    parser = ProofArguments(description=__doc__, allow_abbrev=False)
    parser.add_argument("--credentials-file", required=True, type=Path)
    parser.add_argument("--property-file", required=True, type=Path)
    parser.add_argument("--stream-file", required=True, type=Path)
    parser.add_argument("--start", help="First property-local day (YYYY-MM-DD)")
    parser.add_argument("--end", help="Last property-local day (YYYY-MM-DD)")
    parser.add_argument("--reference-csv", type=Path, help="Compare against a normalized seven-day CSV")
    args = parser.parse_args(argv)
    try:
        start, end = requested_dates(args.start, args.end)
        reference = read_reference(args.reference_csv, start) if args.reference_csv else None
        credentials_json = read_private(args.credentials_file, "service account credentials")
        property_id = read_private(args.property_file, "property ID", ID_PATTERN)
        stream_id = read_private(args.stream_file, "stream ID", ID_PATTERN)
        now = datetime.now(timezone.utc)
        handler = signal.signal(signal.SIGALRM, deadline_expired)
        signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
        try:
            report = request_report(credentials_json, property_id, stream_id, start, end)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, handler)
        zone, daily, caveats = validate_report(report, stream_id, start, now)
    except ProofError as error:
        print(error, file=sys.stderr)
        return 1

    if reference is not None:
        if caveats or not any(count for _, count in daily):
            print("GA4 result is incomplete, subject to a quality caveat, or zero-only.", file=sys.stderr)
            return 1
        mismatches = [day for day, count in daily if reference[day] != count]
        print(f"Matched days: {DAYS - len(mismatches)}/{DAYS}")
        for day in mismatches:
            print(f"Mismatch: {day}")
        return 1 if mismatches else 0

    print(f"Property time zone: {zone}")
    print("Date        Active users")
    for day, count in daily:
        value = "missing" if count is None else str(count)
        print(f"{day}  {value}")
    for caveat in caveats:
        print(caveat)
    return 0


if __name__ == "__main__":
    sys.exit(main())
