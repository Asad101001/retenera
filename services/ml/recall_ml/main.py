"""FastAPI ML service — /embed, /rerank, /entail endpoints."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel, Field

from recall_ml.models import embed, entail, load_models, rerank

log = logging.getLogger("recall.ml")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    log.info("Loading ML models…")
    load_models()
    log.info("Models ready")
    yield


app = FastAPI(title="Recall ML Service", lifespan=lifespan)


# ── request / response schemas ──────────────────────────────────────────────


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


# ── endpoints ────────────────────────────────────────────────────────────────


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
    return {"status": "ok"}
