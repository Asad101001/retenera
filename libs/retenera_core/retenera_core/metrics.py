from prometheus_client import Counter, Gauge, Histogram, start_http_server

EVENTS_PROCESSED = Counter(
    "retenera_events_processed_total",
    "Events handled by a consumer group",
    ["group", "event_type", "outcome"],
)
HANDLER_SECONDS = Histogram(
    "retenera_handler_seconds",
    "Handler wall time per event",
    ["group", "event_type"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
OUTBOX_PUBLISHED = Counter(
    "retenera_outbox_published_total", "Outbox rows published to streams", ["event_type"]
)
OUTBOX_UNSENT = Gauge("retenera_outbox_unsent", "Outbox rows waiting to be published")
WEBHOOK_DELIVERIES = Counter(
    "retenera_webhook_deliveries_total",
    "Outbound webhook delivery attempts",
    ["destination", "outcome"],
)
WEBHOOK_DELIVERIES_PENDING = Gauge(
    "retenera_webhook_deliveries_pending",
    "Outbound webhook deliveries awaiting dispatch or retry",
)
WEBHOOK_DELIVERIES_FAILED = Gauge(
    "retenera_webhook_deliveries_failed",
    "Outbound webhook deliveries in terminal failed state",
)
STREAM_PENDING = Gauge(
    "retenera_stream_pending", "Delivered but unacknowledged messages", ["stream", "group"]
)
HTTP_SECONDS = Histogram(
    "retenera_http_request_seconds",
    "HTTP request latency",
    ["method", "route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
RETRIEVAL_SECONDS = Histogram(
    "retenera_retrieval_seconds",
    "Hybrid retrieval + rerank + NLI wall time",
    ["outcome"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
RETRIEVAL_ABSTENTIONS = Counter(
    "retenera_retrieval_abstentions_total",
    "Queries where retrieval abstained due to low evidence",
    ["reason"],
)


def start_metrics_server(port: int) -> None:
    start_http_server(port)


ATTEMPTS = Counter("retenera_attempts_total", "Study attempts recorded", ["outcome"])
TICKS = Counter("retenera_ticks_total", "Scheduled tick executions", ["name", "outcome"])
LEARNER_UPDATES = Counter("retenera_learner_updates_total", "Learner state rebuilds", ["kind"])
DEAD_LETTERED = Counter(
    "retenera_dead_lettered_total", "Messages moved to a DLQ", ["group", "reason"]
)

INTERVENTION_ATTRIBUTIONS = Counter(
    "retenera_intervention_attributions_total",
    "Causal intervention outcome attributions",
    ["strategy", "outcome"],
)
