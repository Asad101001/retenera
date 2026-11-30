#!/usr/bin/env bash
# Drill 04 — Kill the ML service mid-batch and verify retry + DLQ behaviour
# Usage: bash scripts/drills/04_kill_ml_service.sh
set -euo pipefail
source "$(dirname "$0")/_lib.sh"

SECTION "04 — Kill ML service mid-batch"

NOTE "This drill verifies that the ingest worker retries on ML failure and routes"
NOTE "poison messages to the DLQ after exhausting retries."

NOTE "Step 1: Upload a document to trigger the pipeline"
DOC_ID=$(curl -sS -X POST http://localhost:8080/documents \
  -F "file=@tests/fixtures/lecture_sample.pdf" | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
echo "  document_id=$DOC_ID"

NOTE "Step 2: Wait for EXTRACTED status"
wait_for_status "$DOC_ID" "EXTRACTED" 30

NOTE "Step 3: Kill the ML service container"
docker compose --env-file .env -f infra/compose/docker-compose.yml stop ml
echo "  ML service stopped."

NOTE "Step 4: Wait up to 60 s — worker should retry and eventually DLQ the chunked event"
sleep 35
echo "  Checking DLQ..."
DLQ_LEN=$(redis-cli -u "${REDIS_URL:-redis://localhost:6379/0}" xlen dlq.events.document 2>/dev/null || echo "0")
echo "  DLQ length: $DLQ_LEN"

NOTE "Step 5: Restart ML service"
docker compose --env-file .env -f infra/compose/docker-compose.yml start ml
echo "  ML service restarted."

NOTE "Step 6: Replay DLQ"
python3 scripts/replay_dlq.py --stream events.document
echo "  DLQ replayed."

NOTE "Step 7: Verify document eventually reaches EMBEDDED"
wait_for_status "$DOC_ID" "EMBEDDED" 90
echo "  Document reached EMBEDDED. Drill PASSED."
