#!/usr/bin/env bash
# Daily Postgres backup. Keeps 14 days. Run `mkdir -p backups` once, then crontab -e (as deploy):
#   45 2 * * * bash /home/deploy/projects/symptom-checker-v1/deploy/backup.sh >> /home/deploy/projects/symptom-checker-v1/backups/backup.log 2>&1
set -euo pipefail
umask 077

APP_DIR=/home/deploy/projects/symptom-checker-v1
DEST="$APP_DIR/backups"
STAMP=$(date +%Y%m%d-%H%M%S)

set -a; . "$APP_DIR/shared/.env"; set +a
mkdir -p "$DEST"

OUT="$DEST/db-$STAMP.sql.gz"
trap 'rm -f "$OUT.part"' EXIT   # a failed dump never looks like a good backup
if [ -n "${DATABASE_URL:-}" ]; then
  pg_dump "$DATABASE_URL"
else
  PGPASSWORD="$DB_PASS" pg_dump -h "${POSTGRES_HOST:-127.0.0.1}" -p "${DB_PORT:-5432}" -U "$DB_USER" "$DB_NAME"
fi | gzip > "$OUT.part"
mv "$OUT.part" "$OUT"

find "$DEST" -name 'db-*.sql.gz' -mtime +14 -delete
echo "$(date -Is) backup ok: $STAMP"
