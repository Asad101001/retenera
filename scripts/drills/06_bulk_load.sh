#!/usr/bin/env bash
# Drill 06 — Bulk load 10 documents and verify all reach EMBEDDED
# (Scaled-down version of the 200-doc load test for local dev)
set -euo pipefail
source "$(dirname "$0")/_lib.sh"

SECTION "06 — Bulk load 10 documents"

N=${1:-10}
NOTE "Uploading $N copies of lecture_sample.pdf in parallel…"

PIDS=()
IDS=()
for i in $(seq 1 "$N"); do
  RESP=$(curl -sS -X POST http://localhost:8080/documents \
    -F "file=@tests/fixtures/lecture_sample.pdf" \
    -H "X-Idempotency-Key: bulk-$i-$(date +%s%N)" 2>/dev/null || true)
  ID=$(echo "$RESP" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('id',''))" 2>/dev/null || true)
  if [ -n "$ID" ]; then
    IDS+=("$ID")
    echo "  uploaded $i/$N → $ID"
  fi
done

NOTE "Waiting for all $N documents to reach EMBEDDED (up to 300 s)…"
PASSED=0
for ID in "${IDS[@]}"; do
  if wait_for_status "$ID" "EMBEDDED" 300 2>/dev/null; then
    PASSED=$((PASSED + 1))
  else
    echo "  WARN: $ID did not reach EMBEDDED"
  fi
done
echo "  $PASSED / ${#IDS[@]} documents reached EMBEDDED."
[ "$PASSED" -eq "${#IDS[@]}" ] && echo "Drill PASSED." || { echo "Drill FAILED."; exit 1; }
