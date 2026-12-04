"""Concept graph and question extraction with keyphrase/definition fallback + optional LLM."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass

from recall_core.llm import LLMGateway, LLMUnavailableError

_STOPWORDS = {
    "the",
    "and",
    "for",
    "that",
    "with",
    "from",
    "this",
    "these",
    "those",
    "are",
    "was",
    "were",
    "been",
    "being",
    "have",
    "has",
    "had",
    "does",
    "did",
    "will",
    "would",
    "could",
    "should",
    "into",
    "onto",
    "upon",
    "about",
    "above",
    "below",
    "between",
    "through",
    "during",
    "before",
    "after",
    "without",
    "within",
    "while",
    "where",
    "when",
    "which",
    "what",
    "whose",
    "whom",
    "also",
    "only",
    "other",
    "such",
    "each",
    "more",
    "most",
    "some",
    "many",
    "very",
    "can",
    "may",
    "might",
    "must",
    "not",
    "but",
    "than",
    "then",
    "there",
    "their",
    "they",
    "them",
    "its",
    "our",
    "your",
    "you",
    "use",
    "used",
    "using",
    "uses",
    "based",
    "allows",
    "ensure",
    "ensures",
}

_DEF_PATTERN = re.compile(
    r"\b([A-Z][A-Za-z0-9-]*(?:\s+[A-Z0-9][A-Za-z0-9-]*){0,3})\s+"
    r"(?:is|are|refers to|means|represents)\s+([^.!?]{15,200}[.!?])"
)
_CAP_PHRASE = re.compile(r"\b([A-Z][A-Za-z0-9-]{2,}(?:\s+[A-Z][A-Za-z0-9-]{2,}){0,2})\b")
_PREREQ_CUE = re.compile(
    r"\b(requires?|depends on|builds on|prerequisite|assumes|relies on)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ExtractedConcept:
    name: str
    summary: str
    question_prompt: str
    question_answer: str
    difficulty: int = 3


def _clean_phrase(phrase: str) -> str:
    tokens = [t for t in phrase.strip().split() if t.lower() not in _STOPWORDS]
    return " ".join(tokens[:3])


def extract_deterministic(text: str, *, max_concepts: int = 3) -> list[ExtractedConcept]:
    """Extract key concepts and study questions deterministically without an LLM.

    Prioritizes explicit definitions, then capitalized multi-word technical phrases,
    then frequent domain unigrams/bigrams.
    """
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 25]
    if not sentences:
        return []

    concepts: list[ExtractedConcept] = []
    seen: set[str] = set()
    used_sentences: set[int] = set()

    # 1. Explicit definition patterns ("X is/refers to ...")
    for idx, sent in enumerate(sentences):
        match = _DEF_PATTERN.search(sent)
        if not match:
            continue
        name = _clean_phrase(match.group(1))
        if len(name) < 3 or name.lower() in seen:
            continue
        seen.add(name.lower())
        used_sentences.add(idx)
        concepts.append(
            ExtractedConcept(
                name=name,
                summary=sent[:300],
                question_prompt=f"Define {name} and explain its purpose in this context.",
                question_answer=sent,
                difficulty=3,
            )
        )
        if len(concepts) >= max_concepts:
            return concepts

    # 2. Capitalized technical phrases and TF-weighted domain terms
    word_freq = Counter(
        w.lower()
        for w in re.findall(r"\b[A-Za-z][A-Za-z0-9-]{3,}\b", text)
        if w.lower() not in _STOPWORDS
    )
    for idx, sent in enumerate(sentences):
        if idx in used_sentences:
            continue
        if len(concepts) >= max_concepts:
            break
        candidates = [_clean_phrase(m) for m in _CAP_PHRASE.findall(sent)]
        candidates = [c for c in candidates if len(c) >= 4 and c.lower() not in seen]
        if candidates:
            name = max(candidates, key=lambda c: len(c.split()))
        else:
            words = [
                w
                for w in re.findall(r"\b[A-Za-z][A-Za-z0-9-]{3,}\b", sent)
                if w.lower() not in _STOPWORDS
            ]
            if not words:
                continue
            top_word = max(words, key=lambda w: (word_freq[w.lower()], len(w)))
            name = top_word.upper() if top_word.isupper() else top_word.title()
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        concepts.append(
            ExtractedConcept(
                name=name[:120],
                summary=sent[:300],
                question_prompt=f"Explain how {name} works based on the source material.",
                question_answer=sent,
                difficulty=3,
            )
        )
    return concepts


def has_prerequisite_cue(text: str) -> bool:
    """Return True if *text* contains an explicit prerequisite/dependency cue."""
    return bool(_PREREQ_CUE.search(text))


def extract_with_llm(
    text: str,
    gateway: LLMGateway | None,
    *,
    document_id: str = "",
) -> list[ExtractedConcept]:
    """Use LLMGateway to extract structured concepts & questions, falling back deterministically."""
    if gateway is None or not gateway.providers:
        return extract_deterministic(text)
    prompt = (
        "Extract up to 3 core study concepts and one active-recall question per concept from "
        "the passage below. Return JSON array of objects with keys: "
        "name, summary, question_prompt, question_answer, difficulty (1-5).\n\n"
        f"Passage:\n{text[:3000]}"
    )
    try:
        resp = gateway.generate(
            prompt,
            system="You are a concise study-material extractor. Output valid JSON only.",
            max_tokens=800,
            defer_context={"document_id": document_id, "task": "knowledge_extract"},
        )
        raw = resp.content.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL)
        items = json.loads(raw)
        out: list[ExtractedConcept] = []
        for item in items[:5]:
            out.append(
                ExtractedConcept(
                    name=str(item["name"])[:120],
                    summary=str(item.get("summary", ""))[:500],
                    question_prompt=str(item["question_prompt"]),
                    question_answer=str(item["question_answer"]),
                    difficulty=max(1, min(5, int(item.get("difficulty", 3)))),
                )
            )
        return out or extract_deterministic(text)
    except (LLMUnavailableError, ValueError, KeyError, TypeError):
        return extract_deterministic(text)
