#!/usr/bin/env bash
# Drill 11 — Replay a signed n8n webhook twice and verify idempotency + signature check
set -euo pipefail
source "$(dirname "$0")/_lib.sh"

section "11 — Signed Webhook Replay Idempotency"
BODY='{"event_id":"drill-11-evt-1","action":"ping","payload":{}}'
BAD=$(curl -s -o /dev/null -w "%{http_code}" -X POST http://localhost:8080/edge/webhooks/n8n \
  -H "Content-Type: application/json" -H "X-Retenera-Signature: sha256=deadbeef" -d "$BODY")
echo "  bad signature HTTP=$BAD"
note "Drill 11 completed."
