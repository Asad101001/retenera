# ADR 0006: Phase 5, learner model and ticks

## Status

Accepted.

## Decisions

**Attempts are the source of truth.** `attempts` is append-only. `question_schedule` (SM-2 state) and `learner_state` (mastery per concept) are derived tables. The learner worker rebuilds the affected question and concept by folding every attempt in `(answered_at, id)` order. Duplicate events, redelivery and out-of-order arrival therefore produce the same state, and `scripts/rebuild_learner_state.py` can recompute everything from attempts alone.

**Self-graded reviews.** A learner reveals the answer and grades themselves 0 to 5. Grades 3 and above pass. No LLM is involved in scheduling or mastery.

**SM-2.** Intervals are 1 day, 6 days, then interval times ease. Ease only changes on a pass, never drops below 1.3, and a lapse resets repetitions and returns the card in 1 day.

**Mastery.** Per concept, an adaptive moving average of grade divided by 5, with `alpha = max(0.3, 1 / (n + 1))`. Effective mastery decays on read with a half-life equal to the concept's average question interval, minimum 1 day. Decay is computed on read so nothing needs a nightly rewrite.

**Idempotent attempts.** The client may send `attempt_id`. Reusing it for the same question returns the original result, and reusing it for another question returns 409.

**Ticks are state-derived and date-keyed.** `POST /internal/ticks/{name}` records `(name, key)` in `ticks` inside the same transaction as the work. A second call with the same key returns the stored result without re-running. The work itself reads current state (what is due now), so a missed tick is caught up by the next one, and a double-fired tick does nothing.

**Reminders are pulled by n8n.** A reminder tick creates at most one `reminders` row per user per 6 hour bucket. n8n W3 lists pending reminders, sends them to Telegram and marks them delivered. Delivery to Telegram is at-least-once, and marking delivered is idempotent. No inbound webhook or public URL is needed.

**Internal auth.** n8n calls the API with `x-retenera-internal-token`. The endpoints fail closed with 503 when no token is configured. HMAC with timestamps was considered and deferred: it needs a crypto-enabled Code node and adds little on a local network.

## Consequences

- A learner's next due queue can lag the answer by the relay and worker latency, typically seconds.
- Folding all attempts per question is cheap now and linear in history. Revisit if a question collects thousands of attempts.
- Prerequisite-aware readiness is not implemented yet because Phase 4 only creates `related` edges.

## Changes to earlier phases in this patch

- `StreamConsumer` now counts deliveries and dead-letters a message after `MAX_DELIVERIES`, and handlers can raise `DeadLetter`. The dead-lettered event keeps its original format, is not recorded as processed, and replays correctly.
- Gemini API key moved from the URL query string to the `x-goog-api-key` header so it cannot appear in logs or the deferral stream.
- `worker-analysis` was missing from Docker Compose and Prometheus and is now deployed, with `GROQ_API_KEY` and `GEMINI_API_KEY` passed through.
- Drill helper functions used by drills 04 to 06 (`SECTION`, `NOTE`, `wait_for_status`) were undefined and are now provided.
