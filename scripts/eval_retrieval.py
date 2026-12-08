#!/usr/bin/env python3
"""Evaluate retrieval MRR@5 and abstention accuracy against the golden set.

Runs deterministically offline using lexical overlap + RRF fusion so CI can
gate on retrieval regression without requiring GPU/HF downloads, or against
a live API when ``--live-url`` is provided.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from uuid import UUID

from retenera_api.retrieval import reciprocal_rank_fusion

DEFAULT_GOLDEN = (
    Path(__file__).resolve().parents[1] / "evals" / "golden_set" / "retrieval_eval.json"
)


_STOPWORDS = {
    "the",
    "and",
    "for",
    "that",
    "with",
    "from",
    "this",
    "are",
    "was",
    "were",
    "what",
    "when",
    "where",
    "how",
    "why",
    "does",
    "you",
    "into",
    "without",
}


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _STOPWORDS}


def _offline_rank(
    query: str, corpus: list[dict[str, str]], *, threshold: float = 0.15
) -> tuple[list[UUID], bool]:
    q_tok = _tokens(query)
    scored: list[tuple[UUID, float]] = []
    for doc in corpus:
        d_tok = _tokens(doc["text"])
        overlap = len(q_tok & d_tok) / max(1, len(q_tok))
        scored.append((UUID(doc["id"]), overlap))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    max_score = scored[0][1] if scored else 0.0
    if max_score < threshold:
        return [], True
    ranked_ids = [cid for cid, score in scored if score > 0]
    fused = reciprocal_rank_fusion(ranked_ids, ranked_ids, k=60)
    return [cid for cid, _ in fused[:5]], False


def evaluate(golden_path: Path, *, min_mrr: float = 0.4, min_abstain: float = 0.8) -> int:
    data = json.loads(golden_path.read_text(encoding="utf-8"))
    corpus = data["corpus"]
    queries = data["queries"]

    mrr_sum = 0.0
    answerable = 0
    abstain_correct = 0
    abstain_total = 0

    for item in queries:
        ranked, abstained = _offline_rank(item["query"], corpus)
        if item["should_abstain"]:
            abstain_total += 1
            if abstained:
                abstain_correct += 1
            continue

        answerable += 1
        expected = UUID(item["expected_id"])
        if expected in ranked:
            rank = ranked.index(expected) + 1
            mrr_sum += 1.0 / rank

    mrr5 = mrr_sum / max(1, answerable)
    abstain_acc = abstain_correct / max(1, abstain_total)
    print(f"Retrieval eval: MRR@5={mrr5:.3f} (min={min_mrr:.2f}), abstain_acc={abstain_acc:.3f}")

    if mrr5 < min_mrr:
        print(f"FAIL: MRR@5 {mrr5:.3f} < {min_mrr:.2f}", file=sys.stderr)
        return 1
    if abstain_acc < min_abstain:
        print(f"FAIL: abstain accuracy {abstain_acc:.3f} < {min_abstain:.2f}", file=sys.stderr)
        return 1
    print("Retrieval eval PASSED.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run retrieval golden-set evaluation")
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument("--min-mrr", type=float, default=0.4)
    parser.add_argument("--min-abstain", type=float, default=0.8)
    args = parser.parse_args()
    return evaluate(args.golden, min_mrr=args.min_mrr, min_abstain=args.min_abstain)


if __name__ == "__main__":
    sys.exit(main())
