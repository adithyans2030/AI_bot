"""Alina's own browser bot, without a browser: how captions read from the
Meet page become events, and how those events reach a running class (the
teacher's words kept, a student's never)."""
from __future__ import annotations

import pytest

from app import alina, browser_bot, config, meeting_bot, session_manager, storage
from app.browser_bot import CaptionTracker
from app.meeting_bot import BotProviderError

from tests.test_alina import MEET, _cleanup, _start, setup  # noqa: F401  (fixture)

TEACHER = "Dr Rao"


def _tracker(bot_id="b1"):
    return CaptionTracker(bot_id, is_host=lambda name: name == TEACHER)


def _kinds(events):
    return [(e.kind, e.participant.name) for e in events]


def test_growing_caption_is_sent_once_settled_under_one_utterance_id():
    t = _tracker()
    first = t.update([{"id": "1", "speaker": TEACHER, "text": "Slow start"}], now=0.0)
    assert _kinds(first) == [("speech_start", TEACHER)]

    t.update([{"id": "1", "speaker": TEACHER, "text": "Slow start doubles the window"}], now=1.0)
    settled = t.update([{"id": "1", "speaker": TEACHER, "text": "Slow start doubles the window"}], now=2.6)
    transcripts = [e for e in settled if e.kind == "transcript"]
    assert [e.text for e in transcripts] == ["Slow start doubles the window"]
    assert transcripts[0].participant.is_host is True
    assert ("speech_stop", TEACHER) in _kinds(settled)

    # Meet corrects a word: sent again under the same id, so it replaces.
    again = t.update([{"id": "1", "speaker": TEACHER, "text": "Slow start doubles the window each RTT"}], now=3.0)
    later = t.update([{"id": "1", "speaker": TEACHER, "text": "Slow start doubles the window each RTT"}], now=5.0)
    resent = [e for e in again + later if e.kind == "transcript"]
    assert len(resent) == 1
    assert resent[0].extra["utterance_id"] == transcripts[0].extra["utterance_id"]


def test_long_sentence_is_sent_while_it_grows():
    t = _tracker()
    words = "TCP keeps a congestion window that limits how much data is in flight".split()
    sent = []
    for i in range(1, len(words) + 1):
        events = t.update([{"id": "7", "speaker": TEACHER, "text": " ".join(words[:i])}], now=i * 0.5)
        sent += [e.text for e in events if e.kind == "transcript"]
    assert sent, "a sentence still growing after 3 s is sent before it ends"


def test_students_are_not_hosts_and_unchanged_readings_add_nothing():
    t = _tracker()
    events = t.update([{"id": "2", "speaker": "Asha", "text": "Is it per packet?"}], now=0.0)
    assert events[0].participant.is_host is False
    t.update([{"id": "2", "speaker": "Asha", "text": "Is it per packet?"}], now=2.0)
    assert t.update([{"id": "2", "speaker": "Asha", "text": "Is it per packet?"}], now=3.0) == []


def test_clean_chat_is_one_line_within_meets_limit():
    assert browser_bot.clean_chat("Why\nis   it\tdoubled?") == "Why is it doubled?"
    assert len(browser_bot.clean_chat("x" * 900)) == meeting_bot.CHAT_LIMIT


def test_name_cleanup_drops_meets_you_tag():
    assert browser_bot._clean_name("Alina AI (You)") == "Alina AI"


def test_provider_refuses_without_a_signed_in_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BROWSER_BOT_PROFILE_DIR", tmp_path / "missing")
    with pytest.raises(BotProviderError, match="login"):
        browser_bot.BrowserBotProvider().join(MEET, "Alina (AI student)", "Hi", "")


def test_caption_events_reach_the_class_teacher_kept_student_not(setup):  # noqa: F811
    meeting = _start()
    try:
        bot_id = meeting["bot_id"]
        t = CaptionTracker(bot_id, is_host=lambda name: name == TEACHER)
        teacher_words = "Slow start doubles the congestion window every round trip"
        student_words = "my phone number is nine eight four"
        for now in (0.0, 2.0):
            for event in t.update(
                [{"id": "1", "speaker": TEACHER, "text": teacher_words},
                 {"id": "2", "speaker": "Asha", "text": student_words}], now=now,
            ):
                alina.deliver_event(event)

        transcript = " ".join(e["text"] for e in storage.load_session(meeting["session_id"])["transcript"])
        assert teacher_words in transcript
        assert "phone" not in transcript
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


def test_fatal_status_ends_the_meeting_with_its_message(setup):  # noqa: F811
    meeting = _start()
    try:
        browser_bot._status(meeting["bot_id"], "fatal", "Google Meet would not let Alina join this call.")
        record = alina.get_meeting(meeting["id"])
        assert record["status"] == "failed"
        assert record["error"] == "Google Meet would not let Alina join this call."
    finally:
        _cleanup(meeting)


def test_alinas_own_voice_in_the_captions_is_ignored():
    t = _tracker()
    assert t.update([{"id": "9", "speaker": "You", "text": "Why is the window halved?"}], now=0.0) == []
    assert t.update([{"id": "9", "speaker": "You", "text": "Why is the window halved?"}], now=3.0) == []


LECTURE = (
    "TCP delivers data reliably over an unreliable network. It splits the message into segments. "
    "Every byte has a sequence number. The receiver sends acknowledgements back to the sender. "
    "If an acknowledgement does not arrive in time the sender resends the segment. "
    "Slow start doubles the congestion window every round trip. "
    "After three duplicate acknowledgements the window is halved. "
    "UDP has none of this and is used for video calls. Any doubts so far?"
)


def _speak_slowly(t, text, start=0.0, words_per_reading=3, gap=1.0):
    """Meet's caption block for one speaker, growing a few words at a time."""
    words, events, now = text.split(), [], start
    for i in range(words_per_reading, len(words) + words_per_reading, words_per_reading):
        events += t.update([{"id": "1", "speaker": TEACHER, "text": " ".join(words[:i])}], now=now)
        now += gap
    events += t.update([{"id": "1", "speaker": TEACHER, "text": text}], now=now + 2)
    return events


def _pieces(events):
    latest = {}
    for e in events:
        if e.kind == "transcript":
            latest[e.extra["utterance_id"]] = e.text  # a later send replaces an earlier one
    return list(latest.values())


def test_a_long_block_is_sent_in_sentence_sized_pieces():
    pieces = _pieces(_speak_slowly(_tracker(), LECTURE))
    assert len(pieces) >= 2, "one long block must not stay one utterance"
    assert " ".join(pieces) == LECTURE, "nothing lost or repeated"
    assert all(len(p.split()) <= 70 for p in pieces)
    assert all(p.rstrip().endswith((".", "?", "!")) for p in pieces[:-1]), "cut at sentence ends"


def test_pieces_survive_meet_dropping_the_start_of_a_long_block():
    t = _tracker()
    events = _speak_slowly(t, LECTURE)
    words = LECTURE.split()
    later = LECTURE + " Next we look at flow control and the receive window."
    trimmed = " ".join(later.split()[20:])  # Meet dropped the first 20 words
    events += t.update([{"id": "1", "speaker": TEACHER, "text": trimmed}], now=500.0)
    events += t.update([{"id": "1", "speaker": TEACHER, "text": trimmed}], now=503.0)
    pieces = _pieces(events)
    assert " ".join(pieces) == later
    assert len(words) > 20


def test_long_talk_after_a_question_still_counts_as_recent(setup, monkeypatch):  # noqa: F811
    """The live bug: 6 minutes of one caption block kept the timestamp of its
    first words, so after 90 s Alina thought nothing had been said."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(session_manager.time, "time", lambda: clock["now"])
    meeting = _start()
    try:
        t = CaptionTracker(meeting["bot_id"], is_host=lambda name: name == TEACHER)
        long_talk = " ".join([LECTURE] * 8)
        words = long_talk.split()
        for i in range(3, len(words) + 3, 3):  # about 3 words every 2 s: several minutes
            clock["now"] += 2
            for e in t.update([{"id": "1", "speaker": TEACHER, "text": " ".join(words[:i])}], now=clock["now"]):
                alina.deliver_event(e)
        clock["now"] += 3
        for e in t.update([{"id": "1", "speaker": TEACHER, "text": long_talk}], now=clock["now"]):
            alina.deliver_event(e)
        runtime = session_manager.ACTIVE_SESSIONS[meeting["session_id"]]
        recent = session_manager._recent_transcript_window(runtime, clock["now"], config.MATCH_WINDOW_SECONDS)
        assert clock["now"] - 1000.0 > 3 * config.MATCH_WINDOW_SECONDS
        assert recent.endswith("Any doubts so far?")
        assert len(recent.split()) < len(words), "only the recent part, not the whole talk"
    finally:
        alina.stop_meeting(meeting["id"])
        _cleanup(meeting)


# --- Delivering a question: chat first, voice right after ---


def _delivery_bot(monkeypatch, chat_error=None):
    from concurrent.futures import Future

    from app import browser_bot, config

    events = []
    bot = browser_bot.BrowserBot.__new__(browser_bot.BrowserBot)
    done = Future()

    def send_chat(message):
        events.append("chat")
        if chat_error:
            raise chat_error

    def play(audio):
        events.append(("voice", audio, done.done()))

    monkeypatch.setattr(config, "BROWSER_BOT_SPEAK", True)
    monkeypatch.setattr(browser_bot, "_voice", lambda message: f"wav:{message}")
    monkeypatch.setattr(bot, "_send_chat", send_chat, raising=False)
    monkeypatch.setattr(bot, "_play", play, raising=False)
    return bot, done, events


def test_question_reaches_the_chat_before_it_is_spoken(monkeypatch):
    bot, done, events = _delivery_bot(monkeypatch)
    bot._deliver_question("Why three messages?", done=done)
    # Typed first; the caller already knew it was delivered when the voice played.
    assert events == ["chat", ("voice", "wav:Why three messages?", True)]
    assert done.result() is None


def test_question_is_still_spoken_when_the_chat_fails(monkeypatch):
    from app.meeting_bot import BotProviderError

    bot, done, events = _delivery_bot(monkeypatch, chat_error=BotProviderError("chat is off"))
    bot._deliver_question("Why three messages?", done=done)
    assert events == ["chat", ("voice", "wav:Why three messages?", True)]
    assert isinstance(done.exception(), BotProviderError)
