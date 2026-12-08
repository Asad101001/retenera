set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
[ -f .env ] || cp .env.example .env
COMPOSE="docker compose --env-file .env -f infra/compose/docker-compose.yml"
BASE_URL="${BASE_URL:-http://localhost:8080}"
FIXTURE="$ROOT/tests/fixtures/lecture_sample.pdf"
PG_USER="$(grep -E '^POSTGRES_USER=' .env | cut -d= -f2)"
PG_DB="$(grep -E '^POSTGRES_DB=' .env | cut -d= -f2)"
TMP_PDFS=()

cleanup_pdfs() {
  for f in "${TMP_PDFS[@]:-}"; do
    [ -n "$f" ] && rm -f "$f"
  done
}
trap cleanup_pdfs EXIT

drill_start() {
  DRILL_NAME="$1"
  mkdir -p docs/drills
  DRILL_LOG="docs/drills/$(date +%Y%m%d-%H%M%S)-${DRILL_NAME}.md"
  printf '# Drill: %s\n\n' "$DRILL_NAME" > "$DRILL_LOG"
  echo
  echo "== Drill: $DRILL_NAME =="
}

predict() {
  echo
  read -r -p "Write your prediction before running: " PREDICTION
  printf '## Prediction\n\n%s\n\n## Evidence\n\n' "$PREDICTION" >> "$DRILL_LOG"
}

evidence() {
  local title="$1"
  shift
  echo
  echo "-- $title"
  local out
  out="$("$@" 2>&1 || true)"
  echo "$out"
  printf '### %s\n\n```\n%s\n```\n\n' "$title" "$out" >> "$DRILL_LOG"
}

explain() {
  echo
  read -r -p "Explain any gap between prediction and result: " EXPLANATION
  printf '## Explanation\n\n%s\n' "$EXPLANATION" >> "$DRILL_LOG"
  echo "Saved to $DRILL_LOG"
}

sql() {
  $COMPOSE exec -T postgres psql -U "$PG_USER" -d "$PG_DB" -c "$1"
}

unique_pdf() {
  local out
  out="$(mktemp --suffix=.pdf)"
  TMP_PDFS+=("$out")
  cat "$FIXTURE" > "$out"
  printf '\n%% drill-%s-%s\n' "$(date +%s)" "$$" >> "$out"
  echo "$out"
}

upload() {
  curl -s -X POST -F "file=@$1;type=application/pdf" "$BASE_URL/documents"
}

json_field() {
  python3 -c "import sys, json; print(json.load(sys.stdin)['$1'])"
}

doc_status() {
  curl -s "$BASE_URL/documents/$1" | json_field status
}

wait_status() {
  local id="$1" want="$2" timeout="${3:-90}" waited=0
  while [ "$waited" -lt "$timeout" ]; do
    if [ "$(doc_status "$id")" = "$want" ]; then
      echo "document $id reached $want after ${waited}s"
      return 0
    fi
    sleep 2
    waited=$((waited + 2))
  done
  echo "document $id did not reach $want within ${timeout}s (status: $(doc_status "$id"))"
  return 1
}

SECTION() {
  echo
  echo "== $* =="
}

NOTE() {
  echo "$*"
}

wait_for_status() {
  wait_status "$@"
}

internal_token() {
  grep -E '^INTERNAL_API_TOKEN=' .env | cut -d= -f2
}

fire_tick() {
  local name="$1" key="$2"
  curl -s -X POST "$BASE_URL/internal/ticks/$name" \
    -H "content-type: application/json" \
    -H "x-retenera-internal-token: $(internal_token)" \
    -d "{\"key\": \"$key\"}"
}

seed_due_question() {
  local label="$1" hours_overdue="${2:-1}"
  sql "with c as (insert into concepts (user_id, name) values ('00000000-0000-0000-0000-000000000001', '$label') on conflict (user_id, name) do update set summary = excluded.summary returning id), q as (insert into questions (user_id, concept_id, prompt, answer) select '00000000-0000-0000-0000-000000000001', id, 'Drill question for $label', 'Drill answer' from c returning id, user_id) insert into question_schedule (question_id, user_id, due_at) select id, user_id, now() - interval '$hours_overdue hours' from q"
}
