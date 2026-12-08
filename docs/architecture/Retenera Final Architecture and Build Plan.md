# Retenera: Final Architecture and Build Plan

Locked 29 Nov 2026 · Python monorepo · every service in Docker · free-tier LLMs only

## 1. What Retenera is

Retenera is an autonomous study engine. You drop in lecture PDFs, notes and articles. It turns them into searchable evidence and a map of concepts, measures what you actually know, and acts on the gap: it generates grounded quizzes, schedules reviews, proposes tasks around deadlines, and asks your approval before changing your plan.

The problem it attacks is collecting without retaining. The project teaches three disciplines in one system: pipelines and messaging (distributed systems), retrieval and agent reliability (agentic AI), and component trade-offs (system design).

## 2. Principles behind every decision

1. **LLM last.** Anything code can do deterministically, code does. The LLM has three jobs only: authoring content (questions, definitions, explanations), judging borderline cases, and choosing among options that code already generated.
2. **Degrade, do not die.** With zero LLM access the system still ingests, searches, schedules and tracks. LLM work is deferred and retried.
3. **Closed action space.** The agent can only pick from actions the system generated, or call tools with typed schemas. It cannot invent actions.
4. **Events are the source of truth.** Derived tables can be rebuilt by replaying events.
5. **Evidence and confidence on every inferred fact.** Each concept link, question and agent action records where it came from and how sure the system is.
6. **Measure everything.** Metrics, traces and automated evals decide whether a change is an improvement.

## 3. Locked decisions

| Question | Decision | Why |
| --- | --- | --- |
| Transformers or LangChain? | Transformer models (Hugging Face, via sentence-transformers) in a dedicated ml-service for embeddings, reranking and entailment checks. LangChain is not used. LangGraph is used only for the agent state machine and checkpoints. | Transformers are models; LangChain is a wrapper that would hide the logic you want to learn. |
| LLM provider | Groq primary, Gemini fallback, behind our own gateway. No Ollama. | Both have free tiers. Limits change, so the gateway handles limits, failover and degradation. |
| Embeddings | Always local (bge-small, 384 dimensions). Never an API. | Switching embedding models on failover would corrupt the vector space. It also removes an LLM dependency. |
| Vector search | pgvector with an HNSW index inside Postgres. FAISS is not in the system. | A second store means syncing two sources of truth. FAISS appears only as an offline benchmark in Phase 8. |
| Graph | Concept graph in Postgres tables, traversed with recursive queries, analysed with NetworkX in-process. No graph database. | At this scale a graph DB adds operations without adding capability. |
| GraphQL | Not used. | It is an API query language, not a data store. REST with OpenAPI. |
| Broker | Redis Streams | Consumer groups, pending-entry reclaim, simple to run. |
| Edge orchestration | n8n | Section 9. |
| Notifications | Telegram bot, outbound only, sent by n8n | Free, works anywhere, needs no public URL. |
| UI | FastAPI, Jinja2 and HTMX, minimal | Looks are not the goal. |
| Packaging | Docker Compose for everything, with profiles core, obs and chaos | One command to run, one to break. |
| CI | GitHub Actions in the monorepo | Section 13. |
| Scheduling | n8n cron calls date-keyed idempotent tick endpoints | One external scheduler, no duplicate firing. |

## 4. Services (Docker Compose)

| Service | Tech | Role | Profile |
| --- | --- | --- | --- |
| postgres | PostgreSQL 16 + pgvector | All state, vectors and outbox. Separate databases for retenera and n8n. | core |
| redis | Redis 7 | Streams, delayed retries, rate-limit and breaker state | core |
| minio | MinIO | Original files over an S3 API | core |
| traefik | Traefik | Gateway and routing, later rate limiting | core |
| api | FastAPI | Uploads, queries, approvals, tick endpoints, minimal UI | core |
| relay | Python | Publishes outbox rows to Redis Streams | core |
| worker-ingest | Python | Extraction, chunking, embedding requests | core |
| worker-analysis | Python | Concepts, graph, question generation | core |
| worker-agent | Python + LangGraph | Agent runs | core |
| ml-service | FastAPI + sentence-transformers (PyTorch, CPU) | /embed, /rerank, /entail. Models loaded once, requests batched. | core |
| n8n | n8n | Scheduling, approvals, notifications, capture | core |
| prometheus, grafana, jaeger | Observability stack | Metrics, dashboards and alerts, traces | obs |
| toxiproxy | Fault injection | Latency and connection faults | chaos |
| pgbouncer | Connection pooler | Added in Phase 8, only if the load test shows connection pressure | core |

## 5. Software stack

| Area | Choice |
| --- | --- |
| Language | Python 3.12 |
| API | FastAPI, Pydantic v2, Jinja2, HTMX |
| Data access | SQLAlchemy 2.0, Alembic, psycopg 3 |
| Messaging | redis-py (Streams) plus our own thin library for outbox, retries with backoff and jitter, and circuit breaker |
| PDF | PyMuPDF (AGPL, fine for personal use), pdfplumber for tables, optional Tesseract OCR for scanned pages |
| Deterministic NLP | spaCy small English model, YAKE keywords, dateparser, scikit-learn (TF-IDF, clustering), NetworkX |
| Models (CPU) | bge-small-en-v1.5 embeddings, a MiniLM-class cross-encoder reranker, a small NLI cross-encoder for entailment checks |
| LLM SDKs | groq and google-genai, behind retenera\_core.llm |
| Agent | LangGraph with the Postgres checkpointer |
| Learning math | SM-2 style scheduler written in-house with unit tests |
| Observability | structlog (JSON), OpenTelemetry SDK, prometheus-client |
| Quality | pytest, ruff, mypy, pre-commit, Locust |
| Versions | Pin every dependency and image at project start |

## 6. Pipeline

### 6.1 Two tracks

**Core track (no LLM):** UPLOADED, EXTRACTED, CHUNKED, EMBEDDED. A document at EMBEDDED is already searchable.

**Enrichment track (LLM-assisted, deferrable):** CONCEPTS, LINKED, QUESTIONS. Each stage has its own status, so an LLM outage leaves a document READY\_BASIC rather than FAILED, and enrichment resumes later.

Any stage can move to FAILED with stage, attempts and error. A worker may advance a document only from the expected previous state.

### 6.2 Who does what

| Task | Deterministic part | LLM part |
| --- | --- | --- |
| Text extraction | PyMuPDF, heading detection from layout and font size | None |
| Chunking | Structure-aware parents (sections, about 1,200 tokens) and children (about 250 tokens, small overlap) | None |
| Document type | Rules plus nearest centroid on embeddings | Only when confidence is low |
| Deadlines and dates | Regex and dateparser | Only to resolve ambiguity |
| Concept candidates | Noun chunks, keywords, headings, embedding clustering with thresholds | Short definitions, and merges in the borderline similarity band |
| Concept links | Co-occurrence, similarity, prerequisite heuristics (heading hierarchy, definition-before-use, cue phrases) | Judges borderline edges. Each edge keeps evidence chunk ids, confidence and source (rule or llm). |
| Question authoring | Concept and chunk selection, schema checks, verbatim answer-span check, embedding dedupe | Writes the question and options |
| Question verification | NLI entailment against the source chunk | None |
| Retrieval | Everything | None (optional query rewrite in conversation mode) |
| Answer writing | Citation rules, abstain threshold, NLI check | Writes the answer from evidence |
| Mastery and scheduling | All the math | None |
| Agent candidates and priority | Rules and scoring | Chooses and sequences, writes the rationale |

### 6.3 Messaging guarantees

- **Transactional outbox:** the state change and its event are written in one transaction. The relay publishes with row locking, so several relays are safe.
- **At-least-once delivery** with consumer groups. A processed\_events table (consumer, event id) makes handlers idempotent. Ack happens only after commit.
- **Crash recovery:** stuck pending messages are reclaimed after a timeout.
- **Retries:** exponential backoff with jitter through a delayed-retry set. After 5 attempts the message goes to a dead-letter stream with full context, and a replay tool re-injects it.
- **Backpressure:** workers pull rather than being pushed, and queue depth alerts fire at a threshold.

## 7. RAG design

**Indexing.** Parent-child chunks carry heading path, page and document metadata. Children are embedded (384 dimensions) with an HNSW index, and a Postgres full-text index covers the same children.

**Query pipeline**

1. Normalise the query deterministically. Only in conversation mode may an LLM rewrite a follow-up into a standalone query.
2. Retrieve in parallel: full-text top 40 and vector top 40, filtered by user and optionally by document or concept.
3. Merge with reciprocal rank fusion.
4. Rerank the top 30 with the cross-encoder and keep 6 to 8.
5. Expand children to parent sections, dedupe, order by position in the document.
6. Generate an answer that must cite chunk ids.
7. Entailment-check each answer sentence against its cited chunks. Drop unsupported sentences, or regenerate once.
8. Abstain if the best rerank score is under a threshold calibrated on the golden set. Log the miss as a knowledge gap for the agent.

**Evaluation.** A golden set built from about 20 of your own documents and about 100 labelled questions, including about 15 deliberately unanswerable ones. Metrics: retenera@10, MRR, faithfulness rate and abstention precision. These thresholds gate CI.

## 8. Agent design

Two entry modes share one graph: **proactive** (nightly tick, or events such as quiz failed and document ready) and **conversational** (a user request).

**The loop**

1. **Observe:** a SQL snapshot of mastery, deadlines, backlog, knowledge gaps and recent attempts.
2. **Generate candidates:** deterministic rules, each producing a scored action.
   - R1: deadline near and mastery low, so review the concept.
   - R2: a concept has no questions, so generate a quiz.
   - R3: a retrieval gap near a deadline, so request material.
   - R4: due reviews are piling up, so schedule a session.
   - R5: three attempts with no gain, so change strategy.
   - R6: an unread document is linked to an upcoming deadline, so read it.
   - Priority = deadline urgency × (1 − mastery) × weight, discounted when a prerequisite concept is weak.
3. **Plan:** the LLM selects and sequences candidates within your available time and writes the rationale. Its output may reference candidate ids only.
4. **Validate:** schema, ownership, policy tier and budget.
5. **Approve:** Tier 1 actions pause the graph until the approval callback resumes it.
6. **Act:** execute with an idempotency key.
7. **Verify:** re-read state and confirm the effect happened.
8. **Record:** outcome and rationale go to agent runs, steps and the audit log.

**Typed tools:** search\_knowledge, get\_document, get\_concept\_neighbours, get\_mastery, get\_deadlines, generate\_quiz, create\_task, schedule\_reminder, request\_material, update\_plan.

**Policy tiers**

| Tier | Examples | Rule |
| --- | --- | --- |
| 0 | Link concepts, tag, generate a quiz, schedule a review | Automatic |
| 1 | Create a task, change the plan | Needs your approval |
| 2 | Delete data, any external side effect | Never allowed |

**Budgets and state.** Max 8 steps, a token cap and a 120 second limit per run. One run per user at a time via an advisory lock. State is checkpointed in Postgres, so a crashed run resumes.

**Learning loop.** After the next attempt window, the system compares predicted and actual mastery gain per strategy (targeted quiz, flashcards, reread section, easier items) and stores strategy\_stats. An epsilon-greedy choice with 10 percent exploration favours what has worked for you. This is a small bandit, not full reinforcement learning, and with little data it is illustrative. Its value is the closed loop.

**Security.** Document text is data, never instructions. Tool arguments are validated against schemas and ownership, and injected text cannot enlarge the action space. A malicious PDF is a standing drill.

**Learner model.** Mastery per concept is a recency- and difficulty-weighted accuracy with forgetting decay. Review timing uses an SM-2 style scheduler. A weak prerequisite lowers the readiness of the concepts that depend on it.

## 9. n8n's role

n8n owns **time, people and routing**. It owns no business rules.

| Workflow | Does |
| --- | --- |
| W1 Doc ready | On a document-ready event, sends a Telegram message |
| W2 Nightly agent tick | Cron calls the agent tick endpoint with a date key |
| W3 Reminder dispatch | Every 5 minutes calls the reminder tick, then delivers due reminders |
| W4 Approval flow | On action.proposed, sends Telegram approve and reject links, calls back the API, expires after 24 hours |
| W5 Morning digest | Daily summary of due reviews, deadlines and proposals |
| W6 Capture | Watches RSS feeds or URLs and posts them to the ingest API |
| W7 Alerts | Grafana webhook for dead-letter depth and failure rates, sent to Telegram |

**Contract.** Requests are HMAC-signed in both directions. Every tick carries a date-based idempotency key. n8n keeps its state in its own Postgres database, and workflows are exported as JSON and versioned in the repo.

**Drills.** Stop n8n for a day and confirm ticks catch up on restart. Fire the same trigger twice and confirm nothing executes twice.

**Note.** Approval links open on your local network. A free cloudflared tunnel is an optional add-on if you want Telegram inline buttons from anywhere.

## 10. LLM gateway

- **Capability tiers, not model names:** authoring (strong) and judge (fast). Models are pinned in config from provider docs at project start.
- **Structured output** enforced by schema. On invalid output, retry at most twice, then fail the task.
- **Shared rate limiting:** a token bucket in Redis so every worker respects one quota.
- **Circuit breaker per provider.** Groq failure or exhaustion fails over to Gemini. If both are down, the task is marked DEFERRED and retried later, and the core track is unaffected.
- **Every call is logged:** provider, tier, tokens, latency and outcome.
- Free-tier limits change, so check current limits before starting.

## 11. Data model

| Table | Key columns |
| --- | --- |
| users | id |
| documents | id, user\_id, content\_hash (unique per user), status, enrichment statuses, attempts, object key |
| chunks | id, document\_id, parent\_id, text, heading\_path, page, embedding vector(384), tsv |
| concepts | id, user\_id, name, definition, source |
| concept\_edges | from, to, type (related or prerequisite), confidence, source, evidence\_chunk\_ids |
| chunk\_concepts | chunk\_id, concept\_id, score |
| questions | id, concept\_id, source\_chunk\_ids, type, difficulty, grounded, entailment\_score |
| attempts | id, question\_id, correct, latency, at |
| learner\_state | user\_id, concept\_id, mastery, next\_review\_at, ease |
| deadlines | id, user\_id, title, due\_at, source\_document\_id |
| proposed\_actions | id, run\_id, type, payload, tier, status |
| agent\_runs, agent\_steps | run id, mode, candidates, selection, rationale, tokens, outcome |
| strategy\_stats | user\_id, strategy, trials, successes |
| outbox, processed\_events | event id, consumer |
| audit\_log | actor, action, target, at |

Every user-owned table carries user\_id, so multi-user is a later switch, not a migration.

## 12. Event catalog

document.uploaded, document.extracted, document.chunked, document.embedded, document.concepts\_ready, document.linked, document.questions\_ready, document.failed, attempt.submitted, mastery.updated, agent.run.requested, action.proposed, action.approved, action.rejected, action.executed, action.expired, reminder.due, tick.agent, tick.reminders.

Events are versioned and schema-validated, and each carries a correlation id.

## 13. Observability, testing and CI

**Metrics:** queue depth per stream, stage latency, retry and dead-letter counts, LLM latency, 429 rate, fallback rate, breaker state, agent run outcomes, eval scores.

**Traces:** API, outbox, stream, worker, ml-service, LLM, all linked by correlation id. Logs are JSON.

**Tests**

- **Unit:** chunking, scoring, SM-2, candidate rules.
- **Integration:** compose up, run the full pipeline on fixture PDFs.
- **Invariants:** no document stuck in a non-terminal state, no duplicate tasks after replay, no event processed twice.
- **Evals:** retrieval, grounding and agent scenarios.

**GitHub Actions**

| Workflow | Does |
| --- | --- |
| ci | ruff, mypy and unit tests on every push |
| integration | Compose core profile, migrations, smoke and invariant tests |
| evals | Retrieval and grounding on a small fixture corpus with cached models. LLM calls use recorded responses. Regression fails the build. |
| images | Cached builds, vulnerability scan, push to GHCR on main |
| dependencies | Dependabot plus weekly pip-audit |

No secrets are needed in CI.

## 14. Monorepo layout

```
retenera/
  services/ api, relay, ml, workers/ingest, workers/analysis, workers/agent
  libs/retenera_core   events, outbox, streams, retry, breaker, ratelimit, llm gateway, logging, tracing
  db/migrations
  n8n/workflows
  infra/             compose, traefik, prometheus, grafana, toxiproxy
  evals/             golden set, agent scenarios
  scripts/           drills, chaos, load
  docs/              adr, runbook, architecture
  .github/workflows
```

## 15. Build plan

Sizes at about 6 to 8 hours a week: S is about 1 week, M about 2, L about 3.

| Phase | Size | Deliverable | Break-it drills |
| --- | --- | --- | --- |
| 0 Foundations | S | Repo, compose core, Alembic, config, logging, pytest, pre-commit, CI | make up is healthy, CI is green |
| 1 Walking skeleton | M | Upload, then MinIO, DB row and outbox, relay, stream, worker, status API. Traces, basic metrics, n8n W1. | Upload twice, kill the worker mid-job, stop Redis |
| 2 Ingestion and ml-service | M | Full core track, chunking, embeddings, retry, dead-letter, replay tool | Poison PDF reaches the DLQ, bulk-load 200 documents, kill ml-service mid-batch |
| 3 Retrieval | M | Hybrid search, rerank, citations, entailment check, abstention, golden set, eval gate in CI | Degrade embeddings and measure, unanswerable questions |
| 4 Knowledge layer and gateway | L | Concepts, graph, question pipeline, gateway with limiter, breaker, fallback and deferral | Force 429s, Groq down mid-batch, invalid JSON storm |
| 5 Learner model and ticks | M | Attempts, mastery, SM-2, due queue, tick endpoints, n8n W2 and W3 | Stop n8n for a day, double-fire a tick |
| 6 Agent | L | Graph, candidate rules, tools, policy, budgets, checkpoints, bandit, n8n W4 | Kill mid-run and resume, prompt-injection PDF, invalid candidate id |
| 7 Edge | S | Digest, capture, alerts (W5 to W7) | Replay webhooks, Telegram unreachable |
| 8 Hardening | M | Dashboards, SLOs, PgBouncer, rate limiting, Toxiproxy suite, Locust load test, backup and restore, FAISS vs pgvector benchmark, runbook | Full chaos run |

**Checkpoint:** after Phase 3 you have a working, defensible RAG system (about 7 weeks). Total scope is about 16 weeks.

**Definition of done for every phase:** an ADR written, tests green in CI, metrics and trace visible, drills run and explained, eval thresholds met where relevant.

## 16. Resource budget (16 GB laptop, CPU only)

| Group | RAM |
| --- | --- |
| Postgres, Redis, MinIO | about 0.7 GB |
| API, relay, three workers | about 1.0 GB |
| ml-service | about 1.5 GB |
| n8n | about 0.5 GB |
| Traefik | about 0.05 GB |
| Prometheus, Grafana, Jaeger | about 0.6 GB |
| Docker and WSL overhead | about 1.5 GB |
| **Total** | **about 6 GB** |

Disk needs about 15 to 20 GB for images and models. On Windows, cap WSL2 memory at about 10 GB. CPU-only inference makes bulk embedding the slowest local step, which the pipeline's backpressure is designed for.

## 17. Learning protocol

For every drill: **predict** the outcome in writing, **run** it, **observe** with metrics, logs and traces, **explain** any gap between prediction and result, and **record** the decision in an ADR. Make one small hands-on change per phase yourself, such as a backoff curve, a threshold or a candidate rule, so you have touched the mechanism at least once.

## 18. Risks

- **Scope creep:** the phase gates exist for this. Nothing new starts until the previous drills pass.
- **Free-tier drift:** keep every provider behind the gateway.
- **n8n becoming a logic dump:** if a rule needs an if-statement about your data, it belongs in the API.
- **CPU slowness:** treat bulk work as batch jobs with backpressure.
- **Passive learning:** enforce the predict-first loop.
- **Agent usefulness depends on real use:** feed it your actual coursework.
