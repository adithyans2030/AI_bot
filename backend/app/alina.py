"""Alina: the AI student agent that joins a course's live Google Meet class.

What happens when the teacher clicks "Start meeting" on the course page:

1. Notes: the course's files are pulled straight from its Moodle page and
   indexed (course_sync). If Moodle can't be reached, the last synced notes
   are used. A saved unit can be chosen instead (no Moodle needed).
2. Session: a co-host session starts on those notes, owned by the teacher.
3. Join: a meeting bot (meeting_bot) joins the Meet as "Alina (AI student)"
   and posts a short intro saying she is an AI.
4. Listen: the bot streams who said what to POST /bot/webhook.
   - The teacher's words (the meeting host) go into the session transcript.
   - A student speaking or typing only pauses Alina (human priority). Their
     words are never stored here. (A self-hosted Attendee holds captions
     during the class; bot_cleanup deletes them afterwards.)
5. Decide and act: a background loop runs the AI controller every few
   seconds (session_manager.tick, agent mode, with all its code checks).
   When it asks, Alina posts the question in the meeting chat.
6. End: when the call ends (or the teacher stops Alina), she leaves, the
   session ends and the report is kept with the meeting record.

Guardrail: Alina's display name must contain "AI". She is a clearly
labelled AI participant and is never passed off as a real student.
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import attendee_bot, bot_cleanup, config, course_sync, meeting_bot, session_manager, storage
from .auth import User
from .meeting_bot import BotEvent, BotProviderError, Participant
from .moodle import MoodleClient, MoodleError

log = logging.getLogger("alina")

LIVE_STATUSES = {"joining", "waiting_room", "in_call"}

# Recall.ai bot status codes -> our meeting status.
STATUS_MAP = {
    "joining_call": "joining",
    "in_waiting_room": "waiting_room",
    "in_call_not_recording": "in_call",
    "recording_permission_allowed": "in_call",
    "in_call_recording": "in_call",
}


class MeetingError(Exception):
    pass


@dataclass
class MeetingRuntime:
    record: Dict[str, Any]
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None
    # Who is speaking right now: participant id -> (role, last sign of it).
    # In memory only, like all participant activity.
    speaking: Dict[str, Tuple[str, float]] = field(default_factory=dict)
    # Participant id -> when their last start/stop event happened.
    speech_event_at: Dict[str, float] = field(default_factory=dict)
    # Alina's own chat messages, as seen in the meeting.
    echoes: List[str] = field(default_factory=list)
    # Webhook deliveries already handled (the service retries).
    deliveries: "OrderedDict[str, None]" = field(default_factory=OrderedDict)
    last_status_at: Optional[datetime] = None


ACTIVE: Dict[str, MeetingRuntime] = {}
BOT_INDEX: Dict[str, str] = {}  # bot id -> meeting id
_lock = threading.RLock()
_webhook_token: Optional[str] = None


# --- Guardrails and helpers ---


def check_alina_name(name: Optional[str] = None) -> str:
    name = name if name is not None else config.ALINA_NAME
    if not re.search(r"\bAI\b", name):
        raise MeetingError(
            f'Alina\'s display name must say she is an AI (contain "AI"), got "{name}". '
            "She must never pass as a real student."
        )
    return name


def validate_meeting_url(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in config.ALLOWED_MEETING_HOSTS:
        allowed = ", ".join(config.ALLOWED_MEETING_HOSTS)
        raise MeetingError(f"That doesn't look like a meeting link Alina can join (allowed: https on {allowed}).")
    return url.strip()


def webhook_token() -> str:
    """Secret in the webhook URL, so only the bot service can post events.
    BOT_WEBHOOK_TOKEN from .env, else generated once and kept under data/lti/."""
    global _webhook_token
    if config.BOT_WEBHOOK_TOKEN:
        return config.BOT_WEBHOOK_TOKEN
    if _webhook_token:
        return _webhook_token
    path = config.LTI_DIR / "bot_webhook_token"
    if path.exists():
        _webhook_token = path.read_text(encoding="utf-8").strip()
    else:
        config.LTI_DIR.mkdir(parents=True, exist_ok=True)
        _webhook_token = secrets.token_urlsafe(32)
        path.write_text(_webhook_token, encoding="utf-8")
    return _webhook_token


def webhook_url() -> str:
    return f"{config.BOT_WEBHOOK_BASE_URL}/bot/webhook?token={webhook_token()}"


def public_view(record: Dict[str, Any]) -> Dict[str, Any]:
    view = {k: v for k, v in record.items() if k not in {"owner_sub"}}
    runtime = session_manager.ACTIVE_SESSIONS.get(record["session_id"])
    view["paused"] = bool(runtime and runtime.paused)
    simulated = record.get("provider") == config.MEETING_BOT_PROVIDER == "simulated"
    provider = meeting_bot.get_provider() if simulated else None
    if isinstance(provider, meeting_bot.SimulatedBotProvider) and record.get("bot_id") in provider.bots:
        view["simulated_chat"] = list(provider.bots[record["bot_id"]]["chat"])
    return view


def intro_message(provider: Any) -> str:
    if provider.name == "attendee" and not config.ALINA_INTRO_IS_CUSTOM:
        return config.ALINA_INTRO_MESSAGE_ATTENDEE
    return config.ALINA_INTRO_MESSAGE


def _save(record: Dict[str, Any]) -> None:
    storage.save_meeting(record)


def active_meeting_for_course(course_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        for runtime in ACTIVE.values():
            if runtime.record["course_id"] == str(course_id) and runtime.record["status"] in LIVE_STATUSES:
                return runtime.record
    return None


def live_meetings() -> List[Dict[str, Any]]:
    with _lock:
        return [r.record for r in ACTIVE.values() if r.record["status"] in LIVE_STATUSES]


def get_meeting(meeting_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        runtime = ACTIVE.get(meeting_id)
    if runtime is not None:
        return runtime.record
    if storage.meeting_exists(meeting_id):
        return storage.load_meeting(meeting_id)
    return None


# --- Starting and stopping ---


def start_meeting(
    course_id: str,
    user: User,
    meeting_url: Optional[str] = None,
    class_minutes: Optional[int] = None,
    course_name: Optional[str] = None,
    moodle_client: Optional[MoodleClient] = None,
    unit_id: Optional[str] = None,
    started_by: str = "teacher",
    class_ends_at: Optional[float] = None,
) -> Dict[str, Any]:
    """The course page's "Start meeting": Alina gets the notes from Moodle
    (or from the saved unit `unit_id`, if given) and joins the class.
    Calling it again while she's in the meeting just returns the running
    meeting."""
    course_id = str(course_id)
    name = check_alina_name()
    settings = storage.load_course_settings(course_id)
    meeting_url = validate_meeting_url(meeting_url or settings.get("meet_url") or "")

    existing = active_meeting_for_course(course_id)
    if existing is not None:
        return existing

    # 1. Notes: a saved unit if one was chosen, else straight from the
    # Moodle course page.
    if unit_id:
        if not storage.unit_exists(unit_id):
            raise MeetingError("The chosen unit doesn't exist any more.")
        unit = storage.load_unit(unit_id)
        notes = {"unit_id": unit_id, "chunks": len(unit["chunks"]), "changed": False}
        course_name = course_name or unit["name"]
    else:
        try:
            notes = course_sync.sync_course(course_id, course_name, client=moodle_client)
        except MoodleError as exc:
            notes = course_sync.course_summary(course_id)
            if notes is None:
                raise MeetingError(f"Could not load this course's notes from Moodle: {exc}") from exc
            notes = {**notes, "warning": f"Moodle could not be reached, so the last synced notes are used ({exc})."}

    # 2. A session on those notes, owned by the teacher.
    session = session_manager.start_session(
        notes["unit_id"],
        owner_sub=user.sub if user.authenticated else None,
        course_id=course_id,
        class_minutes=class_minutes or settings.get("class_minutes"),
        misconceptions=settings.get("misconception_questions"),  # None: the default (off)
    )

    # 3. Alina joins.
    try:
        provider = meeting_bot.get_provider()
        bot_id = provider.join(meeting_url, name, intro_message(provider), webhook_url())
    except BotProviderError as exc:
        session_manager.end_session(session["id"])
        raise MeetingError(f"Alina could not join the meeting: {exc}") from exc

    record = {
        "id": uuid.uuid4().hex[:12],
        "course_id": course_id,
        "course_name": course_name,
        "meeting_url": meeting_url,
        "alina_name": name,
        "provider": provider.name,
        "bot_id": bot_id,
        "session_id": session["id"],
        "owner_sub": user.sub if user.authenticated else None,
        "teacher_names": [n for n in [user.name if user.authenticated else None, *settings.get("teacher_names", [])] if n],
        # A simulated meeting has no lobby; a real bot waits to be admitted.
        "status": "in_call" if provider.name == "simulated" else "joining",
        "started_at": time.time(),
        "ended_at": None,
        # "teacher" (Start button) or "autopilot" (joined by herself).
        "started_by": started_by,
        "class_ends_at": class_ends_at,
        "notes": {k: notes.get(k) for k in ("unit_id", "chunks", "changed", "warning") if k in notes}
        | {"materials": len(notes.get("materials", [])), "skipped": len(notes.get("skipped", []))},
        "questions": [],
        "last_decision": None,
        "notice": None,
        "error": None,
        "report": None,
    }
    if getattr(provider, "holds_class_data", False):
        # Saved from the start, so even a crash can't lose track of it.
        record["bot_data"] = {"state": "held", "attempts": 0, "error": None}
    runtime = MeetingRuntime(record)
    with _lock:
        ACTIVE[record["id"]] = runtime
        BOT_INDEX[bot_id] = record["id"]
    _save(record)

    # 4-5. The agent loop.
    if config.AGENT_RUNNER_ENABLED:
        runtime.thread = threading.Thread(target=_run, args=(record["id"], runtime.stop_event), daemon=True)
        runtime.thread.start()
        # The first model call pays for connecting (~5 s, measured); do it
        # while Alina waits to be let in, not on her first question.
        threading.Thread(target=session_manager.question_gen.warm_up, daemon=True).start()
    return record


def stop_meeting(meeting_id: str) -> Dict[str, Any]:
    """The teacher's "Stop Alina": she leaves the call and the session ends."""
    with _lock:
        runtime = ACTIVE.get(meeting_id)
    if runtime is None:
        record = get_meeting(meeting_id)
        if record is None:
            raise MeetingError("Meeting not found.")
        return record
    try:
        meeting_bot.get_provider().leave(runtime.record["bot_id"])
    except BotProviderError as exc:
        runtime.record["error"] = f"Leaving the call failed: {exc}"
    return _finish(runtime, "ended")


def _finish(runtime: MeetingRuntime, status: str, error: Optional[str] = None) -> Dict[str, Any]:
    record = runtime.record
    runtime.stop_event.set()
    with _lock:
        ACTIVE.pop(record["id"], None)
        BOT_INDEX.pop(record.get("bot_id"), None)
    session_id = record.get("session_id")
    try:
        report = session_manager.end_session(session_id) if session_id else None
    except session_manager.SessionNotFound:
        # Lost from memory (a restart): the report comes from the saved file.
        report = session_manager.get_report(session_id) if storage.session_exists(session_id) else None
    record.update(status=status, ended_at=time.time())
    if error:
        record["error"] = error
    if report:
        record["report"] = {
            "session_id": report["session_id"],
            "duration_minutes": report["duration_minutes"],
            "questions": len(report["questions"]),
            "topics_covered": report["topics_covered"],
            "topics_total": report["topics_total"],
            "ai_decisions": report.get("ai_decisions"),
        }
    to_clean = (record.get("bot_data") or {}).get("state") == "held"
    if to_clean:
        record["bot_data"] = {**record["bot_data"], "state": "pending"}
    _save(record)
    if to_clean:
        bot_cleanup.enqueue(record["id"])
    return record


RESTARTED = "The server restarted during this meeting, so Alina left. Start it again."


def recover_meetings() -> None:
    """At startup. A meeting that was live when the server stopped can't be
    resumed (its session was in memory), so it is closed, whatever the
    provider: its report is kept, the bot leaves and any class data it holds
    is deleted. (A browser bot's Chrome stopped with the server.) Unfinished
    deletions are picked up again."""
    for record in storage.list_meetings():
        if record.get("id") in ACTIVE:
            continue
        state = (record.get("bot_data") or {}).get("state")
        if state == "pending":
            bot_cleanup.enqueue(record["id"])
        elif state == "held" or record.get("status") in LIVE_STATUSES:
            try:
                _close_after_restart(record, held=state == "held")
            except Exception:
                log.exception("Could not close meeting %s after a restart", record.get("id"))


def _close_after_restart(record: Dict[str, Any], held: bool) -> None:
    if not held and record.get("bot_id"):
        # No cleanup job will make this bot leave, so ask it to now (a bot
        # from another provider, or one already gone, is left as it is).
        try:
            provider = meeting_bot.get_provider()
            if provider.name == record.get("provider"):
                provider.leave(record["bot_id"])
        except Exception as exc:
            log.warning("After a restart, meeting %s's bot could not be asked to leave: %s", record.get("id"), exc)
    _finish(MeetingRuntime(record), "failed", RESTARTED)


# --- The agent loop ---


def step(meeting_id: str, force: bool = False) -> Optional[Dict[str, Any]]:
    """One turn of Alina's loop: the AI controller decides, and if it asks,
    the question goes to the meeting chat. force=True is the teacher's
    "Ask now": a question is asked without consulting the controller."""
    with _lock:
        runtime = ACTIVE.get(meeting_id)
    if runtime is None or runtime.record["status"] != "in_call":
        return None  # not admitted yet, or already gone
    record = runtime.record
    try:
        _note_current_speakers(runtime)
        result = session_manager.tick(record["session_id"], force=force)
    except session_manager.SessionNotFound:
        _finish(runtime, "ended")
        return None

    if result.get("agent"):
        record["last_decision"] = result["agent"]
    if result.get("triggered"):
        record["notice"] = None
    elif result.get("message"):
        record["notice"] = result["message"]
    if result.get("triggered"):
        delivered, problem = True, None
        provider = None
        try:
            provider = meeting_bot.get_provider()
            provider.send_chat(record["bot_id"], result["question"])
        except BotProviderError as exc:
            delivered, problem = False, str(exc)
        record["questions"].append(
            {
                "timestamp": result.get("timestamp", time.time()),
                "question": result["question"],
                "audience": result.get("audience", "teacher"),
                "source": result.get("source", "notes"),
                "follow_up": bool(result.get("follow_up")),
                "reason": result.get("reason"),
                "why": (result.get("agent") or {}).get("reason"),
                "delivered": delivered,
                "error": problem,
            }
        )
        if delivered and getattr(provider, "confirms_chat", False):
            # None until it is seen in the meeting (see _confirm_delivery).
            record["questions"][-1].update(
                confirmed=None, sent_text=provider.clean_chat(result["question"]), sent_at=time.time()
            )
        _save(record)
    _confirm_delivery(runtime)
    return result


def _note_current_speakers(runtime: MeetingRuntime) -> None:
    """While someone is still talking, keep telling the pacing gate so.
    Captions only arrive once finished, so without this a long sentence
    would look like silence and Alina would talk over it."""
    now = time.time()
    with _lock:
        for pid, (_, seen) in list(runtime.speaking.items()):
            if now - seen > config.SPEAKING_MAX_SECONDS:
                del runtime.speaking[pid]
        roles = {role for role, _ in runtime.speaking.values()}
    session_id = runtime.record["session_id"]
    if "student" in roles:
        session_manager.note_participant_activity(session_id)
    if "teacher" in roles:
        session_manager.note_teacher_speaking(session_id)


def _confirm_delivery(runtime: MeetingRuntime) -> None:
    """Attendee accepts a message even if Meet never shows it. A question is
    confirmed once it is seen in the chat; otherwise the teacher is told."""
    record, changed = runtime.record, False
    with _lock:
        for item in record["questions"]:
            if item.get("confirmed", True) is not None:
                continue
            if item["sent_text"] in runtime.echoes:
                runtime.echoes.remove(item["sent_text"])
                item["confirmed"], changed = True, True
            elif time.time() - item["sent_at"] > config.CHAT_CONFIRM_SECONDS:
                item["confirmed"], changed = False, True
                record["notice"] = "Couldn't confirm that the last question appeared in the Meet chat. Please check."
    if changed:
        _save(record)


def ask_now(meeting_id: str) -> Dict[str, Any]:
    """The teacher's "Ask now" button."""
    with _lock:
        runtime = ACTIVE.get(meeting_id)
    if runtime is None:
        raise MeetingError("Meeting not found or already ended.")
    if runtime.record["status"] != "in_call":
        raise MeetingError("Alina hasn't been let into the meeting yet.")
    result = step(meeting_id, force=True) or {}
    if not result.get("triggered"):
        # No message means another turn was already running.
        message = result.get("message") or "Alina is already working on a question."
        runtime.record["notice"] = message
    return runtime.record


def _run(meeting_id: str, stop_event: threading.Event) -> None:
    while not stop_event.wait(config.AGENT_TICK_SECONDS):
        try:
            step(meeting_id)
        except Exception:  # keep Alina alive through one bad turn
            log.exception("Alina's agent loop failed a turn for meeting %s", meeting_id)
        with _lock:
            if meeting_id not in ACTIVE:
                return


# --- Hearing the class ---


def _role(record: Dict[str, Any], participant: Optional[Participant]) -> str:
    """teacher | alina | student. Unknown speakers count as students, so a
    student's words are never stored by mistake."""
    if participant is None:
        return "student"
    name = (participant.name or "").strip().casefold()
    if name and name == record["alina_name"].casefold():
        return "alina"
    if participant.is_host:
        return "teacher"
    if name and name in {n.casefold() for n in record.get("teacher_names", [])}:
        return "teacher"
    return "student"


def handle_event(payload: Dict[str, Any]) -> Dict[str, Any]:
    """An event from the meeting bot (POST /bot/webhook)."""
    attendee = config.MEETING_BOT_PROVIDER == "attendee"
    event = attendee_bot.parse_event(payload) if attendee else meeting_bot.parse_event(payload)
    return deliver_event(event)


def deliver_event(event: BotEvent) -> Dict[str, Any]:
    """An event about a meeting, already parsed: from handle_event, or
    straight from a bot running in this process (browser_bot)."""
    with _lock:
        meeting_id = BOT_INDEX.get(event.bot_id or "")
        runtime = ACTIVE.get(meeting_id) if meeting_id else None
    if runtime is None:
        return {"handled": False}

    delivery_id = event.extra.get("delivery_id")
    if delivery_id and delivery_id in runtime.deliveries:
        return {"handled": True, "duplicate": True}
    result = _handle(runtime, event)
    if delivery_id:  # only once handled, so a failed one can be retried
        runtime.deliveries[delivery_id] = None
        while len(runtime.deliveries) > 2000:
            runtime.deliveries.popitem(last=False)
    return result


def _track_speaker(runtime: MeetingRuntime, event: BotEvent, role: str) -> None:
    pid = event.participant.id if event.participant else None
    if pid is None or role == "alina":
        return
    with _lock:
        if event.kind in ("speech_start", "speech_stop"):
            # A retried event can arrive after a newer one: ignore it.
            at = event.extra.get("at_ms")
            if isinstance(at, (int, float)):
                if at < runtime.speech_event_at.get(pid, float("-inf")):
                    return
                runtime.speech_event_at[pid] = at
            if event.kind == "speech_start":
                runtime.speaking[pid] = (role, time.time())
            else:
                runtime.speaking.pop(pid, None)
        elif event.kind == "transcript" and pid in runtime.speaking:
            runtime.speaking[pid] = (role, time.time())


def _handle(runtime: MeetingRuntime, event: BotEvent) -> Dict[str, Any]:
    if event.kind == "status":
        _apply_status(runtime, event)
        return {"handled": True}
    if event.kind == "problem":
        runtime.record["error"] = event.text
        _save(runtime.record)
        return {"handled": True}
    if event.kind not in ("transcript", "speech_on", "speech_start", "speech_stop", "chat"):
        return {"handled": False}

    session_id = runtime.record["session_id"]
    role = _role(runtime.record, event.participant)
    _track_speaker(runtime, event, role)
    try:
        if role == "alina":
            if event.kind == "chat":
                with _lock:
                    runtime.echoes.append(" ".join(event.text.split()))
                    del runtime.echoes[:-50]
        elif role == "teacher":
            if event.kind == "transcript" and event.text:
                session_manager.add_transcript(
                    session_id, event.text, utterance_id=event.extra.get("utterance_id")
                )
            elif event.kind in ("speech_start", "speech_stop"):
                session_manager.note_teacher_speaking(session_id)
        elif role == "student":
            # Human priority. Deliberately not the words: only "someone spoke".
            session_manager.note_participant_activity(session_id)
    except session_manager.SessionNotFound:
        return {"handled": False}
    return {"handled": True, "role": role}


def _apply_status(runtime: MeetingRuntime, event: BotEvent) -> None:
    status = event.status or ""
    if status in STATUS_MAP and event.extra.get("at"):
        # Deliveries can arrive out of order: an old "waiting room" must not
        # undo "in the call".
        try:
            at = datetime.fromisoformat(str(event.extra["at"]))
            if runtime.last_status_at is not None and at < runtime.last_status_at:
                return
            runtime.last_status_at = at
        except (ValueError, TypeError):
            pass
    if status in STATUS_MAP:
        runtime.record["status"] = STATUS_MAP[status]
        _save(runtime.record)
    elif status == "recording_permission_denied":
        _finish(runtime, "failed", "The host did not allow Alina to listen (recording permission denied).")
    elif status in ("call_ended", "done"):
        _finish(runtime, "ended")
    elif status == "fatal":
        message = event.extra.get("message") or f"The meeting bot failed ({event.sub_code or 'no reason given'})."
        _finish(runtime, "failed", message)


def simulate(meeting_id: str, speaker: str, text: str = "") -> Dict[str, Any]:
    """Development only: pretend someone spoke in a simulated meeting. Goes
    through the same handle_event() path as real Recall.ai events."""
    with _lock:
        runtime = ACTIVE.get(meeting_id)
    if runtime is None:
        raise MeetingError("Meeting not found or already ended.")
    if runtime.record["provider"] != "simulated":
        raise MeetingError("Simulation only works with MEETING_BOT_PROVIDER=simulated.")
    is_teacher = speaker == "teacher"
    participant = {
        "id": 1 if is_teacher else 2,
        "name": (runtime.record["teacher_names"] or ["Teacher"])[0] if is_teacher else "Student",
        "is_host": is_teacher,
    }
    if text:
        payload = {
            "event": "transcript.data",
            "data": {"data": {"words": [{"text": w} for w in text.split()], "participant": participant},
                     "bot": {"id": runtime.record["bot_id"]}},
        }
    else:
        payload = {
            "event": "participant_events.speech_on",
            "data": {"data": {"participant": participant}, "bot": {"id": runtime.record["bot_id"]}},
        }
    return handle_event(payload)


def check_webhook_signature(payload: Dict[str, Any], signature: Optional[str]) -> bool:
    """Attendee signs every event, and unsigned ones are refused. The other
    providers rely on the secret token in the URL."""
    if config.MEETING_BOT_PROVIDER != "attendee":
        return True
    try:
        return meeting_bot.get_provider().verify_signature(payload, signature)
    except BotProviderError as exc:
        log.error("Attendee events can't be verified: %s", exc)
        return False


def check_webhook_token(token: Optional[str]) -> bool:
    return bool(token) and secrets.compare_digest(token, webhook_token())
