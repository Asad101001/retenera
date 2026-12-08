#!/usr/bin/env bash
# Backup and verify restore of Retenera Postgres database.
set -euo pipefail

BACKUP_DIR="${1:-./backups}"
mkdir -p "$BACKUP_DIR"
STAMP=$(date +%Y%m%d_%H%M%S)
DUMP_FILE="$BACKUP_DIR/retenera_${STAMP}.dump"

echo "Creating pg_dump at $DUMP_FILE..."
docker compose --env-file .env -f infra/compose/docker-compose.yml exec -T postgres \
  pg_dump -U "${POSTGRES_USER:-retenera}" -Fc "${POSTGRES_DB:-retenera}" > "$DUMP_FILE"

echo "Verifying archive integrity with pg_restore --list..."
docker compose --env-file .env -f infra/compose/docker-compose.yml exec -T postgres \
  pg_restore --list < "$DUMP_FILE" > /dev/null

echo "Backup verified: $DUMP_FILE ($(wc -c < "$DUMP_FILE") bytes)"
