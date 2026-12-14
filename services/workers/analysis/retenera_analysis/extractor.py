"""Concept graph and question extraction with keyphrase/definition fallback + optional LLM."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from retenera_core.llm import LLMGateway
from retenera_core.logging import get_logger

log = get_logger("retenera.analysis.extractor")


class LLMExtractionError(RuntimeError):
    """Raised when a provider returns malformed extraction output; the event should retry."""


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
_TECH_GERUNDS = {
    "addressing",
    "buffering",
    "caching",
    "clustering",
    "congestion",
    "demultiplexing",
    "encoding",
    "flooding",
    "forwarding",
    "framing",
    "hashing",
    "indexing",
    "logging",
    "multiplexing",
    "networking",
    "pipelining",
    "polling",
    "routing",
    "scheduling",
    "sharding",
    "streaming",
    "switching",
    "tunneling",
}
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
_GENERIC_Q_RE = re.compile(
    r"based on the source material|in the provided passage|"
    r"^according to the (passage|text|source)[, ]+what is the key|"
    r"^(explain|describe|define|discuss)\s+(how\s+)?[\w .-]{1,60}?(\s+works)?\.?$",
    re.IGNORECASE,
)
_PROPER_NOUN = re.compile(r"\b[A-Z][a-z][A-Za-z0-9-]{2,}\b")
_SENTENCE_END = (".", "!", "?", ":", ";")
_ANSWER_MIN_OVERLAP = 0.5
_ANSWER_MIN_NEW_TERMS = 2
_SUMMARY_MIN_OVERLAP = 0.5


@dataclass(slots=True)
class ExtractedConcept:
    name: str
    summary: str
    question_prompt: str
    question_answer: str
    difficulty: int = 3
    grounded: bool = False
    grounding_detail: str = ""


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


def is_valid_concept_name(name: str, *, trusted: bool = False) -> bool:
    """Reject stopwords, bare verbs/participles, adverbs, and empty fragments.

    ``trusted`` is for LLM-proposed names that are separately checked against the source
    passage; it allows single-word ``-ing`` terms such as "Sharding".
    """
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
        if len(low) < 4:
            return False
        if low.endswith("ing") and (trusted or low in _TECH_GERUNDS):
            return not low.endswith(("ed", "ly"))
        return not low.endswith(_INVALID_SUFFIXES)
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


def _stem(token: str) -> str:
    for suffix in ("ing", "ed", "es", "s", "ly"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return token


def _stems(text: str) -> set[str]:
    return {_stem(t) for t in re.findall(r"[a-z0-9]{3,}", text.lower()) if t not in _STOPWORDS}



def _ml_entailment_score(ml_base_url: str, premise: str, hypothesis: str) -> float:
    """Return the local NLI model's entailment probability for one answer."""
    with httpx.Client(base_url=ml_base_url.rstrip("/"), timeout=15.0) as client:
        response = client.post(
            "/entail", json={"premise": premise, "hypotheses": [hypothesis]}
        )
        response.raise_for_status()
        scores = response.json().get("entailment_probs")
    if not isinstance(scores, list) or len(scores) != 1:
        raise ValueError("ML entailment response has an invalid shape")
    score = float(scores[0])
    if not 0.0 <= score <= 1.0:
        raise ValueError("ML entailment score is outside [0, 1]")
    return score



def _grounding_detail(item: ExtractedConcept, source_text: str) -> str | None:
    """Return a short provenance note if name, question and answer trace to the source.

    The answer must overlap the source and carry at least two content words beyond the
    concept name, so "What is UDP?" / "UDP" is rejected.
    """
    src_tokens = set(re.findall(r"[a-z0-9]+", source_text.lower()))
    name_tokens = [t for t in re.findall(r"[a-z0-9]{2,}", item.name.lower()) if t not in _STOPWORDS]
    if not name_tokens:
        return None
    for tok in name_tokens:
        if (
            tok not in src_tokens
            and tok.rstrip("s") not in src_tokens
            and f"{tok}s" not in src_tokens
        ):
            return None
    src_stems = _stems(source_text)
    if not _stems(item.question_prompt) & src_stems:
        return None
    answer_stems = _stems(item.question_answer)
    if not answer_stems:
        return None
    overlap = len(answer_stems & src_stems) / len(answer_stems)
    if overlap < _ANSWER_MIN_OVERLAP:
        return None
    name_stems = {_stem(t) for t in name_tokens}
    if len(answer_stems - name_stems) < _ANSWER_MIN_NEW_TERMS:
        return None
    return f"name, question and answer matched source (answer overlap {overlap:.2f})"


def _cloze_question(name: str, sentence: str) -> str | None:
    """Fill-in-the-blank prompt built from the source sentence itself, or None."""
    pattern = re.compile(rf"\b{re.escape(name)}\b", re.IGNORECASE)
    if not pattern.search(sentence):
        return None
    blanked = pattern.sub("_____", sentence.strip())
    if len(re.findall(r"[A-Za-z]{3,}", blanked)) < 5:
        return None
    return f"Which term completes this statement from the material? {blanked}"


def _proper_nouns(sentence: str) -> list[str]:
    """Capitalized words that are not capitalized only because they start a sentence."""
    found: list[str] = []
    for m in _PROPER_NOUN.finditer(sentence):
        before = sentence[: m.start()].rstrip()
        if not before or before.endswith(_SENTENCE_END):
            continue
        found.append(m.group(0))
    return found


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
                grounded=True,
                grounding_detail="deterministic: definition sentence from source",
            )
        )
        if len(concepts) >= max_concepts:
            return concepts

    for idx, sent in enumerate(sentences):
        if idx in used_sentences:
            continue
        if len(concepts) >= max_concepts:
            break
        raw_candidates = (
            _MULTI_CAP_PHRASE.findall(sent) + _ACRONYM_PATTERN.findall(sent) + _proper_nouns(sent)
        )
        candidates = [_clean_phrase(m) for m in raw_candidates]
        candidates = [
            c
            for c in candidates
            if c and canonical_concept_key(c) and canonical_concept_key(c) not in seen
        ]
        candidates = [c for c in candidates if _cloze_question(c, sent)]
        if not candidates:
            continue
        name = max(candidates, key=lambda c: (len(c.split()), len(c)))[:120]
        question = _cloze_question(name, sent)
        if question is None:
            continue
        seen.add(canonical_concept_key(name))
        concepts.append(
            ExtractedConcept(
                name=name,
                summary=sent[:300],
                question_prompt=question,
                question_answer=name,
                difficulty=3,
                grounded=True,
                grounding_detail="deterministic: cloze built from source sentence",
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
    ml_base_url: str = "http://ml:8001",
    entailment_threshold: float = 0.7,
) -> list[ExtractedConcept]:
    """Extract concepts and questions with the LLM; validated and grounded in *text*.

    The deterministic extractor is used only when no provider is configured. Provider
    failures propagate so the event is retried instead of storing low-quality fallback
    output. A valid empty array means no concepts were found; malformed output raises
    ``LLMExtractionError`` so the event remains retryable.
    """
    if gateway is None or not gateway.providers:
        return extract_deterministic(text)
    prompt = (
        "Extract up to 3 core study concepts and one active-retenera question per concept from "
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
    resp = gateway.generate(
        prompt,
        system="You are a concise study-material extractor. Output valid JSON only.",
        max_tokens=800,
    )
    items = _parse_llm_items(resp.content)
    if items is None:
        log.warning("llm_extraction_unparseable", document_id=document_id, model=resp.model)
        raise LLMExtractionError(f"{resp.provider} returned malformed extraction JSON")
    if any(
        not isinstance(item, dict)
        or any(
            not isinstance(item.get(field), str) or not item[field].strip()
            for field in ("name", "question_prompt", "question_answer")
        )
        for item in items
    ):
        log.warning("llm_extraction_invalid_schema", document_id=document_id, model=resp.model)
        raise LLMExtractionError(
            f"{resp.provider} returned extraction items with an invalid schema"
        )

    out: list[ExtractedConcept] = []
    seen_keys: set[str] = set()
    rejected = 0
    for item in items[:5]:
        candidate = _build_candidate(item)
        key = canonical_concept_key(candidate.name) if candidate else ""
        if candidate is None or not key or key in seen_keys:
            rejected += 1
            continue
        detail = _grounding_detail(candidate, text)
        if detail is None:
            rejected += 1
            continue
        try:
            entailment = _ml_entailment_score(
                ml_base_url,
                f"Source material:\\n{text[:3000]}\\n"
                f"Question: {candidate.question_prompt}",
                candidate.question_answer,
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            log.warning(
                "llm_extraction_entailment_unavailable",
                document_id=document_id,
                model=resp.model,
                error=str(exc)[:150],
            )
            raise LLMExtractionError("source answer could not be semantically verified") from exc
        if entailment < entailment_threshold:
            rejected += 1
            continue
        candidate.grounded = True
        candidate.grounding_detail = f"{detail}; NLI entailment {entailment:.2f}"
        summary_stems = _stems(candidate.summary)
        if (
            not summary_stems
            or len(summary_stems & _stems(text)) / len(summary_stems) < _SUMMARY_MIN_OVERLAP
        ):
            candidate.summary = candidate.question_answer[:300]
        seen_keys.add(key)
        out.append(candidate)
    if rejected:
        log.info("llm_extraction_filtered", document_id=document_id, rejected=rejected)
    return out


def _parse_llm_items(raw: str) -> list[Any] | None:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL)
    data: Any
    try:
        data = json.loads(raw)
    except ValueError:
        start, end = raw.find("["), raw.rfind("]")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(raw[start : end + 1])
        except ValueError:
            return None
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    return data if isinstance(data, list) else None


def _build_candidate(item: Any) -> ExtractedConcept | None:
    if not isinstance(item, dict):
        return None
    name = re.sub(r"\s+", " ", str(item.get("name", "")).strip())[:120]
    q_prompt = re.sub(r"\s+", " ", str(item.get("question_prompt", "")).strip())
    q_answer = re.sub(r"\s+", " ", str(item.get("question_answer", "")).strip())
    summary = re.sub(r"\s+", " ", str(item.get("summary", "")).strip())[:500]
    if not is_valid_concept_name(name, trusted=True) or not q_prompt or not q_answer:
        return None
    if _GENERIC_Q_RE.search(q_prompt):
        return None
    try:
        difficulty = max(1, min(5, int(item.get("difficulty", 3))))
    except (TypeError, ValueError):
        difficulty = 3
    return ExtractedConcept(
        name=name,
        summary=summary or q_answer[:300],
        question_prompt=q_prompt,
        question_answer=q_answer,
        difficulty=difficulty,
    )
