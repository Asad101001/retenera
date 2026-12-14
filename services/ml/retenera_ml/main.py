"""FastAPI ML service — /embed, /rerank, /entail endpoints."""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from retenera_ml.models import embed, entail, load_models, model_status, rerank

log = logging.getLogger("retenera.ml")


def _load_models_in_background() -> None:
    try:
        load_models()
    except Exception:
        log.exception("Background ML model loading failed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    log.info("Starting background ML model loader...")
    threading.Thread(
        target=_load_models_in_background, name="ml-model-loader", daemon=True
    ).start()
    yield


app = FastAPI(title="Retenera ML Service", lifespan=lifespan)


class EmbedRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1)


class EmbedResponse(BaseModel):
    embeddings: list[list[float]]
    dim: int


class RerankRequest(BaseModel):
    query: str
    passages: list[str] = Field(..., min_length=1)


class RerankResponse(BaseModel):
    scores: list[float]


class EntailRequest(BaseModel):
    premise: str
    hypotheses: list[str] = Field(..., min_length=1)


class EntailResponse(BaseModel):
    entailment_probs: list[float]


@app.post("/embed", response_model=EmbedResponse)
def embed_endpoint(req: EmbedRequest) -> EmbedResponse:
    vecs = embed(req.texts)
    return EmbedResponse(embeddings=vecs, dim=len(vecs[0]) if vecs else 0)


@app.post("/rerank", response_model=RerankResponse)
def rerank_endpoint(req: RerankRequest) -> RerankResponse:
    scores = rerank(req.query, req.passages)
    return RerankResponse(scores=scores)


@app.post("/entail", response_model=EntailResponse)
def entail_endpoint(req: EntailRequest) -> EntailResponse:
    probs = entail(req.premise, req.hypotheses)
    return EntailResponse(entailment_probs=probs)


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness only: the process can answer HTTP requests."""
    return {"status": "ok"}


@app.get("/ready")
def ready() -> JSONResponse:
    """Readiness: all embedding, reranking, and entailment models are loaded."""
    state = model_status()
    if state["ready"]:
        return JSONResponse(
            {"status": "ready", "models_ready": True, "model_state": "ready"}
        )
    return JSONResponse(
        {
            "status": "not_ready",
            "models_ready": False,
            "model_state": state["state"],
            "model_error": state["error"],
        },
        status_code=503,
    )
