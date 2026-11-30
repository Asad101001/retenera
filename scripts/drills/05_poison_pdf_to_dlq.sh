#!/usr/bin/env bash
# Drill 05 — Upload a corrupt PDF and verify it reaches FAILED without crashing worker
set -euo pipefail
source "$(dirname "$0")/_lib.sh"

SECTION "05 — Poison PDF to DLQ"

NOTE "Step 1: Create a fake PDF (not valid PDF bytes)"
echo "NOT A PDF" > /tmp/poison.pdf

NOTE "Step 2: Upload it"
RESP=$(curl -sS -X POST http://localhost:8080/documents -F "file=@/tmp/poison.pdf")
DOC_ID=$(echo "$RESP" | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
echo "  document_id=$DOC_ID"

NOTE "Step 3: Wait for FAILED status (extraction should fail)"
wait_for_status "$DOC_ID" "FAILED" 30
echo "  Document correctly reached FAILED. Worker is still alive."

NOTE "Step 4: Verify worker is still processing new events"
DOC_ID2=$(curl -sS -X POST http://localhost:8080/documents \
  -F "file=@tests/fixtures/lecture_sample.pdf" | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
wait_for_status "$DOC_ID2" "EMBEDDED" 90
echo "  Second document reached EMBEDDED. Worker survived poison PDF. Drill PASSED."
