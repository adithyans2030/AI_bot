"""Alina through a self-hosted Attendee: the requests we send, the events we
accept, and that a class's data is always deleted afterwards."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from app import alina, attendee_bot, bot_cleanup, config, controller, meeting_bot, session_manager, storage
from app.attendee_bot import AttendeeBotProvider
from app.controller import Decision
from app.main import app
from app.meeting_bot import BotProviderError

from tests.fake_attendee import SECRET, FakeAttendee, chat, event, said, sign, speech, state

MEET = "https://meet.google.com/abc-defg-hij"
NOTES = (
    "Search in a binary search tree starts at the root and goes left when the target is smaller and right "
    "when it is larger, so only one side is looked at."
)
QUESTION = "Wait, why does search in a binary search tree only need to look down one side at each node?"
ALINA = "Alina (AI student)"

client = TestClient(app)


@pytest.fixture
def server(monkeypatch, tmp_path):
    for name in ("UNITS_DIR", "SESSIONS_DIR", "LTI_DIR", "COURSES_DIR", "MEETINGS_DIR"):
        folder = tmp_path / name.lower()
        folder.mkdir()
        monkeypatch.setattr(config, name, folder)
    fake = FakeAttendee()
    settings = {
        "MEETING_BOT_PROVIDER": "attendee", "AGENT_RUNNER_ENABLED": False, "CONTROLLER_MODE": "agent",
        "BOT_WEBHOOK_TOKEN": "hook-secret", "ALINA_NAME": ALINA, "ALINA_INTRO_IS_CUSTOM": False,
        "TOOL_BASE_URL": "https://tool.example.edu", "BOT_WEBHOOK_BASE_URL": "https://tool.example.edu",
        "AUTH_REQUIRED": False,
        "MIN_SECONDS_BETWEEN_QUESTIONS": 0, "CONTROLLER_MIN_SILENCE_SECONDS": 0, "CONTROLLER_RECONSULT_SECONDS": 0,
    }
    for key, value in settings.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(meeting_bot, "_provider", fake.provider())
    monkeypatch.setattr(meeting_bot, "_build", lambda name: fake.provider())
    monkeypatch.setattr(controller, "decide", lambda obs: Decision(controller.ASK_QUESTION, "Doubts?", "agent"))
    monkeypatch.setattr(session_manager.question_gen, "generate_question", lambda *a, **k: QUESTION)
    monkeypatch.setattr(bot_cleanup, "_due", {})
    yield fake
    alina.ACTIVE.clear()
    alina.BOT_INDEX.clear()


def start(teacher_names=None):
    unit = client.post("/units", json={"name": "BST", "text": NOTES}).json()["id"]
    if teacher_names:
        client.put("/lms/courses/42/settings", json={"teacher_names": teacher_names})
    resp = client.post("/lms/courses/42/meetings", json={"meet_url": MEET, "unit_id": unit})
    assert resp.status_code == 200, resp.text
    return resp.json()


def post(payload, signature=None, token="hook-secret"):
    headers = {"X-Webhook-Signature": signature if signature is not None else sign(payload)}
    return client.post(f"/bot/webhook?token={token}", json=payload, headers=headers)


def start_in_call(server, **kwargs):
    meeting = start(**kwargs)
    set_state(server, meeting["bot_id"], "joined_recording")
    return meeting


def set_state(server, bot_id, name, **kwargs):
    server.bots[bot_id]["state"] = name
    assert post(state(bot_id, name, **kwargs)).status_code == 200


def transcript(meeting):
    return [t["text"] for t in storage.load_session(meeting["session_id"])["transcript"]]


# --- What we ask Attendee to do ---


def test_join_request(server):
    meeting = start()
    body = server.bots[meeting["bot_id"]]["request"]
    assert body["meeting_url"] == MEET and body["bot_name"] == ALINA
    assert body["webhooks"][0]["url"] == "https://tool.example.edu/bot/webhook?token=hook-secret"
    assert body["recording_settings"]["format"] == "none"  # never a video of the class
    assert body["recording_settings"]["record_participant_speech_start_stop_events"] is True
    assert body["transcription_settings"] == {"meeting_closed_captions": {"google_meet_language": "en-IN"}}
    assert body["google_meet_settings"] == {"use_login": False, "ui_interaction_mode": "robotic"}
    assert meeting["status"] == "joining"


def test_attendance_is_never_requested(server):
    meeting = start()
    triggers = server.bots[meeting["bot_id"]]["request"]["webhooks"][0]["triggers"]
    assert "participant_events.join_leave" not in triggers


def test_intro_says_ai_and_is_accurate_for_attendee(server):
    meeting = start()
    intro = server.bots[meeting["bot_id"]]["request"]["bot_chat_message"]["message"]
    assert "AI" in intro and "not a real student" in intro and "deleted after class" in intro
    assert len(intro) <= 500 and "keep what students say" not in intro


def test_a_custom_intro_is_used(server, monkeypatch):
    monkeypatch.setattr(config, "ALINA_INTRO_IS_CUSTOM", True)
    monkeypatch.setattr(config, "ALINA_INTRO_MESSAGE", "I'm an AI.")
    meeting = start()
    assert server.bots[meeting["bot_id"]]["request"]["bot_chat_message"]["message"] == "I'm an AI."


def test_signed_in_bot_settings():
    provider = AttendeeBotProvider("https://a.example", "k", SECRET, use_login=True, login_group="Alina")
    meet = provider.build_join_request(MEET, ALINA, "hi", "https://t/h")["google_meet_settings"]
    assert meet == {
        "use_login": True, "login_mode": "always", "login_group_name": "Alina", "ui_interaction_mode": "robotic",
    }


@pytest.mark.parametrize("sent, expected", [("Why? \U0001F914 Really", "Why? Really"), ("a\nb\tc", "a b c"), ("x" * 600, "x" * 500)])
def test_chat_is_made_acceptable(server, sent, expected):
    bot_id = start_in_call(server)["bot_id"]
    server.provider().send_chat(bot_id, sent)
    assert server.bots[bot_id]["chat"] == [expected]


def test_bot_is_adopted_when_the_create_reply_is_lost(server):
    server.lose_create_reply = True
    bot_id = server.provider().join(MEET, ALINA, "hi", "https://t/h")
    assert list(server.bots) == [bot_id]


@pytest.mark.parametrize("values, match", [
    (("", "k", SECRET), "ATTENDEE_BASE_URL"),
    (("https://a.example", "", SECRET), "ATTENDEE_API_KEY"),
    (("https://a.example", "k", ""), "ATTENDEE_WEBHOOK_SECRET"),
    (("attendee.example", "k", SECRET), "must look like"),
    (("https://a.example", "k", "not base64!"), "not valid"),
])
def test_settings_are_checked(values, match):
    with pytest.raises(BotProviderError, match=match):
        AttendeeBotProvider(*values)


def test_wrong_settings_give_a_clear_error_and_leave_no_session(server, monkeypatch):
    monkeypatch.setattr(meeting_bot, "_provider", None)

    def broken(name):
        raise BotProviderError("ATTENDEE_API_KEY must be set to use Attendee.")

    monkeypatch.setattr(meeting_bot, "_build", broken)
    unit = client.post("/units", json={"name": "BST", "text": NOTES}).json()["id"]
    before = set(session_manager.ACTIVE_SESSIONS)
    resp = client.post("/lms/courses/42/meetings", json={"meet_url": MEET, "unit_id": unit})
    assert resp.status_code == 400 and "ATTENDEE_API_KEY" in resp.json()["detail"]
    assert set(session_manager.ACTIVE_SESSIONS) == before


# --- Only Attendee's own events are accepted ---


def test_unsigned_forged_or_altered_events_are_refused(server):
    meeting = start_in_call(server)
    payload = said(meeting["bot_id"], "Dr. Rao", "real words", host=True)
    assert client.post("/bot/webhook?token=hook-secret", json=payload).status_code == 401
    assert post(payload, signature="AAAA").status_code == 401
    assert server.provider().verify_signature(payload, "\u00e9\ud800") is False
    good = sign(payload)
    payload["data"]["transcription"]["transcript"] = "changed words"
    assert post(payload, signature=good).status_code == 401
    assert post(payload, token="wrong").status_code == 401
    assert transcript(meeting) == []


def test_recall_shaped_events_do_nothing_here(server):
    meeting = start_in_call(server)
    payload = {"event": "bot.call_ended", "data": {"data": {"code": "call_ended"}, "bot": {"id": meeting["bot_id"]}}}
    assert post(payload).json() == {"handled": False}
    assert meeting["id"] in alina.ACTIVE


def test_signature_covers_non_english_text(server):
    payload = said("bot_x", "பிரியா", "café नमस्ते", host=True)
    assert server.provider().verify_signature(json.loads(json.dumps(payload)), sign(payload))


@pytest.mark.parametrize("data", [None, [], "x", {}, {"transcription": None}, {"transcription": "x", "speaker_uuid": 5}])
@pytest.mark.parametrize("trigger", [*attendee_bot.TRIGGERS, "something.new", None])
def test_odd_payloads_never_crash(server, trigger, data):
    meeting = start_in_call(server)
    assert post(event(meeting["bot_id"], trigger, data)).status_code == 200


# --- Listening ---


def test_teachers_words_are_kept_and_students_never(server):
    meeting = start_in_call(server)
    assert post(said(meeting["bot_id"], "Dr. Rao", "Any doubts so far?", host=True)).json()["role"] == "teacher"
    assert post(said(meeting["bot_id"], "Asha", "my secret words")).json()["role"] == "student"
    post(chat(meeting["bot_id"], "Asha", "my typed words"))
    assert transcript(meeting) == ["Any doubts so far?"]
    saved = storage.session_path(meeting["session_id"]).read_text() + storage.meeting_path(meeting["id"]).read_text()
    assert "secret words" not in saved and "typed words" not in saved and "Asha" not in saved


@pytest.mark.parametrize("host", [None, "true", 1])
def test_only_a_definite_host_flag_counts(server, host):
    meeting = start_in_call(server)
    payload = said(meeting["bot_id"], "Asha", "hello")
    payload["data"]["speaker_is_host"] = host
    assert post(payload).json()["role"] == "student"


def test_co_teacher_by_name(server):
    meeting = start_in_call(server, teacher_names=["Dr. Iyer"])
    assert post(said(meeting["bot_id"], "Dr. Iyer", "Let me add")).json()["role"] == "teacher"


def test_retried_delivery_is_ignored(server):
    meeting = start_in_call(server)
    payload = said(meeting["bot_id"], "Dr. Rao", "Once only", host=True, key="same-key")
    post(payload)
    assert post(payload).json()["duplicate"] is True
    assert transcript(meeting) == ["Once only"]


def test_corrected_caption_replaces_the_first(server):
    meeting = start_in_call(server)
    post(said(meeting["bot_id"], "Dr. Rao", "The trees route", host=True, at=5000))
    post(said(meeting["bot_id"], "Dr. Rao", "The tree's root", host=True, at=5000))
    post(said(meeting["bot_id"], "Dr. Rao", "is on top", host=True, at=9000))
    assert transcript(meeting) == ["The tree's root", "is on top"]


def test_failed_handling_can_be_retried(server, monkeypatch):
    meeting = start_in_call(server)
    payload = said(meeting["bot_id"], "Dr. Rao", "Important", host=True, key="k1")
    real = storage.save_session

    def full_disk(session):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "save_session", full_disk)
    with pytest.raises(OSError):
        post(payload)
    monkeypatch.setattr(storage, "save_session", real)
    assert post(payload).json().get("duplicate") is None
    assert transcript(meeting) == ["Important"]  # saved to disk, once


def test_captions_problem_is_shown(server):
    meeting = start_in_call(server)
    post(event(meeting["bot_id"], "bot_logs.update", {"entry_type": "could_not_enable_closed_captions", "message": "x"}))
    assert "can't hear" in client.get(f"/lms/meetings/{meeting['id']}").json()["error"]


# --- Not talking over anyone ---


def ready_to_ask(server, monkeypatch):
    meeting = start_in_call(server)
    post(said(meeting["bot_id"], "Dr. Rao", "Search goes left or right. Any doubts?", host=True))
    monkeypatch.setattr(config, "CONTROLLER_MIN_SILENCE_SECONDS", 6)
    gate = session_manager.ACTIVE_SESSIONS[meeting["session_id"]].pacing
    return meeting, gate


def age(gate, seconds):
    """Pretend the last speech of any kind was this long ago."""
    gate.last_speech_at = time.time() - seconds
    if gate.last_participant_at is not None:
        gate.last_participant_at = time.time() - seconds


def test_alina_waits_while_the_teacher_is_mid_sentence(server, monkeypatch):
    meeting, gate = ready_to_ask(server, monkeypatch)
    post(speech(meeting["bot_id"], "Dr. Rao", "speech_start", host=True, at=2000))
    age(gate, 60)  # no caption for a minute, but the teacher is still talking
    assert alina.step(meeting["id"])["triggered"] is False
    post(speech(meeting["bot_id"], "Dr. Rao", "speech_stop", host=True, at=3000))
    age(gate, 60)
    assert alina.step(meeting["id"])["triggered"] is True


def test_alina_waits_for_a_student_giving_a_long_answer(server, monkeypatch):
    meeting, gate = ready_to_ask(server, monkeypatch)
    post(speech(meeting["bot_id"], "Asha", "speech_start", at=2000))
    age(gate, 60)
    assert alina.step(meeting["id"])["reason"] == "student_speaking"
    post(speech(meeting["bot_id"], "Asha", "speech_stop", at=3000))
    assert alina.step(meeting["id"])["reason"] == "student_speaking"  # still the polite pause afterwards
    age(gate, 60)
    assert alina.step(meeting["id"])["triggered"] is True


def test_a_lost_stop_event_does_not_silence_alina_forever(server, monkeypatch):
    meeting, gate = ready_to_ask(server, monkeypatch)
    post(speech(meeting["bot_id"], "Asha", "speech_start", at=2000))
    runtime = alina.ACTIVE[meeting["id"]]
    runtime.speaking["dev-Asha"] = ("student", time.time() - config.SPEAKING_MAX_SECONDS - 1)
    age(gate, 200)
    assert alina.step(meeting["id"])["triggered"] is True


def test_a_late_start_event_does_not_undo_a_stop(server, monkeypatch):
    meeting, gate = ready_to_ask(server, monkeypatch)
    post(speech(meeting["bot_id"], "Asha", "speech_stop", at=3000))
    post(speech(meeting["bot_id"], "Asha", "speech_start", at=2000))
    assert alina.ACTIVE[meeting["id"]].speaking == {}


# --- Asking, and knowing whether it arrived ---


def ask(meeting):
    post(said(meeting["bot_id"], "Dr. Rao", "Search goes left or right. Any doubts?", host=True))
    assert alina.step(meeting["id"])["triggered"] is True
    return client.get(f"/lms/meetings/{meeting['id']}").json()["questions"][0]


def test_question_is_confirmed_when_seen_in_chat(server, monkeypatch):
    meeting = start_in_call(server)
    item = ask(meeting)
    assert item["delivered"] is True and item["confirmed"] is None
    assert server.bots[meeting["bot_id"]]["chat"] == [QUESTION]
    post(chat(meeting["bot_id"], ALINA, QUESTION))
    monkeypatch.setattr(session_manager, "tick", lambda *a, **k: {"triggered": False})
    alina.step(meeting["id"])
    status = client.get(f"/lms/meetings/{meeting['id']}").json()
    assert status["questions"][0]["confirmed"] is True and status["notice"] is None


def test_teacher_is_told_when_it_never_appears(server, monkeypatch):
    meeting = start_in_call(server)
    ask(meeting)
    alina.ACTIVE[meeting["id"]].record["questions"][0]["sent_at"] -= config.CHAT_CONFIRM_SECONDS + 1
    monkeypatch.setattr(session_manager, "tick", lambda *a, **k: {"triggered": False})
    alina.step(meeting["id"])
    status = client.get(f"/lms/meetings/{meeting['id']}").json()
    assert status["questions"][0]["confirmed"] is False and "Couldn't confirm" in status["notice"]


def test_a_student_pasting_the_question_does_not_confirm_it(server, monkeypatch):
    meeting = start_in_call(server)
    ask(meeting)
    post(chat(meeting["bot_id"], "Asha", QUESTION))
    monkeypatch.setattr(session_manager, "tick", lambda *a, **k: {"triggered": False})
    alina.step(meeting["id"])
    assert client.get(f"/lms/meetings/{meeting['id']}").json()["questions"][0]["confirmed"] is None


def test_refused_message_is_reported(server):
    meeting = start_in_call(server)
    server.bots[meeting["bot_id"]]["state"] = "leaving"
    item = ask(meeting)
    assert item["delivered"] is False and "HTTP 400" in item["error"] and "confirmed" not in item


# --- Status ---


def test_waiting_room_then_admitted(server):
    meeting = start()
    set_state(server, meeting["bot_id"], "waiting_room", at="2026-12-01T10:00:00+00:00")
    assert alina.step(meeting["id"]) is None
    set_state(server, meeting["bot_id"], "joined_recording", at="2026-12-01T10:00:05.5+00:00")
    assert alina.get_meeting(meeting["id"])["status"] == "in_call"
    post(state(meeting["bot_id"], "waiting_room", at="2026-12-01T10:00:00+00:00"))  # arrives late
    assert alina.get_meeting(meeting["id"])["status"] == "in_call"


@pytest.mark.parametrize("sub_type, expected", [
    ("request_to_join_denied", "declined"), ("waiting_room_timeout_exceeded", "Nobody let Alina"),
    ("login_required", "signed-in accounts"), ("blocked_by_captcha", "stayed out"), ("heartbeat_timeout", "heartbeat_timeout"),
])
def test_failures_are_explained(server, sub_type, expected):
    meeting = start()
    set_state(server, meeting["bot_id"], "fatal_error", sub_type=sub_type)
    record = alina.get_meeting(meeting["id"])
    assert record["status"] == "failed" and expected in record["error"]


@pytest.mark.parametrize("name", ["leaving", "data_deleted", "ready", "brand_new_state"])
def test_other_states_change_nothing(server, name):
    meeting = start_in_call(server)
    post(state(meeting["bot_id"], name))
    assert alina.get_meeting(meeting["id"])["status"] == "in_call"


# --- Deleting the class's data ---


def data_state(meeting):
    return storage.load_meeting(meeting["id"])["bot_data"]["state"]


def test_data_is_deleted_after_class(server):
    meeting = start_in_call(server)
    assert data_state(meeting) == "held"
    set_state(server, meeting["bot_id"], "ended")
    assert data_state(meeting) == "pending"
    bot_cleanup.run_due()
    assert data_state(meeting) == "deleted" and server.bots[meeting["bot_id"]]["state"] == "data_deleted"
    assert bot_cleanup._due == {}


def test_data_is_deleted_after_the_teacher_stops_alina(server):
    meeting = start_in_call(server)
    client.post(f"/lms/meetings/{meeting['id']}/stop")
    bot_cleanup.run_due(now=1000)
    assert data_state(meeting) == "pending"  # still leaving: too early to delete
    server.bots[meeting["bot_id"]]["state"] = "ended"
    bot_cleanup.run_due(now=1000 + bot_cleanup.FIRST_WAIT_SECONDS)
    assert data_state(meeting) == "deleted"


def test_data_is_deleted_when_joining_failed(server):
    meeting = start()
    set_state(server, meeting["bot_id"], "fatal_error", sub_type="request_to_join_denied")
    bot_cleanup.run_due()
    assert data_state(meeting) == "deleted"


def test_outage_is_retried_until_it_works(server):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    server.down = True
    now = 1000.0
    for _ in range(12):
        bot_cleanup.run_due(now=now)
        now += bot_cleanup.MAX_WAIT_SECONDS
    info = storage.load_meeting(meeting["id"])["bot_data"]
    assert info["state"] == "pending" and info["attempts"] == 12 and "Could not reach" in info["error"]
    server.down = False
    bot_cleanup.run_due(now=now)
    info = storage.load_meeting(meeting["id"])["bot_data"]
    assert info["state"] == "deleted" and info["error"] is None


def test_retries_back_off(server):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    server.down = True
    bot_cleanup.run_due(now=1000)
    calls = len(server.calls)
    bot_cleanup.run_due(now=1000 + bot_cleanup.FIRST_WAIT_SECONDS - 1)
    assert len(server.calls) == calls


def test_failed_leave_is_repeated(server):
    meeting = start_in_call(server)
    server.down = True
    stopped = client.post(f"/lms/meetings/{meeting['id']}/stop").json()
    assert "Leaving the call failed" in stopped["error"]
    server.down = False
    bot_cleanup.run_due()
    assert server.bots[meeting["bot_id"]]["state"] == "leaving"


def test_unknown_bot_is_never_reported_as_deleted(server):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    del server.bots[meeting["bot_id"]]
    bot_cleanup.run_due()
    info = storage.load_meeting(meeting["id"])["bot_data"]
    assert info["state"] == "not_found" and "could not be checked" in info["error"]


def test_one_broken_record_does_not_block_others(server):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    bot_cleanup._due = {"no-such-meeting": 0.0, **bot_cleanup._due}
    bot_cleanup.run_due()
    assert data_state(meeting) == "deleted"


def test_data_is_deleted_even_after_switching_provider(server, monkeypatch):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    monkeypatch.setattr(config, "MEETING_BOT_PROVIDER", "simulated")
    monkeypatch.setattr(meeting_bot, "_provider", meeting_bot.SimulatedBotProvider())
    bot_cleanup.run_due()
    assert data_state(meeting) == "deleted"


def restart():
    alina.ACTIVE.clear()
    alina.BOT_INDEX.clear()
    session_manager.ACTIVE_SESSIONS.clear()
    bot_cleanup._due.clear()
    alina.recover_meetings()


def test_restart_mid_class_makes_the_bot_leave_and_deletes_its_data(server):
    meeting = start_in_call(server)
    restart()
    record = alina.get_meeting(meeting["id"])
    assert record["status"] == "failed" and "restarted" in record["error"]
    bot_cleanup.run_due(now=1000)
    assert server.bots[meeting["bot_id"]]["state"] == "leaving"
    server.bots[meeting["bot_id"]]["state"] = "ended"
    bot_cleanup.run_due(now=2000)
    assert data_state(meeting) == "deleted"


def test_restart_resumes_unfinished_deletion(server):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    restart()
    bot_cleanup.run_due()
    assert data_state(meeting) == "deleted"


def test_restart_leaves_finished_meetings_alone_and_closes_other_providers_ones(server):
    meeting = start_in_call(server)
    set_state(server, meeting["bot_id"], "ended")
    bot_cleanup.run_due()
    storage.save_meeting({"id": "recall1", "provider": "recall", "status": "in_call", "bot_id": "b"})
    (config.MEETINGS_DIR / "broken.json").write_text("{not json")
    restart()
    assert bot_cleanup._due == {}  # no class data held by those bots
    assert data_state(meeting) == "deleted"
    # It can't go on without its session, so it isn't left showing as live.
    recall = storage.load_meeting("recall1")
    assert recall["status"] == "failed" and "restarted" in recall["error"]
