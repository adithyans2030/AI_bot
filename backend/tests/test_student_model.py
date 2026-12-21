"""Phase 2: what Alina understands of the unit (student_model.py) and her
open doubts. The model is always a fake (FakeModel), told apart by the
system prompt of each call; similarity checks use the real local
embeddings. The concept cache goes to a temporary folder."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app import config, controller, doubts, question_gen, session_log, session_manager, storage, student_model
from app.doubts import Doubt
from app.student_model import CONFUSED, NOT_COVERED, UNDERSTOOD

from tests.test_tick_guardrails import _cleanup, _make_runtime

# What Gemini listed for the TCP unit (moodle-2), used as realistic data.
CONCEPTS = [
    ("TCP Reliable Delivery", "TCP builds a reliable, ordered byte stream on top of IP where every byte has a "
     "sequence number and the receiver sends cumulative acknowledgements."),
    ("TCP Fast Retransmit", "When the sender receives three duplicate acknowledgements for the same byte, it assumes "
     "that one segment was lost and resends it at once without waiting for the timeout."),
    ("Three Way Handshake", "Before any data is sent, TCP sets up a connection with a three-way handshake involving "
     "SYN, SYN-ACK, and ACK segments."),
    ("TCP Flow Control", "Flow control stops a fast sender from overflowing a slow receiver by having the receiver "
     "advertise a receive window."),
    ("TCP Congestion Control", "Congestion control protects the network itself by having the sender keep a congestion "
     "window and restricting sent data to the smaller of the congestion window and the receive window."),
    ("Slow Start and Congestion Avoidance", "A new connection starts with slow start where the window grows "
     "exponentially, and when it reaches the threshold, TCP switches to congestion avoidance and grows the window "
     "additively."),
    ("Additive Increase and Multiplicative Decrease", "After three duplicate acknowledgements, TCP halves the "
     "congestion window, and together additive increase and multiplicative decrease let many connections share a "
     "link fairly."),
    ("User Datagram Protocol UDP", "UDP sends independent datagrams with no connection setup, no acknowledgements, "
     "no ordering and no congestion control."),
]
CONCEPT_DICTS = [{"name": n, "summary": s, "chunk_ids": []} for n, s in CONCEPTS]
SLOW_START = "Slow Start and Congestion Avoidance"

SLOW_START_TEACHING = (
    "When a connection begins, TCP uses slow start, and the congestion window doubles every round trip time. "
    "This exponential growth continues until the congestion window reaches the slow start threshold. "
    "After the threshold, TCP moves to congestion avoidance and grows the window by one segment each round trip."
)
QUESTION = "Professor, why does the congestion window grow exponentially in slow start but only linearly after the threshold?"
ANSWER = (
    "Good question. Below the threshold the sender has no sign of congestion, so it probes quickly by doubling "
    "the window. Once it passes the threshold it is close to the limit, so it grows slowly to avoid losses."
)
PARTLY = {
    "status": "partly_answered",
    "missing": "how the slow start threshold value is chosen",
    "follow_up": "Thanks, Professor, but how does TCP choose the value of the slow start threshold in the first place?",
    "reason": "The Professor explained the two growth rates, not where the threshold comes from.",
}
BACK_ON_TOPIC = (
    "Let us come back to slow start for a moment. The congestion window doubles each round trip during slow start "
    "until it reaches the slow start threshold, and then congestion avoidance grows it by one segment per round trip. "
    "Any questions on this?"
)
OPEN_DOUBT_Q = (
    "Professor, going back to slow start, how is the slow start threshold value chosen before the congestion "
    "window starts growing linearly?"
)


class FakeModel:
    """Replies by kind of call, as JSON (dict) or as is (str); raises if given
    an exception."""

    def __init__(self, extract=None, check=None, decision=None, open_doubt=None):
        self.replies = {"extract": extract, "check": check, "decision": decision, "open_doubt": open_doubt}
        self.calls = {kind: [] for kind in (*self.replies, "other")}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        kind = {
            student_model.EXTRACT_PROMPT: "extract",
            doubts.SYSTEM_PROMPT: "check",
            controller.SYSTEM_PROMPT: "decision",
            question_gen.OPEN_DOUBT_SYSTEM_PROMPT: "open_doubt",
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
def cache(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONCEPTS_DIR", tmp_path / "concepts")
    return tmp_path / "concepts"


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(config, "CONTROLLER_MODE", "agent")
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", False)  # the concept list alone, unless a test turns them on


def _student() -> student_model.StudentModel:
    return student_model.StudentModel(CONCEPT_DICTS)


def _runtime_asked(session_id, asked_at=100.0, answer=ANSWER, answered_until=118.0):
    """Alina, with her concept list, asked QUESTION at asked_at; the teacher
    answered until answered_until and has been quiet since."""
    runtime = _make_runtime(session_id)
    runtime.session["started_at"] = 0
    runtime.student = _student()
    runtime.session["transcript"].append({"text": SLOW_START_TEACHING, "timestamp": 60})
    session_manager._publish_question(runtime, asked_at, QUESTION, [], None, "agent:ask_question", "teacher", source="live")
    runtime.session["transcript"].append({"text": answer, "timestamp": asked_at + 5})
    runtime.pacing.note_speech(answered_until)
    return runtime


def _events(runtime, kind):
    return [e for e in runtime.session["log"] if e["type"] == kind]


# --- Listing the concepts: the model's JSON, validated by code ---


def test_concepts_are_parsed_and_their_parts_mapped_to_chunks():
    reply = "Here you go:\n```json\n" + json.dumps({"concepts": [
        {"name": "Slow  start", "summary": "The window doubles each round trip.", "parts": [2, 9, "1"]},
        {"name": "Flow control", "summary": "The receiver advertises a window.", "parts": [1]},
    ]}) + "\n```"
    concepts = student_model.parse_concepts(reply, ["c-0", "c-1"])
    assert concepts == [
        {"name": "Slow start", "summary": "The window doubles each round trip.", "chunk_ids": ["c-1"]},
        {"name": "Flow control", "summary": "The receiver advertises a window.", "chunk_ids": ["c-0"]},
    ]


@pytest.mark.parametrize("reply", ["", "Slow start; flow control", '{"concepts": ', '{"concepts": "x"}', "[1, 2]",
                                   '{"concepts": [{"name": "", "summary": "x"}, {"name": "y"}, 3]}'])
def test_unusable_concept_lists_are_rejected(reply):
    assert student_model.parse_concepts(reply, ["c-0"]) == []


def test_duplicate_and_overlong_names_are_dropped_and_the_list_capped(monkeypatch):
    monkeypatch.setattr(config, "CONCEPT_MAX", 3)
    items = [{"name": "Slow start", "summary": "a."}, {"name": "slow START", "summary": "b."},
             {"name": " ".join(["word"] * 9), "summary": "c."}] + [{"name": f"Concept {i}", "summary": "d."} for i in range(5)]
    names = [c["name"] for c in student_model.parse_concepts(json.dumps({"concepts": items}), [])]
    assert names == ["Slow start", "Concept 0", "Concept 1"]


def test_the_prompt_holds_only_the_notes_shared_between_the_parts(monkeypatch):
    monkeypatch.setattr(config, "CONCEPT_NOTES_MAX_WORDS", 100)
    prompt = student_model.build_extract_prompt([" ".join(["alpha"] * 200), " ".join(["beta"] * 200)])
    assert prompt.count("alpha") == 50 and prompt.count("beta") == 50
    assert "Part 1:" in prompt and "Part 2:" in prompt


# --- One model call per unit, cached until the notes change ---


def test_concepts_are_listed_once_and_cached_until_the_notes_change(cache, monkeypatch):
    model = _model(monkeypatch, extract={"concepts": [{"name": "Slow start", "summary": "It doubles.", "parts": [1]}]})
    notes = ["Slow start doubles the window each round trip."]
    first = student_model.unit_concepts("u1", ["c-0"], notes)
    assert first[0]["name"] == "Slow start" and first[0]["chunk_ids"] == ["c-0"]
    assert student_model.unit_concepts("u1", ["c-0"], notes) == first
    assert len(model.calls["extract"]) == 1  # the second class reads the cache
    assert storage.load_concepts("u1")["notes_hash"] == student_model.notes_hash(notes)

    student_model.unit_concepts("u1", ["c-0"], notes + ["New notes about UDP datagrams."])
    assert len(model.calls["extract"]) == 2  # notes changed: listed again


@pytest.mark.parametrize("reply", [RuntimeError("503 Service Unavailable"), "not json at all"])
def test_without_a_usable_model_reply_each_part_of_the_notes_is_a_concept(cache, monkeypatch, reply):
    model = _model(monkeypatch, extract=reply)
    notes = ["Slow start doubles the window each round trip. More text.", "Flow control uses the receive window."]
    concepts = student_model.unit_concepts("u2", ["c-0", "c-1"], notes)
    assert [c["chunk_ids"] for c in concepts] == [["c-0"], ["c-1"]]
    assert concepts[0]["name"].startswith("Slow start doubles")
    assert storage.load_concepts("u2") == {}  # a fallback is never cached: the next class tries the model again
    student_model.unit_concepts("u2", ["c-0", "c-1"], notes)
    assert len(model.calls["extract"]) == 2


def test_a_broken_cache_file_is_ignored(cache, monkeypatch):
    cache.mkdir(parents=True)
    storage.concepts_path("u3").write_text("{broken", encoding="utf-8")
    model = _model(monkeypatch, extract={"concepts": [{"name": "Slow start", "summary": "It doubles.", "parts": [1]}]})
    assert student_model.unit_concepts("u3", ["c-0"], ["Slow start notes."])[0]["name"] == "Slow start"
    assert len(model.calls["extract"]) == 1


def test_the_concept_list_loads_in_the_background_and_a_failure_leaves_alina_as_before(cache, monkeypatch):
    runtime = _make_runtime("concepts-load")
    try:
        _model(monkeypatch, extract={"concepts": [{"name": "Binary search trees", "summary": "Ordered.", "parts": [1]}]})
        session_manager._load_student_model(runtime, "u4")
        assert [c.name for c in runtime.student.concepts] == ["Binary search trees"]
        assert _events(runtime, "concepts_loaded")[0]["count"] == 1

        runtime.student = None
        monkeypatch.setattr(student_model, "unit_concepts", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        session_manager._load_student_model(runtime, "u4")  # must not raise
        assert runtime.student is None
    finally:
        _cleanup("concepts-load")


@pytest.mark.parametrize("mode, enabled, started", [("agent", True, True), ("agent", False, False), ("rules", True, False)])
def test_the_concept_list_is_only_loaded_in_agent_mode_with_concepts_on(monkeypatch, mode, enabled, started):
    monkeypatch.setattr(config, "CONTROLLER_MODE", mode)
    monkeypatch.setattr(config, "CONCEPTS_ENABLED", enabled)
    threads = []
    monkeypatch.setattr(session_manager.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: threads.append(kw)))
    runtime = _make_runtime("concepts-gate")
    monkeypatch.setattr(session_manager, "_load_unit_arrays", lambda unit_id: (
        {"name": "Unit"}, runtime.chunk_ids, runtime.chunk_texts, runtime.embeddings))
    monkeypatch.setattr(storage, "save_session", lambda session: None)
    session = session_manager.start_session("u5")
    try:
        assert bool(threads) is started
    finally:
        session_manager.ACTIVE_SESSIONS.pop(session["id"], None)
        _cleanup("concepts-gate")


# --- The teacher's words, without model calls ---


def test_teaching_a_concept_long_enough_makes_it_understood():
    student = _student()
    transcript = [{"text": SLOW_START_TEACHING, "timestamp": 10}]
    changes = student.note_teaching(transcript, until=20)
    concept = next(c for c in student.concepts if c.name == SLOW_START)
    assert concept.state == UNDERSTOOD and concept.taught_words >= config.CONCEPT_TAUGHT_WORDS
    assert changes == [{"concept": SLOW_START, "from": NOT_COVERED, "to": UNDERSTOOD, "why": "The teacher taught it."}]
    assert sum(c.state == UNDERSTOOD for c in student.concepts) == 1


def test_a_short_mention_or_off_topic_talk_changes_nothing():
    student = _student()
    transcript = [
        {"text": "Slow start makes the congestion window double every round trip.", "timestamp": 10},
        {"text": "Please remember the assignment is due on Friday and the lab is in room four.", "timestamp": 12},
    ]
    assert student.note_teaching(transcript, until=20) == []
    assert all(c.state == NOT_COVERED for c in student.concepts)
    assert student.concepts[5].taught_words > 0 and sum(c.taught_words for c in student.concepts) < 20


def test_words_still_being_captioned_wait_and_nothing_is_read_twice():
    student = _student()
    transcript = [{"text": SLOW_START_TEACHING, "timestamp": 30}]
    assert student.note_teaching(transcript, until=25) == []  # too recent: may still be corrected
    assert len(student.note_teaching(transcript, until=35)) == 1
    words = student.concepts[5].taught_words
    student.note_teaching(transcript, until=45)
    assert student.concepts[5].taught_words == words


def test_teaching_does_not_clear_a_confusion_only_an_answer_does():
    student = _student()
    concept = student.concepts[5]
    student.note_question(concept, QUESTION, now=5)
    student.note_teaching([{"text": SLOW_START_TEACHING, "timestamp": 10}], until=20)
    assert concept.state == CONFUSED


# --- Her questions and the teacher's answers ---


def test_a_question_is_mapped_to_its_concept():
    student = _student()
    assert student.concept_for(QUESTION).name == SLOW_START
    assert student.concept_for("What does the receiver advertise so that a fast sender can't overflow it?").name == "TCP Flow Control"
    assert student.concept_for("Will the exam be held in the main hall this year?") is None


def test_asking_marks_the_concept_confused_until_the_answer_says_otherwise():
    student = _student()
    concept = student.concepts[5]
    changes = student.note_question(concept, QUESTION, now=100)
    assert concept.state == CONFUSED and concept.doubt_question == QUESTION and concept.doubt_since == 100
    assert changes[0]["to"] == CONFUSED
    assert student.note_question(None, "anything?", now=100) == []

    answered = Doubt(QUESTION, asked_at=100, status=doubts.ANSWERED)
    assert student.note_answer(concept, answered, now=130)[0]["to"] == UNDERSTOOD
    assert concept.state == UNDERSTOOD and concept.doubt == ""


@pytest.mark.parametrize("status, missing, doubt", [
    (doubts.PARTLY_ANSWERED, "how the threshold is chosen", "how the threshold is chosen"),
    (doubts.NOT_ANSWERED, "", QUESTION),
    (doubts.NOT_YET_ADDRESSED, "", QUESTION),
])
def test_an_answer_that_leaves_something_open_keeps_it_as_an_open_doubt(status, missing, doubt):
    student = _student()
    concept = student.concepts[5]
    student.note_question(concept, QUESTION, now=100)
    student.note_answer(concept, Doubt(QUESTION, asked_at=100, status=status, missing=missing), now=130)
    assert concept.state == CONFUSED and concept.doubt == doubt


def test_a_failed_check_changes_nothing():
    student = _student()
    concept = student.concepts[5]
    student.note_question(concept, QUESTION, now=100)
    assert student.note_answer(concept, Doubt(QUESTION, asked_at=100, status=doubts.UNKNOWN), now=130) == []
    assert concept.state == CONFUSED and concept.doubt == ""


# --- Which open doubt to ask about, decided by code ---


def _with_open_doubt(now=100.0):
    student = _student()
    concept = student.concepts[5]
    student.note_question(concept, QUESTION, now=now)
    student.note_answer(concept, Doubt(QUESTION, asked_at=now, status=doubts.PARTLY_ANSWERED,
                                       missing=PARTLY["missing"]), now=now + 25)
    return student, concept


def test_an_open_doubt_waits_until_some_time_has_passed():
    student, concept = _with_open_doubt()
    assert student.open_doubt(BACK_ON_TOPIC, invited=True, now=100 + config.OPEN_DOUBT_MIN_SECONDS - 1) is None
    assert student.open_doubt(BACK_ON_TOPIC, invited=False, now=100 + config.OPEN_DOUBT_MIN_SECONDS) is concept


def test_an_open_doubt_needs_the_teacher_back_on_the_topic_or_an_invitation():
    student, concept = _with_open_doubt()
    later = 100 + config.OPEN_DOUBT_MIN_SECONDS + 60
    udp = "UDP sends independent datagrams with no connection setup and no acknowledgements at all, so it is very light."
    assert student.open_doubt(udp, invited=False, now=later) is None
    assert student.open_doubt(udp, invited=True, now=later) is concept
    assert student.open_doubt("", invited=False, now=later) is None
    assert student.open_doubt("", invited=True, now=later) is concept


def test_an_open_doubt_is_asked_about_again_only_once():
    student, concept = _with_open_doubt()
    concept.reasked = True
    assert student.open_doubt(BACK_ON_TOPIC, invited=True, now=1000) is None


def test_the_open_doubt_prompt_holds_the_doubt_and_the_teachers_words_only():
    prompt = question_gen.build_open_doubt_prompt(SLOW_START, QUESTION, PARTLY["missing"], BACK_ON_TOPIC)
    assert QUESTION in prompt and PARTLY["missing"] in prompt and "Any questions on this?" in prompt


@pytest.mark.parametrize("reply", ["", "Why?", '{"question": "Why?"}', '{"question": "Tell me about it."}', "[1]",
                                   '{"question": ', '{"other": "How is the threshold chosen at the start?"}'])
def test_unusable_open_doubt_replies_give_no_question(reply):
    assert question_gen.parse_open_doubt_question(reply) == ""


def test_an_open_doubt_question_off_the_doubt_is_dropped(monkeypatch):
    _model(monkeypatch, open_doubt={"question": "Professor, going back to earlier, when is the exam for this course going to be held?"})
    assert question_gen.open_doubt_question(SLOW_START, QUESTION, PARTLY["missing"], BACK_ON_TOPIC) == ""


# --- In a class: the agent tick ---


def test_asking_answer_and_coming_back_to_an_open_doubt(agent, monkeypatch):
    runtime = _runtime_asked("concepts-1")
    model = _model(monkeypatch, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."},
                   open_doubt={"question": OPEN_DOUBT_Q})
    try:
        concept = runtime.student.get(runtime.doubt.concept_id)
        assert concept.name == SLOW_START and concept.state == CONFUSED
        assert _events(runtime, "question_generated")[0]["concept"] == SLOW_START

        # With follow-ups off the answer is still checked, for her concepts.
        session_manager.tick("concepts-1", now=123)
        assert len(model.calls["check"]) == 1
        assert concept.state == CONFUSED and concept.doubt == PARTLY["missing"]
        assert session_manager.tick("concepts-1", now=125)["reason"] == "cooldown"  # and no follow-up

        # Minutes later the teacher is back on slow start and invites questions.
        later = 100 + config.OPEN_DOUBT_MIN_SECONDS + 20
        runtime.session["transcript"].append({"text": BACK_ON_TOPIC, "timestamp": later - 10})
        runtime.pacing.note_speech(later - 4)
        result = session_manager.tick("concepts-1", now=later)
        assert result["triggered"] is True and result["question"] == OPEN_DOUBT_Q and result["source"] == "open_doubt"
        assert concept.reasked is True and len(model.calls["open_doubt"]) == 1
        assert model.calls["other"] == []  # no normal question was written
        assert _events(runtime, "open_doubt")[0] == {**_events(runtime, "open_doubt")[0],
                                                      "concept": SLOW_START, "asked": True}
        assert runtime.doubt.question == OPEN_DOUBT_Q and runtime.doubt.concept_id == concept.id
        assert [e["to"] for e in _events(runtime, "concept_update") if e["concept"] == SLOW_START][:1] == [CONFUSED]
    finally:
        _cleanup("concepts-1")


@pytest.mark.parametrize("reply", [RuntimeError("503 Service Unavailable"), "no json", {"question": "Why?"}])
def test_if_the_open_doubt_question_fails_a_question_is_written_the_usual_way(agent, monkeypatch, reply):
    runtime = _runtime_asked("concepts-2")
    model = _model(monkeypatch, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."}, open_doubt=reply)
    usual = "Professor, what happens to the congestion window when a timeout occurs during congestion avoidance?"
    written = []
    monkeypatch.setattr(question_gen, "generate_question", lambda *a, **k: written.append(k) or usual)
    try:
        session_manager.tick("concepts-2", now=123)
        later = 100 + config.OPEN_DOUBT_MIN_SECONDS + 20
        runtime.session["transcript"].append({"text": BACK_ON_TOPIC, "timestamp": later - 10})
        runtime.pacing.note_speech(later - 4)
        result = session_manager.tick("concepts-2", now=later)
        assert result["triggered"] is True and result["question"] == usual and result["source"] == "live"
        assert len(written) == 1 and len(model.calls["open_doubt"]) == 1
        assert runtime.student.concepts[5].reasked is True  # not tried again
        assert _events(runtime, "open_doubt")[0]["asked"] is False
    finally:
        _cleanup("concepts-2")


def test_the_teachers_words_are_read_into_the_concepts_on_the_tick(agent, monkeypatch):
    runtime = _make_runtime("concepts-3")
    runtime.session["started_at"] = 0
    runtime.student = _student()
    _model(monkeypatch, decision={"action": "stay_silent", "reason": "Wait."})
    try:
        runtime.session["transcript"].append({"text": SLOW_START_TEACHING, "timestamp": 50})
        runtime.pacing.note_speech(52)
        session_manager.tick("concepts-3", now=54)  # still settling (CONCEPT_SETTLE_SECONDS)
        assert runtime.student.concepts[5].state == NOT_COVERED
        session_manager.tick("concepts-3", now=58)  # read at most every CONCEPT_UPDATE_SECONDS
        assert runtime.student.concepts[5].state == NOT_COVERED
        session_manager.tick("concepts-3", now=64)
        assert runtime.student.concepts[5].state == UNDERSTOOD
        assert _events(runtime, "concept_update")[0]["why"] == "The teacher taught it."
    finally:
        _cleanup("concepts-3")


def test_a_follow_ups_answer_updates_the_concept(agent, monkeypatch):
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", True)
    runtime = _runtime_asked("concepts-4")
    model = _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "Part is unclear."})
    try:
        session_manager.tick("concepts-4", now=123)
        result = session_manager.tick("concepts-4", now=125)
        assert result["follow_up"] is True
        assert runtime.doubt.is_follow_up and runtime.doubt.concept_id == "k5"

        model.replies["check"] = {"status": "answered", "missing": "", "follow_up": "",
                                  "reason": "The Professor explained the threshold."}
        runtime.session["transcript"].append({"text": (
            "The threshold starts very high, and after a loss TCP sets it to half of the congestion window "
            "at that moment, so the next slow start stops earlier."), "timestamp": 130})
        runtime.pacing.note_speech(140)
        session_manager.tick("concepts-4", now=145)
        assert len(model.calls["check"]) == 2
        assert runtime.student.concepts[5].state == UNDERSTOOD
        assert runtime.doubt.closed and not doubts.follow_up_allowed(runtime.doubt, 150, 40, False)  # no follow-up of a follow-up
    finally:
        _cleanup("concepts-4")


def test_without_the_concept_list_follow_ups_answers_are_not_checked(agent, monkeypatch):
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", True)
    runtime = _runtime_asked("concepts-5")
    runtime.student = None
    model = _model(monkeypatch, check=PARTLY, decision={"action": "follow_up", "reason": "x"})
    try:
        session_manager.tick("concepts-5", now=123)
        session_manager.tick("concepts-5", now=125)
        runtime.session["transcript"].append({"text": ANSWER, "timestamp": 130})
        runtime.pacing.note_speech(140)
        session_manager.tick("concepts-5", now=145)
        assert len(model.calls["check"]) == 1  # as in Phase 1
    finally:
        _cleanup("concepts-5")


def test_the_controller_is_told_when_alina_is_still_unsure_about_the_current_topic(agent, monkeypatch):
    runtime = _runtime_asked("concepts-6")
    _model(monkeypatch, check=PARTLY)
    try:
        session_manager.tick("concepts-6", now=123)
        later = 100 + config.OPEN_DOUBT_MIN_SECONDS + 20
        assert session_manager._observe(runtime, later).open_doubt_on_topic is False  # the teacher is quiet
        runtime.session["transcript"].append({"text": BACK_ON_TOPIC.replace(" Any questions on this?", ""),
                                              "timestamp": later - 10})
        obs = session_manager._observe(runtime, later)
        assert obs.open_doubt_on_topic is True
        assert "Still unsure about this topic: YES" in controller.build_user_prompt(obs)
    finally:
        _cleanup("concepts-6")


def test_rules_mode_is_unchanged(monkeypatch):
    runtime = _runtime_asked("concepts-7")  # rules mode: conftest default
    model = _model(monkeypatch, check=PARTLY)
    try:
        session_manager.tick("concepts-7", now=125)
        assert model.calls["check"] == [] and runtime.student.concepts[5].state == CONFUSED
        assert runtime.student.concepts[5].doubt == ""
    finally:
        _cleanup("concepts-7")


# --- The report ---


def test_the_report_shows_what_alina_understood_by_the_end(agent, monkeypatch):
    runtime = _runtime_asked("concepts-8")
    _model(monkeypatch, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."},
           open_doubt={"question": OPEN_DOUBT_Q})
    try:
        session_manager.tick("concepts-8", now=123)
        later = 100 + config.OPEN_DOUBT_MIN_SECONDS + 20
        runtime.session["transcript"].append({"text": BACK_ON_TOPIC, "timestamp": later - 10})
        runtime.pacing.note_speech(later - 4)
        session_manager.tick("concepts-8", now=later)
        runtime.session.update(unit_id="u", unit_name="TCP", ai_label="AI", total_chunks=1)
        report = session_manager.end_session("concepts-8", now=later + 60)

        first, again = report["questions"]
        assert first["concept"] == SLOW_START and again["open_doubt"] is True and first["open_doubt"] is False
        counts = report["understanding"]["counts"]
        assert counts[CONFUSED] == 1 and sum(counts.values()) == len(CONCEPTS)
        markdown = session_log.render_report_markdown(report)
        assert "_(earlier doubt)_" in markdown and "## What Alina understood by the end" in markdown
        assert f"- Confused: {SLOW_START} (still unclear: {PARTLY['missing']})" in markdown
    finally:
        _cleanup("concepts-8")


def test_without_a_concept_list_the_report_has_no_understanding_section():
    runtime = _make_runtime("concepts-9")
    try:
        runtime.session.update(unit_id="u", unit_name="TCP", ai_label="AI", total_chunks=1, started_at=0)
        report = session_manager.end_session("concepts-9", now=60)
        assert report["understanding"] is None
        assert "What Alina understood" not in session_log.render_report_markdown(report)
    finally:
        _cleanup("concepts-9")
