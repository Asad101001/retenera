#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

drill_start double-fire-tick
echo "Scenario: the same reminder tick is fired twice with the same key, as n8n might after a retry."
predict

seed_due_question "Drill concept $(date +%s)" 2 > /dev/null
KEY="drill-$(date +%s)"
FIRST="$(fire_tick reminders "$KEY")"
SECOND="$(fire_tick reminders "$KEY")"

evidence "first response" echo "$FIRST"
evidence "second response" echo "$SECOND"
evidence "reminders created for this run" sql "select count(*) from reminders where created_at > now() - interval '1 minute'"
evidence "reminder.due events" sql "select count(*) from outbox where event_type = 'reminder.due' and created_at > now() - interval '1 minute'"
evidence "tick record" sql "select name, tick_key, result from ticks where tick_key = '$KEY'"

explain
