# Firebase Analytics GA4 read proof

This opt-in CLI exchanges a service account assertion with Google and makes one
direct Google Analytics Data API request for daily
active users on one Firebase app's GA4 stream. It requires Python 3.11+ on
Linux with system timezone data, a Python CA trust store, and the Trellum
source checkout with `google-auth` installed. It writes the summary to stdout
and keeps no response files.

Use a GA4 property linked to your Firebase app and identify its numeric GA4
property ID and numeric app stream ID. Enable the Google Analytics Data API in
the service account's Cloud project and give the service account Viewer access
on the GA4 property. Use a downloaded Google service account JSON key. The CLI
requests the `https://www.googleapis.com/auth/analytics.readonly` scope.
Place each of the three inputs in its own owner-only
regular file outside Git with permissions such as `0600`. Use a private
directory for these files.

```sh
python scripts/qa/firebase_analytics/check_daily.py \
  --credentials-file /private/ga4/service-account.json \
  --property-file /private/ga4/property-id \
  --stream-file /private/ga4/app-stream-id
```

The default is seven consecutive days from nine through three days ago,
inclusive, in the property's timezone. For a reproducible window, pass
`--start YYYY-MM-DD --end YYYY-MM-DD` covering seven consecutive days and use
the same dates, stream and Active users metric to compare in GA4. The CLI
asks GA4 to retain zero-count rows, prints missing days as `missing`,
shows an explicit zero when GA4 returns it, and surfaces privacy threshold, sampling and other coverage caveats.
Active users are distinct per day, so one user can appear on multiple days.
A successful request with only missing days verifies access and leaves the
data comparison open.

See the [GA4 runReport reference](https://developers.google.com/analytics/devguides/reporting/data/v1/rest/v1beta/properties/runReport)
and [response metadata reference](https://developers.google.com/analytics/devguides/reporting/data/v1/rest/v1beta/ResponseMetaData).

The focused tests use synthetic responses and a mock HTTPS connection.

```sh
python -m pytest scripts/qa/firebase_analytics/test_check_daily.py
```

## Verify against a GA4 export

In GA4, use the same seven property-local dates, one app stream and Active
users grouped by Date. Export and normalize that slice to a CSV with
exactly two columns named `Date,Active users`. Use `YYYY-MM-DD` or
`YYYYMMDD` dates and nonnegative integer counts, with exactly one row for
each of the seven dates and at least one positive count. See
[the synthetic example](example_reference.csv).

Add `--start YYYY-MM-DD --end YYYY-MM-DD --reference-csv /private/ga4/daily.csv`
to the command above. The comparison prints the matched-day count and any
mismatch dates. It exits unsuccessfully for missing dates, mismatches,
zero-only controls, or a GA4 quality caveat. The input is a normalized
slice of the export and must fit within 1 KiB.
