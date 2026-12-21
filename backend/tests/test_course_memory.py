"""Phase 3: Alina's memory across classes (course_memory.py). The model is
always a fake; matching uses the real local embeddings; the memory and the
concept cache go to a temporary folder (conftest.py)."""
from __future__ import annotations

import json

import pytest

from app import config, course_memory, session_log, session_manager, storage, student_model
from app.student_model import CONFUSED, NOT_COVERED, UNDERSTOOD

from tests.test_student_model import (
    ANSWER, BACK_ON_TOPIC, CONCEPTS, OPEN_DOUBT_Q, PARTLY, QUESTION, SLOW_START, SLOW_START_TEACHING, _model, _student,
)
from tests.test_tick_guardrails import _cleanup, _make_runtime

EXTRACT = {"concepts": [{"name": n, "summary": s, "parts": [1]} for n, s in CONCEPTS]}
ANSWERED = {"status": "answered", "missing": "", "follow_up": "", "reason": "The Professor explained the threshold."}


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(config, "CONTROLLER_MODE", "agent")
    monkeypatch.setattr(config, "FOLLOW_UPS_ENABLED", False)


def _class(session_id, course_id="course-7", unit_id="unit-tcp"):
    """A class starting on the TCP notes: Alina's concepts are loaded (and
    her memory, if she has one)."""
    runtime = _make_runtime(session_id)
    runtime.session.update(
        started_at=0, course_id=course_id, unit_id=unit_id, unit_name="TCP", ai_label="AI", total_chunks=1,
    )
    session_manager._load_student_model(runtime, unit_id)
    return runtime


def _ask_and_get_a_partial_answer(runtime, session_id):
    runtime.session["transcript"].append({"text": SLOW_START_TEACHING, "timestamp": 60})
    session_manager._publish_question(runtime, 100, QUESTION, [], None, "agent:ask_question", "teacher", source="live")
    runtime.session["transcript"].append({"text": ANSWER, "timestamp": 105})
    runtime.pacing.note_speech(118)
    session_manager.tick(session_id, now=123)


def _events(runtime, kind):
    return [e for e in runtime.session["log"] if e["type"] == kind]


def _slow_start(student):
    return next(c for c in student.concepts if c.name == SLOW_START)


# --- Two classes in a row ---


def test_an_open_doubt_is_remembered_and_asked_about_in_the_next_class(agent, monkeypatch):
    model = _model(monkeypatch, extract=EXTRACT, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."},
                   open_doubt={"question": OPEN_DOUBT_Q})
    first = _class("memory-1")
    try:
        _ask_and_get_a_partial_answer(first, "memory-1")
        report = session_manager.end_session("memory-1", now=300)
        assert report["understanding"]["saved_for_next_class"] == {"understood": 0, "open_doubts": 1}
        assert report["understanding"]["remembered"] is None  # her first class on these notes
    finally:
        _cleanup("memory-1")

    second = _class("memory-2")
    try:
        concept = _slow_start(second.student)
        assert concept.state == CONFUSED and concept.doubt == PARTLY["missing"] and concept.earlier_class
        loaded = _events(second, "memory_loaded")[0]
        assert (loaded["understood"], loaded["open_doubts"]) == (0, 1)

        # The teacher is on slow start again and invites questions: her doubt
        # from last class comes first, and she says it is from last class.
        second.session["transcript"].append({"text": BACK_ON_TOPIC, "timestamp": 50})
        second.pacing.note_speech(56)
        result = session_manager.tick("memory-2", now=60)
        assert result["triggered"] is True and result["question"] == OPEN_DOUBT_Q and result["source"] == "open_doubt"
        prompt = model.calls["open_doubt"][-1]["messages"][1]["content"]
        assert "Your earlier question (in an earlier class)" in prompt and PARTLY["missing"] in prompt
        assert _events(second, "question_generated")[-1]["earlier_class"] is True

        # This time it is answered: understood, and remembered as understood.
        model.replies["check"] = ANSWERED
        second.session["transcript"].append({"text": (
            "The threshold starts very high, and after a loss TCP sets it to half of the congestion window, "
            "so the next slow start stops earlier."), "timestamp": 65})
        second.pacing.note_speech(75)
        session_manager.tick("memory-2", now=80)
        assert concept.state == UNDERSTOOD
        report = session_manager.end_session("memory-2", now=400)
        assert report["understanding"]["remembered"] == {"understood": 0, "open_doubts": 1}
        assert report["understanding"]["saved_for_next_class"] == {"understood": 1, "open_doubts": 0}
        markdown = session_log.render_report_markdown(report)
        assert "_(doubt from an earlier class)_" in markdown
        assert "- Started from earlier classes: 0 understood, 1 open doubts" in markdown
        assert "- Kept for the next class: 1 understood, 0 open doubts" in markdown
    finally:
        _cleanup("memory-2")

    third = _class("memory-3")
    try:
        assert _slow_start(third.student).state == UNDERSTOOD and not _slow_start(third.student).doubt
    finally:
        _cleanup("memory-3")
    assert len(model.calls["extract"]) == 1  # the concept list is cached across all three


def test_the_memory_holds_only_alinas_own_state(agent, monkeypatch):
    _model(monkeypatch, extract=EXTRACT, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."})
    runtime = _class("memory-4")
    try:
        _ask_and_get_a_partial_answer(runtime, "memory-4")
        session_manager.note_participant_activity("memory-4", timestamp=130)  # someone in the class spoke
        session_manager.end_session("memory-4", now=300)
    finally:
        _cleanup("memory-4")
    data = storage.load_memory("course-7")
    assert list(data) == ["units"] and list(data["units"]) == ["unit-tcp"]
    entry = data["units"]["unit-tcp"]
    assert set(entry) == {"updated_at", "concepts"}
    for item in entry["concepts"]:
        assert set(item) <= {"name", "summary", "state", "doubt", "doubt_question", "classes_open"}
    text = json.dumps(data)
    assert "probes quickly" not in text and "Let us come back" not in text  # no transcript
    assert "participant" not in text and "student" not in text.lower()
    assert [c["name"] for c in entry["concepts"]] == [SLOW_START]  # not-covered concepts aren't kept


def test_each_course_and_each_set_of_notes_has_its_own_memory(agent, monkeypatch):
    _model(monkeypatch, extract=EXTRACT, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."})
    runtime = _class("memory-5")
    try:
        _ask_and_get_a_partial_answer(runtime, "memory-5")
        session_manager.end_session("memory-5", now=300)
    finally:
        _cleanup("memory-5")
    for session_id, course, unit in (("memory-6", "another-course", "unit-tcp"), ("memory-7", "course-7", "unit-other")):
        other = _class(session_id, course_id=course, unit_id=unit)
        try:
            assert _events(other, "memory_loaded") == [] and _slow_start(other.student).state == NOT_COVERED
        finally:
            _cleanup(session_id)


def test_classes_outside_a_course_share_a_local_memory_kept_apart_by_their_notes():
    assert course_memory.course_key({"course_id": "42"}) == "42"
    assert course_memory.course_key({"course_id": None}) == "local"
    assert course_memory.course_key({}) == "local"


# --- What is kept, and for how long ---


def test_a_doubt_is_carried_to_at_most_memory_doubt_classes_later_classes():
    student = _student()
    concept = _slow_start(student)
    concept.state, concept.doubt, concept.doubt_question = CONFUSED, "how the threshold is chosen", QUESTION
    first = course_memory.summarize(student)["concepts"][0]
    assert first["classes_open"] == 1 and first["doubt"] == "how the threshold is chosen"

    concept.earlier_class, concept.classes_open = True, 1  # still open in the next class
    assert course_memory.summarize(student)["concepts"][0]["classes_open"] == 2

    concept.classes_open = config.MEMORY_DOUBT_CLASSES  # and the one after: let go
    item = course_memory.summarize(student)["concepts"][0]
    assert item["state"] == CONFUSED and "doubt" not in item


def test_at_most_memory_max_doubts_are_kept(monkeypatch):
    monkeypatch.setattr(config, "MEMORY_MAX_DOUBTS", 1)
    student = _student()
    for concept in student.concepts[:3]:
        concept.state, concept.doubt = CONFUSED, f"what {concept.name} means"
    kept = [c for c in course_memory.summarize(student)["concepts"] if c.get("doubt")]
    assert len(kept) == 1


def test_only_the_most_recent_notes_are_remembered_per_course(monkeypatch):
    monkeypatch.setattr(config, "MEMORY_MAX_UNITS", 2)
    clock = iter(range(1, 100))
    monkeypatch.setattr(course_memory.time, "time", lambda: float(next(clock)))
    student = _student()
    _slow_start(student).state = UNDERSTOOD
    for unit in ("u1", "u2", "u3"):
        course_memory.save("c", unit, student)
    assert sorted(storage.load_memory("c")["units"]) == ["u2", "u3"]


def test_a_broken_memory_file_means_starting_afresh(agent, monkeypatch):
    _model(monkeypatch, extract=EXTRACT)
    config.MEMORY_DIR.mkdir(parents=True)
    storage.memory_path("course-7").write_text("{broken", encoding="utf-8")
    runtime = _class("memory-8")
    try:
        assert runtime.student is not None and _events(runtime, "memory_loaded") == []
        session_manager.end_session("memory-8", now=300)  # and saving replaces it
    finally:
        _cleanup("memory-8")
    assert "unit-tcp" in storage.load_memory("course-7")["units"]


def test_a_failure_to_load_or_save_never_stops_the_class(agent, monkeypatch):
    _model(monkeypatch, extract=EXTRACT)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "load_memory", boom)
    monkeypatch.setattr(storage, "save_memory", boom)
    runtime = _class("memory-9")
    try:
        assert runtime.student is not None  # concepts loaded all the same
        report = session_manager.end_session("memory-9", now=300)
        assert report["understanding"]["saved_for_next_class"] is None
    finally:
        _cleanup("memory-9")


def test_with_memory_off_nothing_is_saved_or_loaded(agent, monkeypatch):
    monkeypatch.setattr(config, "MEMORY_ENABLED", False)
    _model(monkeypatch, extract=EXTRACT, check=PARTLY, decision={"action": "stay_silent", "reason": "Wait."})
    course_memory.save("course-7", "unit-tcp", _student_with_a_doubt())
    runtime = _class("memory-10")
    try:
        assert _slow_start(runtime.student).state == NOT_COVERED
        _ask_and_get_a_partial_answer(runtime, "memory-10")
        session_manager.end_session("memory-10", now=300)
    finally:
        _cleanup("memory-10")
    assert storage.load_memory("course-7")["units"]["unit-tcp"]["concepts"][0]["doubt"] == "saved before"


def test_without_the_concept_list_nothing_is_saved(monkeypatch):
    runtime = _make_runtime("memory-11")  # rules mode: no concepts
    try:
        runtime.session.update(started_at=0, course_id="course-7", unit_id="unit-tcp", unit_name="TCP",
                               ai_label="AI", total_chunks=1)
        session_manager.end_session("memory-11", now=60)
    finally:
        _cleanup("memory-11")
    assert storage.load_memory("course-7") == {}


def _student_with_a_doubt():
    student = _student()
    concept = _slow_start(student)
    concept.state, concept.doubt, concept.doubt_question = CONFUSED, "saved before", QUESTION
    return student


# --- Matching remembered concepts to this class's ---


def test_remembered_concepts_are_matched_by_name_whatever_the_case():
    student = _student()
    counts = course_memory.apply(student, {"concepts": [
        {"name": "tcp flow control", "state": "understood"},
        {"name": SLOW_START.upper(), "state": "confused", "doubt": "how the threshold is chosen",
         "doubt_question": QUESTION, "classes_open": 1},
    ]})
    assert counts == {"understood": 1, "open_doubts": 1}
    concept = _slow_start(student)
    assert concept.earlier_class and concept.classes_open == 1 and concept.doubt_question == QUESTION
    # Old enough at once: asked when the teacher is on the topic.
    assert student.open_doubt(BACK_ON_TOPIC, invited=False, now=10) is concept


def test_after_the_notes_change_concepts_are_matched_by_meaning_or_forgotten():
    student = _student()
    course_memory.apply(student, {"concepts": [
        {"name": "Flow control in TCP", "summary": "The receiver advertises a receive window so a fast sender "
         "cannot overwhelm it.", "state": "understood"},
        {"name": "TCP three-way handshake", "summary": "A connection is opened with SYN, SYN-ACK and ACK before "
         "data flows.", "state": "understood"},
        {"name": "Binary search trees", "summary": "Smaller keys go left and larger keys go right.", "state": "understood"},
    ]})
    understood = sorted(c.name for c in student.concepts if c.state == UNDERSTOOD)
    # TCP Congestion Control is close in name to flow control, but not matched.
    assert understood == ["TCP Flow Control", "Three Way Handshake"]


def test_a_name_alone_is_not_enough_to_match_a_renamed_concept():
    student = _student()
    course_memory.apply(student, {"concepts": [{"name": "Flow control in TCP", "state": "understood"},
                                               {"name": "Control in TCP", "state": "understood"}]})
    assert all(c.state == NOT_COVERED for c in student.concepts if c.name == "TCP Congestion Control")


@pytest.mark.parametrize("entry", [{"concepts": [{"state": "understood"}]}, {"concepts": [{"name": SLOW_START, "state": "weird"}]},
                                   {"concepts": [{"name": SLOW_START, "state": "confused"}]}])
def test_odd_entries_change_nothing_or_only_the_state(entry):
    student = _student()
    counts = course_memory.apply(student, entry)
    assert counts["open_doubts"] == 0
    assert not _slow_start(student).doubt
