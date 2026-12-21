"""In-memory orchestration for active sessions.

Ties together: transcript buffer, pacing gate, unit chunk embeddings,
retrieval, and question generation. Persists to JSON via storage.py after
every mutating event so a crash doesn't lose the log.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

import numpy as np

from . import (
    config, controller, doubts, ingestion, question_gen, question_quality, retrieval, session_log, slide_vision,
    storage, student_model, course_memory,
)
from .pacing import PacingGate

log = logging.getLogger("session_manager")


@dataclass
class SlideState:
    """In-memory only — never persisted. Holds at most the single most
    recent frame's thumbnail (for cheap perceptual diffing) and the single
    most recent high-confidence slide read. No frame history, no image
    storage beyond that one thumbnail."""

    thumbnail: Optional[np.ndarray] = None
    slide_title: Optional[str] = None
    key_text: Optional[str] = None
    confidence: str = "low"
    last_frame_at: float = 0.0


@dataclass
class SessionRuntime:
    session: Dict[str, Any]
    pacing: PacingGate
    chunk_ids: List[str]
    chunk_texts: List[str]
    embeddings: np.ndarray
    slide: SlideState = field(default_factory=SlideState)
    # Coverage tracking: chunk_ids that have been the basis of a fired
    # question this session (updated in tick() and wrap_up()). In-memory
    # only during the session, same as SlideState — the persisted-log
    # equivalent is derived on demand in session_log.generate_report() from
    # each question_generated event's topic_chunk_ids, so this doesn't need
    # its own persistence.
    asked_chunk_ids: Set[str] = field(default_factory=set)
    # FastAPI runs sync route handlers in a thread pool, so overlapping
    # requests for the SAME session are genuinely possible — and likely in
    # practice, since the frontend polls tick() every 5s while a real LLM
    # call routinely takes longer than that. Without this lock, multiple
    # concurrent tick() calls can all see "pacing gate says fire" before
    # any of them updates the gate, and all fire a question. Guards tick()
    # only (see there for why): the endpoint that's actually polled
    # automatically and repeatedly, not the click-triggered ones.
    lock: threading.Lock = field(default_factory=threading.Lock)
    # Meeting-bot caption id -> its transcript entry (see add_transcript).
    utterances: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # --- AI controller state (in memory; decisions are also in the log) ---
    # Teacher's pause switch: while set, the co-host never acts on its own.
    paused: bool = False
    # When each question was asked, for the per-hour budget.
    question_times: List[float] = field(default_factory=list)
    # When the controller last consulted the AI (rate-limits LLM calls).
    last_decision_at: Optional[float] = None
    # The questions asked so far, so new ones don't repeat them.
    asked_questions: List[str] = field(default_factory=list)
    # When generation last produced nothing usable (rate-limits retries in
    # rules mode, where no controller decision does it).
    last_failed_at: Optional[float] = None
    # The controller runs wrap-up at most once per session.
    agent_wrap_up_done: bool = False
    # Where the last question came from ("notes" | "live"), so the next one
    # tries the other source first (config.LIVE_QUESTIONS).
    last_question_source: Optional[str] = None
    # Alina's last question to the teacher and whether the answer cleared
    # it up (doubts.py). Replaced by each new question to the teacher.
    doubt: Optional[doubts.Doubt] = None
    # What Alina understands of the unit (student_model.py). None until the
    # concept list has loaded (in the background), or when it is off.
    student: Optional[student_model.StudentModel] = None
    concepts_read_at: float = float("-inf")
    # Common-mistake checks (when the teacher has switched them on): how many
    # this class, and her questions to the teacher since the last one.
    mistakes_asked: int = 0
    since_mistake: int = 0


ACTIVE_SESSIONS: Dict[str, SessionRuntime] = {}

FAILURE_MESSAGES = {
    "no_good_question": "No question good enough to ask came up. Try again once more has been said.",
    "no_content": "Nothing has been said yet to base a question on.",
    "llm_unavailable": "The AI model isn't answering. Check that Ollama is running.",
}


class SessionNotFound(Exception):
    pass


class UnitNotFound(Exception):
    pass


def _load_unit_arrays(unit_id: str):
    if not storage.unit_exists(unit_id):
        raise UnitNotFound(unit_id)
    unit = storage.load_unit(unit_id)
    chunk_ids = [c["id"] for c in unit["chunks"]]
    chunk_texts = [c["text"] for c in unit["chunks"]]
    embeddings = (
        np.array([c["embedding"] for c in unit["chunks"]], dtype=np.float32)
        if unit["chunks"]
        else np.zeros((0, 0), dtype=np.float32)
    )
    return unit, chunk_ids, chunk_texts, embeddings


def start_session(
    unit_id: str,
    owner_sub: Optional[str] = None,
    course_id: Optional[str] = None,
    class_minutes: Optional[int] = None,
    misconceptions: Optional[bool] = None,
) -> Dict[str, Any]:
    unit, chunk_ids, chunk_texts, embeddings = _load_unit_arrays(unit_id)
    session_id = uuid.uuid4().hex[:12]
    now = time.time()
    session = session_log.new_session_record(
        session_id, unit_id, unit["name"], now, total_chunks=len(chunk_ids)
    )
    # Moodle user id of the teacher who started it (None when auth is off),
    # so only that teacher can drive or read this session.
    session["owner_sub"] = owner_sub
    session["course_id"] = course_id
    # Planned length, so the controller knows when the class is near its end.
    session["class_minutes"] = class_minutes or config.CLASS_LENGTH_MINUTES
    # Common-mistake checks: the course's choice, else the default (off).
    session["misconception_questions"] = config.MISCONCEPTION_QUESTIONS if misconceptions is None else bool(misconceptions)
    storage.save_session(session)

    runtime = SessionRuntime(
        session=session,
        pacing=PacingGate(session_start=now),
        chunk_ids=chunk_ids,
        chunk_texts=chunk_texts,
        embeddings=embeddings,
    )
    ACTIVE_SESSIONS[session_id] = runtime
    if config.CONCEPTS_ENABLED and config.CONTROLLER_MODE == "agent":
        # One model call per unit at most (cached): never delays the start.
        threading.Thread(target=_load_student_model, args=(runtime, unit_id), daemon=True).start()
    return session


def _load_student_model(runtime: SessionRuntime, unit_id: str) -> None:
    try:
        concepts = student_model.unit_concepts(unit_id, runtime.chunk_ids, runtime.chunk_texts)
        if concepts:
            student = student_model.StudentModel(concepts)
            if config.MEMORY_ENABLED:
                _remember(runtime, student, unit_id)
            runtime.student = student  # only once it is complete
            session_log.log_event(runtime.session, "concepts_loaded", count=len(concepts))
    except Exception:  # Alina just works without her concept list
        log.exception("Couldn't load the unit's concepts")


def _remember(runtime: SessionRuntime, student: student_model.StudentModel, unit_id: str) -> None:
    """Start from what Alina remembers of earlier classes on these notes
    (course_memory.py). A failure only means she starts afresh."""
    try:
        entry = course_memory.load(course_memory.course_key(runtime.session), unit_id)
        if entry:
            counts = course_memory.apply(student, entry)
            session_log.log_event(runtime.session, "memory_loaded", **counts)
    except Exception:
        log.exception("Couldn't load Alina's memory of earlier classes")


def _save_memory(runtime: SessionRuntime) -> None:
    """At the end of a class: Alina's own state, for the next class. Never
    stops the class from ending."""
    unit_id = runtime.session.get("unit_id")
    if runtime.student is None or not config.MEMORY_ENABLED or not unit_id:
        return
    try:
        counts = course_memory.save(course_memory.course_key(runtime.session), unit_id, runtime.student)
        session_log.log_event(runtime.session, "memory_saved", **counts)
    except Exception:
        log.exception("Couldn't save Alina's memory of this class")


def _get_runtime(session_id: str) -> SessionRuntime:
    runtime = ACTIVE_SESSIONS.get(session_id)
    if runtime is None:
        raise SessionNotFound(session_id)
    return runtime


def add_transcript(
    session_id: str, text: str, timestamp: Optional[float] = None, utterance_id: Optional[str] = None
) -> None:
    """utterance_id: a meeting bot can send the same caption again, possibly
    corrected. It then replaces the first version instead of being added."""
    runtime = _get_runtime(session_id)
    ts = timestamp if timestamp is not None else time.time()
    known = runtime.utterances.get(utterance_id) if utterance_id else None
    if known is not None:
        if known["text"] == text:
            # Also the way a retry arrives after a failed save: save again.
            storage.save_session(runtime.session)
            return
        known["text"] = text
    else:
        entry = {"text": text, "timestamp": ts}
        runtime.session["transcript"].append(entry)
        if utterance_id:
            runtime.utterances[utterance_id] = entry
    runtime.pacing.note_speech(ts)
    storage.save_session(runtime.session)


def note_teacher_speaking(session_id: str) -> None:
    """The teacher is talking right now, even though the words haven't
    arrived yet. Only resets the silence timer; nothing is stored."""
    _get_runtime(session_id).pacing.note_speech(time.time())


def get_session_record(session_id: str) -> Dict[str, Any]:
    """The session record, active or already ended (for access checks)."""
    runtime = ACTIVE_SESSIONS.get(session_id)
    if runtime is not None:
        return runtime.session
    if storage.session_exists(session_id):
        return storage.load_session(session_id)
    raise SessionNotFound(session_id)


def note_participant_activity(session_id: str, timestamp: Optional[float] = None) -> None:
    """Someone in the class (not the teacher) was heard in the shared Meet
    tab's audio. Feeds the pacing gate's human-priority hold only.

    Deliberately in memory only: never logged, persisted or reported. Who
    spoke, how often, or for how long is participation data, which this
    system never records (same guardrail as attendance)."""
    runtime = _get_runtime(session_id)
    runtime.pacing.note_participant_speech(timestamp if timestamp is not None else time.time())


def add_note(session_id: str, text: str, timestamp: Optional[float] = None) -> Dict[str, Any]:
    runtime = _get_runtime(session_id)
    ts = timestamp if timestamp is not None else time.time()
    event = session_log.log_event(runtime.session, "teacher_note", timestamp=ts, text=text)
    storage.save_session(runtime.session)
    return event


def _recent_transcript_window(runtime: SessionRuntime, now: float, window_seconds: int) -> str:
    cutoff = now - window_seconds
    recent = [t["text"] for t in runtime.session["transcript"] if t["timestamp"] >= cutoff]
    return " ".join(recent)


def _last_spoken(runtime: SessionRuntime, max_words: int = 150) -> str:
    """The last thing the teacher said, however long ago."""
    words = " ".join(t["text"] for t in runtime.session["transcript"]).split()
    return " ".join(words[-max_words:])


def _chunk_preview(text: str, max_words: int = 12) -> str:
    words = text.split()
    preview = " ".join(words[:max_words])
    return preview + ("..." if len(words) > max_words else "")


def _asked_previews(runtime: SessionRuntime) -> List[str]:
    """Short previews of already-asked chunks, for the "don't repeat these"
    block in the question-generation prompt. Sorted for determinism (the
    underlying set has no stable order)."""
    id_to_text = dict(zip(runtime.chunk_ids, runtime.chunk_texts))
    return [
        _chunk_preview(id_to_text[chunk_id])
        for chunk_id in sorted(runtime.asked_chunk_ids)
        if chunk_id in id_to_text
    ]


# --- Slide capture (optional signal, alongside transcript matching) ---
#
# Perception only: process_frame() reads a frame and updates in-memory
# state. It never touches the pacing gate and never calls question_gen
# directly — a slide can never trigger a question by itself, only sharpen
# the topic match the next time the existing pacing-gated tick() fires.


def _slide_snapshot(runtime: SessionRuntime) -> Dict[str, Any]:
    return {
        "slide_title": runtime.slide.slide_title,
        "key_text": runtime.slide.key_text,
        "confidence": runtime.slide.confidence,
    }


def process_frame(session_id: str, frame: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Called when the frontend sends a captured slide frame."""
    runtime = _get_runtime(session_id)
    now = now if now is not None else time.time()

    new_thumb = slide_vision.frame_thumbnail(frame)
    previous_thumb = runtime.slide.thumbnail
    diff = slide_vision.thumbnail_diff(new_thumb, previous_thumb)

    # Every frame that arrives, whether or not it triggers a fresh vision
    # call, proves sharing is still active — this is what keeps a static
    # slide from going "stale" just because it hasn't visually changed.
    runtime.slide.last_frame_at = now
    if new_thumb is not None:
        runtime.slide.thumbnail = new_thumb

    if previous_thumb is not None and diff < config.SLIDE_FRAME_DIFF_THRESHOLD:
        # Slide hasn't visibly changed since the last processed frame —
        # skip the (comparatively expensive) vision call entirely.
        return {"processed": False, "slide": _slide_snapshot(runtime)}

    read = slide_vision.read_slide(frame)
    if read["confidence"] == "high":
        runtime.slide.slide_title = read["slide_title"]
        runtime.slide.key_text = read["key_text"]
        runtime.slide.confidence = "high"
    # else: low-confidence read, discarded per spec — deliberately NOT
    # cleared here either. A single bad frame (transition, glare) shouldn't
    # wipe out a still-relevant title; staleness (see _current_slide_signal)
    # is what eventually retires an old read if sharing actually stopped.

    return {"processed": True, "slide": _slide_snapshot(runtime)}


def _current_slide_signal(runtime: SessionRuntime, now: float) -> Optional[Dict[str, Optional[str]]]:
    """The slide's title/text if a fresh, high-confidence read exists,
    else None — meaning "behave exactly as if slide capture were off"."""
    slide = runtime.slide
    if slide.confidence != "high" or not slide.slide_title:
        return None
    if now - slide.last_frame_at > config.SLIDE_STALENESS_SECONDS:
        return None
    return {"slide_title": slide.slide_title, "key_text": slide.key_text}


def match_topic(
    session_id: str, now: Optional[float] = None, window_text: Optional[str] = None
) -> List[retrieval.ScoredChunk]:
    """Run topic matching against the recent transcript window, and — when
    a fresh slide read is available — also against the slide's title/text,
    then merge. Run and log exactly as before when no slide signal exists
    (the default: nothing changes if this feature is never used)."""
    runtime = _get_runtime(session_id)
    now = now if now is not None else time.time()
    if window_text is None:
        window_text = _recent_transcript_window(runtime, now, config.MATCH_WINDOW_SECONDS)
    slide_signal = _current_slide_signal(runtime, now)

    top_chunks: List[retrieval.ScoredChunk] = []
    if runtime.embeddings.shape[0] > 0:
        # Merge strategy: take the MAX score per chunk across the
        # transcript-window query and the slide-text query, not an
        # average. A slide title is a direct, unambiguous topic signal;
        # averaging it against a possibly-weak or off-topic transcript
        # score for that same chunk would water down a strong match
        # instead of trusting it. Whichever signal is more confident about
        # a given chunk wins for that chunk.
        best_by_id: Dict[str, retrieval.ScoredChunk] = {}
        all_ids_k = len(runtime.chunk_ids)

        # Both queries below get the coverage penalty (soft, see
        # retrieval.top_k_chunks) — either one could otherwise re-surface
        # an already-covered chunk.
        if window_text.strip():
            query_vec = ingestion.embed_text(window_text)
            for c in retrieval.top_k_chunks(
                query_vec,
                runtime.chunk_ids,
                runtime.chunk_texts,
                runtime.embeddings,
                k=all_ids_k,
                asked_chunk_ids=runtime.asked_chunk_ids,
            ):
                best_by_id[c.chunk_id] = c

        if slide_signal:
            slide_query = f"{slide_signal['slide_title']}. {slide_signal['key_text'] or ''}".strip()
            slide_vec = ingestion.embed_text(slide_query)
            for c in retrieval.top_k_chunks(
                slide_vec,
                runtime.chunk_ids,
                runtime.chunk_texts,
                runtime.embeddings,
                k=all_ids_k,
                asked_chunk_ids=runtime.asked_chunk_ids,
            ):
                existing = best_by_id.get(c.chunk_id)
                if existing is None or c.score > existing.score:
                    best_by_id[c.chunk_id] = c

        top_chunks = sorted(best_by_id.values(), key=lambda c: -c.score)[: config.RETRIEVAL_TOP_K]

    session_log.log_event(
        runtime.session,
        "topic_match",
        window_text_preview=_chunk_preview(window_text, 20),
        slide_informed=slide_signal is not None,
        top_chunks=[
            {"chunk_id": c.chunk_id, "score": c.score, "preview": _chunk_preview(c.text)}
            for c in top_chunks
        ],
    )
    storage.save_session(runtime.session)
    return top_chunks


def _slide_text(slide_signal: Optional[Dict[str, Optional[str]]]) -> Optional[str]:
    return (slide_signal["key_text"] or slide_signal["slide_title"]) if slide_signal else None


def _grounding_score(runtime: SessionRuntime, question: str, chunks: List[retrieval.ScoredChunk]) -> float:
    """How closely a generated question matches the course chunks it was
    based on (max cosine similarity, local embeddings). Low = off-topic."""
    if not chunks or not question.strip() or runtime.embeddings.shape[0] == 0:
        return 0.0
    index_of = {chunk_id: i for i, chunk_id in enumerate(runtime.chunk_ids)}
    rows = [index_of[c.chunk_id] for c in chunks if c.chunk_id in index_of]
    if not rows:
        return 0.0
    scores = retrieval.cosine_similarity(ingestion.embed_text(question), runtime.embeddings[rows])
    return float(np.max(scores))


def _main_chunk_id(runtime: SessionRuntime, question: str, chunks: List[retrieval.ScoredChunk]) -> Optional[str]:
    """The chunk a question is really about. Only this one counts as
    covered: marking everything retrieved made a 7-chunk unit look 80%
    covered after two or three questions."""
    index_of = {chunk_id: i for i, chunk_id in enumerate(runtime.chunk_ids)}
    known = [c.chunk_id for c in chunks if c.chunk_id in index_of]
    if not known:
        return None
    rows = runtime.embeddings[[index_of[chunk_id] for chunk_id in known]]
    return known[int(np.argmax(retrieval.cosine_similarity(ingestion.embed_text(question), rows)))]


def _publish_question(
    runtime: SessionRuntime,
    now: float,
    question_text: str,
    top_chunks: List[retrieval.ScoredChunk],
    slide_signal: Optional[Dict[str, Optional[str]]],
    reason: str,
    audience: str = "teacher",
    agent: Optional[controller.Decision] = None,
    source: str = "notes",
    grounding: Optional[float] = None,
    follow_up_of: Optional[str] = None,
    concept: Optional[student_model.Concept] = None,
    mistake: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    # A question about the live lesson counts towards the notes' coverage
    # only when it is also close to a part of them.
    covers = source == "notes" or (grounding is not None and grounding >= config.MIN_GROUNDING_SCORE)
    main_chunk_id = _main_chunk_id(runtime, question_text, top_chunks) if covers else None
    about = [main_chunk_id] if main_chunk_id else []
    fields: Dict[str, Any] = {
        "question": question_text,
        "trigger_reason": reason,
        "shown": True,
        "topic_chunk_ids": about,
        "slide_informed": slide_signal is not None,
        "audience": audience,
        "source": source,
    }
    if follow_up_of is not None:
        fields.update(follow_up=True, follow_up_of=follow_up_of)
    if mistake is not None:
        # For the teacher's report: what she suggested and the correct idea.
        fields.update(misconception=True, belief=mistake["belief"], correct=mistake["correct"])
    if agent is not None:
        fields["agent_reason"] = agent.reason
    if concept is None and runtime.student is not None and audience == "teacher":
        concept = runtime.student.concept_for(question_text)
    if concept is not None:
        fields["concept"] = concept.name
        if source == "open_doubt" and concept.earlier_class:
            fields["earlier_class"] = True  # her doubt from an earlier class
    event = session_log.log_event(runtime.session, "question_generated", **fields)
    if audience == "teacher" and (follow_up_of is None or runtime.student is not None):
        # A new doubt of Alina's: the teacher's answer to it will be checked.
        # A follow-up's answer is checked only to update her concepts.
        runtime.doubt = doubts.Doubt(
            question=question_text, asked_at=now, concept_id=concept.id if concept else None,
            is_follow_up=follow_up_of is not None,
            belief=mistake["belief"] if mistake else "", correct=mistake["correct"] if mistake else "",
        )
        if runtime.student is not None and follow_up_of is None:
            _log_concept_changes(runtime, runtime.student.note_question(concept, question_text, now))
    if audience == "teacher" and follow_up_of is None:
        if mistake is not None:
            runtime.mistakes_asked, runtime.since_mistake = runtime.mistakes_asked + 1, 0
        else:
            runtime.since_mistake += 1
    runtime.pacing.note_question_shown(now)
    # Every fired question updates coverage — pacing-triggered, agent-chosen
    # or force=True manual triggers alike, since all go through this path.
    runtime.asked_chunk_ids.update(about)
    runtime.asked_questions.append(question_text)
    runtime.question_times.append(now)
    runtime.last_question_source = source
    storage.save_session(runtime.session)

    result = {
        "triggered": True,
        "reason": reason,
        "question": question_text,
        "source": source,
        "timestamp": event["timestamp"],
        "topic_chunks": [{"chunk_id": c.chunk_id, "preview": _chunk_preview(c.text)} for c in top_chunks],
        "ai_label": config.AI_LABEL,
        "slide_informed": slide_signal is not None,
        "audience": audience,
    }
    if follow_up_of is not None:
        result.update(follow_up=True, follow_up_of=follow_up_of)
    if agent is not None:
        result["agent"] = agent.as_dict()
    return result


def _generate_and_publish(
    runtime: SessionRuntime,
    session_id: str,
    now: float,
    reason: str,
    *,
    audience: str = "teacher",
    agent: Optional[controller.Decision] = None,
    manual: bool = False,
    check_participant: bool = True,
    check_grounding: bool = False,
) -> Dict[str, Any]:
    """Retrieve, generate, check and publish one question. Shared by the
    rules path and the agent path."""
    agent_field = {"agent": agent.as_dict()} if agent is not None else {}

    window_text = _recent_transcript_window(runtime, now, config.MATCH_WINDOW_SECONDS)
    if manual and not window_text.strip():
        # The teacher asked for a question during a long quiet spell: use
        # what they last talked about.
        window_text = _last_spoken(runtime)
    top_chunks = match_topic(session_id, now, window_text)
    slide_signal = _current_slide_signal(runtime, now)
    slide_text = _slide_text(slide_signal)

    if not top_chunks and not window_text.strip() and not slide_text:
        return {
            "triggered": False,
            "reason": "no_content",
            "message": FAILURE_MESSAGES["no_content"],
            **agent_field,
        }

    participant_marker = runtime.pacing.last_participant_at
    # Open doubts first (agent mode): something Alina is still confused
    # about, now that the teacher is back on it or invites questions.
    question_text, doubt_concept = ("", None) if manual else _open_doubt_question(runtime, window_text, audience, now)
    # Then, if the teacher switched them on, now and then a common-mistake check.
    mistake = None if manual or question_text else _mistake_question(runtime, window_text, top_chunks, audience)
    if mistake is not None:
        question_text = mistake["question"]
    failure = None
    if not question_text:
        try:
            question_text = question_gen.generate_question(
                top_chunks,
                window_text,
                slide_text=slide_text,
                previous_questions=list(runtime.asked_questions),
                audience=audience,
                sources=_question_sources(runtime, audience),
            )
            failure = None if question_text else "no_good_question"
        except question_gen.QuestionUnavailable as exc:
            question_text, failure = "", "llm_unavailable"
            log.warning("%s", exc)
    if failure:
        runtime.last_failed_at = now
        session_log.log_event(runtime.session, "question_skipped", reason=failure)
        storage.save_session(runtime.session)
        return {"triggered": False, "reason": failure, "message": FAILURE_MESSAGES[failure], **agent_field}

    # Human priority, part 2: generation takes seconds. If a student
    # started speaking meanwhile, drop the question rather than talk over
    # them. The gate isn't advanced, so it can fire again once the class
    # goes quiet. (A manual force=True test question is kept.)
    if check_participant and runtime.pacing.last_participant_at != participant_marker:
        session_log.log_event(
            runtime.session,
            "question_suppressed",
            reason="participant_spoke",
            question=question_text,
            topic_chunk_ids=[c.chunk_id for c in top_chunks],
        )
        storage.save_session(runtime.session)
        return {"triggered": False, "reason": "participant_spoke", **agent_field}

    # Off-topic guard: a question must be about what the teacher just taught
    # (LIVE_QUESTIONS) or traced back to the course chunks it was based on.
    # One that is neither is dropped, never shown.
    score = _grounding_score(runtime, question_text, top_chunks)
    source = "notes"
    if (
        config.LIVE_QUESTIONS
        and question_quality.transcript_relevance(question_text, window_text) >= config.LIVE_MIN_RELEVANCE
    ):
        source = "live"
    if doubt_concept is not None:
        source = "open_doubt"  # already checked against the doubt (open_doubt_question)
    if mistake is not None:
        source = "misconception"  # already checked against what was taught (misconception_question)
    if check_grounding and source == "notes":
        if score < config.MIN_GROUNDING_SCORE:
            session_log.log_event(
                runtime.session,
                "question_rejected",
                reason="not_grounded",
                grounding_score=round(score, 3),
                question=question_text,
                topic_chunk_ids=[c.chunk_id for c in top_chunks],
            )
            storage.save_session(runtime.session)
            return {"triggered": False, "reason": "not_grounded", **agent_field}

    return _publish_question(
        runtime, now, question_text, top_chunks, slide_signal, reason, audience, agent,
        source=source, grounding=score, concept=doubt_concept, mistake=mistake,
    )


def _question_sources(runtime: SessionRuntime, audience: str) -> tuple:
    """Where the next question comes from: with LIVE_QUESTIONS, what the
    teacher has just taught (the notes are only background), for the
    teacher and the class alike; otherwise a fact from the notes."""
    return ("live",) if config.LIVE_QUESTIONS else ("notes",)


def tick(session_id: str, now: Optional[float] = None, force: bool = False) -> Dict[str, Any]:
    """Called every few seconds by the frontend. Decides whether AI Co-host
    acts now, and if so carries the action out.

    - force=True: the teacher's manual "Force question now" — always asks.
    - CONTROLLER_MODE="agent" (default): the AI controller decides, with
      code checks before and after (see controller.py).
    - CONTROLLER_MODE="rules": the fixed pacing gate decides.

    Guardrails that hold in every mode, hardening against real failure
    modes seen in practice:

    1. Concurrency: a real local LLM call routinely takes longer than the
       frontend's poll interval, so overlapping tick() calls for the same
       session are the normal case. A non-blocking per-session lock makes
       a tick that finds another one in progress no-op instead of firing a
       second, redundant question.
    2. No fabricating from nothing: with no transcript, no slide signal and
       nothing matched, there's nothing to ground a question in, so none
       is generated.
    3. Human priority: a student speaking holds questions, and a question
       finished after a student started speaking is dropped.
    """
    runtime = _get_runtime(session_id)
    now = now if now is not None else time.time()

    if force:
        return _rules_tick(runtime, session_id, now, force=True)
    if config.CONTROLLER_MODE == "agent":
        return _agent_tick(runtime, session_id, now)
    return _rules_tick(runtime, session_id, now, force=False)


def _rules_tick(runtime: SessionRuntime, session_id: str, now: float, force: bool) -> Dict[str, Any]:
    if runtime.paused and not force:
        return {"triggered": False, "reason": "paused"}

    decision = runtime.pacing.check(now)
    if not (decision.triggered or force):
        return {"triggered": False}
    if not force and runtime.last_failed_at is not None:
        if now - runtime.last_failed_at < config.CONTROLLER_RECONSULT_SECONDS:
            return {"triggered": False, "reason": "recently_failed"}

    if not runtime.lock.acquire(blocking=False):
        return {"triggered": False}

    try:
        # Re-check now that the lock is held — pacing state may have
        # changed while waiting (e.g. another tick just fired and updated it).
        decision = runtime.pacing.check(now)
        if not (decision.triggered or force):
            return {"triggered": False}

        reason = decision.reason if decision.triggered else "manual"
        return _generate_and_publish(runtime, session_id, now, reason, manual=force, check_participant=not force)
    finally:
        runtime.lock.release()


# --- The agent loop ---


def _observe(runtime: SessionRuntime, now: float) -> controller.Observation:
    started_at = runtime.session.get("started_at", 0.0)
    class_minutes = runtime.session.get("class_minutes") or config.CLASS_LENGTH_MINUTES
    elapsed_minutes = max(0.0, now - started_at) / 60
    window_text = _recent_transcript_window(runtime, now, config.MATCH_WINDOW_SECONDS)
    slide_signal = _current_slide_signal(runtime, now)
    total = len(runtime.chunk_ids)
    return controller.Observation(
        elapsed_minutes=elapsed_minutes,
        minutes_remaining=max(0.0, class_minutes - elapsed_minutes),
        silence_seconds=max(0.0, now - runtime.pacing.last_speech_at),
        seconds_since_last_question=max(0.0, now - runtime.pacing.last_question_at),
        questions_asked=len(runtime.question_times),
        questions_last_hour=sum(1 for t in runtime.question_times if t > now - 3600),
        coverage_ratio=(len(runtime.asked_chunk_ids) / total) if total else 1.0,
        recent_transcript=window_text,
        slide_title=slide_signal["slide_title"] if slide_signal else None,
        recently_asked=_asked_previews(runtime),
        wrap_up_done=runtime.agent_wrap_up_done,
        has_content=bool(window_text.strip() or slide_signal),
        open_doubt_on_topic=(
            runtime.student is not None and runtime.student.open_doubt(window_text, False, now) is not None
        ),
        **_doubt_fields(runtime, now),
    )


# --- Alina's open doubt (doubts.py) ---


def _student_spoke_since(runtime: SessionRuntime, when: float) -> bool:
    """Only whether someone in the class spoke: who or what is never kept."""
    last = runtime.pacing.last_participant_at
    return last is not None and last >= when


def _doubt_fields(runtime: SessionRuntime, now: float) -> Dict[str, Any]:
    doubt = runtime.doubt
    if doubt is None or doubt.closed:
        return {}  # nothing open: the AI isn't nudged to keep asking about it
    answer_words = doubts.words_since(runtime.session["transcript"], doubt.asked_at)
    allowed = config.CONTROLLER_MODE == "agent" and doubts.follow_up_allowed(
        doubt, now, answer_words, _student_spoke_since(runtime, doubt.asked_at)
    )
    return {
        "open_question": doubt.question,
        "answer_status": None if doubt.status == doubts.PENDING else doubt.status,
        "still_unclear": doubt.missing or None,
        "follow_up_allowed": allowed,
    }


def _update_doubt(runtime: SessionRuntime, now: float) -> None:
    """Check whether the teacher's answer cleared up Alina's last question,
    when code says it is time (doubts.check_due): at most one model call,
    with the session lock held so two ticks never check the same answer."""
    doubt = runtime.doubt
    if doubt is None or doubt.closed or runtime.paused:
        return
    if not (config.FOLLOW_UPS_ENABLED or runtime.student is not None):
        return  # with follow-ups and concepts off, checking answers would only cost model calls
    if doubt.is_follow_up and runtime.student is None:
        return
    transcript = runtime.session["transcript"]
    answer_words = doubts.words_since(transcript, doubt.asked_at)
    silence = max(0.0, now - runtime.pacing.last_speech_at)
    due = doubts.check_due(doubt, answer_words, silence, now)
    if due is None or not runtime.lock.acquire(blocking=False):
        return
    try:
        if runtime.doubt is not doubt:
            return  # replaced meanwhile
        if due == "no_response":
            doubts.close_unanswered(doubt, now)
        else:
            note = doubts.misconception_note(doubt.belief, doubt.correct) if doubt.belief else ""
            result = doubts.check_answer(doubt.question, doubts.answer_text(transcript, doubt.asked_at), note)
            doubts.apply_check(doubt, result, now, answer_words)
        if runtime.student is not None:
            concept = runtime.student.get(doubt.concept_id)
            _log_concept_changes(runtime, runtime.student.note_answer(concept, doubt, now))
        session_log.log_event(
            runtime.session,
            "doubt_check",
            question=doubt.question,
            status=doubt.status,
            missing=doubt.missing,
            reason=doubt.reason,
            follow_up_drafted=bool(doubt.follow_up),
            model_called=due == "check",
        )
        storage.save_session(runtime.session)
    finally:
        runtime.lock.release()


def _publish_follow_up(runtime: SessionRuntime, now: float, decision: controller.Decision) -> Dict[str, Any]:
    """Ask the follow-up drafted with the answer check. Not put through the
    repeat or "already taught" filters (a follow-up is meant to be about the
    same thing), but still grounded: it must stay on Alina's question and
    the teacher's answer, or it is dropped."""
    doubt = runtime.doubt
    agent_field = {"agent": decision.as_dict()}
    if doubt is None or not doubt.follow_up:
        return {"triggered": False, "reason": "no_follow_up", **agent_field}
    doubt.followed_up = doubt.closed = True  # at most one follow-up per question, asked or not
    context = f"{doubt.question} {doubts.answer_text(runtime.session['transcript'], doubt.asked_at)}"
    relevance = question_quality.transcript_relevance(doubt.follow_up, context)
    if relevance < config.LIVE_MIN_RELEVANCE:
        session_log.log_event(
            runtime.session,
            "question_rejected",
            reason="follow_up_not_grounded",
            grounding_score=round(relevance, 3),
            question=doubt.follow_up,
        )
        storage.save_session(runtime.session)
        return {"triggered": False, "reason": "not_grounded", **agent_field}
    concept = runtime.student.get(doubt.concept_id) if runtime.student is not None else None
    return _publish_question(
        runtime, now, doubt.follow_up, [], None, f"agent:{controller.FOLLOW_UP}", "teacher", decision,
        source="follow_up", follow_up_of=doubt.question, concept=concept,
    )


# --- What Alina understands (student_model.py) ---


def _log_concept_changes(runtime: SessionRuntime, changes: List[Dict[str, Any]]) -> None:
    for change in changes:
        session_log.log_event(runtime.session, "concept_update", **change)


def _update_concepts(runtime: SessionRuntime, now: float) -> None:
    """Read the teacher's settled words into Alina's concepts. No model
    call: local embeddings only, at most every CONCEPT_UPDATE_SECONDS."""
    student = runtime.student
    if student is None or now - runtime.concepts_read_at < config.CONCEPT_UPDATE_SECONDS:
        return
    if not runtime.lock.acquire(blocking=False):
        return
    try:
        runtime.concepts_read_at = now
        changes = student.note_teaching(runtime.session["transcript"], until=now - config.CONCEPT_SETTLE_SECONDS)
        if changes:
            _log_concept_changes(runtime, changes)
            storage.save_session(runtime.session)
    finally:
        runtime.lock.release()


def _open_doubt_question(
    runtime: SessionRuntime, window_text: str, audience: str, now: float
) -> tuple:
    """(question, concept) about an open doubt worth asking now, or ("",
    None). Code picks the doubt (student_model.open_doubt); one model call
    words it. Any failure means the usual way of writing a question."""
    student = runtime.student
    if student is None or audience != "teacher":
        return "", None
    concept = student.open_doubt(window_text, controller.invited(window_text), now)
    if concept is None:
        return "", None
    concept.reasked = True  # at most once, whatever happens next
    try:
        question = question_gen.open_doubt_question(
            concept.name, concept.doubt_question, concept.doubt, window_text, earlier_class=concept.earlier_class
        )
    except question_gen.QuestionUnavailable as exc:
        log.warning("%s", exc)
        question = ""
    session_log.log_event(
        runtime.session, "open_doubt", concept=concept.name, doubt=concept.doubt, asked=bool(question),
        earlier_class=concept.earlier_class,
    )
    return (question, concept) if question else ("", None)


def _precheck(runtime: SessionRuntime, now: float) -> tuple:
    obs = _observe(runtime, now)
    since_decision = None if runtime.last_decision_at is None else now - runtime.last_decision_at
    code = controller.precheck(
        obs,
        paused=runtime.paused,
        student_speaking=runtime.pacing.participant_recently_active(now),
        seconds_since_last_decision=since_decision,
    )
    return obs, code


def _held(code: str) -> Dict[str, Any]:
    decision = controller.Decision(controller.STAY_SILENT, controller.PRECHECK_MESSAGES[code], "guardrail")
    return {"triggered": False, "reason": code, "agent": decision.as_dict()}


def _agent_tick(runtime: SessionRuntime, session_id: str, now: float) -> Dict[str, Any]:
    _update_doubt(runtime, now)
    _update_concepts(runtime, now)
    obs, code = _precheck(runtime, now)
    if code:
        return _held(code)

    if not runtime.lock.acquire(blocking=False):
        return {"triggered": False}

    try:
        # Re-check with the lock held (another tick may have just acted).
        obs, code = _precheck(runtime, now)
        if code:
            return _held(code)
        runtime.last_decision_at = now

        if controller.invited(obs.recent_transcript) and obs.follow_up_allowed:
            # "Does that make sense?" right after answering Alina, and the
            # answer left something open: the follow-up is the reply.
            proposed = controller.Decision(
                controller.FOLLOW_UP, "The teacher checked if it was clear, and part of it wasn't.", "guardrail"
            )
        elif controller.invited(obs.recent_transcript) and not obs.follow_up_only:
            # The class is waiting for questions: no need to ask the AI
            # whether this is a good moment (saves a model call's wait).
            proposed = controller.Decision(
                controller.ASK_QUESTION, "The teacher invited questions, so Alina asks one right away.", "guardrail"
            )
        else:
            proposed = controller.decide(obs)
        if proposed is None:
            # Model unreachable or reply unusable: the rules pacing gate
            # decides instead, so the co-host keeps working.
            gate = runtime.pacing.check(now)
            decision = (
                controller.Decision(
                    # In the cooldown, only the follow-up may be asked.
                    controller.FOLLOW_UP if obs.follow_up_only else controller.ASK_QUESTION,
                    f"The AI was unavailable, and the pacing rules fired ({gate.reason}).",
                    "fallback",
                )
                if gate.triggered
                else controller.Decision(
                    controller.STAY_SILENT, "The AI was unavailable, and the pacing rules say wait.", "fallback"
                )
            )
        else:
            decision = controller.validate(proposed, obs)
            if decision is not proposed:
                session_log.log_event(
                    runtime.session,
                    "agent_veto",
                    proposed_action=proposed.action,
                    proposed_reason=proposed.reason,
                    veto_reason=decision.reason,
                )

        # Audit trail: every decision the AI was consulted on is logged.
        session_log.log_event(runtime.session, "agent_decision", **decision.as_dict())
        storage.save_session(runtime.session)

        if decision.action == controller.STAY_SILENT:
            return {"triggered": False, "agent": decision.as_dict()}

        if decision.action == controller.FOLLOW_UP:
            return _publish_follow_up(runtime, now, decision)

        if decision.action == controller.RUN_WRAP_UP:
            result = _wrap_up(
                runtime, now, max_questions=1, trigger_reason="agent:run_wrap_up", agent_reason=decision.reason
            )
            # A failed attempt doesn't use up the session's one wrap-up.
            runtime.agent_wrap_up_done = "reason" not in result
            if not result["generated"]:
                return {"triggered": False, "reason": result.get("reason", "covered"), "agent": decision.as_dict()}
            runtime.pacing.note_question_shown(now)
            question = result["questions"][0]
            runtime.doubt = doubts.Doubt(question=question["question"], asked_at=now)
            return {
                "triggered": True,
                "reason": "agent:run_wrap_up",
                "question": question["question"],
                "timestamp": question["timestamp"],
                "topic_chunks": [{"chunk_id": question["chunk_id"], "preview": question["preview"]}],
                "ai_label": config.AI_LABEL,
                "slide_informed": False,
                "audience": "teacher",
                "wrap_up": True,
                "agent": decision.as_dict(),
            }

        audience = "class" if decision.action == controller.ASK_THE_CLASS else "teacher"
        return _generate_and_publish(
            runtime,
            session_id,
            now,
            f"agent:{decision.action}",
            audience=audience,
            agent=decision,
            check_participant=True,
            check_grounding=True,
        )
    finally:
        runtime.lock.release()


def set_misconceptions(session_id: str, on: bool) -> None:
    """The teacher switched common-mistake checks on or off mid-class."""
    runtime = _get_runtime(session_id)
    if bool(runtime.session.get("misconception_questions")) != on:
        runtime.session["misconception_questions"] = on
        session_log.log_event(runtime.session, "setting_changed", misconception_questions=on)
        storage.save_session(runtime.session)


def _mistake_due(runtime: SessionRuntime, audience: str) -> bool:
    """Whether her next question to the teacher may be a common-mistake
    check: switched on, few enough this class, and not too often."""
    return (
        bool(runtime.session.get("misconception_questions"))
        and audience == "teacher"
        and runtime.mistakes_asked < config.MISCONCEPTION_MAX_PER_CLASS
        and runtime.since_mistake >= config.MISCONCEPTION_EVERY - 1
    )


def _mistake_question(
    runtime: SessionRuntime, window_text: str, top_chunks: List[retrieval.ScoredChunk], audience: str
) -> Optional[Dict[str, str]]:
    """A common-mistake check if one is due and a good one comes up, else
    None (the question is then written the usual way)."""
    if not _mistake_due(runtime, audience):
        return None
    try:
        found = question_gen.misconception_question(
            window_text, [c.text for c in top_chunks], list(runtime.asked_questions)
        )
    except question_gen.QuestionUnavailable as exc:
        log.warning("%s", exc)
        found = None
    session_log.log_event(runtime.session, "misconception", asked=found is not None)
    return found


def set_paused(session_id: str, paused: bool) -> Dict[str, Any]:
    """The teacher's pause switch. While paused the co-host never acts on
    its own (the manual Force question button still works)."""
    runtime = _get_runtime(session_id)
    if runtime.paused != paused:
        runtime.paused = paused
        session_log.log_event(runtime.session, "cohost_paused" if paused else "cohost_resumed")
        storage.save_session(runtime.session)
    return {"paused": runtime.paused}


def wrap_up(session_id: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Deliberate end-of-session coverage pass, triggered by the teacher
    (POST /sessions/{id}/wrap-up). Does NOT end the session or touch the
    pacing gate; callable independently while the session is still
    active, the same way add_note() is. In agent mode the controller can
    also choose a one-question wrap-up near the end of class.

    If the unit's already sufficiently covered (>= config.COVERAGE_WRAP_UP_THRESHOLD
    of chunks touched, or nothing left uncovered), returns a status-only
    result and does NOT call question_gen — no manufactured question just
    to have something to show. Otherwise generates 1-2 questions grounded
    in chunks that were never the basis of a fired question this session,
    picked by relevance to the *full* session transcript so the pick is
    "uncovered AND still relevant to what was actually discussed," not
    arbitrary.
    """
    runtime = _get_runtime(session_id)
    now = now if now is not None else time.time()
    return _wrap_up(runtime, now, max_questions=2, trigger_reason="wrap_up")


def _wrap_up(
    runtime: SessionRuntime,
    now: float,
    max_questions: int,
    trigger_reason: str,
    agent_reason: Optional[str] = None,
) -> Dict[str, Any]:
    total = len(runtime.chunk_ids)
    coverage_ratio = (len(runtime.asked_chunk_ids) / total) if total > 0 else 1.0
    unmatched_indices = [i for i, cid in enumerate(runtime.chunk_ids) if cid not in runtime.asked_chunk_ids]

    if not unmatched_indices or coverage_ratio >= config.COVERAGE_WRAP_UP_THRESHOLD:
        return {
            "generated": False,
            "coverage_ratio": coverage_ratio,
            "message": "Session covered the unit's main content.",
        }

    unmatched_ids = [runtime.chunk_ids[i] for i in unmatched_indices]
    unmatched_texts = [runtime.chunk_texts[i] for i in unmatched_indices]
    unmatched_embeddings = runtime.embeddings[unmatched_indices]

    full_transcript = " ".join(t["text"] for t in runtime.session["transcript"])
    if full_transcript.strip():
        query_vec = ingestion.embed_text(full_transcript)
    else:
        # Nothing to judge relevance against — fall back to a neutral zero
        # vector, which ties every chunk's score and just takes the first
        # couple of unmatched chunks in original order.
        query_vec = np.zeros(unmatched_embeddings.shape[1], dtype=np.float32)

    picked = retrieval.top_k_chunks(
        query_vec, unmatched_ids, unmatched_texts, unmatched_embeddings, k=min(max_questions, len(unmatched_ids))
    )

    questions: List[Dict[str, Any]] = []
    problem: Optional[str] = None
    for chunk in picked:
        try:
            question_text = question_gen.generate_question(
                [chunk],
                full_transcript,
                previous_questions=list(runtime.asked_questions),
                wrap_up=True,
            )
        except question_gen.QuestionUnavailable as exc:
            log.warning("%s", exc)
            problem = "llm_unavailable"
            break
        if not question_text:
            problem = "no_good_question"
            continue
        fields: Dict[str, Any] = {
            "question": question_text,
            "trigger_reason": trigger_reason,
            "shown": True,
            "topic_chunk_ids": [chunk.chunk_id],
            "slide_informed": False,
            "wrap_up": True,
            "audience": "teacher",
        }
        if agent_reason:
            fields["agent_reason"] = agent_reason
        event = session_log.log_event(runtime.session, "question_generated", **fields)
        runtime.asked_chunk_ids.add(chunk.chunk_id)
        runtime.asked_questions.append(question_text)
        runtime.question_times.append(now)
        questions.append(
            {
                "question": question_text,
                "timestamp": event["timestamp"],
                "chunk_id": chunk.chunk_id,
                "preview": _chunk_preview(chunk.text),
            }
        )

    storage.save_session(runtime.session)

    if not questions and problem:
        return {
            "generated": False,
            "coverage_ratio": coverage_ratio,
            "reason": problem,
            "message": FAILURE_MESSAGES[problem],
        }

    return {
        "generated": True,
        "coverage_ratio": (len(runtime.asked_chunk_ids) / total) if total > 0 else 1.0,
        "questions": questions,
    }


def end_session(session_id: str, now: Optional[float] = None) -> Dict[str, Any]:
    runtime = _get_runtime(session_id)
    now = now if now is not None else time.time()
    runtime.session["ended_at"] = now
    if runtime.student is not None:
        # Alina's own picture of the unit at the end (Phase 3 keeps it).
        session_log.log_event(runtime.session, "student_model", **runtime.student.summary())
        _save_memory(runtime)
    session_log.log_event(runtime.session, "session_end")
    storage.save_session(runtime.session)
    report = session_log.generate_report(runtime.session)
    del ACTIVE_SESSIONS[session_id]
    return report


def get_report(session_id: str) -> Dict[str, Any]:
    if session_id in ACTIVE_SESSIONS:
        session = ACTIVE_SESSIONS[session_id].session
    elif storage.session_exists(session_id):
        session = storage.load_session(session_id)
    else:
        raise SessionNotFound(session_id)
    return session_log.generate_report(session)
