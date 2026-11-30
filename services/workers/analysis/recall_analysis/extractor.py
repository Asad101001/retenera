"""Concept graph and question extraction with deterministic fallback + optional LLM."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from recall_core.llm import LLMGateway, LLMUnavailableError


@dataclass(slots=True)
class ExtractedConcept:
    name: str
    summary: str
    question_prompt: str
    question_answer: str
    difficulty: int = 3


def extract_deterministic(text: str, *, max_concepts: int = 3) -> list[ExtractedConcept]:
    """Extract key concepts and study questions deterministically without an LLM."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 25]
    concepts: list[ExtractedConcept] = []
    seen: set[str] = set()
    for sent in sentences:
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", sent)]
        if not words:
            continue
        title = " ".join(words[:3]).title()
        key = title.lower()
        if key in seen:
            continue
        seen.add(key)
        concepts.append(
            ExtractedConcept(
                name=title,
                summary=sent[:300],
                question_prompt=f"Explain the role of {title} based on the material.",
                question_answer=sent,
                difficulty=3,
            )
        )
        if len(concepts) >= max_concepts:
            break
    return concepts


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
