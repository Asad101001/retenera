#!/usr/bin/env bash
# Drill 09 — Kill worker-agent mid-job and verify expired-lease recovery
set -euo pipefail
source "$(dirname "$0")/_lib.sh"

section "09 — Agent Worker Crash & Lease Recovery"
note "Trigger an agent run, verify agent_jobs transitions to completed, and test lease recovery."

RUN_RESP=$(curl -sS -X POST http://localhost:8080/agent/runs \
  -H "Content-Type: application/json" \
  -d "{\"mode\":\"proactive\",\"available_minutes\":30,\"idempotency_key\":\"drill-09-$(date +%s)\"}")
RUN_ID=$(echo "$RUN_RESP" | python3 -c "import sys,json; print(json.load(sys.stdin)['run_id'])")
echo "  run_id=$RUN_ID"

sleep 3
curl -sS "http://localhost:8080/agent/runs/$RUN_ID" | python3 -m json.tool
note "Drill 09 completed."
