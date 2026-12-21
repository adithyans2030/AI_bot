"""What Alina understands of the unit: its concepts, taken from the notes,
each not_covered, confused or understood.

    not_covered ──(the teacher teaches it)──────────────► understood
         │
         └──(Alina asks about it)──► confused ──(the answer clears it up)──► understood
                                        │
                                        └── an open doubt: asked about again
                                            (at most once) when the teacher is
                                            back on the topic or invites questions

- The concepts are listed once per unit by one model call (validated JSON)
  and cached until the notes change. If that fails, each part of the notes
  becomes a concept, so this never stops a class.
- Every state change is made by code: from the teacher's words (local
  embeddings, no model call) and from the answer checks in doubts.py.
- Only the teacher's words are read (the session transcript holds nothing
  else). Nothing here describes students: it is Alina's own picture.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np

from . import config, doubts, ingestion, question_quality, retrieval, storage

log = logging.getLogger("student_model")

NOT_COVERED = "not_covered"
CONFUSED = "confused"
UNDERSTOOD = "understood"
STATES = (NOT_COVERED, CONFUSED, UNDERSTOOD)


@dataclass
class Concept:
    id: str
    name: str
    summary: str
    chunk_ids: List[str] = field(default_factory=list)
    state: str = NOT_COVERED
    taught_words: int = 0  # teacher words matched to this concept so far
    doubt: str = ""  # what is still unclear to Alina, when confused
    doubt_question: str = ""  # her question that left it unclear
    doubt_since: Optional[float] = None
    reasked: bool = False  # an open doubt is asked about again at most once
    earlier_class: bool = False  # the open doubt is remembered from an earlier class
    classes_open: int = 0  # how many earlier classes it has stayed open (course_memory.py)

    @property
    def text(self) -> str:
        return f"{self.name}. {self.summary}"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "state": self.state, "doubt": self.doubt or None,
            "earlier_class": self.earlier_class and bool(self.doubt),
        }


# --- Listing the concepts (once per unit) ---

EXTRACT_PROMPT = (
    "You read the notes of a university course unit and list the key concepts a student must "
    "understand from them. Use only what the notes say.\n"
    "- 4 to 12 concepts, in the order the notes teach them.\n"
    "- name: 2 to 6 words. summary: one sentence, from the notes, saying what it is.\n"
    "- parts: the numbers of the parts of the notes it comes from.\n"
    'Reply with JSON only, no other text: {"concepts": [{"name": "...", "summary": "...", '
    '"parts": [1]}]}'
)

_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def notes_hash(chunk_texts: List[str]) -> str:
    return hashlib.sha1("\n\x00".join(chunk_texts).encode("utf-8")).hexdigest()


def build_extract_prompt(chunk_texts: List[str]) -> str:
    per_part = max(40, config.CONCEPT_NOTES_MAX_WORDS // max(1, len(chunk_texts)))
    parts = [f"Part {i}:\n{' '.join(t.split()[:per_part])}" for i, t in enumerate(chunk_texts, start=1)]
    return "\n\n".join(parts) + "\n\nList the concepts now."


def parse_concepts(text: str, chunk_ids: List[str]) -> List[Dict[str, Any]]:
    """Validate the model's JSON. Unusable entries are dropped; [] if nothing
    usable is left."""
    match = _JSON_OBJECT.search(text or "")
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return []
    items = data.get("concepts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    concepts: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())
        summary = " ".join(str(item.get("summary") or "").split())
        if not name or not summary or len(name.split()) > 8 or name.lower() in seen:
            continue
        parts = item.get("parts") if isinstance(item.get("parts"), list) else []
        ids = [chunk_ids[p - 1] for p in parts if isinstance(p, int) and 1 <= p <= len(chunk_ids)]
        seen.add(name.lower())
        concepts.append({"name": name, "summary": " ".join(summary.split()[:50]), "chunk_ids": ids})
        if len(concepts) == config.CONCEPT_MAX:
            break
    return concepts


def concepts_from_parts(chunk_ids: List[str], chunk_texts: List[str]) -> List[Dict[str, Any]]:
    """No model: each part of the notes is a concept, named by its start."""
    concepts = []
    for chunk_id, text in zip(chunk_ids, chunk_texts):
        first = (question_quality.sentences(text, min_words=3) or [text])[0]
        if first.strip():
            concepts.append({
                "name": " ".join(first.split()[:8]), "summary": " ".join(first.split()[:40]), "chunk_ids": [chunk_id],
            })
    return concepts[: config.CONCEPT_MAX]


def _ask_model(chunk_texts: List[str]) -> str:
    from .question_gen import get_client  # same client, model and timeout as the rest

    response = get_client().chat.completions.create(
        model=config.LLM_MODEL,
        messages=[
            {"role": "system", "content": EXTRACT_PROMPT},
            {"role": "user", "content": build_extract_prompt(chunk_texts)},
        ],
        temperature=0.1,
        max_tokens=1200,
    )
    return response.choices[0].message.content or ""


def unit_concepts(unit_id: str, chunk_ids: List[str], chunk_texts: List[str]) -> List[Dict[str, Any]]:
    """The unit's concepts: from the cache while the notes are unchanged,
    else one model call (cached only if it worked), else the parts."""
    if not chunk_texts:
        return []
    digest = notes_hash(chunk_texts)
    cached = storage.load_concepts(unit_id)
    if cached and cached.get("notes_hash") == digest and cached.get("concepts"):
        return cached["concepts"]
    try:
        concepts = parse_concepts(_ask_model(chunk_texts), chunk_ids)
    except Exception as exc:
        log.warning("Couldn't list the unit's concepts with the model: %s", exc)
        concepts = []
    if concepts:
        storage.save_concepts(unit_id, {"notes_hash": digest, "concepts": concepts})
        return concepts
    return concepts_from_parts(chunk_ids, chunk_texts)


# --- Alina's picture during a class ---


class StudentModel:
    def __init__(self, concepts: List[Dict[str, Any]]):
        self.concepts = [
            Concept(id=f"k{i}", name=c["name"], summary=c["summary"], chunk_ids=list(c.get("chunk_ids") or []))
            for i, c in enumerate(concepts)
        ]
        self.vectors = (
            ingestion.embed_texts([c.text for c in self.concepts]) if self.concepts else np.zeros((0, 0), np.float32)
        )
        self.processed_until = float("-inf")  # transcript read up to this timestamp

    def get(self, concept_id: Optional[str]) -> Optional[Concept]:
        return next((c for c in self.concepts if c.id == concept_id), None)

    def _similarities(self, text: str) -> np.ndarray:
        return retrieval.cosine_similarity(ingestion.embed_text(text), self.vectors)

    def concept_for(self, question: str) -> Optional[Concept]:
        """The concept a question of Alina's is about, if any is close enough."""
        if not self.concepts or not question.strip():
            return None
        sims = self._similarities(question)
        best = int(np.argmax(sims))
        return self.concepts[best] if float(sims[best]) >= config.CONCEPT_QUESTION_SIMILARITY else None

    # The teacher's words.
    def note_teaching(self, transcript: List[Dict[str, Any]], until: float) -> List[Dict[str, Any]]:
        """Read the teacher's words that arrived since the last call (up to
        `until`, so captions still being corrected wait). Each sentence counts
        towards the concept it is closest to, if close enough; a concept
        taught for CONCEPT_TAUGHT_WORDS is understood, unless Alina is
        confused about it (only an answer clears that up). Returns changes."""
        new = [t["text"] for t in transcript if self.processed_until < t["timestamp"] <= until]
        self.processed_until = max(self.processed_until, until)
        said = question_quality.sentences(" ".join(new), min_words=4)
        if not said or not self.concepts:
            return []
        vectors = ingestion.embed_texts(said)
        changes = []
        for sentence, vector in zip(said, vectors):
            row = retrieval.cosine_similarity(vector, self.vectors)
            best = int(np.argmax(row))
            if float(row[best]) < config.CONCEPT_MATCH_SIMILARITY:
                continue
            concept = self.concepts[best]
            concept.taught_words += len(sentence.split())
            if concept.state == NOT_COVERED and concept.taught_words >= config.CONCEPT_TAUGHT_WORDS:
                concept.state = UNDERSTOOD
                changes.append(_change(concept, NOT_COVERED, "The teacher taught it."))
        return changes

    # Alina's questions and the teacher's answers.
    def note_question(self, concept: Optional[Concept], question: str, now: float) -> List[Dict[str, Any]]:
        """Alina asked about it: she wasn't sure, until the answer says otherwise."""
        if concept is None or concept.state == CONFUSED:
            return []
        before, concept.state = concept.state, CONFUSED
        concept.doubt, concept.doubt_question, concept.doubt_since = "", question, now
        return [_change(concept, before, "Alina asked about it.")]

    def note_answer(self, concept: Optional[Concept], doubt: doubts.Doubt, now: float) -> List[Dict[str, Any]]:
        """After an answer check: answered clears the doubt; otherwise what is
        still unclear stays as an open doubt."""
        if concept is None:
            return []
        before = concept.state
        if doubt.status == doubts.ANSWERED:
            concept.state, concept.doubt = UNDERSTOOD, ""
            return [_change(concept, before, "The teacher's answer cleared it up.")] if before != UNDERSTOOD else []
        if doubt.status in doubts.STATUSES:  # partly / not answered / not yet addressed
            concept.state = CONFUSED
            concept.doubt = doubt.missing or doubt.question
            concept.doubt_question = doubt.question
            return [_change(concept, before, f"Still unclear: {concept.doubt}")] if before != CONFUSED else []
        return []

    # Open doubts.
    def open_doubt(self, window_text: str, invited: bool, now: float) -> Optional[Concept]:
        """The open doubt worth asking about now, chosen by code: Alina is
        still confused about it, hasn't asked about it again yet, some time
        has passed, and the teacher is back on the topic or invites
        questions."""
        candidates = [
            c for c in self.concepts
            if c.state == CONFUSED and c.doubt and not c.reasked
            and c.doubt_since is not None and now - c.doubt_since >= config.OPEN_DOUBT_MIN_SECONDS
        ]
        if not candidates:
            return None
        if not window_text.strip():
            return candidates[0] if invited else None
        sims = self._similarities(window_text)
        index = {c.id: i for i, c in enumerate(self.concepts)}
        best = max(candidates, key=lambda c: float(sims[index[c.id]]))
        on_topic = float(sims[index[best.id]]) >= config.OPEN_DOUBT_RELEVANCE
        return best if on_topic or invited else None

    def summary(self) -> Dict[str, Any]:
        counts = {state: sum(1 for c in self.concepts if c.state == state) for state in STATES}
        return {"counts": counts, "concepts": [c.as_dict() for c in self.concepts]}


def _change(concept: Concept, before: str, why: str) -> Dict[str, Any]:
    return {"concept": concept.name, "from": before, "to": concept.state, "why": why}
