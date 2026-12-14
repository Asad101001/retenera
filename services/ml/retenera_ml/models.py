"""ML model loading and inference — thread-safe lazy/background loading."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from sentence_transformers import CrossEncoder, SentenceTransformer

from retenera_ml.readiness import ModelReadiness

_CACHE = Path(os.environ.get("MODEL_CACHE_DIR", "models_cache"))

EMBED_MODEL = os.environ.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
RERANK_MODEL = os.environ.get("RERANK_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
NLI_MODEL = os.environ.get("NLI_MODEL", "cross-encoder/nli-MiniLM2-L6-H768")


@dataclass
class Models:
    embedder: SentenceTransformer
    reranker: CrossEncoder
    nli: CrossEncoder


_models: Models | None = None
_models_lock = threading.Lock()
_readiness = ModelReadiness()


def model_status() -> dict[str, str | bool | None]:
    """Return a safe snapshot of the model loader state for readiness checks."""
    return _readiness.snapshot()


def models_ready() -> bool:
    """Return True only once all models are loaded in memory."""
    return bool(_readiness.snapshot()["ready"])


def load_models() -> Models:
    """Load all models from cache (or download on first run), thread-safely."""
    global _models
    if _models is not None:
        return _models
    with _models_lock:
        if _models is not None:
            return _models
        _readiness.mark_loading()
        try:
            _CACHE.mkdir(parents=True, exist_ok=True)
            embedder = SentenceTransformer(EMBED_MODEL, cache_folder=str(_CACHE))
            reranker = CrossEncoder(
                RERANK_MODEL, max_length=512, automodel_args={"torch_dtype": "auto"}
            )
            nli = CrossEncoder(NLI_MODEL, max_length=512, automodel_args={"torch_dtype": "auto"})
            loaded = Models(embedder=embedder, reranker=reranker, nli=nli)
        except Exception as exc:
            _readiness.mark_failed(exc)
            raise
        _models = loaded
        _readiness.mark_ready()
        return loaded


def embed(texts: list[str]) -> list[list[float]]:
    """Embed a batch of texts -> list of float vectors."""
    m = load_models()
    vecs: np.ndarray = m.embedder.encode(
        texts,
        normalize_embeddings=True,
        batch_size=64,
        show_progress_bar=False,
    )
    return vecs.tolist()


def rerank(query: str, passages: list[str]) -> list[float]:
    """Score query-passage pairs with cross-encoder; higher is better."""
    m = load_models()
    pairs = [(query, p) for p in passages]
    scores: np.ndarray = m.reranker.predict(pairs, show_progress_bar=False)
    return scores.tolist()


def entail(premise: str, hypotheses: list[str]) -> list[float]:
    """Return entailment probability for each (premise, hypothesis) pair.

    The nli-MiniLM2 label order is: contradiction, neutral, entailment.
    """
    import torch
    from torch.nn.functional import softmax

    m = load_models()
    pairs = [(premise, h) for h in hypotheses]
    logits: np.ndarray = m.nli.predict(pairs, apply_softmax=False, show_progress_bar=False)
    probs = softmax(torch.tensor(logits), dim=-1).numpy()
    return probs[:, 2].tolist()
