"""Attendee (https://github.com/attendee-labs/attendee): a self-hosted
meeting bot, so Alina can join Google Meet without a third-party service.

Written against Attendee commit 82203d3 (30 Nov 2026). What differs from
Recall.ai, and is handled here or in alina.py:

- Meet's own captions are the transcript (nothing is sent to a transcription
  company). A caption can be delivered again, so each carries an id.
- Captions arrive only once finished. Speech start/stop events tell us
  someone is talking in the meantime.
- "Sent" only means the bot tried: a chat message that Meet never showed is
  not reported. The bot's own messages come back as chat events, which is
  what confirms them.
- Attendee stores captions, chat and who joined until told to delete them
  (bot_cleanup does, after every class). Video recording is switched off.
- Its default way of clicking through Meet imitates a human "to evade bot
  detection". Alina is openly an AI, so the plain mode is always used.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import uuid
from typing import Any, Dict, Optional
from urllib.parse import quote, urlparse

import httpx

from .meeting_bot import CHAT_LIMIT, BotEvent, BotProviderError, Participant

TRIGGERS = [
    "bot.state_change",
    "transcript.update",
    "chat_messages.update",
    "participant_events.speech_start_stop",
    "bot_logs.update",
    # Never participant_events.join_leave: that is attendance.
]

# Attendee bot state -> the status codes alina.py already understands.
# States not listed (e.g. leaving, data_deleted) change nothing.
STATES = {
    "joining": "joining_call",
    "waiting_room": "in_waiting_room",
    "joined_not_recording": "in_call_not_recording",
    "joined_recording": "in_call_recording",
    "joined_recording_paused": "in_call_recording",
    "joined_recording_permission_denied": "recording_permission_denied",
    "post_processing": "call_ended",
    "ended": "call_ended",
    "fatal_error": "fatal",
}

FAILURES = {
    "request_to_join_denied": "Alina's request to join was declined in Google Meet.",
    "waiting_room_timeout_exceeded": "Nobody let Alina into the meeting in time.",
    "login_required": "This meeting only allows signed-in accounts. Ask IT to set up Alina's own account.",
    "bot_login_attempt_failed": "Alina's Google account could not sign in. Ask IT to check it.",
    "blocked_by_captcha": "Google Meet asked Alina to prove she is human, so she stayed out.",
    "meeting_not_found": "That Google Meet link doesn't lead to a meeting.",
}


class AttendeeBotProvider:
    name = "attendee"
    confirms_chat = True  # the bot's own messages come back as chat events
    holds_class_data = True  # bot_cleanup must delete it after the class

    def __init__(
        self,
        base_url: str,
        api_key: str,
        webhook_secret: str,
        caption_language: str = "en-IN",
        use_login: bool = False,
        login_group: str = "",
        http: Optional[httpx.Client] = None,
    ):
        missing = [
            name
            for name, value in (
                ("ATTENDEE_BASE_URL", base_url),
                ("ATTENDEE_API_KEY", api_key),
                ("ATTENDEE_WEBHOOK_SECRET", webhook_secret),
            )
            if not value
        ]
        if missing:
            raise BotProviderError(f"{', '.join(missing)} must be set to use Attendee.")
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise BotProviderError("ATTENDEE_BASE_URL must look like https://attendee.example.edu")
        try:
            self._secret = base64.b64decode(webhook_secret, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BotProviderError(
                "ATTENDEE_WEBHOOK_SECRET is not valid; copy it from Attendee's Settings > Webhooks page."
            ) from exc
        if not self._secret:
            raise BotProviderError("ATTENDEE_WEBHOOK_SECRET is empty.")
        self.api_url = f"{base_url.rstrip('/')}/api/v1/bots"
        self.caption_language = caption_language
        self.use_login = use_login
        self.login_group = login_group
        self.http = http or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Token {api_key}", "Content-Type": "application/json"}

    # --- Calls to Attendee ---

    def _send(self, method: str, path: str = "", body: Any = None, params: Any = None) -> httpx.Response:
        try:
            return self.http.request(method, f"{self.api_url}{path}", json=body, params=params, headers=self.headers)
        except httpx.HTTPError as exc:
            raise BotProviderError(f"Could not reach Attendee: {exc}") from exc

    def _request(self, method: str, path: str = "", body: Any = None, params: Any = None) -> Dict[str, Any]:
        response = self._send(method, path, body, params)
        if response.status_code >= 300:
            raise BotProviderError(f"Attendee returned HTTP {response.status_code}: {response.text[:300]}")
        try:
            data = response.json() if response.content else {}
        except ValueError as exc:
            raise BotProviderError("Attendee returned something that isn't JSON.") from exc
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _path(bot_id: str, action: str = "") -> str:
        return f"/{quote(bot_id, safe='')}" + (f"/{action}" if action else "")

    @staticmethod
    def clean_chat(message: str) -> str:
        """One line (Enter sends), no emoji (Attendee refuses them), within
        Meet's limit."""
        text = "".join(ch for ch in message if ord(ch) <= 0xFFFF)
        return " ".join(text.split())[:CHAT_LIMIT].rstrip()

    def build_join_request(
        self, meeting_url: str, bot_name: str, intro_message: str, webhook_url: str
    ) -> Dict[str, Any]:
        meet: Dict[str, Any] = {"use_login": self.use_login, "ui_interaction_mode": "robotic"}
        if self.use_login:
            meet["login_mode"] = "always"
            if self.login_group:
                meet["login_group_name"] = self.login_group
        body: Dict[str, Any] = {
            "meeting_url": meeting_url,
            "bot_name": bot_name[:100],
            "webhooks": [{"url": webhook_url, "triggers": TRIGGERS}],
            "transcription_settings": {"meeting_closed_captions": {"google_meet_language": self.caption_language}},
            "recording_settings": {"format": "none", "record_participant_speech_start_stop_events": True},
            "google_meet_settings": meet,
            "automatic_leave_settings": {
                "waiting_room_timeout_seconds": 600,
                # Attendee leaves after 10 quiet minutes by default, but a
                # quiet class is exactly what Alina is for.
                "silence_timeout_seconds": 3600,
                # A forgotten bot never stays longer than this.
                "max_uptime_seconds": 4 * 3600,
            },
            # Lets us find the bot again if the reply to this request is lost.
            "deduplication_key": f"alina-{uuid.uuid4().hex}",
        }
        intro = self.clean_chat(intro_message)
        if intro:
            body["bot_chat_message"] = {"to": "everyone", "message": intro}
        return body

    def join(self, meeting_url: str, bot_name: str, intro_message: str, webhook_url: str) -> str:
        body = self.build_join_request(meeting_url, bot_name, intro_message, webhook_url)
        try:
            bot = self._request("POST", body=body)
        except BotProviderError:
            # The bot may exist even though the reply never arrived (or was a
            # server error). Adopt it rather than leave it in the class.
            bot_id = self._find(body["deduplication_key"])
            if bot_id is None:
                raise
            return bot_id
        if not bot.get("id"):
            raise BotProviderError("Attendee did not return a bot id.")
        return str(bot["id"])

    def _find(self, deduplication_key: str) -> Optional[str]:
        try:
            found = self._request("GET", params={"deduplication_key": deduplication_key}).get("results") or []
        except BotProviderError:
            return None
        return str(found[0]["id"]) if found and found[0].get("id") else None

    def send_chat(self, bot_id: str, message: str) -> None:
        text = self.clean_chat(message)
        if not text:
            raise BotProviderError("There was nothing to send.")
        self._request("POST", self._path(bot_id, "send_chat_message"), {"to": "everyone", "message": text})

    def leave(self, bot_id: str) -> None:
        self._request("POST", self._path(bot_id, "leave"))

    def bot_state(self, bot_id: str) -> Optional[str]:
        """The bot's state, or None if Attendee doesn't know the bot."""
        response = self._send("GET", self._path(bot_id))
        if response.status_code == 404:
            return None
        if response.status_code >= 300:
            raise BotProviderError(f"Attendee returned HTTP {response.status_code}: {response.text[:300]}")
        try:
            return str(response.json().get("state") or "")
        except (ValueError, AttributeError) as exc:
            raise BotProviderError("Attendee returned something unexpected for the bot's state.") from exc

    def delete_data(self, bot_id: str) -> None:
        """Captions, chat, participants and webhook copies. Attendee only
        allows this once the bot has ended or failed."""
        self._request("POST", self._path(bot_id, "delete_data"))

    # --- Events from Attendee ---

    def verify_signature(self, payload: Dict[str, Any], signature: Optional[str]) -> bool:
        """HMAC-SHA256 over the canonical JSON, as Attendee signs it."""
        if not signature:
            return False
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        try:
            digest = hmac.new(self._secret, canonical.encode("utf-8"), hashlib.sha256).digest()
            return hmac.compare_digest(base64.b64encode(digest), signature.encode("utf-8"))
        except UnicodeError:
            return False


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _participant(data: Dict[str, Any], prefix: str) -> Optional[Participant]:
    pid, name = data.get(f"{prefix}_uuid"), data.get(f"{prefix}_name")
    if pid is None and name is None:
        return None
    return Participant(
        id=str(pid) if pid is not None else None,
        name=str(name) if name is not None else None,
        # Chat events don't say whether the sender is the host.
        is_host=data.get(f"{prefix}_is_host") is True,
    )


def parse_event(payload: Dict[str, Any]) -> BotEvent:
    """Attendee webhook payload -> BotEvent."""
    trigger = str(payload.get("trigger") or "")
    bot_id = str(payload["bot_id"]) if payload.get("bot_id") is not None else None
    data = _dict(payload.get("data"))
    event = BotEvent("other", bot_id, raw_event=trigger)
    if payload.get("idempotency_key"):
        event.extra["delivery_id"] = str(payload["idempotency_key"])

    if trigger == "transcript.update":
        event.kind = "transcript"
        event.participant = _participant(data, "speaker")
        event.text = str(_dict(data.get("transcription")).get("transcript") or "").strip()
        if data.get("speaker_uuid") is not None and data.get("timestamp_ms") is not None:
            event.extra["utterance_id"] = f"{data['speaker_uuid']}:{data['timestamp_ms']}"
    elif trigger == "participant_events.speech_start_stop":
        if data.get("event_type") in ("speech_start", "speech_stop"):
            event.kind = data["event_type"]
            event.participant = _participant(data, "participant")
            event.extra["at_ms"] = data.get("timestamp_ms")
    elif trigger == "chat_messages.update":
        event.kind = "chat"
        event.participant = _participant(data, "sender")
        event.text = str(data.get("text") or "")
    elif trigger == "bot.state_change":
        status = STATES.get(str(data.get("new_state") or ""))
        if status:
            event.kind, event.status = "status", status
            event.sub_code = data.get("event_sub_type")
            event.extra["at"] = data.get("created_at")
            if event.sub_code in FAILURES:
                event.extra["message"] = FAILURES[event.sub_code]
    elif trigger == "bot_logs.update" and data.get("entry_type") == "could_not_enable_closed_captions":
        event.kind = "problem"
        event.text = "Alina could not turn on captions, so she can't hear the class."
    return event
