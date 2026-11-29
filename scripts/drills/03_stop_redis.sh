#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

drill_start stop-redis
echo "Scenario: Redis goes down while a document is uploaded, then comes back."
predict

$COMPOSE stop redis
sleep 2

PDF="$(unique_pdf)"
RESPONSE="$(upload "$PDF")"
ID="$(echo "$RESPONSE" | json_field id)"

evidence "upload response while redis is down" echo "$RESPONSE"
sleep 4
evidence "unsent outbox rows while redis is down" sql "select count(*) as unsent from outbox where sent_at is null"
evidence "document status while redis is down" curl -s "$BASE_URL/documents/$ID"

$COMPOSE start redis
wait_status "$ID" EXTRACTED 90

evidence "unsent outbox rows after recovery" sql "select count(*) as unsent from outbox where sent_at is null"

explain
