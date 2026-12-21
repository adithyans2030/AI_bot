"""Local-LLM-backed question generation, grounded in retrieved unit chunks.

Uses the `openai` package pointed at a local Ollama server's OpenAI-compatible
endpoint, so no extra dependency is needed and no API key/credits/account is
required. Swapping to a different OpenAI-compatible backend (cloud or local)
is just a config change — see config.py.

question_quality (code) picks facts from the notes that the teacher hasn't
said yet; one model call phrases a question for each; question_quality then
drops the ones that aren't fit to ask and picks the best of the rest.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Dict, List, Optional, Sequence

import numpy as np

from openai import OpenAI

from . import config, ingestion, question_quality, retrieval
from .retrieval import ScoredChunk

log = logging.getLogger("question_gen")

_client = None


class QuestionUnavailable(Exception):
    """The model couldn't be reached, or took too long."""


def get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(
            api_key=config.LLM_API_KEY,
            base_url=config.LLM_BASE_URL,
            timeout=config.LLM_TIMEOUT_SECONDS,
            max_retries=0,  # a late question is worse than none; the next tick tries again
        )
    return _client


_EXAMPLE_LESSON = (
    "Example. The teacher said: \"Water boils at 100 degrees at sea level. On a mountain it boils at a "
    "lower temperature.\"\n"
    "Fact 1: Cooking depends on temperature, so rice takes longer to cook on a mountain.\n"
    "Fact 2: In a sealed pot trapped steam raises the pressure, so the boiling point rises.\n"
)

# Alina's character, shared by both prompts. Adapted from the teacher's
# role-play brief to the one thing she does here: ask a question in a live
# class chat. Kept short, because LLM_MODEL is a small model. She is an AI
# playing a student, and says so (her Meet name and intro): never human.
ALINA_PERSONA = (
    "You are Alina, a university student (undergraduate or postgraduate) taking this course, "
    "in a live online class. You are an AI playing this student, and the class knows it; never "
    "claim to be human.\n"
    "- Curious and motivated. Respectful: you call the teacher \"Professor\".\n"
    "- You know what a student taking this course knows, not what an expert knows, and you "
    "ask about what is genuinely unclear to you, the way a student would.\n"
    "- You sound like a student talking, never like a textbook or an assistant. You use the "
    "lesson's terms, and you may hedge when unsure (\"I think\", \"I might be wrong, but\").\n"
    "- You never lecture or correct the Professor, and never mention real papers, authors or "
    "results.\n\n"
)

SYSTEM_PROMPT = (
    ALINA_PERSONA
    + "You get what the Professor just said, and some facts the Professor has NOT mentioned yet. "
    "For each fact, write the question you would type in the class chat, so that the fact is "
    "the answer.\n"
    "- Ask with Why, How, What if, What happens or Which. Connect it to what the Professor just "
    "said. No yes/no questions.\n"
    "- Do NOT give the answer away: you don't know the fact yet.\n"
    "- ONE sentence of 10 to 28 words, in natural spoken English.\n"
    "- Begin only some questions with \"Professor,\" or a short hedge, not every one.\n"
    "- It must make sense on its own to someone who only heard the Professor.\n\n"
    + _EXAMPLE_LESSON
    + "1: Professor, how does boiling at a lower temperature on a mountain change the time it takes to cook rice?\n"
    "2: I might be wrong, but what would happen to the boiling point if we sealed the pot so the steam "
    "couldn't escape?"
)

# For the controller's ask_the_class action: Alina turns to her classmates,
# to get real students thinking and talking.
CLASS_SYSTEM_PROMPT = (
    ALINA_PERSONA
    + "Now you write short prompts that get your CLASSMATES (not the Professor) thinking and "
    "talking.\n\n"
    "You get what the Professor just said, and some facts that have NOT been mentioned yet. For "
    "each fact, write one prompt for your classmates, so that the fact is the answer.\n"
    "- Speak to the class: \"Can anyone explain why...?\", \"What do you all think happens if...?\"\n"
    "- It can be answered out loud in a sentence or two, with a reason and not just yes or no.\n"
    "- Do NOT give the answer away.\n"
    "- ONE sentence of 10 to 25 words, using the lesson's own terms.\n"
    "- Don't address the Professor.\n\n"
    + _EXAMPLE_LESSON
    + "1: What do you all think boiling at a lower temperature does to the time it takes to cook rice?\n"
    "2: Can anyone explain what happens to the boiling point if we seal the pot so the steam can't escape?"
)

# Questions about what the Professor has just taught in the meeting. The
# matching course notes come along as background, to understand the
# lesson, never as a topic. question_quality.assess_live keeps only
# questions that stay close to what was taught, not to the notes.
_LIVE_RULES = (
    "- The background notes are only to help you understand. NEVER ask about something from "
    "the notes that the Professor has not talked about yet.\n"
    "- Focus on the Professor's latest point.\n"
    "- Don't ask them to repeat what they just explained, and don't answer it yourself.\n"
    "- ONE sentence of 10 to 28 words, in natural spoken English. No yes/no questions.\n"
)
_LIVE_EXAMPLE = (
    "Example. Background: \"Boiling point depends on air pressure. Pressure cookers raise the "
    "pressure so food cooks faster. Salt raises the boiling point slightly.\"\n"
    "The Professor taught: \"Water boils at 100 degrees at sea level. On a mountain it boils at a "
    "lower temperature, because the air pressure is lower.\"\n"
)
LIVE_SYSTEM_PROMPT = (
    ALINA_PERSONA
    + "You get what the Professor has just taught in class, and background from the course notes. "
    "Write 3 different questions you would type in the class chat about what the Professor JUST "
    "taught. Each one asks why or how something they said works, what happens in a case they "
    "didn't cover, or how two things they said connect or differ.\n"
    + _LIVE_RULES
    + "- Ask with Why, How, What if, What happens or Which.\n"
    "- Begin only some questions with \"Professor,\" or a short hedge, not every one.\n\n"
    + _LIVE_EXAMPLE
    + "1: How does lower air pressure actually make it easier for the water to start boiling?\n"
    "2: Professor, what would happen to the boiling point in a place below sea level?\n"
    "3: I might be wrong, but why does the pressure of the air matter for boiling at all?\n"
    "(Not: \"How do pressure cookers work?\" The Professor hasn't taught that yet.)"
)
# The same, when Alina turns to her classmates (ask_the_class).
LIVE_CLASS_SYSTEM_PROMPT = (
    ALINA_PERSONA
    + "You get what the Professor has just taught in class, and background from the course notes. "
    "Write 3 different prompts that get your CLASSMATES (not the Professor) thinking and talking "
    "about what the Professor JUST taught.\n"
    + _LIVE_RULES
    + "- Speak to the class: \"Can anyone explain why...?\", \"What do you all think happens if...?\"\n"
    "- Don't address the Professor.\n\n"
    + _LIVE_EXAMPLE
    + "1: Can anyone explain why lower air pressure lets water boil at a lower temperature?\n"
    "2: What do you all think happens to the boiling point in a place below sea level?\n"
    "3: Can anyone think of why cooking on a mountain might take longer than at sea level?"
)


def _limit_words(text: str, max_words: int, keep: str) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text.strip()
    return " ".join(words[:max_words] if keep == "start" else words[-max_words:])


def build_user_prompt(
    targets: List[question_quality.Target],
    transcript_window: str,
    slide_text: Optional[str] = None,
    previous_questions: Optional[List[str]] = None,
    wrap_up: bool = False,
    audience: str = "teacher",
) -> str:
    transcript_block = (
        _limit_words(transcript_window, config.QUESTION_TRANSCRIPT_WORDS, "end") or "(no recent transcript)"
    )
    slide_block = (
        f"\n\nCurrently visible on the shared slide:\n{_limit_words(slide_text, 80, 'start')}"
        if slide_text and slide_text.strip()
        else ""
    )
    # Omitted entirely when empty (session start) — "Questions already
    # asked: (none)" wastes tokens and adds no signal.
    asked_block = (
        "\n\nQuestions already asked this session (ask something different):\n"
        + "\n".join(f"- {q}" for q in previous_questions[-6:])
        if previous_questions
        else ""
    )
    wrap_up_block = (
        "\n\nThis is an end-of-session wrap-up moment: the class is about to end and these facts have not "
        "come up at all, so name the topic in each question."
        if wrap_up
        else ""
    )
    facts = "\n".join(
        f"Fact {i}: {(t.context + ' ' if t.context else '') + t.fact}" for i, t in enumerate(targets, start=1)
    )
    kind = "prompt for the students" if audience == "class" else "student question"
    return (
        f"The Professor just said:\n{transcript_block}"
        f"{slide_block}{asked_block}{wrap_up_block}\n\n"
        f"Facts the Professor has not mentioned:\n{facts}\n\n"
        f"Write one {kind} for each fact, numbered, one per line, and nothing else."
    )


def latest_point(transcript_window: str, max_words: int = 45) -> str:
    """The teacher's last sentence or two: what a question should be about."""
    said = question_quality.sentences(transcript_window)
    latest = " ".join(said[-2:]) if said else transcript_window
    return _limit_words(latest, max_words, "end")


def background_notes(chunk_texts: List[str]) -> str:
    """The best-matching notes, cut short: context, not a topic list."""
    return _limit_words(" ".join(chunk_texts[:2]), config.LIVE_BACKGROUND_WORDS, "start")


def build_live_prompt(
    transcript_window: str,
    slide_text: Optional[str] = None,
    previous_questions: Optional[List[str]] = None,
    background: str = "",
    audience: str = "teacher",
) -> str:
    transcript_block = _limit_words(transcript_window, config.QUESTION_TRANSCRIPT_WORDS, "end")
    background_block = (
        f"Background from the course notes (only to help you understand; don't ask about "
        f"anything here the Professor hasn't taught):\n{background}\n\n"
        if background.strip()
        else ""
    )
    slide_block = (
        f"\n\nCurrently visible on the shared slide:\n{_limit_words(slide_text, 80, 'start')}"
        if slide_text and slide_text.strip()
        else ""
    )
    asked_block = (
        "\n\nQuestions already asked this session (ask something different):\n"
        + "\n".join(f"- {q}" for q in previous_questions[-6:])
        if previous_questions
        else ""
    )
    kind = "prompts for your classmates" if audience == "class" else "questions"
    return (
        f"{background_block}"
        f"What the Professor has taught in the last minute or two:\n{transcript_block}{slide_block}\n\n"
        f"The Professor's latest point:\n\"{latest_point(transcript_window)}\"{asked_block}\n\n"
        f"Write 3 {kind} about what the Professor just taught, numbered, one per line, and nothing else."
    )


# Asking about an open doubt again (student_model.py): something Alina asked
# about earlier that the answer left unclear, now that the Professor is back
# on the topic or invites questions. JSON, so the reply is checked by code.
OPEN_DOUBT_SYSTEM_PROMPT = (
    ALINA_PERSONA
    + "Earlier you asked the Professor something (in this class, or in an earlier class if the "
    "prompt says so), and part of it is still unclear to you. Write ONE question to clear up "
    "that doubt now, connected to what the Professor is saying now.\n"
    "- Say it is about something from earlier, e.g. start with \"Professor, going back to\" or "
    "\"Sorry, earlier I asked about\"; for an earlier class, \"Professor, in the last class I "
    "asked about\".\n"
    "- Only about your doubt and what the Professor has said. Don't answer it yourself.\n"
    "- ONE sentence of 10 to 30 words, ending with a question mark. No yes/no questions.\n"
    'Reply with JSON only, no other text: {"question": "<the question>"}'
)


def build_open_doubt_prompt(
    topic: str, earlier_question: str, still_unclear: str, transcript_window: str, earlier_class: bool = False
) -> str:
    said = _limit_words(transcript_window, config.QUESTION_TRANSCRIPT_WORDS, "end") or "(nothing just now)"
    when = "in an earlier class" if earlier_class else "earlier in this class"
    return (
        f"The topic: {topic}\n"
        f"Your earlier question ({when}): {earlier_question or '(not kept)'}\n"
        f"What is still unclear to you: {still_unclear}\n\n"
        f"What the Professor is saying now:\n{said}\n\n"
        "Write the question now."
    )


def parse_open_doubt_question(text: str) -> str:
    """The question from the model's JSON, if it is fit to ask, else ""."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return ""
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    question = question_quality.clean(" ".join(str(data.get("question") or "").split()))
    return question if question_quality.form_problem(question) is None else ""


def open_doubt_question(
    topic: str, earlier_question: str, still_unclear: str, transcript_window: str, earlier_class: bool = False
) -> str:
    """A question about an open doubt, kept only if it stays on the doubt and
    what the Professor said (LIVE_MIN_RELEVANCE). "" if none: the caller
    then writes a question the usual way. Raises QuestionUnavailable if the
    model can't be reached."""
    reply = _ask_model(
        OPEN_DOUBT_SYSTEM_PROMPT,
        build_open_doubt_prompt(topic, earlier_question, still_unclear, transcript_window, earlier_class),
    )
    question = parse_open_doubt_question(reply)
    if not question:
        return ""
    context = f"{topic}. {earlier_question} {still_unclear} {transcript_window}"
    if question_quality.transcript_relevance(question, context) < config.LIVE_MIN_RELEVANCE:
        return ""
    return question


# Common-mistake checks (misconception questions), only when the teacher has
# switched them on. The model proposes the mistaken idea and the correct
# one; code writes the question around it, so it is always a question
# ("Professor, I think ..., is that right?") and never a claim.
MISCONCEPTION_SYSTEM_PROMPT = (
    ALINA_PERSONA
    + "The Professor has switched on common-mistake checks: now and then you say what you think "
    "you understood, with a mistake in it that students taking this course often make, so the "
    "Professor can correct it for the whole class.\n\n"
    "You get what the Professor has just taught. Write ONE such mistaken idea about the "
    "Professor's latest point:\n"
    "- belief: what you think, with the common mistake in it: mixing up two things the Professor "
    "said, getting a cause, direction or order backwards, or stretching a rule too far. Wrong, "
    "but believable to a student; never silly, offensive or unsafe. 5 to 20 words, written to "
    "follow \"I think\" (start in lowercase unless it starts with a name), no question mark.\n"
    "- correct: what the Professor actually said about it, one sentence.\n"
    "- Only about what the Professor has said, nothing from outside the lesson.\n"
    'Reply with JSON only, no other text: {"belief": "...", "correct": "..."}'
)

_LEADING_I_THINK = re.compile(r"^(?:i\s+think|i\s+believe|i\s+guess)(?:\s+that)?[\s,]+", re.IGNORECASE)
MISCONCEPTION_BELIEF_WORDS = (5, 20)
# A belief this close to a sentence the teacher said is just their own words
# (word for word scored 0.97; real mistakes 0.71-0.77, and a true paraphrase
# 0.83, so code cannot prove a belief wrong: the answer check sees that).
MISCONCEPTION_MAX_SIMILARITY_TO_TEACHING = 0.95


def build_misconception_prompt(transcript_window: str, background: str, previous: Sequence[str] = ()) -> str:
    asked = "".join(f"\n- {q}" for q in list(previous)[-6:])
    return (
        (f"Background from the course notes (only to help you understand):\n{background}\n\n" if background else "")
        + f"What the Professor has taught in the last minute or two:\n"
        f"{_limit_words(transcript_window, config.QUESTION_TRANSCRIPT_WORDS, 'end')}\n\n"
        f"The Professor's latest point:\n\"{latest_point(transcript_window)}\""
        + (f"\n\nYour questions so far (don't repeat them):{asked}" if asked else "")
        + "\n\nWrite the mistaken idea now."
    )


def parse_misconception(text: str) -> Optional[Dict[str, str]]:
    """{"belief", "correct"} from the model's JSON, cleaned up; None if
    unusable."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    belief = _LEADING_I_THINK.sub("", " ".join(str(data.get("belief") or "").split())).strip().rstrip(".!;,")
    correct = " ".join(str(data.get("correct") or "").split())
    low, high = MISCONCEPTION_BELIEF_WORDS
    if not low <= len(belief.split()) <= high or "?" in belief or len(correct.split()) < 4:
        return None
    if belief.casefold().rstrip(".") == correct.casefold().rstrip("."):
        return None
    return {"belief": belief, "correct": correct}


def misconception_wording(belief: str) -> str:
    """Code, not the model, makes it a question."""
    return f"Professor, I think {belief}, is that right?"


def misconception_question(
    transcript_window: str, chunk_texts: Sequence[str] = (), previous_questions: Sequence[str] = ()
) -> Optional[Dict[str, str]]:
    """{"question", "belief", "correct"}, or None if there's no good one:
    the caller then writes a question the usual way. Kept only if the
    mistake and the correction are both about what the Professor just
    taught, the belief isn't just the Professor's own sentence, and it isn't
    a repeat. Raises QuestionUnavailable if the model can't be reached."""
    if len(transcript_window.split()) < config.LIVE_MIN_WORDS:
        return None  # too little taught yet
    background = background_notes(list(chunk_texts))
    reply = _ask_model(MISCONCEPTION_SYSTEM_PROMPT, build_misconception_prompt(transcript_window, background, previous_questions))
    found = parse_misconception(reply)
    if found is None:
        return None
    question = misconception_wording(found["belief"])
    if question_quality.form_problem(question) is not None:
        return None
    relevance = question_quality.transcript_relevance
    if min(relevance(found["belief"], transcript_window), relevance(found["correct"], transcript_window)) < config.LIVE_MIN_RELEVANCE:
        return None
    said = question_quality.sentences(transcript_window, min_words=4)
    belief_vec = ingestion.embed_text(found["belief"])
    if said and float(np.max(retrieval.cosine_similarity(belief_vec, ingestion.embed_texts(said)))) >= MISCONCEPTION_MAX_SIMILARITY_TO_TEACHING:
        return None
    if previous_questions:
        asked = ingestion.embed_texts(list(previous_questions))
        if float(np.max(retrieval.cosine_similarity(ingestion.embed_text(question), asked))) >= config.QUESTION_REPEAT_SIMILARITY:
            return None
    return {"question": question, **found}


def warm_up() -> None:
    """Open the connection to the model (and wake it) before it is needed.
    Never raises: a failure here just means the first question is slower."""
    try:
        get_client().chat.completions.create(
            model=config.LLM_MODEL, messages=[{"role": "user", "content": "Hi"}], max_tokens=1
        )
    except Exception as exc:
        log.info("Model warm-up failed (the first question may be slow): %s", exc)


def _ask_model(system: str, user: str) -> str:
    try:
        response = get_client().chat.completions.create(
            model=config.LLM_MODEL,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=0.5,
            max_tokens=220,
        )
    except Exception as exc:
        raise QuestionUnavailable(f"The AI model could not be reached: {exc}") from exc
    return response.choices[0].message.content or ""


def _notes_candidates(
    chunk_texts: List[str],
    transcript_window: str,
    said: str,
    slide_text: Optional[str],
    previous: List[str],
    wrap_up: bool,
    audience: str,
) -> List[question_quality.Candidate]:
    """Questions whose answer is a fact from the notes the teacher hasn't said."""
    targets = question_quality.pick_targets(chunk_texts, said, previous)
    if not targets:
        return []  # nothing unsaid in the notes to ask about; never invent something
    reply = _ask_model(
        CLASS_SYSTEM_PROMPT if audience == "class" else SYSTEM_PROMPT,
        build_user_prompt(targets, transcript_window, slide_text, previous, wrap_up, audience),
    )
    parsed = question_quality.parse_candidates(reply, targets)
    return question_quality.assess(parsed, chunk_texts, said, previous)


def _live_candidates(
    chunk_texts: List[str],
    transcript_window: str,
    said: str,
    slide_text: Optional[str],
    previous: List[str],
    audience: str,
) -> List[question_quality.Candidate]:
    """Questions about what the teacher has just taught, with the matching
    notes as background. Kept only if they stay close to what was taught,
    and closer to it than to the notes (question_quality.assess_live)."""
    if len(transcript_window.split()) < config.LIVE_MIN_WORDS:
        return []  # too little taught yet to ask about
    background = background_notes(chunk_texts)
    reply = _ask_model(
        LIVE_CLASS_SYSTEM_PROMPT if audience == "class" else LIVE_SYSTEM_PROMPT,
        build_live_prompt(transcript_window, slide_text, previous, background, audience),
    )
    return question_quality.assess_live(
        question_quality.parse_candidates(reply), said, previous,
        background=background, latest=latest_point(transcript_window),
    )


def generate_candidates(
    chunks: List[ScoredChunk],
    transcript_window: str,
    slide_text: Optional[str] = None,
    previous_questions: Optional[List[str]] = None,
    wrap_up: bool = False,
    audience: str = "teacher",
    sources: Sequence[str] = ("notes",),
) -> List[question_quality.Candidate]:
    """Everything the model proposed for this moment, scored, best first.

    sources: where questions may come from, in the order to try them:
    "live" (what the teacher has just taught, with the notes as background)
    and "notes" (a fact from the notes the teacher hasn't said). The next
    source is tried only if one gives no usable question."""
    previous = list(previous_questions or [])
    chunk_texts = [c.text for c in chunks]
    said = _limit_words(
        " ".join(part for part in (slide_text, transcript_window) if part), config.QUESTION_TRANSCRIPT_WORDS, "end"
    )
    tried: List[question_quality.Candidate] = []
    for source in sources:
        if source == "live":
            candidates = _live_candidates(chunk_texts, transcript_window, said, slide_text, previous, audience)
        else:
            candidates = _notes_candidates(
                chunk_texts, transcript_window, said, slide_text, previous, wrap_up, audience
            )
        for c in candidates:
            log.debug("candidate (%s) %.2f %s: %s", c.source, c.score, c.problem or "ok", c.text)
        if candidates and candidates[0].problem is None:
            return candidates + tried
        tried.extend(candidates)
    return tried


def generate_question(
    chunks: List[ScoredChunk],
    transcript_window: str,
    slide_text: Optional[str] = None,
    previous_questions: Optional[List[str]] = None,
    wrap_up: bool = False,
    audience: str = "teacher",
    sources: Sequence[str] = ("notes",),
) -> str:
    """The best question for this moment, or "" if none was good enough.

    audience="teacher": a student-style question for the teacher (the
    default). audience="class": a prompt inviting the students to answer.
    sources: see generate_candidates.
    Raises QuestionUnavailable if the model can't be reached."""
    candidates = generate_candidates(
        chunks, transcript_window, slide_text, previous_questions, wrap_up, audience, sources
    )
    best = candidates[0] if candidates else None
    return best.text if best is not None and best.problem is None else ""
