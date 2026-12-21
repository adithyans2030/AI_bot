"""Phase 1: did the teacher's answer clear up Alina's question, and the
one follow-up she may ask. The model is always a fake (FakeModel), told
apart by the system prompt of each call; similarity checks use the real
local embeddings."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app import config, controller, doubts, question_gen, session_log, session_manager
from app.doubts import Doubt

from tests.test_tick_guardrails import _cleanup, _make_runtime

QUESTION = "How does the sender decide how long the timeout should be before it retransmits a segment?"
ANSWER = (
    "Good question. The sender measures the round trip time of each segment and keeps a smoothed average of it. "
    "The timeout is set a little above that average, so that it does not fire too early."
)
FOLLOW_UP = "Thanks, but what happens to the timeout length after the sender has already retransmitted a segment once?"
PARTLY = {
    "status": "partly_answered",
    "missing": "what happens to the timeout after a retransmission",
    "follow_up": FOLLOW_UP,
    "reason": "The Professor explained how the timeout is set, not how it changes.",
}


class FakeModel:
    """Replies by kind of call. `check` and `decision` are dicts sent as JSON
    (or a string sent as is); an exception is raised instead if given one."""

    def __init__(self, check=None, decision=None):
        self.check, self.decision = check, decision
        self.calls = {"check": [], "decision": [], "other": []}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        kind = "check" if system == doubts.SYSTEM_PROMPT else "decision" if system == controller.SYSTEM_PROMPT else "other"
        self.calls[kind].append(kwargs)
        reply = {"check": self.check, "decision": self.decision}.get(kind)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply) if reply is not None else ""
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(config, "CONTROLLER_MODE", "agent")
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", True)


def _model(monkeypatch, **replies) -> FakeModel:
    model = FakeModel(**replies)
    monkeypatch.setattr(question_gen, "get_client", lambda: model)
    return model


def _asked_and_answered(session_id, answer=ANSWER, asked_at=100.0, answered_until=118.0):
    """Alina asked QUESTION at asked_at; the teacher answered until
    answered_until and has been quiet since."""
    runtime = _make_runtime(session_id)
    runtime.session["started_at"] = 0
    runtime.session["transcript"].append({"text": "Today we look at how TCP retransmits lost segments.", "timestamp": 60})
    session_manager._publish_question(runtime, asked_at, QUESTION, [], None, "agent:ask_question", "teacher", source="live")
    runtime.session["transcript"].append({"text": answer, "timestamp": asked_at + 5})
    runtime.pacing.note_speech(answered_until)
    return runtime


# --- The model's JSON, validated by code ---


@pytest.mark.parametrize(
    "reply, status",
    [
        (json.dumps(PARTLY), "partly_answered"),
        ('Sure! {"status": "answered", "missing": "", "follow_up": "", "reason": "Explained."} Done.', "answered"),
        ('```json\n{"status": "NOT_YET_ADDRESSED", "reason": "Not yet."}\n```', "not_yet_addressed"),
    ],
)
def test_check_replies_are_parsed(reply, status):
    assert doubts.parse_check(reply).status == status


@pytest.mark.parametrize(
    "reply", ["", "answered", '{"status": "maybe"}', '{"status": ', "[1]", '{"follow_up": "Why?"}']
)
def test_unusable_check_replies_are_rejected(reply):
    assert doubts.parse_check(reply) is None


def test_a_follow_up_unfit_to_ask_is_dropped_but_the_status_kept():
    for bad in ["Why?", "Tell me more about timeouts.", "Why this? And why that?", " ".join(["word"] * 40) + "?"]:
        result = doubts.parse_check(json.dumps({**PARTLY, "follow_up": bad}))
        assert result.status == "partly_answered" and result.follow_up == ""


def test_an_answered_question_never_carries_a_follow_up():
    result = doubts.parse_check(json.dumps({**PARTLY, "status": "answered"}))
    assert result.follow_up == ""


def test_missing_is_kept_short():
    result = doubts.parse_check(json.dumps({**PARTLY, "missing": " ".join(["x"] * 80)}))
    assert len(result.missing.split()) == doubts.MAX_MISSING_WORDS


# --- When code checks, without the model ---


def test_the_answer_is_checked_only_once_enough_was_said_and_the_teacher_paused():
    doubt = Doubt(QUESTION, asked_at=100)
    assert doubts.check_due(doubt, answer_words=5, silence_seconds=10, now=120) is None  # too little said
    assert doubts.check_due(doubt, answer_words=30, silence_seconds=1, now=120) is None  # still talking
    assert doubts.check_due(doubt, answer_words=30, silence_seconds=config.ANSWER_PAUSE_SECONDS, now=120) == "check"
    late = 100 + config.ANSWER_MAX_WAIT_SECONDS
    assert doubts.check_due(doubt, answer_words=30, silence_seconds=0, now=late) == "check"  # never paused
    assert doubts.check_due(doubt, answer_words=3, silence_seconds=0, now=late) == "no_response"


def test_a_failed_check_is_retried_once_later():
    doubt = Doubt(QUESTION, asked_at=100)
    doubts.apply_check(doubt, None, now=120, answer_words=30)
    assert doubt.status == doubts.UNKNOWN and not doubt.closed
    assert doubts.check_due(doubt, 30, 10, now=125) is None  # too soon
    assert doubts.check_due(doubt, 30, 10, now=120 + config.ANSWER_RETRY_SECONDS) == "check"
    doubts.apply_check(doubt, None, now=140, answer_words=30)
    assert doubt.closed and doubts.check_due(doubt, 30, 10, now=200) is None


def test_not_yet_addressed_is_rechecked_once_after_more_teaching_then_let_go():
    doubt = Doubt(QUESTION, asked_at=100)
    not_yet = doubts.CheckResult(doubts.NOT_YET_ADDRESSED, "", "", "Later.")
    doubts.apply_check(doubt, not_yet, now=120, answer_words=20)
    assert doubts.check_due(doubt, 40, 10, now=150) is None  # not much more taught
    assert doubts.check_due(doubt, 20 + config.ANSWER_RECHECK_WORDS, 10, now=200) == "check"
    doubts.apply_check(doubt, not_yet, now=200, answer_words=90)
    assert doubt.closed  # no nagging
    assert not doubts.follow_up_allowed(doubt, now=210, answer_words=90, student_spoke_since_question=False)


def _checked(status="partly_answered", follow_up=FOLLOW_UP, checked_at=120.0, words=30):
    doubt = Doubt(QUESTION, asked_at=100)
    doubts.apply_check(doubt, doubts.CheckResult(status, "x", follow_up, "r"), now=checked_at, answer_words=words)
    return doubt


def test_follow_up_timing_is_decided_by_code():
    allowed = lambda doubt, now=125, words=30, student=False: doubts.follow_up_allowed(doubt, now, words, student)  # noqa: E731
    assert allowed(_checked())
    assert allowed(_checked("not_answered"))
    assert not allowed(_checked("answered"))
    assert not allowed(_checked(follow_up=""))
    assert not allowed(_checked(), now=100 + config.FOLLOW_UP_MIN_SECONDS - 1, words=30)  # too soon after the question
    assert not allowed(_checked(), now=120 + config.FOLLOW_UP_WINDOW_SECONDS + 1)  # too long after the check
    assert not allowed(_checked(), words=30 + config.FOLLOW_UP_STALE_WORDS + 1)  # the teacher moved on
    assert not allowed(_checked(), student=True)  # a student may have answered it
    asked = _checked()
    asked.followed_up = True
    assert not allowed(asked)


def test_a_question_left_unanswered_is_closed_without_a_model_call():
    doubt = Doubt(QUESTION, asked_at=100)
    doubts.close_unanswered(doubt, now=300)
    assert doubt.closed and doubt.status == doubts.NOT_YET_ADDRESSED


# --- The whole loop, with the fake model ---


def test_partly_answered_question_gets_one_follow_up(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-1")
    model = _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "Part is unclear."})
    try:
        # 5 s after the answer: checked, but too short a pause to speak yet.
        assert session_manager.tick("doubt-1", now=123)["reason"] == "teacher_speaking"
        assert runtime.doubt.status == "partly_answered" and len(model.calls["check"]) == 1

        # 25 s after the question: inside the 90 s cooldown, but a follow-up has its own timing.
        result = session_manager.tick("doubt-1", now=125)
        assert result["triggered"] is True and result["follow_up"] is True
        assert result["question"] == FOLLOW_UP and result["follow_up_of"] == QUESTION
        assert runtime.question_times == [100.0, 125]  # counts in the hourly budget

        # Only one per question: later pauses go back to the normal cooldown.
        runtime.pacing.note_speech(140)
        assert session_manager.tick("doubt-1", now=150)["reason"] == "cooldown"
        assert len(model.calls["check"]) == 1  # the follow-up itself isn't checked

        generated = [e for e in runtime.session["log"] if e["type"] == "question_generated"]
        assert generated[-1]["follow_up"] is True and generated[-1]["topic_chunk_ids"] == []
        check = [e for e in runtime.session["log"] if e["type"] == "doubt_check"][0]
        assert check["status"] == "partly_answered" and check["model_called"] is True
    finally:
        _cleanup("doubt-1")


def test_the_check_sees_only_the_question_and_what_the_teacher_said_after_it(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-2")
    model = _model(monkeypatch, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."})
    try:
        session_manager.note_participant_activity("doubt-2", timestamp=50)  # before the question: no hold
        session_manager.tick("doubt-2", now=123)
        prompt = model.calls["check"][0]["messages"][1]["content"]
        assert QUESTION in prompt and "smoothed average" in prompt
        assert "Today we look at" not in prompt  # said before the question
    finally:
        _cleanup("doubt-2")


def test_a_follow_up_that_repeats_the_question_is_not_rejected_as_a_repeat(agent, monkeypatch):
    # A follow-up is meant to stay on the same question: the repeat filter
    # (QUESTION_REPEAT_SIMILARITY) would drop this one, so it must not apply.
    close = "Sorry Professor, how does the sender decide how long the timeout should be before retransmitting?"
    runtime = _asked_and_answered("doubt-3")
    _model(monkeypatch, check={**PARTLY, "status": "not_answered", "follow_up": close},
           decision={"action": "follow_up", "reason": "Not answered."})
    try:
        session_manager.tick("doubt-3", now=123)
        result = session_manager.tick("doubt-3", now=125)
        assert result["triggered"] is True and result["question"] == close
    finally:
        _cleanup("doubt-3")


def test_answered_question_gets_no_follow_up_and_the_model_is_not_consulted_in_the_cooldown(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-4")
    model = _model(monkeypatch, check={**PARTLY, "status": "answered"}, decision={"action": "follow_up", "reason": "x"})
    try:
        session_manager.tick("doubt-4", now=123)
        assert runtime.doubt.closed
        assert session_manager.tick("doubt-4", now=125)["reason"] == "cooldown"
        assert model.calls["decision"] == []
    finally:
        _cleanup("doubt-4")


def test_follow_up_is_vetoed_when_code_does_not_allow_it():
    obs = controller.Observation(
        elapsed_minutes=5, minutes_remaining=40, silence_seconds=8, seconds_since_last_question=200,
        questions_asked=1, questions_last_hour=1, coverage_ratio=0.1, recent_transcript="x",
    )
    vetoed = controller.validate(controller.Decision(controller.FOLLOW_UP, "r", "agent"), obs)
    assert vetoed.action == controller.STAY_SILENT and vetoed.source == "guardrail"


def test_only_a_follow_up_may_be_asked_inside_the_cooldown(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-5")
    _model(monkeypatch, check=PARTLY, decision={"action": "ask_question", "reason": "New topic."})
    try:
        session_manager.tick("doubt-5", now=123)
        result = session_manager.tick("doubt-5", now=125)
        assert result["triggered"] is False and result["agent"]["action"] == "stay_silent"
        assert [e for e in runtime.session["log"] if e["type"] == "agent_veto"]
    finally:
        _cleanup("doubt-5")


@pytest.mark.parametrize("reply", ["not json at all", ConnectionError("model down")])
def test_a_failed_check_means_no_follow_up_and_the_class_goes_on(agent, monkeypatch, reply):
    runtime = _asked_and_answered("doubt-6")
    model = _model(monkeypatch, check=reply, decision={"action": "follow_up", "reason": "x"})
    try:
        session_manager.tick("doubt-6", now=123)
        assert runtime.doubt.status == doubts.UNKNOWN
        assert session_manager.tick("doubt-6", now=125)["reason"] == "cooldown"
        session_manager.tick("doubt-6", now=123 + config.ANSWER_RETRY_SECONDS)  # the one retry
        assert len(model.calls["check"]) == 2 and runtime.doubt.closed
        session_manager.tick("doubt-6", now=200)
        assert len(model.calls["check"]) == 2  # never more
    finally:
        _cleanup("doubt-6")


def test_no_follow_up_once_a_student_has_spoken_since_the_question(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-7")
    _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "x"})
    try:
        session_manager.note_participant_activity("doubt-7", timestamp=102)  # may have answered it
        session_manager.tick("doubt-7", now=123)
        assert session_manager.tick("doubt-7", now=125)["reason"] == "cooldown"
    finally:
        _cleanup("doubt-7")


def test_a_follow_up_still_needs_the_hourly_budget(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-8")
    _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "x"})
    try:
        runtime.question_times = [10, 20, 30, 40, 50, 100]  # 6 this hour
        session_manager.tick("doubt-8", now=123)
        assert session_manager.tick("doubt-8", now=125)["reason"] == "budget"
    finally:
        _cleanup("doubt-8")


def test_an_off_topic_follow_up_is_dropped(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-9")
    off = "Sorry Professor, what were the main causes of the French Revolution in Europe?"
    _model(monkeypatch, check={**PARTLY, "follow_up": off}, decision={"action": "follow_up", "reason": "x"})
    try:
        session_manager.tick("doubt-9", now=123)
        result = session_manager.tick("doubt-9", now=125)
        assert result["triggered"] is False and result["reason"] == "not_grounded"
        assert runtime.doubt.closed and runtime.question_times == [100.0]
    finally:
        _cleanup("doubt-9")


def test_does_that_make_sense_after_a_partial_answer_gets_the_follow_up(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-10", answer=f"{ANSWER} Does that make sense?", answered_until=121)
    model = _model(monkeypatch, check=PARTLY, decision={"action": "stay_silent", "reason": "x"})
    try:
        # One tick: the answer is checked (4 s pause), then the invitation is
        # answered with the follow-up straight away.
        result = session_manager.tick("doubt-10", now=125)
        assert result["triggered"] is True and result["follow_up"] is True
        assert model.calls["decision"] == []  # the invitation needs no decision
    finally:
        _cleanup("doubt-10")


def test_prompts_to_the_class_are_not_tracked_as_doubts(agent):
    runtime = _make_runtime("doubt-11")
    try:
        session_manager._publish_question(runtime, 100, "Can anyone explain why TCP numbers bytes?", [], None,
                                          "agent:ask_the_class", "class", source="live")
        assert runtime.doubt is None
    finally:
        _cleanup("doubt-11")


def test_with_follow_ups_off_answers_are_not_even_checked(agent, monkeypatch):
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", False)
    runtime = _asked_and_answered("doubt-12")
    model = _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "x"})
    try:
        session_manager.tick("doubt-12", now=123)
        assert session_manager.tick("doubt-12", now=125)["reason"] == "cooldown"
        assert model.calls["check"] == []
    finally:
        _cleanup("doubt-12")


def test_rules_mode_is_unchanged(monkeypatch):
    runtime = _asked_and_answered("doubt-13")  # rules mode: conftest default
    model = _model(monkeypatch, check=PARTLY)
    try:
        session_manager.tick("doubt-13", now=125)
        assert model.calls["check"] == [] and runtime.doubt.status == doubts.PENDING
    finally:
        _cleanup("doubt-13")


def test_the_report_shows_how_each_answer_went(agent, monkeypatch):
    runtime = _asked_and_answered("doubt-14")
    _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "Part is unclear."})
    try:
        session_manager.tick("doubt-14", now=123)
        session_manager.tick("doubt-14", now=125)
        runtime.session.update(unit_id="u", unit_name="TCP", ai_label="AI", ended_at=None, total_chunks=1)
        report = session_log.generate_report(runtime.session)
        first, follow = report["questions"]
        assert first["answer_status"] == "partly_answered" and first["follow_up"] is False
        assert follow["follow_up"] is True
        assert report["ai_decisions"]["answer_checks"] == 1 and report["ai_decisions"]["follow_ups"] == 1
        markdown = session_log.render_report_markdown(report)
        assert "_(follow-up)_" in markdown and "The teacher's answer: partly answered" in markdown
    finally:
        _cleanup("doubt-14")
