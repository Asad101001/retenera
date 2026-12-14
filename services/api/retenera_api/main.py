import hashlib
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from prometheus_client import make_asgi_app
from pydantic import BaseModel
from redis import Redis
from sqlalchemy import Engine, text

from retenera_api.agent import router as agent_router
from retenera_api.edge import router as edge_router
from retenera_api.learning import router as learning_router
from retenera_api.learning import utc_now
from retenera_api.retrieval import QueryRequest, QueryResponse, retrieve_and_ground
from retenera_core.blobstore import BlobStore, make_blobstore
from retenera_core.config import Settings, get_settings
from retenera_core.db import make_engine, make_redis
from retenera_core.events import DocumentUploaded, make_event
from retenera_core.logging import (
    configure_logging,
    correlation_context,
    get_logger,
    new_correlation_id,
)
from retenera_core.metrics import HTTP_SECONDS
from retenera_core.outbox import count_webhook_deliveries, enqueue
from retenera_core.tracing import setup_tracing, span

log = get_logger("retenera.api")
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


class DocumentOut(BaseModel):
    id: UUID
    filename: str
    status: str
    page_count: int | None = None
    char_count: int | None = None
    error: str | None = None
    duplicate: bool = False


class ConceptOut(BaseModel):
    id: UUID
    name: str
    summary: str
    source_document_id: UUID | None = None


class QuestionOut(BaseModel):
    id: UUID
    concept_id: UUID
    prompt: str
    answer: str
    difficulty: int


def _query_documents(engine: Engine, user_id: UUID, limit: int = 50) -> list[DocumentOut]:
    limit = max(1, min(limit, 200))
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "select id, filename, status, page_count, char_count, error "
                "from documents where user_id = :user_id "
                "order by created_at desc limit :limit"
            ),
            {"user_id": user_id, "limit": limit},
        ).all()
    return [
        DocumentOut(
            id=r.id,
            filename=r.filename,
            status=r.status,
            page_count=r.page_count,
            char_count=r.char_count,
            error=r.error,
        )
        for r in rows
    ]


def create_app(
    *,
    engine: Engine | None = None,
    redis_client: "Redis[str] | None" = None,
    blobstore: BlobStore | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging("retenera-api", cfg.log_level)
        setup_tracing("retenera-api", cfg.otel_endpoint)
        app.state.engine = engine or make_engine(cfg.database_url)
        app.state.redis = redis_client or make_redis(cfg.redis_url)
        app.state.blobstore = blobstore or make_blobstore(cfg)
        app.state.blobstore.ensure()
        yield
        if engine is None:
            app.state.engine.dispose()

    app = FastAPI(title="Retenera API", version="0.2.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.clock = utc_now
    app.include_router(learning_router)
    app.include_router(agent_router)
    app.include_router(edge_router)
    app.mount("/metrics", make_asgi_app())

    @app.middleware("http")
    async def observe(request: Request, call_next: Any) -> Response:
        correlation_id = request.headers.get("x-correlation-id") or new_correlation_id()
        started = time.monotonic()
        with (
            correlation_context(correlation_id),
            span(f"{request.method} {request.url.path}"),
        ):
            response: Response = await call_next(request)
        route = request.scope.get("route")
        route_path = getattr(route, "path", "unmatched")
        elapsed = time.monotonic() - started
        HTTP_SECONDS.labels(request.method, route_path, str(response.status_code)).observe(elapsed)
        response.headers["x-correlation-id"] = correlation_id
        if route_path not in {"/health"}:
            log.info(
                "http_request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=round(elapsed * 1000, 1),
                correlation_id=correlation_id,
            )
        return response

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "index.html")

    @app.get("/ui/documents", response_class=HTMLResponse)
    def documents_partial(request: Request, limit: int = 50) -> HTMLResponse:
        docs = _query_documents(request.app.state.engine, cfg.default_user_id, limit)
        return templates.TemplateResponse(request, "documents.html", {"documents": docs})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready(request: Request) -> JSONResponse:
        checks: dict[str, str] = {}
        try:
            with request.app.state.engine.connect() as conn:
                conn.execute(text("select 1"))
                unsent = int(
                    conn.execute(
                        text("select count(*) from outbox where sent_at is null")
                    ).scalar_one()
                )
                failed_webhooks = count_webhook_deliveries(conn, "failed")
            checks["postgres"] = "ok"
            checks["outbox"] = "ok" if unsent < 1000 else f"backlog:{unsent}"
            checks["webhook_deliveries"] = (
                "ok" if failed_webhooks == 0 else f"degraded:failed={failed_webhooks}"
            )
        except Exception as exc:
            checks["postgres"] = f"error: {exc.__class__.__name__}"
            checks["outbox"] = "unavailable"
            checks["webhook_deliveries"] = "unavailable"
        try:
            request.app.state.redis.ping()
            checks["redis"] = "ok"
        except Exception as exc:
            checks["redis"] = f"error: {exc.__class__.__name__}"
        blobstore = getattr(request.app.state, "blobstore", None)
        if blobstore is not None and hasattr(blobstore, "client") and hasattr(blobstore, "bucket"):
            try:
                exists = blobstore.client.bucket_exists(blobstore.bucket)
                checks["blobstore"] = "ok" if exists else "error: BucketNotFound"
            except Exception as exc:
                checks["blobstore"] = f"error: {exc.__class__.__name__}"
        healthy = all(
            v == "ok"
            or (k == "outbox" and v.startswith("backlog:"))
            or (k == "webhook_deliveries" and v.startswith("degraded:"))
            for k, v in checks.items()
        )
        return JSONResponse(checks, status_code=200 if healthy else 503)

    @app.post("/documents", response_model=DocumentOut, status_code=202)
    def upload_document(
        request: Request, response: Response, file: Annotated[UploadFile, File()]
    ) -> DocumentOut:
        data = file.file.read(cfg.max_upload_bytes + 1)
        if len(data) > cfg.max_upload_bytes:
            raise HTTPException(413, "file too large")
        if not data.startswith(b"%PDF-"):
            raise HTTPException(415, "only PDF files are supported")
        content_hash = hashlib.sha256(data).hexdigest()
        user_id = cfg.default_user_id
        object_key = f"raw/{user_id}/{content_hash}.pdf"
        filename = os.path.basename(file.filename or "upload.pdf")[:255] or "upload.pdf"
        request.app.state.blobstore.put(object_key, data, "application/pdf")
        with request.app.state.engine.begin() as conn:
            row = conn.execute(
                text(
                    "insert into documents "
                    "(user_id, filename, content_type, content_hash, object_key, size_bytes) "
                    "values (:user_id, :filename, 'application/pdf', :hash, :key, :size) "
                    "on conflict (user_id, content_hash) do nothing "
                    "returning id, filename, status"
                ),
                {
                    "user_id": user_id,
                    "filename": filename,
                    "hash": content_hash,
                    "key": object_key,
                    "size": len(data),
                },
            ).one_or_none()
            if row is None:
                existing = conn.execute(
                    text(
                        "select id, filename, status, page_count, char_count, error "
                        "from documents where user_id = :user_id and content_hash = :hash"
                    ),
                    {"user_id": user_id, "hash": content_hash},
                ).one()
                response.status_code = 200
                return DocumentOut(
                    id=existing.id,
                    filename=existing.filename,
                    status=existing.status,
                    page_count=existing.page_count,
                    char_count=existing.char_count,
                    error=existing.error,
                    duplicate=True,
                )
            enqueue(
                conn,
                make_event(
                    DocumentUploaded(
                        document_id=row.id,
                        object_key=object_key,
                        filename=filename,
                        content_hash=content_hash,
                    ),
                    user_id=user_id,
                ),
            )
        log.info("document_accepted", document_id=str(row.id), size_bytes=len(data))
        return DocumentOut(id=row.id, filename=row.filename, status=row.status)

    @app.get("/documents/{document_id}", response_model=DocumentOut)
    def get_document(document_id: UUID, request: Request) -> DocumentOut:
        with request.app.state.engine.connect() as conn:
            row = conn.execute(
                text(
                    "select id, filename, status, page_count, char_count, error "
                    "from documents where id = :id and user_id = :user_id"
                ),
                {"id": document_id, "user_id": cfg.default_user_id},
            ).one_or_none()
        if row is None:
            raise HTTPException(404, "document not found")
        return DocumentOut(
            id=row.id,
            filename=row.filename,
            status=row.status,
            page_count=row.page_count,
            char_count=row.char_count,
            error=row.error,
        )

    @app.get("/documents", response_model=list[DocumentOut])
    def list_documents(request: Request, limit: int = 50) -> list[DocumentOut]:
        return _query_documents(request.app.state.engine, cfg.default_user_id, limit)

    @app.post("/query", response_model=QueryResponse)
    def query_documents(body: QueryRequest, request: Request) -> QueryResponse:
        return retrieve_and_ground(
            request.app.state.engine,
            user_id=cfg.default_user_id,
            query=body.query,
            settings=cfg,
            document_id=body.document_id,
            top_k=body.top_k,
        )

    @app.get("/concepts", response_model=list[ConceptOut])
    def list_concepts(request: Request, limit: int = 50) -> list[ConceptOut]:
        limit = max(1, min(limit, 200))
        with request.app.state.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "select id, name, summary, source_document_id from concepts "
                    "where user_id = :u order by created_at desc limit :limit"
                ),
                {"u": cfg.default_user_id, "limit": limit},
            ).all()
        return [
            ConceptOut(
                id=r.id,
                name=r.name,
                summary=r.summary,
                source_document_id=r.source_document_id,
            )
            for r in rows
        ]

    @app.get("/concepts/{concept_id}/questions", response_model=list[QuestionOut])
    def list_concept_questions(concept_id: UUID, request: Request) -> list[QuestionOut]:
        with request.app.state.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "select id, concept_id, prompt, answer, difficulty from questions "
                    "where user_id = :u and concept_id = :cid and grounded is true "
                    "order by created_at desc"
                ),
                {"u": cfg.default_user_id, "cid": concept_id},
            ).all()
        return [
            QuestionOut(
                id=r.id,
                concept_id=r.concept_id,
                prompt=r.prompt,
                answer=r.answer,
                difficulty=r.difficulty,
            )
            for r in rows
        ]

    return app


app = create_app()
