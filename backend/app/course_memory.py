"""Alina's memory across classes: a short summary of her OWN state, per
course and notes, saved at the end of a class and loaded in the next one.

    {"units": {"<unit_id>": {
        "updated_at": 1797830000.0,
        "concepts": [
            {"name": "TCP Flow Control", "summary": "...", "state": "understood"},
            {"name": "Slow Start", "summary": "...", "state": "confused",
             "doubt": "how the threshold is chosen",
             "doubt_question": "Professor, why does ...?", "classes_open": 1}
        ]}}}

- Only what Alina understood and what is still unclear to her: concept
  names and summaries (from the notes), her own questions, and what the
  answer check said was missing.
  Nothing about students, no attendance or participation, no transcript.
- No model calls: concepts are matched by name, or, when the notes changed
  and the concepts were listed again, by name and summary with local
  embeddings: a concept's own new version scored 0.53-0.94, any other at
  most 0.69 (names alone don't work: "TCP Flow Control" vs "TCP Congestion
  Control" is 0.85). Unmatched, it is simply forgotten.
- Short by design: not-covered concepts aren't kept, at most
  MEMORY_MAX_DOUBTS open doubts, each carried to at most
  MEMORY_DOUBT_CLASSES later classes, at most MEMORY_MAX_UNITS notes.
- Any failure (missing or broken file) means Alina starts afresh, as before.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

import numpy as np

from . import config, ingestion, retrieval, storage, student_model
from .student_model import CONFUSED, NOT_COVERED, UNDERSTOOD

log = logging.getLogger("course_memory")

# A re-listed concept must also beat the next best by this much: when two
# are about as close, neither is trusted.
MATCH_MARGIN = 0.05


def course_key(session: Dict[str, Any]) -> str:
    """One memory file per course; classes started outside a course (the
    Live class page) share "local", kept apart by their notes."""
    return str(session.get("course_id") or "local")


def load(key: str, unit_id: str) -> Optional[Dict[str, Any]]:
    entry = (storage.load_memory(key).get("units") or {}).get(unit_id)
    return entry if isinstance(entry, dict) and isinstance(entry.get("concepts"), list) else None


# --- Starting a class from it ---


def _match(student: student_model.StudentModel, remembered: List[Dict[str, Any]]) -> List[tuple]:
    """(remembered entry, concept) pairs: same name, else close enough in
    meaning. Each concept is matched at most once."""
    by_name = {c.name.casefold(): c for c in student.concepts}
    pairs, used, rest = [], set(), []
    for item in remembered:
        concept = by_name.get(str(item.get("name") or "").casefold())
        if concept is not None and concept.id not in used:
            pairs.append((item, concept))
            used.add(concept.id)
        else:
            rest.append(item)
    rest = [item for item in rest if str(item.get("name") or "").strip()]
    if rest and student.concepts:
        # The notes changed, so the list was made again: compare meanings.
        texts = [f"{item['name']}. {item.get('summary') or ''}".strip() for item in rest]
        for item, vector in zip(rest, ingestion.embed_texts(texts)):
            row = retrieval.cosine_similarity(vector, student.vectors)
            order = np.argsort(-row)
            best = int(order[0])
            second = float(row[order[1]]) if len(order) > 1 else 0.0
            concept = student.concepts[best]
            if (
                float(row[best]) >= config.MEMORY_MATCH_SIMILARITY
                and float(row[best]) - second >= MATCH_MARGIN
                and concept.id not in used
            ):
                pairs.append((item, concept))
                used.add(concept.id)
    return pairs


def apply(student: student_model.StudentModel, entry: Dict[str, Any]) -> Dict[str, int]:
    """Start this class from what Alina remembers. Returns counts."""
    understood = doubts = 0
    for item, concept in _match(student, entry.get("concepts") or []):
        state = item.get("state")
        if state == UNDERSTOOD:
            concept.state = UNDERSTOOD
            understood += 1
        elif state == CONFUSED:
            concept.state = CONFUSED
            doubt = " ".join(str(item.get("doubt") or "").split())
            if doubt:
                concept.doubt = doubt
                concept.doubt_question = " ".join(str(item.get("doubt_question") or "").split())
                # From an earlier class: old enough to ask about once the
                # teacher is on the topic or invites questions.
                concept.doubt_since = float("-inf")
                concept.earlier_class = True
                concept.classes_open = max(1, int(item.get("classes_open") or 1))
                doubts += 1
    return {"understood": understood, "open_doubts": doubts}


# --- Saving it at the end of a class ---


def summarize(student: student_model.StudentModel) -> Dict[str, Any]:
    """Alina's state now, short. An open doubt carried from an earlier class
    and still open counts one more class; past MEMORY_DOUBT_CLASSES it is let
    go (the concept stays confused, without a doubt to ask about)."""
    concepts, open_doubts = [], 0
    for c in student.concepts:
        if c.state == NOT_COVERED:
            continue
        item: Dict[str, Any] = {"name": c.name, "summary": c.summary, "state": c.state}
        if c.state == CONFUSED and c.doubt:
            classes_open = c.classes_open + 1 if c.earlier_class else 1
            if classes_open <= config.MEMORY_DOUBT_CLASSES and open_doubts < config.MEMORY_MAX_DOUBTS:
                item.update(doubt=c.doubt, doubt_question=c.doubt_question, classes_open=classes_open)
                open_doubts += 1
        concepts.append(item)
    return {"updated_at": time.time(), "concepts": concepts}


def save(key: str, unit_id: str, student: student_model.StudentModel) -> Dict[str, int]:
    """Replace this unit's entry with Alina's state now. Returns counts."""
    data = storage.load_memory(key)
    units = data.get("units") if isinstance(data.get("units"), dict) else {}
    units[unit_id] = summarize(student)
    # Keep the most recent notes only.
    keep = sorted(units, key=lambda u: (units[u] or {}).get("updated_at") or 0, reverse=True)[: config.MEMORY_MAX_UNITS]
    storage.save_memory(key, {"units": {u: units[u] for u in keep}})
    concepts = units[unit_id]["concepts"]
    return {
        "understood": sum(1 for c in concepts if c["state"] == UNDERSTOOD),
        "open_doubts": sum(1 for c in concepts if c.get("doubt")),
    }
