#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

drill_start duplicate-upload
echo "Scenario: the same PDF is uploaded twice under different filenames."
predict

PDF="$(unique_pdf)"
FIRST="$(upload "$PDF")"
SECOND="$(upload "$PDF")"
ID="$(echo "$FIRST" | json_field id)"

evidence "first response" echo "$FIRST"
evidence "second response" echo "$SECOND"
wait_status "$ID" EXTRACTED 60
evidence "documents with this content" sql "select id, status, page_count from documents where id = '$ID'"
evidence "events for this document" sql "select event_type, count(*) from outbox where payload->'payload'->>'document_id' = '$ID' group by 1 order by 1"

explain
