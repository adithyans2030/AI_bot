"""Choosing what to ask about, and the best of several generated questions.

A small local model can phrase a question well but is poor at judging
whether it is worth asking. So the judging is done here, in code; nothing
in this module calls the LLM.

1. pick_targets: facts in the course notes that fit what the teacher is
   saying but that the teacher has NOT said yet. Each question is written
   to have one of these facts as its answer, so it can be answered from
   the course and hasn't been answered already.
2. assess: the finished questions are checked (one complete question,
   sensible length, on topic, not a repeat, not the teacher's own sentence
   handed back, doesn't give its answer away) and ranked.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np

from . import config, ingestion, retrieval

# Phrases that give away the prompt, or aren't something to say in class.
_META = re.compile(
    r"\b(?:the|these|your|our|provided|given) (?:unit |course |study )?(?:notes?|materials?|transcript|passage|text|facts?)\b"
    r"|\bas an ai\b|\bfact \d\b|\bthe teacher\b"
    # Tails that talk about the prompt: "...even though it's not explicitly
    # mentioned in the explanation?"
    r"|\b(?:explicitly|not|never|wasn'?t|isn'?t) (?:been )?mentioned\b|\bthe explanation\b"
    r"|\bdoesn'?t always make sense\b",
    re.IGNORECASE,
)
# Labels small models put in front: "1.", "- ", "**2:**", "Question 2:"
_LABEL = re.compile(
    r"^\s*(?:[-*•]+\s*)?\**\s*(?:(?:fact|question|q)\s*)?(?:(?P<n>\d+)\s*[.):\]]+)?\s*\**\s*",
    re.IGNORECASE,
)
_OPEN = re.compile(r"\b(?:why|how|what if|what happens|what would|which|when would|what makes)\b", re.IGNORECASE)
# "so X, right?" and "does that mean X?" mostly restate what was just said.
_RESTATES = re.compile(
    r"\bdoes (?:that|this|it) mean\b|\bright\?$|\bis that (?:right|correct)\?$|\bcorrect\?$", re.IGNORECASE
)
# A fact worded like this needs the sentence before it to make sense.
_DEPENDENT = re.compile(
    r"^(?:this|that|these|those|it|its|they|such|both|otherwise|however|therefore|because of this|in total"
    r"|for example)\b|\b(?:found this way|already described|described above|as above|this (?:guarantee|same|specific))\b",
    re.IGNORECASE,
)
# Study advice isn't a fact worth a question.
_NOT_A_FACT = re.compile(r"\b(?:exam|past[- ]paper|textbook exercises?|this (?:unit|chapter|module|lecture))\b", re.IGNORECASE)
_STOP = set(
    "a an the and or but if then than so of to in on at by for from with as is are was were be been being it its this "
    "that these those there here we you they he she do does did has have had can could will would should may might "
    "must not no only just also very more most much many what which who why how when where".split()
)
_ANGLES = (
    ("what_if", re.compile(r"\bwhat (?:if|happens|would)\b|\bsuppose\b|\bif (?:we|you|i|the|a)\b", re.IGNORECASE)),
    ("why", re.compile(r"\bwhy\b|\bhow come\b|\bwhat makes\b", re.IGNORECASE)),
    ("how", re.compile(r"\bhow\b", re.IGNORECASE)),
)


@dataclass
class Target:
    """A fact from the notes for a question to be about."""

    fact: str
    context: str = ""  # the sentence before, when the fact refers back to it
    score: float = 0.0


@dataclass
class Candidate:
    text: str
    target: Optional[Target] = None
    grounding: float = 0.0
    relevance: float = 0.0
    repeat: float = 0.0  # similarity to the closest question already asked
    echo: float = 0.0  # similarity to the closest sentence the teacher said
    leak: float = 0.0  # share of the fact's own words the question gives away
    on_fact: float = 0.0  # similarity to the fact it was written for
    score: float = 0.0
    problem: Optional[str] = None
    source: str = "notes"  # "notes": a fact from the notes; "live": what the teacher just said


def sentences(text: str, min_words: int = 4) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    return [s.strip() for s in parts if len(s.split()) >= min_words]


def _words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP and len(w) > 1}


def _stems(text: str) -> set:
    """Rough stems, so "denormalize" and "denormalizing" match."""
    return {w[:5] for w in _words(text)}


def adds_something(question: str, fact: str, transcript: str) -> bool:
    """Whether the question brings in any idea from its fact that the
    teacher hasn't used. One that doesn't is usually asking for what was
    just explained ("Why would they denormalize?")."""
    return bool((_stems(question) & _stems(fact)) - _stems(transcript))


def _closest(queries: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    """For each row of matrix, its similarity to the closest query."""
    return np.max(np.stack([retrieval.cosine_similarity(q, matrix) for q in queries]), axis=0)


def pick_targets(
    chunk_texts: Sequence[str],
    transcript: str,
    previous_questions: Sequence[str] = (),
    count: int = 4,
) -> List[Target]:
    """The facts most worth asking about now: close to what the teacher is
    saying (their last sentences count most), not yet said by the teacher,
    not already asked about, and different from each other."""
    facts: List[Target] = []
    passages: List[str] = []  # each fact with its neighbouring sentences
    for chunk in chunk_texts:
        listed = sentences(chunk, min_words=7)
        for i, fact in enumerate(listed):
            if len(fact.split()) > 60 or fact.endswith("?") or _NOT_A_FACT.search(fact):
                continue
            facts.append(Target(fact=fact, context=listed[i - 1] if i and _DEPENDENT.search(fact) else ""))
            passages.append(" ".join(listed[max(0, i - 1) : i + 2]))
    if not facts:
        # Notes written as short bullet points: take each chunk's start.
        facts = [Target(fact=" ".join(chunk.split()[:50])) for chunk in chunk_texts if chunk.strip()]
        passages = [t.fact for t in facts]
    if not facts:
        return []

    vecs = ingestion.embed_texts([f"{t.context} {t.fact}".strip() for t in facts])
    nothing = np.zeros(len(facts), dtype=np.float32)
    relevance, covered, asked = nothing, nothing, nothing
    said = sentences(transcript)
    if transcript.strip():
        window = retrieval.cosine_similarity(ingestion.embed_text(transcript), vecs)
        latest = retrieval.cosine_similarity(ingestion.embed_text(" ".join(said[-3:]) or transcript), vecs)
        # The passage a fact sits in says what it is about better than the
        # sentence alone ("it never moves other nodes" could be anything).
        passage = retrieval.cosine_similarity(ingestion.embed_text(transcript), ingestion.embed_texts(passages))
        relevance = 0.35 * window + 0.35 * latest + 0.6 * passage
    if said:
        # Compared without the context sentence: what matters is whether
        # this fact itself has been said.
        # A fact can be spread over two sentences of speech, so pairs count.
        spoken = said + [f"{a} {b}" for a, b in zip(said, said[1:])]
        covered = _closest(ingestion.embed_texts(spoken), ingestion.embed_texts([t.fact for t in facts]))
    if previous_questions:
        asked = _closest(ingestion.embed_texts(list(previous_questions)), vecs)

    said_words = _words(transcript)
    for i, target in enumerate(facts):
        fact_words = _words(target.fact)
        new_share = len(fact_words - said_words) / max(1, len(fact_words))
        target.score = float(
            relevance[i]
            - 1.2 * max(0.0, covered[i] - 0.55)
            - 0.8 * max(0.0, asked[i] - 0.45)
            + 0.15 * new_share
        )

    # Greedy pick, steering away from facts too like one already picked.
    order = sorted(range(len(facts)), key=lambda i: -facts[i].score)
    unsaid = [i for i in order if covered[i] < config.QUESTION_COVERED_SIMILARITY]
    picked: List[int] = []
    for i in unsaid:
        if len(picked) == count:
            break
        if picked and float(np.max(retrieval.cosine_similarity(vecs[i], vecs[picked]))) > 0.8:
            continue
        picked.append(i)
    return [facts[i] for i in picked]


def angle(question: str) -> str:
    for name, pattern in _ANGLES:
        if pattern.search(question):
            return name
    return "other"


def clean(line: str) -> str:
    """One line of the model's reply, without its label, quotes or markup."""
    text = _LABEL.sub("", line.strip(), count=1)
    text = " ".join(text.replace("**", "").strip().strip("\"“”").split())
    return text[:1].upper() + text[1:]


def _first_question(text: str) -> str:
    """"What if X? Would Y?" -> "What if X?": two questions at once are hard
    to answer out loud."""
    first = text[: text.find("?") + 1]
    # A short opener ("Wait, really?") isn't the question itself.
    return first if len(first.split()) >= config.QUESTION_MIN_WORDS else text


def parse_candidates(reply: str, targets: Sequence[Target] = ()) -> List[Candidate]:
    """The separate questions in a model reply, labels removed, each matched
    to the fact it was written for (by its number, else by its position)."""
    candidates: List[Candidate] = []
    seen = set()
    for line in (reply or "").splitlines():
        if "?" not in line:
            continue
        label = _LABEL.match(line.strip())
        number = int(label.group("n")) if label and label.group("n") else len(candidates) + 1
        text = clean(line)
        text = _first_question(text[: text.rfind("?") + 1])
        if text.lower() in seen:
            continue
        seen.add(text.lower())
        target = targets[number - 1] if 1 <= number <= len(targets) else None
        candidates.append(Candidate(text=text, target=target))
    return candidates


def form_problem(text: str) -> Optional[str]:
    """Why this can't be asked as it stands, judged on wording alone."""
    words = len(text.split())
    if not text.endswith("?"):
        return "not_a_question"
    if words < config.QUESTION_MIN_WORDS:
        return "too_short"
    if words > config.QUESTION_MAX_WORDS:
        return "too_long"
    if text.count("?") > 1:
        return "several_questions"
    if _META.search(text):
        return "mentions_source"
    return None


def assess(
    candidates: List[Candidate],
    chunk_texts: Sequence[str],
    transcript: str,
    previous_questions: Sequence[str] = (),
) -> List[Candidate]:
    """Every candidate with its scores, best first. Ones with a `problem`
    come last and must not be asked."""
    for c in candidates:
        c.problem = form_problem(c.text)
    usable = [c for c in candidates if c.problem is None]
    if usable:
        vectors = ingestion.embed_texts([c.text for c in usable])
        said = sentences(transcript)
        notes = list(chunk_texts)
        note_vecs = ingestion.embed_texts(notes) if notes else None
        said_vecs = ingestion.embed_texts(said) if said else None
        window_vec = ingestion.embed_text(transcript) if transcript.strip() else None
        asked_vecs = ingestion.embed_texts(list(previous_questions)) if previous_questions else None
        last_angle = angle(previous_questions[-1]) if previous_questions else None

        for c, vec in zip(usable, vectors):
            if note_vecs is not None:
                # Same measure as the off-topic guard in session_manager.
                c.grounding = float(np.max(retrieval.cosine_similarity(vec, note_vecs)))
            if window_vec is not None:
                c.relevance = float(retrieval.cosine_similarity(vec, window_vec[None, :])[0])
            if asked_vecs is not None:
                c.repeat = float(np.max(retrieval.cosine_similarity(vec, asked_vecs)))
            if said_vecs is not None:
                c.echo = float(np.max(retrieval.cosine_similarity(vec, said_vecs)))
            if c.target is not None:
                fact_vec = ingestion.embed_text(f"{c.target.context} {c.target.fact}".strip())
                c.on_fact = float(retrieval.cosine_similarity(vec, fact_vec[None, :])[0])
                if said and not adds_something(c.text, f"{c.target.context} {c.target.fact}", transcript):
                    c.on_fact -= 0.5
                new_words = _words(c.target.fact) - _words(transcript)
                if new_words:
                    c.leak = len(new_words & _words(c.text)) / len(new_words)

            if note_vecs is not None and c.grounding < config.MIN_GROUNDING_SCORE:
                c.problem = "not_grounded"
            elif c.repeat >= config.QUESTION_REPEAT_SIMILARITY:
                c.problem = "repeat"
            elif c.echo >= config.QUESTION_ECHO_SIMILARITY:
                c.problem = "echoes_teacher"

            score = (c.target.score if c.target is not None else 0.2) + 0.2 * c.grounding + 0.2 * c.relevance
            # A question that drifted from its fact may not be answerable.
            score += 0.4 * c.on_fact
            score -= 0.3 * c.repeat
            # Beyond "on topic", closeness to one sentence means it is
            # probably asking for what was just said.
            score -= 0.8 * max(0.0, c.echo - 0.7)
            score -= 0.3 * max(0.0, c.leak - 0.5)
            if _OPEN.search(c.text):
                score += 0.08
            if _RESTATES.search(c.text):
                score -= 0.12
            if last_angle and angle(c.text) != last_angle:
                score += 0.04
            c.score = score

    return sorted(candidates, key=lambda c: (c.problem is not None, -c.score))


def transcript_relevance(question: str, transcript: str) -> float:
    """How closely a question matches what the teacher said (cosine, local
    embeddings). The off-topic measure for questions about the live lesson."""
    if not question.strip() or not transcript.strip():
        return 0.0
    vecs = ingestion.embed_texts([transcript, question])
    return float(retrieval.cosine_similarity(vecs[0], vecs[1:])[0])


def assess_live(
    candidates: List[Candidate],
    transcript: str,
    previous_questions: Sequence[str] = (),
    background: str = "",
    latest: str = "",
) -> List[Candidate]:
    """assess() for questions about what the teacher has just taught. There
    is no fact behind them, so instead a question must:
    - stay close to what was taught (LIVE_MIN_RELEVANCE), and
    - be closer to what was taught than to the background notes
      (LIVE_NOTES_MARGIN), and not use several of the notes' words that
      the teacher hasn't said (LIVE_NOTES_ONLY_TERMS): otherwise it is about
      a part of the notes the teacher hasn't reached ("not_taught_yet").
    Questions about the teacher's latest point rank first. Repeats and
    echoes are caught as usual."""
    for c in candidates:
        c.source = "live"
    assessed = assess(candidates, [], transcript, previous_questions)
    usable = [c for c in assessed if c.problem is None]
    if usable:
        vectors = ingestion.embed_texts([c.text for c in usable])
        notes_sim = (
            retrieval.cosine_similarity(ingestion.embed_text(background), vectors) if background.strip() else None
        )
        latest_sim = retrieval.cosine_similarity(ingestion.embed_text(latest), vectors) if latest.strip() else None
        notes_only = _stems(background) - _stems(transcript)
        for i, c in enumerate(usable):
            if c.relevance < config.LIVE_MIN_RELEVANCE:
                c.problem = "not_about_the_lesson"
            elif notes_sim is not None and (
                float(notes_sim[i]) - c.relevance > config.LIVE_NOTES_MARGIN
                or len(_stems(c.text) & notes_only) >= config.LIVE_NOTES_ONLY_TERMS
            ):
                c.problem = "not_taught_yet"
            else:
                # Ranked against each other only, so what was taught leads.
                c.score += 0.4 * c.relevance
                if latest_sim is not None:
                    c.score += 0.3 * float(latest_sim[i])
    return sorted(assessed, key=lambda c: (c.problem is not None, -c.score))
