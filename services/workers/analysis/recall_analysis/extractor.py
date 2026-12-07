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
    "all",
    "any",
    "both",
    "few",
    "same",
    "own",
    "so",
    "too",
    "just",
    "now",
    "here",
    "how",
    "why",
    "who",
    "however",
    "therefore",
    "thus",
    "since",
    "until",
    "unless",
    "although",
    "though",
    "because",
    "whether",
    "different",
    "similar",
    "various",
    "several",
    "multiple",
    "single",
    "certain",
    "common",
    "general",
    "specific",
    "particular",
    "main",
    "major",
    "minor",
    "new",
    "old",
    "first",
    "second",
    "third",
    "next",
    "last",
    "previous",
    "following",
    "example",
    "examples",
    "note",
    "notes",
    "figure",
    "table",
    "section",
    "chapter",
    "lost",
    "resend",
    "acked",
    "gives",
    "give",
    "given",
    "get",
    "gets",
    "got",
    "make",
    "makes",
    "made",
    "take",
    "takes",
    "taken",
    "send",
    "sends",
    "sent",
    "receive",
    "receives",
    "received",
    "handle",
    "handles",
    "handled",
    "provide",
    "provides",
    "provided",
    "include",
    "includes",
    "including",
    "contain",
    "contains",
    "require",
    "requires",
    "required",
    "need",
    "needs",
    "needed",
    "work",
    "works",
    "working",
    "occur",
    "occurs",
    "occurred",
    "happen",
    "happens",
    "happened",
    "become",
    "becomes",
    "became",
    "show",
    "shows",
    "shown",
    "call",
    "called",
    "known",
    "defined",
    "described",
    "explained",
    "discussed",
    "mentioned",
}

_INVALID_SUFFIXES = ("ed", "ing", "ly")
_ACRONYM_ALLOWLIST = {
    "udp",
    "tcp",
    "ip",
    "dns",
    "http",
    "https",
    "snmp",
    "arp",
    "icmp",
    "tls",
    "ssl",
    "ssh",
    "bgp",
    "ospf",
    "nat",
    "dhcp",
    "sql",
    "api",
    "cpu",
    "ram",
    "os",
    "io",
}

_DEF_PATTERN = re.compile(
    r"\b([A-Z][A-Za-z0-9-]*(?:\s+[A-Z0-9][A-Za-z0-9-]*){0,3})\s+"
    r"(?:is|are|refers to|means|represents)\s+([^.!?]{15,200}[.!?])"
)
_MULTI_CAP_PHRASE = re.compile(r"\b([A-Z][A-Za-z0-9-]*(?:\s+[A-Z0-9][A-Za-z0-9-]*){1,3})\b")
_ACRONYM_PATTERN = re.compile(r"\b([A-Z][A-Z0-9-]{1,9})\b")
_PREREQ_CUE = re.compile(
    r"\b(requires?|depends on|builds on|prerequisite|assumes|relies on)\b",
    re.IGNORECASE,
)
_GENERIC_Q_RE = re.compile(r"^explain how .+ works based on the source material\.?$", re.IGNORECASE)


@dataclass(slots=True)
class ExtractedConcept:
    name: str
    summary: str
    question_prompt: str
    question_answer: str
    difficulty: int = 3


def canonical_concept_key(name: str) -> str:
    """Normalize a concept label for deduplication without merging distinct concepts."""
    cleaned = re.sub(r"[^a-z0-9\s-]", " ", name.lower()).strip()
    tokens = [t for t in cleaned.split() if t not in {"the", "a", "an"}]
    if not tokens:
        return ""
    last = tokens[-1]
    if len(last) > 4 and last.endswith("s") and not last.endswith(("ss", "us", "is")):
        tokens[-1] = last[:-1]
    return " ".join(tokens)


def is_valid_concept_name(name: str) -> bool:
    """Reject stopwords, bare verbs/participles, adverbs, and empty fragments."""
    stripped = name.strip()
    if len(stripped) < 2 or len(stripped) > 120:
        return False
    tokens = re.findall(r"[A-Za-z0-9-]+", stripped)
    if not tokens:
        return False
    if len(tokens) == 1:
        tok = tokens[0]
        low = tok.lower()
        if low in _STOPWORDS:
            return False
        if tok.isupper() and (2 <= len(tok) <= 10 or low in _ACRONYM_ALLOWLIST):
            return True
        return not (len(low) < 4 or low.endswith(_INVALID_SUFFIXES))
    non_stop = [t for t in tokens if t.lower() not in _STOPWORDS]
    if not non_stop:
        return False
    return not (tokens[-1].lower() in _STOPWORDS or tokens[-1].lower().endswith("ly"))


def _clean_phrase(phrase: str) -> str:
    tokens = phrase.strip().split()
    while tokens and tokens[0].lower() in _STOPWORDS:
        tokens.pop(0)
    while tokens and tokens[-1].lower() in _STOPWORDS:
        tokens.pop()
    candidate = " ".join(tokens[:4])
    return candidate if is_valid_concept_name(candidate) else ""


def _is_grounded_in_text(item: ExtractedConcept, source_text: str) -> bool:
    """Verify the concept or its core terms appear in the source passage."""
    src_low = source_text.lower()
    name_low = item.name.lower().strip()
    if name_low in src_low:
        return True
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", name_low) if t not in _STOPWORDS]
    if not tokens:
        return False
    matched = sum(1 for t in tokens if t in src_low)
    return matched >= max(1, (len(tokens) + 1) // 2)


def _make_grounded_question(name: str, sentence: str) -> str:
    """Build a specific recall prompt anchored to the actual fact in *sentence*."""
    clean_sent = sentence.strip()
    def_match = _DEF_PATTERN.search(clean_sent)
    if def_match and canonical_concept_key(def_match.group(1)) == canonical_concept_key(name):
        return f"What is {name}, and what role does it play according to the text?"
    context_words = [
        w
        for w in re.findall(r"\b[A-Za-z][A-Za-z0-9-]{3,}\b", clean_sent)
        if w.lower() not in _STOPWORDS and w.lower() not in name.lower()
    ]
    if context_words:
        anchor = ", ".join(dict.fromkeys(context_words[:3]))
        return f"How does {name} relate to {anchor} in the provided passage?"
    return f"According to the passage, what is the key function or property of {name}?"


def extract_deterministic(text: str, *, max_concepts: int = 3) -> list[ExtractedConcept]:
    """Extract key concepts and study questions deterministically without an LLM."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 25]
    if not sentences:
        return []

    concepts: list[ExtractedConcept] = []
    seen: set[str] = set()
    used_sentences: set[int] = set()

    for idx, sent in enumerate(sentences):
        match = _DEF_PATTERN.search(sent)
        if not match:
            continue
        name = _clean_phrase(match.group(1))
        key = canonical_concept_key(name)
        if not name or not key or key in seen:
            continue
        seen.add(key)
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

    word_freq = Counter(
        w.lower()
        for w in re.findall(r"\b[A-Za-z][A-Za-z0-9-]{3,}\b", text)
        if w.lower() not in _STOPWORDS and not w.lower().endswith(_INVALID_SUFFIXES)
    )
    for idx, sent in enumerate(sentences):
        if idx in used_sentences:
            continue
        if len(concepts) >= max_concepts:
            break
        raw_candidates = _MULTI_CAP_PHRASE.findall(sent) + _ACRONYM_PATTERN.findall(sent)
        candidates = [_clean_phrase(m) for m in raw_candidates]
        candidates = [
            c
            for c in candidates
            if c and canonical_concept_key(c) and canonical_concept_key(c) not in seen
        ]
        if candidates:
            name = max(candidates, key=lambda c: (len(c.split()), len(c)))
        else:
            words = [
                w
                for w in re.findall(r"\b[A-Za-z][A-Za-z0-9-]{3,}\b", sent)
                if is_valid_concept_name(w) and canonical_concept_key(w) not in seen
            ]
            if not words:
                continue
            top_word = max(words, key=lambda w: (word_freq[w.lower()], len(w)))
            name = top_word.upper() if top_word.isupper() else top_word.title()
        key = canonical_concept_key(name)
        if not is_valid_concept_name(name) or not key or key in seen:
            continue
        seen.add(key)
        concepts.append(
            ExtractedConcept(
                name=name[:120],
                summary=sent[:300],
                question_prompt=_make_grounded_question(name[:120], sent),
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
        "the passage below.\n"
        "Rules:\n"
        "- Each concept 'name' MUST be a specific technical noun phrase or acronym explicitly "
        "present in the passage (never generic verbs, adjectives, or fragments like 'Lost', "
        "'Resend', 'Different', 'All', or 'Gives').\n"
        "- Do NOT output duplicate or synonymous concepts.\n"
        "- Each 'question_prompt' MUST test a concrete mechanism, distinction, or fact stated "
        "in the passage (never generic filler like 'Explain how X works based on "
        "the source material').\n"
        "- Both 'summary' and 'question_answer' must be strictly grounded in the passage.\n"
        "Return a JSON array of objects with keys: "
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
    except LLMUnavailableError:
        raise

    try:
        raw = resp.content.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL)
        items = json.loads(raw)
        if not isinstance(items, list):
            return extract_deterministic(text)
        out: list[ExtractedConcept] = []
        seen_keys: set[str] = set()
        for item in items[:5]:
            if not isinstance(item, dict):
                continue
            name = re.sub(r"\s+", " ", str(item.get("name", "")).strip())[:120]
            key = canonical_concept_key(name)
            if not is_valid_concept_name(name) or not key or key in seen_keys:
                continue
            q_prompt = re.sub(r"\s+", " ", str(item.get("question_prompt", "")).strip())
            q_answer = re.sub(r"\s+", " ", str(item.get("question_answer", "")).strip())
            summary = re.sub(r"\s+", " ", str(item.get("summary", "")).strip())[:500]
            if not q_prompt or not q_answer or _GENERIC_Q_RE.match(q_prompt):
                continue
            candidate = ExtractedConcept(
                name=name,
                summary=summary or q_answer[:300],
                question_prompt=q_prompt,
                question_answer=q_answer,
                difficulty=max(1, min(5, int(item.get("difficulty", 3)))),
            )
            if not _is_grounded_in_text(candidate, text):
                continue
            seen_keys.add(key)
            out.append(candidate)
        return out or extract_deterministic(text)
    except (ValueError, KeyError, TypeError):
        return extract_deterministic(text)
