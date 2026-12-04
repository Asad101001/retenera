from prometheus_client import Counter, Gauge, Histogram, start_http_server

EVENTS_PROCESSED = Counter(
    "recall_events_processed_total",
    "Events handled by a consumer group",
    ["group", "event_type", "outcome"],
)
HANDLER_SECONDS = Histogram(
    "recall_handler_seconds",
    "Handler wall time per event",
    ["group", "event_type"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
OUTBOX_PUBLISHED = Counter(
    "recall_outbox_published_total", "Outbox rows published to streams", ["event_type"]
)
OUTBOX_UNSENT = Gauge("recall_outbox_unsent", "Outbox rows waiting to be published")
STREAM_PENDING = Gauge(
    "recall_stream_pending", "Delivered but unacknowledged messages", ["stream", "group"]
)
HTTP_SECONDS = Histogram(
    "recall_http_request_seconds",
    "HTTP request latency",
    ["method", "route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
RETRIEVAL_SECONDS = Histogram(
    "recall_retrieval_seconds",
    "Hybrid retrieval + rerank + NLI wall time",
    ["outcome"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
RETRIEVAL_ABSTENTIONS = Counter(
    "recall_retrieval_abstentions_total",
    "Queries where retrieval abstained due to low evidence",
    ["reason"],
)


def start_metrics_server(port: int) -> None:
    start_http_server(port)


ATTEMPTS = Counter("recall_attempts_total", "Study attempts recorded", ["outcome"])
TICKS = Counter("recall_ticks_total", "Scheduled tick executions", ["name", "outcome"])
LEARNER_UPDATES = Counter("recall_learner_updates_total", "Learner state rebuilds", ["kind"])
DEAD_LETTERED = Counter(
    "recall_dead_lettered_total", "Messages moved to a DLQ", ["group", "reason"]
)
