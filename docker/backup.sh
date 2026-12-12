#!/bin/sh
# Nightly backup loop (compose service `backup`).
#
# Produces, under $BACKUP_DIR (default /backups):
#   db-YYYYMMDD-HHMM.dump         pg_dump custom format, VERIFIED readable
#   studios-YYYYMMDD-HHMM.tar.gz  studio state (uploads, output, project config;
#                                 git checkouts + caches excluded — reproducible)
#   orgs-YYYYMMDD-HHMM.tar.gz     organization-level uploaded data-source files
#   status.json                   what the last run did, read by the health check
#
# Three things this is careful about, each learned the expensive way by
# somebody:
#
#   * A dump is not a backup until something has read it back. pg_dump can exit
#     0 having written a truncated file when the disk fills, and you find out at
#     restore time. Every dump is checked with `pg_restore --list` and deleted
#     if it fails, so a bad dump never displaces a good one in retention.
#   * Backups on the volume they protect are not backups. $BACKUP_DIR is its own
#     volume, and BACKUP_REMOTE_TARGET copies off the host entirely. If it is
#     unset this says so on every run — quietly having no disaster recovery is
#     worse than loudly having none.
#   * status.json exists so `manage.py doctor` and /system can fail when backups
#     silently stopped. A backup system nobody is watching is a backup system
#     that stopped six weeks ago.
set -eu

INTERVAL="${BACKUP_INTERVAL_SECONDS:-86400}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
DEST="${BACKUP_DIR:-/backups}"
REMOTE="${BACKUP_REMOTE_TARGET:-}"
mkdir -p "$DEST"
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"

# Written after every attempt, success or failure, so "the backup container
# died three weeks ago" is visible rather than inferred from an absence.
write_status() {
    backup_stamp=null
    if [ "${2:-false}" = true ]; then backup_stamp="\"$STAMP\""; fi
    cat > "$DEST/.status.tmp" <<EOF
{
  "last_attempt_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "last_success_at": ${1:-null},
  "backup_stamp": $backup_stamp,
  "ok": ${2:-false},
  "detail": "${3:-}",
  "keep_days": ${KEEP_DAYS},
  "off_host_copy": ${4:-false}
}
EOF
    mv "$DEST/.status.tmp" "$DEST/status.json"
}

LAST_SUCCESS=null
[ -f "$DEST/status.json" ] && LAST_SUCCESS="$(
    sed -n 's/.*"last_success_at": \([^,]*\).*/\1/p' "$DEST/status.json" | head -1
)"
[ -z "$LAST_SUCCESS" ] && LAST_SUCCESS=null

if [ -z "$REMOTE" ]; then
    echo "[backup] WARNING: BACKUP_REMOTE_TARGET is not set. Backups stay on this"
    echo "[backup]          host, so losing the host loses them too. Set it to an"
    echo "[backup]          rsync/ssh target you control."
fi

archive_uploads() {
    area="$1"
    shift
    if [ -d "/data/$area" ]; then
        source=/data
    else
        # A fresh install can lack either directory. Still produce a
        # restorable archive without writing to the read-only data volume.
        source="$STAGE/empty"
        mkdir -p "$source/$area" || return 1
    fi
    tar -czf "$STAGE/$area-$STAMP.tar.gz" "$@" -C "$source" "$area"
}

valid_ssh_target() {
    # Never point a deleting mirror at a local path, a home directory or /.
    case "${REMOTE%/}/" in
        */../*|*/./*|*//*|*[[:cntrl:]]*) return 1 ;;
    esac
    printf '%s\n' "$REMOTE" | grep -Eq '^([[:alnum:]_][[:alnum:]_.-]*@)?([[:alnum:]_][[:alnum:]_.-]*|\[[[:xdigit:]:]+\]):/[^/]'
}

while true; do
    STAMP="$(date +%Y%m%d-%H%M)"
    echo "[backup] $STAMP starting"
    STAGE="$(mktemp -d "$DEST/.pending.XXXXXX")"
    DUMP="db-$STAMP.dump"
    failure=""
    if ! pg_dump "$DATABASE_URL" --format=custom --file="$STAGE/$DUMP"; then
        failure="pg_dump failed"
    elif ! pg_restore --list "$STAGE/$DUMP" > /dev/null 2>&1; then
        failure="dump failed verification"
    elif ! archive_uploads studios --exclude='*/output/.query_cache' --exclude='*/repo'; then
        failure="studio archive failed"
    elif ! archive_uploads orgs; then
        failure="organization archive failed"
    elif ! mv "$STAGE"/*.tar.gz "$DEST/" || ! mv "$STAGE/$DUMP" "$DEST/"; then
        failure="could not publish backup files"
    fi
    rm -rf "$STAGE"
    if [ -n "$failure" ]; then
        echo "[backup] $STAMP FAILED: $failure"
        write_status "$LAST_SUCCESS" false "$failure"
        sleep "$INTERVAL"
        continue
    fi

    copied=false
    if [ -n "$REMOTE" ]; then
        if ! valid_ssh_target; then
            echo "[backup] Set BACKUP_REMOTE_TARGET to host:/dedicated-directory."
            write_status "$LAST_SUCCESS" false "invalid SSH backup destination"
            sleep "$INTERVAL"
            continue
        fi
        if ! command -v rsync >/dev/null || ! command -v ssh >/dev/null; then
            echo "[backup] Enable docker-compose.backup-remote.yml for SSH copies."
            write_status "$LAST_SUCCESS" false "off-host copy requires rsync and ssh"
            sleep "$INTERVAL"
            continue
        fi
        # Excluded files are also protected from deletion on the receiver.
        digits='[0-9][0-9][0-9][0-9]'
        stamp_pattern="$digits$digits-$digits"
        if ! rsync -a --timeout=300 --delete --exclude='*/' \
            --include="/db-$stamp_pattern.dump" --include="/studios-$stamp_pattern.tar.gz" \
            --include="/orgs-$stamp_pattern.tar.gz" --exclude='*' -- "$DEST/" "$REMOTE/"; then
            echo "[backup] $STAMP WARNING: off-host copy failed; keeping the local backup."
            write_status "$LAST_SUCCESS" false "off-host copy failed"
            sleep "$INTERVAL"
            continue
        fi
        copied=true
    fi

    # Retention runs only after a verified success, so a run of failures can
    # never age out the last good backup.
    find "$DEST" -name '*.dump' -mtime +"$KEEP_DAYS" -delete
    find "$DEST" -name '*.tar.gz' -mtime +"$KEEP_DAYS" -delete

    LAST_SUCCESS="\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\""
    write_status "$LAST_SUCCESS" true "verified" "$copied"
    echo "[backup] $STAMP done, verified ($(du -h "$DEST/$DUMP" | cut -f1))"
    sleep "$INTERVAL"
done
