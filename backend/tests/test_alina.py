"""Alina end to end, through the HTTP API: the subject page starts the
meeting, notes come from (fake) Moodle, Alina joins labelled as AI, hears
the teacher, is held back by students, asks in chat, and leaves.

The meeting bot is the simulated provider and the LLM calls are stubbed;
retrieval, the AI controller's code checks and the off-topic check are real.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import alina, auth, config, controller, course_sync, meeting_bot, session_manager, storage
from app.controller import Decision
from app.main import app
from app.moodle import MoodleClient

from tests.fake_moodle import COURSE_ID, FakeMoodle

MEET = "https://meet.google.com/abc-defg-hij"
TEACHER_SPEECH = (
    "So search in a binary search tree starts at the root and goes left when the target is smaller "
    "and right when it is larger. Okay, any doubts so far?"
)
ON_TOPIC = "Wait, why does search in a binary search tree only need to look down one side at each node?"

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    fake = FakeMoodle()
    monkeypatch.setattr(MoodleClient, "from_config", classmethod(lambda cls, http=None: fake.client()))
    monkeypatch.setattr(config, "MEETING_BOT_PROVIDER", "simulated")
    monkeypatch.setattr(config, "AGENT_RUNNER_ENABLED", False)
    monkeypatch.setattr(config, "CONTROLLER_MODE", "agent")
    monkeypatch.setattr(config, "BOT_WEBHOOK_TOKEN", "hook-secret")
    monkeypatch.setattr(config, "ALINA_NAME", "Alina (AI student)")
    # Let the controller be consulted straight away in tests.
    monkeypatch.setattr(config, "MIN_SECONDS_BETWEEN_QUESTIONS", 0)
    monkeypatch.setattr(config, "CONTROLLER_MIN_SILENCE_SECONDS", 0)
    monkeypatch.setattr(config, "CONTROLLER_RECONSULT_SECONDS", 0)
    monkeypatch.setattr(meeting_bot, "_provider", meeting_bot.SimulatedBotProvider())
    monkeypatch.setattr(controller, "decide", lambda obs: Decision(controller.ASK_QUESTION, "Teacher asked for doubts.", "agent"))
    monkeypatch.setattr(session_manager.question_gen, "generate_question", lambda *a, **k: ON_TOPIC)
    yield fake
    for meeting_id in list(alina.ACTIVE):
        alina.stop_meeting(meeting_id)
    # Meeting and session files are removed by each test's _cleanup().
    for path in [storage.unit_path(course_sync.course_unit_id(COURSE_ID)), storage.course_settings_path(COURSE_ID)]:
        if path.exists():
            path.unlink()


def _start(meet=MEET, **extra):
    client.put(f"/lms/courses/{COURSE_ID}/settings", json={"meet_url": meet})
    resp = client.post(f"/lms/courses/{COURSE_ID}/meetings", json=extra)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _cleanup(meeting):
    for path in [storage.meeting_path(meeting["id"]), storage.session_path(meeting["session_id"])]:
        if path.exists():
            path.unlink()


def test_start_meeting_loads_moodle_notes_and_joins_labelled_as_ai(setup):
    meeting = _start()
    try:
        assert meeting["status"] == "in_call"
        assert meeting["alina_name"] == "Alina (AI student)"
        assert meeting["notes"]["unit_id"] == "moodle-42" and meeting["notes"]["chunks"] >= 5
        assert "core_course_get_contents" in setup.calls
        intro = meeting["simulated_chat"][0]
        assert "AI" in intro and "not a real student" in intro

        page = client.get(f"/lms/courses/{COURSE_ID}").json()
        assert page["active_meeting"]["id"] == meeting["id"]
        assert page["notes"]["chunks"] == meeting["notes"]["chunks"]
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_alina_hears_the_teacher_and_asks_in_the_meeting_chat():
    meeting = _start()
    try:
        assert client.post(f"/lms/meetings/{meeting['id']}/simulate",
                           json={"speaker": "teacher", "text": TEACHER_SPEECH}).json()["role"] == "teacher"
        result = alina.step(meeting["id"])
        assert result["triggered"] is True and result["question"] == ON_TOPIC

        status = client.get(f"/lms/meetings/{meeting['id']}").json()
        assert status["simulated_chat"][-1] == ON_TOPIC
        asked = status["questions"][0]
        # "any doubts so far?" is an invitation: answered without consulting the AI.
        assert asked["delivered"] is True and asked["why"] == "The teacher invited questions, so Alina asks one right away."
        assert status["last_decision"]["action"] == "ask_question"
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_students_hold_alina_back_and_their_words_are_never_stored():
    meeting = _start()
    try:
        client.post(f"/lms/meetings/{meeting['id']}/simulate", json={"speaker": "teacher", "text": TEACHER_SPEECH})
        student_words = "I think the tree is like a linked list sometimes"
        role = client.post(f"/lms/meetings/{meeting['id']}/simulate",
                           json={"speaker": "student", "text": student_words}).json()["role"]
        assert role == "student"

        result = alina.step(meeting["id"])
        assert result["triggered"] is False and result["reason"] == "student_speaking"

        session_file = storage.session_path(meeting["session_id"]).read_text(encoding="utf-8")
        assert "linked list sometimes" not in session_file
        assert "binary search tree starts at the root" in session_file  # the teacher's words are kept
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_off_topic_question_never_reaches_the_chat(monkeypatch):
    monkeypatch.setattr(session_manager.question_gen, "generate_question",
                        lambda *a, **k: "What were the main causes of the French Revolution?")
    meeting = _start()
    try:
        client.post(f"/lms/meetings/{meeting['id']}/simulate", json={"speaker": "teacher", "text": TEACHER_SPEECH})
        result = alina.step(meeting["id"])
        assert result["reason"] == "not_grounded"
        assert client.get(f"/lms/meetings/{meeting['id']}").json()["simulated_chat"] == [config.ALINA_INTRO_MESSAGE]
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_a_name_without_ai_is_refused(monkeypatch):
    monkeypatch.setattr(config, "ALINA_NAME", "Alina")
    client.put(f"/lms/courses/{COURSE_ID}/settings", json={"meet_url": MEET})
    resp = client.post(f"/lms/courses/{COURSE_ID}/meetings", json={})
    assert resp.status_code == 400 and "must say she is an AI" in resp.json()["detail"]


@pytest.mark.parametrize("url", ["http://meet.google.com/abc", "https://evil.example/meet", "not a link"])
def test_only_google_meet_links_are_accepted(url):
    assert client.put(f"/lms/courses/{COURSE_ID}/settings", json={"meet_url": url}).status_code == 400
    assert client.post(f"/lms/courses/{COURSE_ID}/meetings", json={"meet_url": url}).status_code == 400


def test_start_needs_a_meeting_link():
    resp = client.post(f"/lms/courses/{COURSE_ID}/meetings", json={})
    assert resp.status_code == 400


def test_clicking_start_twice_keeps_one_alina():
    first = _start()
    try:
        second = client.post(f"/lms/courses/{COURSE_ID}/meetings", json={}).json()
        assert second["id"] == first["id"]
        assert len(meeting_bot._provider.bots) == 1
    finally:
        alina.stop_meeting(first["id"])
        _cleanup(first)


def test_moodle_down_falls_back_to_last_synced_notes(setup):
    first = _start()
    alina.stop_meeting(first["id"])
    _cleanup(first)
    setup.down = True
    second = _start()
    try:
        assert second["notes"]["unit_id"] == "moodle-42"
        assert "last synced notes" in second["notes"]["warning"]
    finally:
        alina.stop_meeting(second["id"])
        _cleanup(second)


def test_moodle_down_with_no_notes_yet_is_a_clear_error(setup):
    setup.down = True
    client.put(f"/lms/courses/{COURSE_ID}/settings", json={"meet_url": MEET})
    resp = client.post(f"/lms/courses/{COURSE_ID}/meetings", json={})
    assert resp.status_code == 400 and "Moodle" in resp.json()["detail"]


def test_bot_webhook_drives_the_meeting_status():
    meeting = _start()
    bot = meeting["bot_id"]
    try:
        assert client.post("/bot/webhook?token=wrong", json={}).status_code == 401
        assert client.post("/bot/webhook", json={}).status_code == 401

        def status(event, code, sub_code=None):
            return client.post(
                "/bot/webhook?token=hook-secret",
                json={"event": event, "data": {"data": {"code": code, "sub_code": sub_code}, "bot": {"id": bot}}},
            )

        status("bot.in_waiting_room", "in_waiting_room")
        assert alina.get_meeting(meeting["id"])["status"] == "waiting_room"
        assert alina.step(meeting["id"]) is None  # not admitted yet: Alina does nothing
        status("bot.in_call_recording", "in_call_recording")
        assert alina.get_meeting(meeting["id"])["status"] == "in_call"

        status("bot.call_ended", "call_ended")
        ended = client.get(f"/lms/meetings/{meeting['id']}").json()
        assert ended["status"] == "ended" and ended["report"]["session_id"] == meeting["session_id"]
        assert meeting["id"] not in alina.ACTIVE
    finally:
        _cleanup(meeting)


def test_fatal_bot_error_is_recorded():
    meeting = _start()
    try:
        client.post(
            "/bot/webhook?token=hook-secret",
            json={"event": "bot.fatal", "data": {"data": {"code": "fatal", "sub_code": "google_meet_bot_blocked"},
                                                 "bot": {"id": meeting["bot_id"]}}},
        )
        failed = alina.get_meeting(meeting["id"])
        assert failed["status"] == "failed" and "google_meet_bot_blocked" in failed["error"]
    finally:
        _cleanup(meeting)


def test_stop_meeting_makes_alina_leave():
    meeting = _start()
    try:
        stopped = client.post(f"/lms/meetings/{meeting['id']}/stop").json()
        assert stopped["status"] == "ended"
        assert meeting_bot._provider.bots[meeting["bot_id"]]["left"] is True
    finally:
        _cleanup(meeting)


def test_teachers_only_reach_their_own_course_and_meetings(monkeypatch):
    meeting = _start()
    try:
        monkeypatch.setattr(config, "AUTH_REQUIRED", True)
        monkeypatch.setattr(config, "APP_SECRET", "test-secret-" + "z" * 32)

        def headers(course, sub="t1", staff=True):
            user = auth.User(sub=sub, name="T", is_staff=staff, course_id=course, course_title="DS")
            return {"Authorization": f"Bearer {auth.issue_app_token(user)}"}

        assert client.get(f"/lms/courses/{COURSE_ID}").status_code == 401
        assert client.get(f"/lms/courses/{COURSE_ID}", headers=headers("other-course")).status_code == 404
        assert client.get(f"/lms/courses/{COURSE_ID}", headers=headers(COURSE_ID, staff=False)).status_code == 403
        assert client.get(f"/lms/courses/{COURSE_ID}", headers=headers(COURSE_ID)).status_code == 200
        # The meeting was started with auth off (no owner), so a signed-in teacher can't see it.
        assert client.get(f"/lms/meetings/{meeting['id']}", headers=headers(COURSE_ID)).status_code == 404
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


# --- Running without Moodle, on a saved unit ---


@pytest.fixture
def saved_unit():
    resp = client.post("/units", json={"name": "BST", "text": TEACHER_SPEECH + " " + ON_TOPIC})
    unit_id = resp.json()["id"]
    yield unit_id
    storage.unit_path(unit_id).unlink()


def test_alina_can_start_on_a_saved_unit_without_moodle(setup, saved_unit):
    meeting = _start(unit_id=saved_unit)
    try:
        assert meeting["status"] == "in_call" and meeting["notes"]["unit_id"] == saved_unit
        assert setup.calls == []  # Moodle was never contacted
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_unknown_unit_is_refused():
    client.put(f"/lms/courses/{COURSE_ID}/settings", json={"meet_url": MEET})
    assert client.post(f"/lms/courses/{COURSE_ID}/meetings", json={"unit_id": "nope"}).status_code == 404
    assert client.post(f"/lms/courses/{COURSE_ID}/meetings", json={"unit_id": "../x"}).status_code == 422


def test_another_courses_unit_is_refused(monkeypatch, saved_unit):
    unit = storage.load_unit(saved_unit)
    storage.save_unit({**unit, "course_id": "someone-elses"})
    monkeypatch.setattr(config, "AUTH_REQUIRED", True)
    monkeypatch.setattr(config, "APP_SECRET", "test-secret-" + "z" * 32)
    user = auth.User(sub="t1", name="T", is_staff=True, course_id=COURSE_ID, course_title="DS")
    resp = client.post(
        f"/lms/courses/{COURSE_ID}/meetings",
        json={"unit_id": saved_unit, "meet_url": MEET},
        headers={"Authorization": f"Bearer {auth.issue_app_token(user)}"},
    )
    assert resp.status_code == 404


def test_ask_now_posts_a_question_in_the_chat(monkeypatch, saved_unit):
    # Whatever the controller would have said: the teacher asked for it.
    monkeypatch.setattr(controller, "decide", lambda obs: Decision(controller.STAY_SILENT, "No.", "agent"))
    meeting = _start(unit_id=saved_unit)
    try:
        client.post(f"/lms/meetings/{meeting['id']}/simulate", json={"speaker": "teacher", "text": TEACHER_SPEECH})
        status = client.post(f"/lms/meetings/{meeting['id']}/ask").json()
        assert status["simulated_chat"][-1] == ON_TOPIC
        assert status["questions"][0]["reason"] in ("manual", "silence", "interval")
        assert status["notice"] is None
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_ask_now_explains_itself_when_there_is_no_question(monkeypatch, saved_unit):
    monkeypatch.setattr(session_manager.question_gen, "generate_question", lambda *a, **k: "")
    meeting = _start(unit_id=saved_unit)
    try:
        client.post(f"/lms/meetings/{meeting['id']}/simulate", json={"speaker": "teacher", "text": TEACHER_SPEECH})
        status = client.post(f"/lms/meetings/{meeting['id']}/ask").json()
        assert status["questions"] == [] and "No question good enough" in status["notice"]
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_meeting_status_shows_the_pause_switch(saved_unit):
    meeting = _start(unit_id=saved_unit)
    try:
        assert meeting["paused"] is False
        client.post(f"/sessions/{meeting['session_id']}/pause", json={"paused": True})
        assert client.get(f"/lms/meetings/{meeting['id']}").json()["paused"] is True
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_ask_now_after_the_meeting_ended_is_refused(saved_unit):
    meeting = _start(unit_id=saved_unit)
    try:
        client.post(f"/lms/meetings/{meeting['id']}/stop")
        assert client.post(f"/lms/meetings/{meeting['id']}/ask").status_code == 400
    finally:
        _cleanup(meeting)


# --- A server restart during a class ---


@pytest.fixture
def data_dirs(monkeypatch, tmp_path):
    """Meetings and sessions in a temporary folder: recover_meetings reads
    every saved meeting."""
    for name in ("MEETINGS_DIR", "SESSIONS_DIR"):
        folder = tmp_path / name.lower()
        folder.mkdir()
        monkeypatch.setattr(config, name, folder)


def _restart():
    """What a restart (e.g. uvicorn --reload) does: everything in memory is gone."""
    alina.ACTIVE.clear()
    alina.BOT_INDEX.clear()
    session_manager.ACTIVE_SESSIONS.clear()
    alina.recover_meetings()


def test_a_meeting_cut_off_by_a_restart_is_closed_with_its_report(data_dirs):
    meeting = _start()
    _restart()
    record = client.get(f"/lms/meetings/{meeting['id']}").json()
    assert record["status"] == "failed" and "restarted" in record["error"]
    assert record["ended_at"] is not None and record["report"]["session_id"] == meeting["session_id"]
    assert meeting_bot._provider.bots[meeting["bot_id"]]["left"] is True  # asked to leave
    assert alina.live_meetings() == []
    _restart()  # a second restart leaves the closed meeting as it is
    assert client.get(f"/lms/meetings/{meeting['id']}").json()["ended_at"] == record["ended_at"]


def test_meetings_that_already_ended_are_left_alone(data_dirs):
    meeting = _start()
    stopped = client.post(f"/lms/meetings/{meeting['id']}/stop").json()
    _restart()
    record = client.get(f"/lms/meetings/{meeting['id']}").json()
    assert record["status"] == "ended" and record["error"] is None and record["ended_at"] == stopped["ended_at"]


def test_a_bot_that_cannot_be_reached_after_a_restart_does_not_stop_the_cleanup(data_dirs, monkeypatch):
    first = _start()
    storage.save_meeting({**first, "id": "other", "bot_id": "gone", "session_id": "no-such-session"})
    monkeypatch.setattr(meeting_bot._provider, "leave", lambda bot_id: (_ for _ in ()).throw(RuntimeError("down")))
    _restart()
    for meeting_id in (first["id"], "other"):
        assert storage.load_meeting(meeting_id)["status"] == "failed"


# --- Common-mistake checks: the teacher's switch ---


def test_common_mistake_checks_are_off_until_the_teacher_switches_them_on():
    page = client.get(f"/lms/courses/{COURSE_ID}").json()
    assert page["misconception_questions_default"] is False
    assert "misconception_questions" not in page["settings"]
    meeting = _start()
    try:
        assert session_manager.ACTIVE_SESSIONS[meeting["session_id"]].session["misconception_questions"] is False
    finally:
        client.post(f"/lms/meetings/{meeting['id']}/stop")
        _cleanup(meeting)


def test_the_teachers_switch_is_saved_for_the_course_and_reaches_a_running_class():
    saved = client.put(f"/lms/courses/{COURSE_ID}/settings", json={"misconception_questions": True}).json()
    assert saved["misconception_questions"] is True
    meeting = _start()
    try:
        session = session_manager.ACTIVE_SESSIONS[meeting["session_id"]].session
        assert session["misconception_questions"] is True
        # Switched off mid-class: takes effect at once.
        client.put(f"/lms/courses/{COURSE_ID}/settings", json={"misconception_questions": False})
        assert session["misconception_questions"] is False
        assert [e["misconception_questions"] for e in session["log"] if e["type"] == "setting_changed"] == [False]
        # Other settings saved later leave it as it is.
        client.put(f"/lms/courses/{COURSE_ID}/settings", json={"class_minutes": 45})
        assert client.get(f"/lms/courses/{COURSE_ID}").json()["settings"]["misconception_questions"] is False
    finally:
        client.post(f"/lms/meetings/{meeting['id']}/stop")
        _cleanup(meeting)
