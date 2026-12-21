"""Alina's open doubt: her last question to the teacher, whether the
teacher's answer cleared it up, and the follow-up she may ask.

    question asked ─► teacher answers ─► check (one model call) ─► status
                                                        │
              partly_answered / not_answered ─► follow-up drafted in the
              same call, asked at most once, only if code allows it

- Only the teacher's words are read: the session transcript holds nothing
  else (alina._handle routes students to note_participant_activity, which
  keeps no words). A student speaking after the question holds the
  follow-up, since they may have answered it; who spoke is never kept.
- The model only proposes. Code validates its JSON, decides when a
  follow-up is allowed (follow_up_allowed) and checks it before it is
  asked (session_manager._publish_follow_up).
- Anything unusable (no answer, bad JSON, a broken follow-up) means no
  follow-up: the class carries on exactly as without this module.

State is in memory, like the rest of the controller state; every check is
also written to the session log as a "doubt_check" event.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from . import config, question_quality

log = logging.getLogger("doubts")

ANSWERED = "answered"
PARTLY_ANSWERED = "partly_answered"
NOT_ANSWERED = "not_answered"
NOT_YET_ADDRESSED = "not_yet_addressed"
STATUSES = (ANSWERED, PARTLY_ANSWERED, NOT_ANSWERED, NOT_YET_ADDRESSED)
# Statuses after which a follow-up makes sense.
FOLLOW_UP_STATUSES = (PARTLY_ANSWERED, NOT_ANSWERED)
PENDING = "pending"  # not checked yet
UNKNOWN = "unknown"  # the check failed (model down or unusable reply)

MAX_ANSWER_WORDS = 250
MAX_MISSING_WORDS = 30


@dataclass
class Doubt:
    question: str
    asked_at: float
    status: str = PENDING
    missing: str = ""
    follow_up: str = ""
    reason: str = ""
    attempts: int = 0  # model calls made for this doubt, failed ones included
    last_attempt_at: Optional[float] = None
    checked_at: Optional[float] = None
    words_at_check: int = 0  # teacher words since the question, at the last check
    followed_up: bool = False
    closed: bool = False  # nothing more will happen for this doubt
    # The concept it is about (student_model.py), if any.
    concept_id: Optional[str] = None
    # A follow-up's own answer is checked too, to update the concept, but it
    # never leads to a second follow-up.
    is_follow_up: bool = False
    # A common-mistake check (misconception question): the mistaken idea she
    # suggested and the correct one. "answered" then means corrected.
    belief: str = ""
    correct: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"question": self.question, "status": self.status, "missing": self.missing}


@dataclass
class CheckResult:
    status: str
    missing: str
    follow_up: str
    reason: str


# --- What the teacher said after the question ---


def answer_text(transcript: List[Dict[str, Any]], since: float) -> str:
    """The teacher's words since the question, the start kept: an answer
    comes first. The transcript holds the teacher's words only."""
    words = " ".join(t["text"] for t in transcript if t["timestamp"] >= since).split()
    return " ".join(words[:MAX_ANSWER_WORDS])


def words_since(transcript: List[Dict[str, Any]], since: float) -> int:
    return len(" ".join(t["text"] for t in transcript if t["timestamp"] >= since).split())


# --- When to check ---


def check_due(doubt: Optional[Doubt], answer_words: int, silence_seconds: float, now: float) -> Optional[str]:
    """What to do about the doubt now, decided by code alone:
    "check" (call the model), "no_response" (close it as not yet addressed,
    no call), or None (wait)."""
    if doubt is None or doubt.closed:
        return None
    if doubt.status == UNKNOWN:
        # One retry, a little later, after a failed check.
        if doubt.attempts >= config.ANSWER_CHECK_ATTEMPTS:
            return None
        if doubt.last_attempt_at is not None and now - doubt.last_attempt_at < config.ANSWER_RETRY_SECONDS:
            return None
    elif doubt.status == NOT_YET_ADDRESSED:
        # Re-checked once, after the teacher has taught some more.
        if doubt.attempts >= config.ANSWER_CHECK_ATTEMPTS:
            return None
        grown = answer_words - doubt.words_at_check >= config.ANSWER_RECHECK_WORDS
        return "check" if grown and silence_seconds >= config.ANSWER_PAUSE_SECONDS else None
    elif doubt.status != PENDING:
        return None
    waited = now - doubt.asked_at
    if answer_words >= config.ANSWER_MIN_WORDS:
        if silence_seconds >= config.ANSWER_PAUSE_SECONDS or waited >= config.ANSWER_MAX_WAIT_SECONDS:
            return "check"
        return None
    if waited >= config.ANSWER_MAX_WAIT_SECONDS:
        return "no_response"
    return None


# --- The model call ---

SYSTEM_PROMPT = (
    "You help Alina, a clearly labelled AI playing a university student in a live online class. "
    "Alina asked the Professor a question. You get her question and what the Professor said "
    "after it. Decide whether the Professor's words answered it:\n"
    "- answered: the Professor explained what she asked.\n"
    "- partly_answered: the Professor addressed it but left part of it unexplained.\n"
    "- not_answered: the Professor responded but did not explain what she asked (talked about "
    "something else, or only said it was a good question).\n"
    "- not_yet_addressed: the Professor has not responded to her question yet, or said they will "
    "come back to it later.\n\n"
    "If partly_answered or not_answered, also write the ONE follow-up question Alina would ask "
    "next, about what is still unclear: polite, as a student, one sentence of 8 to 28 words, "
    "ending with a question mark. It may start with \"Sorry Professor,\" or \"Thanks, but\". "
    "Base it only on her question and the Professor's words. Otherwise follow_up is \"\".\n\n"
    'Reply with JSON only, no other text: {"status": "<one of the four>", '
    '"missing": "<what is still unclear, a few words, or empty>", '
    '"follow_up": "<the question, or empty>", "reason": "<one short sentence>"}'
)


def build_user_prompt(question: str, answer: str) -> str:
    return (
        f"Alina's question:\n{question}\n\n"
        f"What the Professor said after it:\n{answer or '(nothing yet)'}\n\n"
        "Decide now."
    )


_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def _limit_words(text: str, max_words: int) -> str:
    return " ".join(str(text or "").split()[:max_words])


def parse_check(text: str) -> Optional[CheckResult]:
    """Validate the model's JSON. None if unusable. A follow-up that isn't
    fit to ask is dropped (status kept), so it is simply never asked."""
    if not text:
        return None
    match = _JSON_OBJECT.search(text)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    status = str(data.get("status", "")).strip().lower()
    if status not in STATUSES:
        return None
    follow_up = ""
    if status in FOLLOW_UP_STATUSES:
        follow_up = question_quality.clean(" ".join(str(data.get("follow_up") or "").split()))
        if question_quality.form_problem(follow_up) is not None:
            follow_up = ""
    return CheckResult(
        status=status,
        missing=_limit_words(data.get("missing"), MAX_MISSING_WORDS),
        follow_up=follow_up,
        reason=" ".join(str(data.get("reason") or "No reason given.").split())[:200],
    )


def misconception_note(belief: str, correct: str) -> str:
    """Added to the check of a common-mistake question, so that an answer
    that agrees with the mistake never counts as answered."""
    return (
        "\n\nNote: this question was a deliberate check of a common mistake, switched on by the "
        f"Professor. Alina suggested: \"{belief}\". The correct idea: \"{correct}\". "
        "answered means the Professor said it is not right and explained the correct idea. If the "
        "Professor agreed with it or didn't say whether it is right, it is not_answered."
    )


def check_answer(question: str, answer: str, note: str = "") -> Optional[CheckResult]:
    """One model call. None if the model is unreachable or its reply is
    unusable: then no follow-up, and the class goes on as before."""
    from .question_gen import get_client  # same client, model and timeout as the rest

    try:
        response = get_client().chat.completions.create(
            model=config.CONTROLLER_MODEL,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(question, answer) + note},
            ],
            temperature=0.2,
            max_tokens=200,
        )
        return parse_check(response.choices[0].message.content or "")
    except Exception as exc:
        log.warning("Answer check failed: %s", exc)
        return None


def apply_check(doubt: Doubt, result: Optional[CheckResult], now: float, answer_words: int) -> None:
    doubt.attempts += 1
    doubt.last_attempt_at = now
    if result is None:
        doubt.status = UNKNOWN
        if doubt.attempts >= config.ANSWER_CHECK_ATTEMPTS:
            doubt.closed = True
        return
    doubt.status, doubt.missing, doubt.follow_up, doubt.reason = (
        result.status, result.missing, result.follow_up, result.reason
    )
    doubt.checked_at, doubt.words_at_check = now, answer_words
    if result.status == ANSWERED or (result.status in FOLLOW_UP_STATUSES and not result.follow_up):
        doubt.closed = True
    elif result.status == NOT_YET_ADDRESSED and doubt.attempts >= config.ANSWER_CHECK_ATTEMPTS:
        doubt.closed = True  # asked about twice, still not addressed: let it go, no nagging


def close_unanswered(doubt: Doubt, now: float) -> None:
    """The teacher said (almost) nothing after the question: no call needed."""
    doubt.status, doubt.reason = NOT_YET_ADDRESSED, "The Professor has not responded to the question yet."
    doubt.checked_at, doubt.last_attempt_at = now, now
    doubt.closed = True


# --- Whether a follow-up may be asked now ---


def follow_up_allowed(
    doubt: Optional[Doubt], now: float, answer_words: int, student_spoke_since_question: bool
) -> bool:
    """Code's decision, never the model's. A follow-up needs a doubt the
    answer left open, a drafted follow-up not asked yet, the right timing,
    a draft that isn't out of date, and no student having spoken since the
    question (they may have answered it)."""
    if not config.FOLLOW_UPS_ENABLED or doubt is None or doubt.closed or doubt.followed_up or doubt.is_follow_up:
        return False
    if doubt.status not in FOLLOW_UP_STATUSES or not doubt.follow_up or doubt.checked_at is None:
        return False
    if student_spoke_since_question:
        return False
    if now - doubt.asked_at < config.FOLLOW_UP_MIN_SECONDS:
        return False
    if now - doubt.checked_at > config.FOLLOW_UP_WINDOW_SECONDS:
        return False
    return answer_words - doubt.words_at_check <= config.FOLLOW_UP_STALE_WORDS
