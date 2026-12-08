#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

drill_start missed-ticks-catchup
echo "Scenario: n8n is down for a day, so no ticks run while reviews pile up. It then comes back."
predict

$COMPOSE stop n8n
seed_due_question "Drill concept A $(date +%s)" 26 > /dev/null
seed_due_question "Drill concept B $(date +%s)" 25 > /dev/null

evidence "pending reminders while n8n is down (nobody has ticked)" curl -s -H "x-retenera-internal-token: $(internal_token)" "$BASE_URL/internal/reminders/pending"
evidence "due reviews waiting" curl -s "$BASE_URL/summary"

$COMPOSE start n8n
RESULT="$(fire_tick reminders "catchup-$(date +%s)")"

evidence "first tick after the outage" echo "$RESULT"
evidence "pending reminders after the tick" curl -s -H "x-retenera-internal-token: $(internal_token)" "$BASE_URL/internal/reminders/pending"

explain
