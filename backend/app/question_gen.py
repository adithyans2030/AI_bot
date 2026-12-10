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

import logging
from typing import List, Optional

from openai import OpenAI

from . import config, question_quality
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


def generate_candidates(
    chunks: List[ScoredChunk],
    transcript_window: str,
    slide_text: Optional[str] = None,
    previous_questions: Optional[List[str]] = None,
    wrap_up: bool = False,
    audience: str = "teacher",
) -> List[question_quality.Candidate]:
    """Everything the model proposed for this moment, scored, best first."""
    previous = list(previous_questions or [])
    chunk_texts = [c.text for c in chunks]
    said = _limit_words(
        " ".join(part for part in (slide_text, transcript_window) if part), config.QUESTION_TRANSCRIPT_WORDS, "end"
    )
    targets = question_quality.pick_targets(chunk_texts, said, previous)
    if not targets:
        return []  # nothing unsaid in the notes to ask about; never invent something
    try:
        response = get_client().chat.completions.create(
            model=config.LLM_MODEL,
            messages=[
                {"role": "system", "content": CLASS_SYSTEM_PROMPT if audience == "class" else SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": build_user_prompt(targets, transcript_window, slide_text, previous, wrap_up, audience),
                },
            ],
            temperature=0.5,
            max_tokens=220,
        )
    except Exception as exc:
        raise QuestionUnavailable(f"The AI model could not be reached: {exc}") from exc

    parsed = question_quality.parse_candidates(response.choices[0].message.content or "", targets)
    candidates = question_quality.assess(parsed, chunk_texts, said, previous)
    for c in candidates:
        log.debug("candidate %.2f %s: %s", c.score, c.problem or "ok", c.text)
    return candidates


def generate_question(
    chunks: List[ScoredChunk],
    transcript_window: str,
    slide_text: Optional[str] = None,
    previous_questions: Optional[List[str]] = None,
    wrap_up: bool = False,
    audience: str = "teacher",
) -> str:
    """The best question for this moment, or "" if none was good enough.

    audience="teacher": a student-style question for the teacher (the
    default). audience="class": a prompt inviting the students to answer.
    Raises QuestionUnavailable if the model can't be reached."""
    candidates = generate_candidates(chunks, transcript_window, slide_text, previous_questions, wrap_up, audience)
    best = candidates[0] if candidates else None
    return best.text if best is not None and best.problem is None else ""
