#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

drill_start kill-worker
echo "Scenario: the ingest worker is killed while it is processing a document."
predict

INGEST_ARTIFICIAL_DELAY_SECONDS=20 $COMPOSE up -d --no-deps worker-ingest
sleep 5

PDF="$(unique_pdf)"
ID="$(upload "$PDF" | json_field id)"
sleep 6
$COMPOSE kill worker-ingest

evidence "status right after the kill" curl -s "$BASE_URL/documents/$ID"
evidence "pending messages" $COMPOSE exec -T redis redis-cli xpending events.document ingest

INGEST_ARTIFICIAL_DELAY_SECONDS=0 $COMPOSE up -d --no-deps worker-ingest
wait_status "$ID" EXTRACTED 120

evidence "extracted events for this document (expect 1)" sql "select count(*) from outbox where event_type = 'document.extracted' and payload->'payload'->>'document_id' = '$ID'"
evidence "pending messages after recovery" $COMPOSE exec -T redis redis-cli xpending events.document ingest

explain
