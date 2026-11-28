"""The Recall.ai provider sends the documented requests, and webhook events
are parsed from Recall's documented payload shapes (docs.recall.ai, Nov 2026)."""
from __future__ import annotations

import json

import httpx
import pytest

from app import meeting_bot
from app.meeting_bot import BotProviderError, RecallBotProvider, SimulatedBotProvider


def _recall(handler):
    return RecallBotProvider("key-abc", "us-west-2", http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_join_sends_alinas_name_transcript_webhook_and_intro():
    seen = {}

    def handler(request):
        seen["url"], seen["auth"] = str(request.url), request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "bot-1"})

    bot_id = _recall(handler).join(
        "https://meet.google.com/abc-defg-hij", "Alina (AI student)", "Hi, I'm an AI.", "https://tool/bot/webhook?token=t"
    )
    assert bot_id == "bot-1"
    assert seen["url"] == "https://us-west-2.recall.ai/api/v1/bot/"
    assert seen["auth"] == "Token key-abc"
    body = seen["body"]
    assert body["meeting_url"] == "https://meet.google.com/abc-defg-hij"
    assert body["bot_name"] == "Alina (AI student)"
    endpoint = body["recording_config"]["realtime_endpoints"][0]
    assert endpoint == {
        "type": "webhook",
        "url": "https://tool/bot/webhook?token=t",
        "events": ["transcript.data", "participant_events.speech_on", "participant_events.chat_message"],
    }
    assert "recallai_streaming" in body["recording_config"]["transcript"]["provider"]
    assert body["chat"]["on_bot_join"] == {"send_to": "everyone", "message": "Hi, I'm an AI."}


def test_send_chat_and_leave_use_the_documented_paths():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content) if request.content else None))
        return httpx.Response(200, json={})

    provider = _recall(handler)
    provider.send_chat("bot-1", "x" * 600)
    provider.leave("bot-1")
    assert seen[0][0] == "/api/v1/bot/bot-1/send_chat_message/"
    assert len(seen[0][1]["message"]) == 500  # Google Meet chat limit
    assert seen[1][0] == "/api/v1/bot/bot-1/leave_call/"


@pytest.mark.parametrize("status, match", [(507, "no free bots"), (400, "HTTP 400"), (401, "HTTP 401")])
def test_recall_errors_are_reported(status, match):
    provider = _recall(lambda request: httpx.Response(status, text="nope"))
    with pytest.raises(BotProviderError, match=match):
        provider.join("https://meet.google.com/x", "Alina (AI student)", "hi", "https://tool/hook")


def test_recall_needs_an_api_key():
    with pytest.raises(BotProviderError, match="RECALL_API_KEY"):
        RecallBotProvider("", "us-west-2")


def test_simulated_provider_records_chat_and_leaving():
    provider = SimulatedBotProvider()
    bot_id = provider.join("https://meet.google.com/x", "Alina (AI student)", "intro", "hook")
    provider.send_chat(bot_id, "A question?")
    provider.leave(bot_id)
    assert provider.bots[bot_id]["chat"] == ["intro", "A question?"]
    with pytest.raises(BotProviderError):
        provider.send_chat(bot_id, "after leaving")


def _rt(event, inner, bot_id="bot-1"):
    return {"event": event, "data": {"data": inner, "bot": {"id": bot_id, "metadata": {}}}}


def test_parse_transcript_event():
    event = meeting_bot.parse_event(
        _rt(
            "transcript.data",
            {
                "words": [{"text": "Any", "start_timestamp": {"relative": 1.0}}, {"text": "doubts?"}],
                "participant": {"id": 7, "name": "Dr. Rao", "is_host": True, "platform": "google_meet"},
            },
        )
    )
    assert event.kind == "transcript" and event.bot_id == "bot-1"
    assert event.text == "Any doubts?"
    assert event.participant.name == "Dr. Rao" and event.participant.is_host is True


def test_parse_participant_and_chat_events():
    speech = meeting_bot.parse_event(
        _rt("participant_events.speech_on", {"participant": {"id": 9, "name": "Asha", "is_host": False}})
    )
    assert speech.kind == "speech_on" and speech.participant.id == "9"
    chat = meeting_bot.parse_event(
        _rt("participant_events.chat_message", {"participant": {"id": 9, "name": "Asha"}, "data": {"text": "hi"}})
    )
    assert chat.kind == "chat" and chat.text == "hi"
    partial = meeting_bot.parse_event(_rt("transcript.partial_data", {"words": [{"text": "An"}]}))
    assert partial.kind == "other"  # only final utterances are used


def test_parse_status_events():
    ended = meeting_bot.parse_event(_rt("bot.call_ended", {"code": "call_ended", "sub_code": None}))
    assert ended.kind == "status" and ended.status == "call_ended"
    fatal = meeting_bot.parse_event(_rt("bot.fatal", {"code": "fatal", "sub_code": "google_meet_bot_blocked"}))
    assert fatal.status == "fatal" and fatal.sub_code == "google_meet_bot_blocked"
    # No code in the payload: fall back to the event name.
    assert meeting_bot.parse_event(_rt("bot.in_waiting_room", {})).status == "in_waiting_room"
