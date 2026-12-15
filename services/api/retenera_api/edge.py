"""Phase 7 edge layer: daily digest, note capture, and signed n8n webhook receiver."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text

from retenera_core.events import DocumentExtracted, make_event
from retenera_core.outbox import enqueue

router = APIRouter(prefix="/edge", tags=["edge"])


class CaptureIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    content: str = Field(..., min_length=10, max_length=100_000)
    source_url: str | None = Field(default=None, max_length=1000)


class CaptureOut(BaseModel):
    document_id: str
    status: str
    duplicate: bool = False


class DigestOut(BaseModel):
    due_count: int
    weak_concepts: list[dict[str, Any]]
    pending_approvals: int
    recent_documents: int
    summary_text: str


class WebhookIn(BaseModel):
    event_id: str = Field(..., min_length=4, max_length=128)
    action: str = Field(..., min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


def verify_hmac_signature(
    secret: str,
    body: bytes,
    signature_header: str | None,
    *,
    allow_insecure: bool = False,
) -> bool:
    """Verify ``sha256=<hex>`` HMAC signature in constant time (fails closed by default)."""
    if not secret:
        return allow_insecure
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=").strip()
    return hmac.compare_digest(expected, provided)


@router.get("/digest", response_model=DigestOut)
def daily_digest(request: Request) -> DigestOut:
    cfg = request.app.state.settings
    user_id = cfg.default_user_id
    now = request.app.state.clock()
    with request.app.state.engine.connect() as conn:
        due_count = int(
            conn.execute(
                text(
                    "select count(*) from question_schedule where user_id = :u and due_at <= :now"
                ),
                {"u": user_id, "now": now},
            ).scalar_one()
        )
        weak_rows = (
            conn.execute(
                text(
                    "select c.id, c.name, ls.mastery "
                    "from learner_state ls join concepts c on c.id = ls.concept_id "
                    "where ls.user_id = :u and c.user_id = :u and ls.mastery < 0.65 "
                    "order by ls.mastery asc limit 5"
                ),
                {"u": user_id},
            )
            .mappings()
            .all()
        )
        pending_approvals = int(
            conn.execute(
                text(
                    "select count(*) from proposed_actions "
                    "where user_id = :u and tier = 1 and status = 'proposed'"
                ),
                {"u": user_id},
            ).scalar_one()
        )
        recent_docs = int(
            conn.execute(
                text(
                    "select count(*) from documents "
                    "where user_id = :u and created_at >= now() - interval '7 days'"
                ),
                {"u": user_id},
            ).scalar_one()
        )

    weak_list = [
        {"id": str(r["id"]), "name": r["name"], "mastery": round(float(r["mastery"]), 2)}
        for r in weak_rows
    ]
    weak_names = ", ".join(w["name"] for w in weak_list) or "None"
    summary = (
        f"Retenera Daily Digest: {due_count} due reviews, "
        f"{pending_approvals} pending approvals, "
        f"{recent_docs} docs this week. Weakest: {weak_names}."
    )
    return DigestOut(
        due_count=due_count,
        weak_concepts=weak_list,
        pending_approvals=pending_approvals,
        recent_documents=recent_docs,
        summary_text=summary,
    )


@router.post("/capture", response_model=CaptureOut, status_code=202)
def capture_note(body: CaptureIn, request: Request) -> CaptureOut:
    cfg = request.app.state.settings
    user_id = cfg.default_user_id
    raw_text = f"{body.title}\n\n{body.content}"
    if body.source_url:
        raw_text += f"\n\nSource: {body.source_url}"
    data = raw_text.encode("utf-8")
    content_hash = hashlib.sha256(data).hexdigest()
    doc_id = uuid4()
    object_key = f"raw/{user_id}/{content_hash}.txt"
    text_key = f"text/{doc_id}.txt"

    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text(
                "insert into documents "
                "(id, user_id, filename, content_type, content_hash, object_key, "
                "size_bytes, status, page_count, char_count, text_key) "
                "values (:id, :u, :fn, 'text/plain', :hash, :okey, :sz, "
                "'EXTRACTED', 1, :cc, :tkey) "
                "on conflict (user_id, content_hash) do nothing returning id, status"
            ),
            {
                "id": doc_id,
                "u": user_id,
                "fn": f"{body.title[:80]}.txt",
                "hash": content_hash,
                "okey": object_key,
                "sz": len(data),
                "cc": len(raw_text),
                "tkey": text_key,
            },
        ).one_or_none()
        if row is None:
            existing = conn.execute(
                text(
                    "select id, status from documents where user_id = :u and content_hash = :hash"
                ),
                {"u": user_id, "hash": content_hash},
            ).one()
            return CaptureOut(document_id=str(existing.id), status=existing.status, duplicate=True)
        request.app.state.blobstore.put(object_key, data, "text/plain; charset=utf-8")
        request.app.state.blobstore.put(text_key, data, "text/plain; charset=utf-8")
        enqueue(
            conn,
            make_event(
                DocumentExtracted(
                    document_id=row.id,
                    page_count=1,
                    char_count=len(raw_text),
                    text_key=text_key,
                ),
                user_id=user_id,
            ),
        )
    return CaptureOut(document_id=str(row.id), status=row.status)


@router.post("/webhooks/n8n")
async def receive_n8n_webhook(request: Request) -> dict[str, Any]:
    cfg = request.app.state.settings
    raw_body = await request.body()
    sig = request.headers.get("x-retenera-signature")
    if not verify_hmac_signature(
        cfg.n8n_hmac_secret,
        raw_body,
        sig,
        allow_insecure=cfg.allow_insecure_webhooks,
    ):
        raise HTTPException(401, "invalid webhook signature")

    payload = WebhookIn.model_validate_json(raw_body)
    event_uuid = hashlib.sha256(f"n8n:{payload.event_id}".encode()).hexdigest()[:32]
    formatted_uuid = (
        f"{event_uuid[:8]}-{event_uuid[8:12]}-{event_uuid[12:16]}-"
        f"{event_uuid[16:20]}-{event_uuid[20:32]}"
    )
    with request.app.state.engine.begin() as conn:
        inserted = conn.execute(
            text(
                "insert into processed_events (consumer, event_id) "
                "values ('n8n-webhook', cast(:eid as uuid)) "
                "on conflict (consumer, event_id) do nothing returning event_id"
            ),
            {"eid": formatted_uuid},
        ).one_or_none()
        if inserted is None:
            return {"status": "duplicate", "event_id": payload.event_id}
    return {"status": "accepted", "event_id": payload.event_id, "action": payload.action}


@router.get("/webhook-deliveries")
def list_webhook_deliveries(
    request: Request,
    status: str | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 100))
    with request.app.state.engine.connect() as conn:
        if status:
            rows = (
                conn.execute(
                    text(
                        "select id, event_id, destination, status, attempt_count, max_attempts, "
                        "next_attempt_at, last_error, delivered_at, created_at "
                        "from webhook_deliveries where status = :st "
                        "order by updated_at desc limit :lim"
                    ),
                    {"st": status, "lim": limit},
                )
                .mappings()
                .all()
            )
        else:
            rows = (
                conn.execute(
                    text(
                        "select id, event_id, destination, status, attempt_count, max_attempts, "
                        "next_attempt_at, last_error, delivered_at, created_at "
                        "from webhook_deliveries order by updated_at desc limit :lim"
                    ),
                    {"lim": limit},
                )
                .mappings()
                .all()
            )
    return [dict(r) for r in rows]


@router.post("/webhook-deliveries/{delivery_id}/retry")
def retry_webhook_delivery(delivery_id: UUID, request: Request) -> dict[str, Any]:
    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text(
                "update webhook_deliveries "
                "set status = 'pending', attempt_count = 0, next_attempt_at = now(), "
                "last_error = null, lease_token = null, lease_expires_at = null, "
                "updated_at = now() "
                "where id = :id and status = 'failed' returning id, status"
            ),
            {"id": delivery_id},
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "failed webhook delivery not found")
    return {"id": str(row.id), "status": row.status}
