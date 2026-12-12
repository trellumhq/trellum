#!/bin/sh
# Exercise a trusted PostgreSQL backup in a scratch database:
#   docker compose run --rm --entrypoint /bin/sh backup /restore_drill.sh
# This checks the database only. Uploads and separate encryption keys need
# their own recovery exercise.
set -eu

DEST="${BACKUP_DIR:-/backups}"
DUMP="${1:-}"
CREATED=false
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"

finish() {
    result=$?
    trap - EXIT
    if [ "$CREATED" = true ]; then
        if ! psql -X "$ADMIN_URL" -v ON_ERROR_STOP=1 -c "DROP DATABASE \"$SCRATCH\"" >/dev/null; then
            echo "Could not drop scratch database $SCRATCH" >&2
            result=1
        fi
    fi

    ok=false
    if [ "$result" -eq 0 ]; then ok=true; fi
    name="$(printf '%s' "${DUMP##*/}" | tr -c '[:alnum:]._-' '_')"
    status="$(mktemp "$DEST/.drill.XXXXXX")"
    printf '{"last_drill_at": "%s", "ok": %s, "dump": "%s"}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$ok" "$name" > "$status"
    chmod 644 "$status"
    mv "$status" "$DEST/drill.json"
    if [ "$ok" = true ]; then
        echo "Database restore drill passed."
    else
        echo "Database restore drill FAILED." >&2
    fi
    exit "$result"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM

if [ -z "$DUMP" ]; then
    # db-YYYYMMDD-HHMM.dump names sort chronologically.
    for file in "$DEST"/db-*.dump; do
        if [ -f "$file" ]; then DUMP="$file"; fi
    done
fi
[ -f "$DUMP" ] || { echo "No dump found for this drill." >&2; exit 1; }

# Replace only the database path. Keep connection options such as sslmode.
BASE="${DATABASE_URL%%\?*}"
OPTIONS="${DATABASE_URL#"$BASE"}"
case "$BASE" in
    postgres://*/*|postgresql://*/*) ;;
    *) echo "Expected a PostgreSQL URL with a database path." >&2; exit 1 ;;
esac
SCRATCH="trellum_restore_drill_$(date +%s)_$(od -An -N6 -tx1 /dev/urandom | tr -d ' ')"
ADMIN_URL="${BASE%/*}/postgres$OPTIONS"
TARGET_URL="${BASE%/*}/$SCRATCH$OPTIONS"
echo "Restoring into scratch database $SCRATCH"
psql -X "$ADMIN_URL" -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"$SCRATCH\"" >/dev/null
CREATED=true
[ "$(psql -X "$TARGET_URL" -Atc 'SELECT current_database()')" = "$SCRATCH" ] || {
    echo "The target is not the scratch database." >&2
    exit 1
}

# A partial restore can have users and organizations but lack other data,
# constraints or indexes. Counts alone cannot turn an error into a pass.
pg_restore --exit-on-error --dbname "$TARGET_URL" --no-owner --no-privileges "$DUMP"
for TABLE in accounts_user orgs_organization; do
    COUNT="$(psql -X "$TARGET_URL" -v ON_ERROR_STOP=1 -Atc "SELECT count(*) FROM $TABLE")"
    echo "$TABLE: $COUNT"
    [ "$COUNT" -gt 0 ] || exit 1
done
# These tables must be readable, but can legitimately have no rows.
psql -X "$TARGET_URL" -v ON_ERROR_STOP=1 -c '
    SELECT id FROM core_auditlog LIMIT 1;
    SELECT id FROM orgs_orgmembership LIMIT 1;
    SELECT id FROM django_migrations LIMIT 1;
' >/dev/null
