"""Phase 4: common-mistake checks (misconception questions). Off by default;
always worded as a question by code. The model is always a fake; the
relevance and repeat checks use the real local embeddings."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app import config, controller, doubts, question_gen, question_quality, session_log, session_manager

from tests.test_student_model import SLOW_START_TEACHING
from tests.test_tick_guardrails import _cleanup, _make_runtime

MISTAKE = {
    "belief": "slow start grows the congestion window by one segment every round trip",
    "correct": "In slow start the congestion window doubles every round trip until it reaches the threshold.",
}
QUESTION = "Professor, I think slow start grows the congestion window by one segment every round trip, is that right?"
USUAL = [
    "Why does the congestion window stop doubling once it reaches the slow start threshold?",
    "How does TCP decide how big the congestion window should be when a connection begins?",
    "What happens to the congestion window if a segment is lost during congestion avoidance?",
    "Why does congestion avoidance grow the window by only one segment each round trip?",
    "How does the sender know that the congestion window has reached the slow start threshold?",
    "What would happen if TCP kept doubling the congestion window after the threshold?",
]


class FakeModel:
    def __init__(self, mistake=None, check=None, decision=None):
        self.replies = {"mistake": mistake, "check": check, "decision": decision}
        self.calls = {kind: [] for kind in (*self.replies, "other")}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        kind = {
            question_gen.MISCONCEPTION_SYSTEM_PROMPT: "mistake",
            doubts.SYSTEM_PROMPT: "check",
            controller.SYSTEM_PROMPT: "decision",
        }.get(system, "other")
        self.calls[kind].append(kwargs)
        reply = self.replies.get(kind)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply) if reply is not None else ""
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def _model(monkeypatch, **replies) -> FakeModel:
    model = FakeModel(**replies)
    monkeypatch.setattr(question_gen, "get_client", lambda: model)
    return model


@pytest.fixture
def usual(monkeypatch):
    """Questions written the usual way (generate_question), counted."""
    written = []
    monkeypatch.setattr(question_gen, "generate_question", lambda *a, **k: written.append(k) or USUAL[len(written) - 1])
    return written


def _class(session_id, on=True):
    runtime = _make_runtime(session_id)
    runtime.session.update(started_at=0, misconception_questions=on)
    runtime.session["transcript"].append({"text": SLOW_START_TEACHING, "timestamp": 50})
    return runtime


def _ask(runtime, now, **kw):
    return session_manager._generate_and_publish(
        runtime, runtime.session["id"], now, "agent:ask_question", check_grounding=True, **kw
    )


def _events(runtime, kind):
    return [e for e in runtime.session["log"] if e["type"] == kind]


# --- The model's JSON, validated by code ---


def test_a_mistake_is_parsed_and_cleaned_up():
    reply = 'Sure: {"belief": "I think that slow start grows the window by one segment each round trip.", ' \
            '"correct": "Slow start doubles the window each round trip."}'
    assert question_gen.parse_misconception(reply) == {
        "belief": "slow start grows the window by one segment each round trip",
        "correct": "Slow start doubles the window each round trip.",
    }


@pytest.mark.parametrize("reply", [
    "", "slow start is linear", "[1]", '{"belief": ',
    json.dumps({**MISTAKE, "belief": "slow start is linear"}),  # too short
    json.dumps({**MISTAKE, "belief": " ".join(["word"] * 21)}),  # too long
    json.dumps({**MISTAKE, "belief": "does slow start grow the window by one segment each time?"}),  # a question
    json.dumps({"belief": MISTAKE["belief"]}),  # no correct idea
    json.dumps({"belief": MISTAKE["belief"], "correct": MISTAKE["belief"] + "."}),  # not a mistake
])
def test_unusable_mistakes_are_rejected(reply):
    assert question_gen.parse_misconception(reply) is None


def test_code_always_words_it_as_a_question():
    question = question_gen.misconception_wording(MISTAKE["belief"])
    assert question == QUESTION
    assert question.startswith("Professor, I think ") and question.endswith(", is that right?")
    longest = question_gen.misconception_wording(" ".join(["segment"] * question_gen.MISCONCEPTION_BELIEF_WORDS[1]))
    assert question_quality.form_problem(longest) is None


# --- Code checks before it is asked ---


def test_a_good_mistake_about_what_was_just_taught_is_kept(monkeypatch):
    model = _model(monkeypatch, mistake=MISTAKE)
    found = question_gen.misconception_question(SLOW_START_TEACHING, ["Binary search trees keep keys in order."])
    assert found == {"question": QUESTION, **MISTAKE}
    prompt = model.calls["mistake"][0]["messages"][1]["content"]
    assert "doubles every round trip" in prompt and "Binary search trees" in prompt


@pytest.mark.parametrize("mistake", [
    {**MISTAKE, "belief": "the exam will be held in the main hall at the end of next week"},  # off the lesson
    {**MISTAKE, "correct": "The library is open until nine on weekdays and closed on Sundays."},  # correction off it
    # The teacher's own sentence, not a mistake.
    {**MISTAKE, "belief": "when a connection begins, TCP uses slow start, and the congestion window doubles every round trip time"},
])
def test_a_mistake_off_the_lesson_or_copied_from_it_is_dropped(monkeypatch, mistake):
    _model(monkeypatch, mistake=mistake)
    assert question_gen.misconception_question(SLOW_START_TEACHING) is None


def test_a_mistake_check_that_repeats_an_earlier_question_is_dropped(monkeypatch):
    _model(monkeypatch, mistake=MISTAKE)
    assert question_gen.misconception_question(SLOW_START_TEACHING, previous_questions=[QUESTION]) is None


def test_with_too_little_taught_the_model_is_not_even_asked(monkeypatch):
    model = _model(monkeypatch, mistake=MISTAKE)
    assert question_gen.misconception_question("Slow start doubles the window.") is None
    assert model.calls["mistake"] == []


def test_an_unreachable_model_is_reported_like_any_question(monkeypatch):
    _model(monkeypatch, mistake=ConnectionError("down"))
    with pytest.raises(question_gen.QuestionUnavailable):
        question_gen.misconception_question(SLOW_START_TEACHING)


# --- In a class ---


def test_off_by_default(monkeypatch, usual):
    assert config.MISCONCEPTION_QUESTIONS is False
    model = _model(monkeypatch, mistake=MISTAKE)
    runtime = _make_runtime("mistake-0")
    try:
        runtime.session.update(started_at=0)
        runtime.session["transcript"].append({"text": SLOW_START_TEACHING, "timestamp": 50})
        for i in range(4):
            assert _ask(runtime, 60 + i)["source"] != "misconception"
        assert model.calls["mistake"] == [] and len(usual) == 4
    finally:
        _cleanup("mistake-0")


def test_when_switched_on_every_third_question_is_a_mistake_check_at_most_twice_a_class(monkeypatch, usual):
    model = _model(monkeypatch, mistake=MISTAKE)
    runtime = _class("mistake-1")
    try:
        sources = []
        for i in range(8):
            if i == 5:  # a second, different mistake later on
                model.replies["mistake"] = {
                    "belief": "after the threshold TCP goes back to slow start and doubles the window again",
                    "correct": "After the threshold congestion avoidance grows the window by one segment each round trip.",
                }
            sources.append(_ask(runtime, 60 + i)["source"])
        assert [s == "misconception" for s in sources] == [False, False, True, False, False, True, False, False]
        assert len(model.calls["mistake"]) == 2  # only asked when one is due
        event = [e for e in _events(runtime, "question_generated") if e.get("misconception")][0]
        assert event["question"] == QUESTION and event["belief"] == MISTAKE["belief"] and event["correct"] == MISTAKE["correct"]
    finally:
        _cleanup("mistake-1")


def test_if_no_good_mistake_comes_up_the_usual_question_is_asked_and_it_is_tried_again_next_time(monkeypatch, usual):
    model = _model(monkeypatch, mistake="not json")
    runtime = _class("mistake-2")
    try:
        assert [_ask(runtime, 60 + i)["source"] for i in range(3)] == ["live", "live", "live"]
        assert _events(runtime, "misconception")[0]["asked"] is False
        model.replies["mistake"] = MISTAKE
        assert _ask(runtime, 70)["source"] == "misconception"
    finally:
        _cleanup("mistake-2")


def test_never_on_ask_now_nor_to_the_class(monkeypatch, usual):
    model = _model(monkeypatch, mistake=MISTAKE)
    runtime = _class("mistake-3")
    runtime.since_mistake = 10
    try:
        assert _ask(runtime, 60, manual=True)["source"] != "misconception"
        assert _ask(runtime, 61, audience="class")["source"] != "misconception"
        assert model.calls["mistake"] == []
    finally:
        _cleanup("mistake-3")


@pytest.mark.parametrize("check, outcome", [
    ({"status": "answered", "missing": "", "follow_up": "", "reason": "Corrected."}, "corrected in class"),
    ({"status": "not_answered", "missing": "whether it is right", "follow_up": "", "reason": "Agreed."},
     "NOT corrected in class: worth going over next time"),
])
def test_the_answer_check_knows_it_was_a_mistake_and_the_report_says_if_it_was_corrected(monkeypatch, check, outcome):
    monkeypatch.setattr(config, "CONTROLLER_MODE", "agent")
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", True)
    model = _model(monkeypatch, mistake=MISTAKE, check=check, decision={"action": "stay_silent", "reason": "Wait."})
    runtime = _class("mistake-4")
    runtime.since_mistake = 10
    try:
        assert _ask(runtime, 100)["source"] == "misconception"
        assert runtime.doubt.belief == MISTAKE["belief"] and runtime.doubt.correct == MISTAKE["correct"]
        runtime.session["transcript"].append({"text": (
            "Not quite. In slow start the window doubles each round trip, it only grows by one segment "
            "per round trip later, in congestion avoidance, after the threshold."), "timestamp": 105})
        runtime.pacing.note_speech(115)
        session_manager.tick("mistake-4", now=120)
        prompt = model.calls["check"][0]["messages"][1]["content"]
        assert "deliberate check of a common mistake" in prompt and MISTAKE["correct"] in prompt
        runtime.session.update(unit_id="u", unit_name="TCP", ai_label="AI", total_chunks=1, ended_at=None)
        report = session_log.generate_report(runtime.session)
        assert report["ai_decisions"]["mistake_checks"] == 1 and report["questions"][0]["misconception"] is True
        markdown = session_log.render_report_markdown(report)
        assert "_(common-mistake check)_" in markdown and "## Common-mistake checks" in markdown
        assert f'She suggested: "{MISTAKE["belief"]}". The correct idea: "{MISTAKE["correct"]}". ({outcome})' in markdown
    finally:
        _cleanup("mistake-4")


def test_switching_it_on_or_off_mid_class_takes_effect_and_is_logged(monkeypatch, usual):
    model = _model(monkeypatch, mistake=MISTAKE)
    runtime = _class("mistake-5", on=False)
    runtime.since_mistake = 10
    try:
        assert _ask(runtime, 60)["source"] != "misconception"
        session_manager.set_misconceptions("mistake-5", True)
        assert _ask(runtime, 61)["source"] == "misconception"
        session_manager.set_misconceptions("mistake-5", True)  # no change: not logged again
        assert [e["misconception_questions"] for e in _events(runtime, "setting_changed")] == [True]
    finally:
        _cleanup("mistake-5")


def test_a_question_written_the_usual_way_is_never_marked_as_a_mistake(monkeypatch, usual):
    _model(monkeypatch, mistake=MISTAKE)
    runtime = _class("mistake-6")
    try:
        _ask(runtime, 60)
        event = _events(runtime, "question_generated")[0]
        assert "misconception" not in event and runtime.doubt.belief == ""
    finally:
        _cleanup("mistake-6")
