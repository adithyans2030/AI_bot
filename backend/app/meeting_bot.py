"""Getting Alina into a meeting: the meeting-bot providers, and parsing the
events they send back.

Google Meet has no official API for a third-party participant to join and
listen, so a bot service does it. Three providers share one small interface:

- RecallBotProvider: Recall.ai (https://docs.recall.ai). Its bot joins the
  real Google Meet under Alina's name, streams a live transcript to our
  webhook, and posts Alina's questions in the meeting chat.
- AttendeeBotProvider (attendee_bot.py): Attendee, hosted by the university
  itself, so class data doesn't go to a meeting-bot company.
- SimulatedBotProvider: no real meeting. For development and tests: speech
  is fed in through POST /lms/meetings/{id}/simulate, and "chat messages"
  are kept in memory.

Meet specifics (from Recall's docs, Nov 2026): an anonymous bot waits in
the lobby until someone in the meeting admits it; meetings limited to the
university's accounts block anonymous bots; chat goes to everyone and is
capped at 500 characters.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from . import config

CHAT_LIMIT = 500


class BotProviderError(Exception):
    pass


class SimulatedBotProvider:
    name = "simulated"

    def __init__(self):
        self.bots: Dict[str, Dict[str, Any]] = {}

    def join(self, meeting_url: str, bot_name: str, intro_message: str, webhook_url: str) -> str:
        bot_id = f"sim-{uuid.uuid4().hex[:12]}"
        self.bots[bot_id] = {
            "meeting_url": meeting_url,
            "bot_name": bot_name,
            "webhook_url": webhook_url,
            "chat": [intro_message] if intro_message else [],
            "left": False,
        }
        return bot_id

    def send_chat(self, bot_id: str, message: str) -> None:
        bot = self.bots.get(bot_id)
        if bot is None or bot["left"]:
            raise BotProviderError("That bot is not in a meeting.")
        bot["chat"].append(message[:CHAT_LIMIT])

    def leave(self, bot_id: str) -> None:
        if bot_id in self.bots:
            self.bots[bot_id]["left"] = True


class RecallBotProvider:
    name = "recall"

    # Transcript and participant events stream to our webhook in real time.
    # (Bot status changes such as call_ended are set up once in the Recall
    # dashboard's Webhooks tab, pointing at the same URL.)
    REALTIME_EVENTS = ["transcript.data", "participant_events.speech_on", "participant_events.chat_message"]

    def __init__(self, api_key: str, region: str, http: Optional[httpx.Client] = None):
        if not api_key:
            raise BotProviderError("RECALL_API_KEY is not set.")
        self.base_url = f"https://{region}.recall.ai/api/v1"
        self.http = http or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Token {api_key}", "Content-Type": "application/json"}

    def _post(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            response = self.http.post(f"{self.base_url}{path}", json=body, headers=self.headers)
        except httpx.HTTPError as exc:
            raise BotProviderError(f"Could not reach Recall.ai: {exc}") from exc
        if response.status_code == 507:
            raise BotProviderError("Recall.ai has no free bots right now (HTTP 507); try again in a moment.")
        if response.status_code >= 400:
            raise BotProviderError(f"Recall.ai returned HTTP {response.status_code}: {response.text[:300]}")
        return response.json() if response.content else {}

    def join(self, meeting_url: str, bot_name: str, intro_message: str, webhook_url: str) -> str:
        body = {
            "meeting_url": meeting_url,
            "bot_name": bot_name[:100],
            "recording_config": {
                "transcript": {
                    "provider": {"recallai_streaming": {"mode": "prioritize_low_latency", "language_code": "en"}},
                    # Per-speaker streams, so the teacher (meeting host) can be
                    # told apart from students. Recall notes this costs more.
                    "diarization": {"use_separate_streams_when_available": True},
                },
                "realtime_endpoints": [{"type": "webhook", "url": webhook_url, "events": self.REALTIME_EVENTS}],
            },
            "chat": {"on_bot_join": {"send_to": "everyone", "message": intro_message[:CHAT_LIMIT]}},
            # Give up if nobody admits Alina from the lobby within 10 minutes.
            "automatic_leave": {"waiting_room_timeout": 600},
        }
        bot = self._post("/bot/", body)
        if not bot.get("id"):
            raise BotProviderError("Recall.ai did not return a bot id.")
        return str(bot["id"])

    def send_chat(self, bot_id: str, message: str) -> None:
        self._post(f"/bot/{bot_id}/send_chat_message/", {"message": message[:CHAT_LIMIT]})

    def leave(self, bot_id: str) -> None:
        self._post(f"/bot/{bot_id}/leave_call/")


_provider = None


def _build(name: str):
    if name == "recall":
        return RecallBotProvider(config.RECALL_API_KEY, config.RECALL_REGION)
    if name == "attendee":
        from .attendee_bot import AttendeeBotProvider

        return AttendeeBotProvider(
            config.ATTENDEE_BASE_URL,
            config.ATTENDEE_API_KEY,
            config.ATTENDEE_WEBHOOK_SECRET,
            caption_language=config.ATTENDEE_CAPTION_LANGUAGE,
            use_login=config.ATTENDEE_USE_LOGIN,
            login_group=config.ATTENDEE_LOGIN_GROUP,
        )
    if name == "browser":
        from .browser_bot import BrowserBotProvider

        return BrowserBotProvider()
    if name == "simulated":
        return SimulatedBotProvider()
    raise BotProviderError(f"Unknown MEETING_BOT_PROVIDER: {name}")


def get_provider():
    """The configured provider (one instance per process)."""
    global _provider
    if _provider is None or _provider.name != config.MEETING_BOT_PROVIDER:
        _provider = _build(config.MEETING_BOT_PROVIDER)
    return _provider


def provider_named(name: str):
    """The provider a meeting was started with, even if the setting has
    changed since (its class data still has to be deleted)."""
    return get_provider() if name == config.MEETING_BOT_PROVIDER else _build(name)


# --- Events coming back from the meeting ---


@dataclass
class Participant:
    id: Optional[str]
    name: Optional[str]
    is_host: Optional[bool]


@dataclass
class BotEvent:
    # "transcript" | "speech_on" | "speech_start" | "speech_stop" | "chat" |
    # "status" | "problem" | "other"
    kind: str
    bot_id: Optional[str]
    participant: Optional[Participant] = None
    text: str = ""
    status: Optional[str] = None  # e.g. in_call_recording, call_ended, done, fatal
    sub_code: Optional[str] = None
    raw_event: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


def _participant(data: Dict[str, Any]) -> Optional[Participant]:
    p = data.get("participant")
    if not isinstance(p, dict):
        return None
    pid = p.get("id")
    return Participant(id=str(pid) if pid is not None else None, name=p.get("name"), is_host=p.get("is_host"))


def parse_event(payload: Dict[str, Any]) -> BotEvent:
    """Recall.ai webhook payload -> BotEvent. Real-time events carry
    data.data (words / participant); status events carry data.data.code."""
    event = str(payload.get("event") or "")
    data = payload.get("data") or {}
    inner = data.get("data") or {}
    bot = data.get("bot") or {}
    bot_id = str(bot["id"]) if bot.get("id") is not None else None

    if event in ("transcript.data", "transcript.partial_data"):
        if event == "transcript.partial_data":
            return BotEvent("other", bot_id, raw_event=event)
        words: List[Dict[str, Any]] = inner.get("words") or []
        text = " ".join(str(w.get("text", "")).strip() for w in words if w.get("text")).strip()
        return BotEvent("transcript", bot_id, _participant(inner), text=text, raw_event=event)
    if event == "participant_events.speech_on":
        return BotEvent("speech_on", bot_id, _participant(inner), raw_event=event)
    if event == "participant_events.chat_message":
        message = (inner.get("data") or {}).get("text") or ""
        return BotEvent("chat", bot_id, _participant(inner), text=str(message), raw_event=event)
    if event.startswith("bot."):
        status = inner.get("code") or event[len("bot."):]
        return BotEvent("status", bot_id, status=str(status), sub_code=inner.get("sub_code"), raw_event=event)
    return BotEvent("other", bot_id, raw_event=event)
