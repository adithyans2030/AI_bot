"""A stand-in for an Attendee server, following the rules in its source
(commit 82203d3): which states allow what, what chat it refuses, and how it
signs webhooks."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid

import httpx

from app.attendee_bot import AttendeeBotProvider

SECRET = base64.b64encode(b"attendee-webhook-secret-32-bytes").decode()
CAN_LEAVE = {"joining", "waiting_room", "joined_not_recording", "joined_recording", "joined_recording_paused"}
CAN_CHAT = {"joined_not_recording", "joined_recording", "joined_recording_paused"}


class FakeAttendee:
    def __init__(self):
        self.bots = {}
        self.calls = []
        self.down = False
        self.lose_create_reply = False

    def provider(self, **kwargs) -> AttendeeBotProvider:
        http = httpx.Client(transport=httpx.MockTransport(self._handle))
        return AttendeeBotProvider("https://attendee.example.edu/", "key-abc", SECRET, http=http, **kwargs)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if request.headers.get("authorization") != "Token key-abc":
            return httpx.Response(401, json={"detail": "Invalid token"})
        parts = request.url.path.split("/")[4:]  # /api/v1/bots[/id[/action]]
        body = json.loads(request.content) if request.content else {}
        if not parts:
            return self._collection(request, body)
        bot = self.bots.get(parts[0])
        if bot is None:
            return httpx.Response(404, json={"error": "Bot not found"})
        action = parts[1] if len(parts) > 1 else None
        if action is None:
            return httpx.Response(200, json={"id": parts[0], "state": bot["state"]})
        if action == "leave":
            if bot["state"] not in CAN_LEAVE:
                return httpx.Response(400, json={"error": "Event leave_requested not allowed"})
            bot["state"] = "leaving"
        elif action == "send_chat_message":
            if bot["state"] not in CAN_CHAT:
                return httpx.Response(400, json={"error": f"Bot is in state {bot['state']}"})
            if any(ord(ch) > 0xFFFF for ch in body["message"]):
                return httpx.Response(400, json={"message": ["Message cannot contain emojis"]})
            bot["chat"].append(body["message"])
            return httpx.Response(200)  # no body, like the real one
        elif action == "delete_data":
            if bot["state"] not in {"ended", "fatal_error"}:
                return httpx.Response(400, json={"error": "Bot is not in a state where data can be deleted"})
            bot["state"] = "data_deleted"
        return httpx.Response(200, json={"id": parts[0], "state": bot["state"]})

    def _collection(self, request: httpx.Request, body: dict) -> httpx.Response:
        if request.method == "GET":
            key = request.url.params["deduplication_key"]
            found = [{"id": i} for i, b in self.bots.items() if b["request"]["deduplication_key"] == key]
            return httpx.Response(200, json={"results": found})
        bot_id = f"bot_{uuid.uuid4().hex[:16]}"
        self.bots[bot_id] = {"state": "joining", "request": body, "chat": []}
        if self.lose_create_reply:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(201, json={"id": bot_id, "state": "joining"})


def event(bot_id, trigger, data, key=None):
    return {
        "idempotency_key": key or str(uuid.uuid4()),
        "bot_id": bot_id,
        "bot_metadata": None,
        "trigger": trigger,
        "data": data,
    }


def sign(payload, secret=SECRET):
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return base64.b64encode(hmac.new(base64.b64decode(secret), text.encode(), hashlib.sha256).digest()).decode()


def said(bot_id, name, text, host=False, at=1000, key=None):
    data = {
        "speaker_name": name, "speaker_uuid": f"dev-{name}", "speaker_user_uuid": None, "speaker_is_host": host,
        "timestamp_ms": at, "duration_ms": 900, "transcription": {"transcript": text},
    }
    return event(bot_id, "transcript.update", data, key)


def speech(bot_id, name, kind, host=False, at=1000):
    data = {
        "id": "pe_1", "participant_name": name, "participant_uuid": f"dev-{name}", "participant_user_uuid": None,
        "participant_is_host": host, "event_type": kind, "event_data": {}, "timestamp_ms": at,
    }
    return event(bot_id, "participant_events.speech_start_stop", data)


def chat(bot_id, name, text):
    data = {
        "id": "chat_1", "text": text, "timestamp_ms": 1000, "timestamp": 1, "to": "Everyone",
        "sender_name": name, "sender_uuid": f"dev-{name}", "sender_user_uuid": None, "additional_data": {},
    }
    return event(bot_id, "chat_messages.update", data)


def state(bot_id, new_state, sub_type=None, at="2026-12-01T10:00:00.000001+00:00"):
    data = {
        "event_type": "x", "event_sub_type": sub_type, "event_metadata": {}, "old_state": "x",
        "new_state": new_state, "created_at": at,
    }
    return event(bot_id, "bot.state_change", data)
