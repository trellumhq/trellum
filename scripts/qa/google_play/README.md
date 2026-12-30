# Google Play Store Performance proof

Use a published app’s monthly Store Performance **country** report.
Keep report inputs and credentials outside Git. Use regular files owned by
the running user with owner-only permissions such as `0600`. The report size
limit is 4 MiB.

## Download one report with a service account

Install `google-auth`. Use your own Google Cloud service account and have
the Play Console owner grant its email access to bulk reports. Google
documents global **View app information** permission for bulk reports.
Use a dedicated account because that access covers the Play Console account.
Store Performance does not require the financial-data permission.
See [Play Console bulk report access](https://support.google.com/googleplay/android-developer/answer/6135870?hl=en#zippy=%2Ccontrol-access-to-google-cloud-storage).

In Play Console, open **Manage account → Play apps reports → Statistics**
and select **Copy Cloud Storage URI**. Save the bucket name (such as `pubsite_prod_rev_0123456789`) or
the copied `gs://` location in a private file. The proof uses the bucket name
from the location and builds the requested object name from the app and month.
Save the service account JSON and the published app package name in separate
private files. Choose a completed month with published report data:

```sh
python scripts/qa/google_play/check_store_performance.py \
  --bucket-file /private/play-bucket.txt \
  --credentials-file /private/play-service-account.json \
  --package-file /private/play-package.txt --sample-month 2026-11
```

The sample prints one date, country, visitor count, and acquisition count
for manual comparison in Play Console. It selects the row with the most
visitors, breaking ties by earliest date and then country code. If all rows
have zero visitors or the report has no rows, sampling fails. Compare the
printed counts against the same app, date, and country in Play Console to
check parity.

To compare expected counts automatically, use a specific day and country.
Either `--package-file` or `--package` works in both modes.

The proof derives the report month from the day. Supply either or both expected
counts from the same Play Console selection. A present row with zero counts is
valid. An absent row, duplicate country/day, mismatched expectation, or wrong
app or month fails. Comparison mode prints only a status. Reports and
credentials stay in memory.

```sh
python scripts/qa/google_play/check_store_performance.py \
  --bucket-file /private/play-bucket.txt \
  --credentials-file /private/play-service-account.json \
  --package com.example.app --country US --day 2026-11-06 \
  --expected-visitors 30 --expected-acquisitions 3
```

The service account uses the Cloud Storage read-only scope. The proof sends
one object GET to Google Cloud Storage with a 15-second deadline covering
authentication and download. The requested object is
`stats/store_performance/store_performance_[package]_[yyyyMM]_country.csv`.
It uses no ambient Google login or bucket listing.
[Cloud Storage object download](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/get).

## Optional check with a downloaded CSV

Use the monthly **country** CSV from [Play Console monthly reports](https://support.google.com/googleplay/android-developer/answer/6135870?hl=en).
The CSV must contain Date, Package name, Country (or Country/region), Store
listing acquisitions, Store listing visitors, and Store listing conversion
rate. UTF-8 (optional BOM) and UTF-16 (with BOM) are accepted. The proof
does not aggregate rows.

From the repository root, copy the synthetic example to a private file and
check its row:

```sh
report=$(mktemp)
cp scripts/qa/google_play/example_store_performance.csv "$report"
python scripts/qa/google_play/check_store_performance.py \
  --csv "$report" --package com.example.app --country US --day 2026-11-06 \
  --expected-visitors 30 --expected-acquisitions 3
rm "$report"
```
