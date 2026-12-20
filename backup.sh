#!/usr/bin/env bash
# Backs up the MySQL database and the media directory — previously nothing
# in this repo or its docs touched backups at all (no mysqldump cron, no
# media backup step, not even a manual runbook note). Meant to be run from
# cron on the production host, e.g.:
#   0 2 * * * cd /path/to/ahl && ./backup.sh >> backups/backup.log 2>&1
# Every step here is safe to re-run — output files are timestamped, nothing
# is overwritten, and old backups beyond BACKUP_RETENTION_DAYS are pruned
# automatically so this can't silently fill the disk over time.
#
# Usage: ./backup.sh
set -euo pipefail
cd "$(dirname "$0")"

# setting NAME DEFAULT — from the environment, else the same .env settings.py
# loads, else DEFAULT. The file is read, never `source`d: python-dotenv accepts
# unquoted values with spaces (JOURNAL_NAME=Ajna Health Lens), which the shell
# runs as a command, and that used to stop this script before it dumped anything.
setting() {
    local value="${!1:-}"
    if [ -z "$value" ] && [ -f ".env" ]; then
        value="$(sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1[[:space:]]*=[[:space:]]*//p" .env | tail -n 1 | tr -d '\r')"
        case "$value" in
            \"*) value="${value#\"}"; value="${value%%\"*}" ;;
            \'*) value="${value#\'}"; value="${value%%\'*}" ;;
            *) value="$(printf '%s' "$value" | sed 's/[[:space:]]#.*$//; s/[[:space:]]*$//')" ;;
        esac
    fi
    printf '%s' "${value:-$2}"
}

DB_NAME="$(setting DB_NAME ajna_health_lens)"
DB_USER="$(setting DB_USER ajna_user)"
DB_PASSWORD="$(setting DB_PASSWORD "")"
DB_HOST="$(setting DB_HOST localhost)"
DB_PORT="$(setting DB_PORT 3306)"
MEDIA_ROOT="$(setting MEDIA_ROOT media)"
PRIVATE_MEDIA_ROOT="$(setting PRIVATE_MEDIA_ROOT private_media)"
BACKUP_DIR="$(setting BACKUP_DIR backups)"
BACKUP_RETENTION_DAYS="$(setting BACKUP_RETENTION_DAYS 14)"

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"

echo "==> [1/3] Dumping MySQL database ($DB_NAME)"
# MYSQL_PWD (not --password=...) so the DB password never shows up in `ps`
# output — mysqldump/mysql both honor it the same way.
MYSQL_PWD="$DB_PASSWORD" mysqldump \
    --host="$DB_HOST" --port="$DB_PORT" --user="$DB_USER" \
    --single-transaction --routines --triggers --no-tablespaces \
    "$DB_NAME" | gzip > "$BACKUP_DIR/db-$TIMESTAMP.sql.gz"

echo "==> [2/3] Archiving media directories ($MEDIA_ROOT, $PRIVATE_MEDIA_ROOT)"
# private_media holds article PDFs and CVs (see ajna_health_lens/storage.py).
MEDIA_DIRS=""
for dir in "$MEDIA_ROOT" "$PRIVATE_MEDIA_ROOT"; do
    if [ -d "$dir" ]; then MEDIA_DIRS="$MEDIA_DIRS $dir"; else echo "    $dir does not exist — skipping"; fi
done
if [ -n "$MEDIA_DIRS" ]; then
    # shellcheck disable=SC2086 — word-splitting the directory list is intended
    tar -czf "$BACKUP_DIR/media-$TIMESTAMP.tar.gz" $MEDIA_DIRS
fi

echo "==> [3/3] Pruning backups older than $BACKUP_RETENTION_DAYS days"
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'db-*.sql.gz' -o -name 'media-*.tar.gz' \) \
    -mtime "+$BACKUP_RETENTION_DAYS" -print -delete

echo "==> Done. Wrote $BACKUP_DIR/db-$TIMESTAMP.sql.gz"
