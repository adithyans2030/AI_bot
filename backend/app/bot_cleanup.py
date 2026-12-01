"""Deletes what the meeting bot stored about a class, once the class is over.

A self-hosted Attendee keeps captions, chat and who joined until it is told
to delete them, and only allows that after its bot has left. So every
meeting is marked when Alina joins ("held"), queued when it ends
("pending"), and retried until Attendee confirms ("deleted"). The mark is
saved with the meeting, so a server restart can't make us forget one.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional

from . import config, meeting_bot, storage
from .meeting_bot import BotProviderError

log = logging.getLogger("bot_cleanup")

CHECK_SECONDS = 5
FIRST_WAIT_SECONDS = 10
MAX_WAIT_SECONDS = 600

_due: Dict[str, float] = {}  # meeting id -> when to try next
_lock = threading.Lock()
_thread: Optional[threading.Thread] = None


def enqueue(meeting_id: str) -> None:
    """Queue a finished meeting whose record is already saved as pending."""
    global _thread
    with _lock:
        _due.setdefault(meeting_id, 0.0)
        if config.AGENT_RUNNER_ENABLED and (_thread is None or not _thread.is_alive()):
            _thread = threading.Thread(target=_run, daemon=True, name="bot-cleanup")
            _thread.start()


def _run() -> None:
    while True:
        try:
            run_due()
        except Exception:
            log.exception("Deleting meeting-bot data failed a turn; it will be retried")
        time.sleep(CHECK_SECONDS)


def run_due(now: Optional[float] = None) -> None:
    now = now if now is not None else time.time()
    with _lock:
        ready = [meeting_id for meeting_id, at in _due.items() if at <= now]
    for meeting_id in ready:
        try:
            wait = _attempt(meeting_id)
        except Exception:  # one bad record must not block the others
            log.exception("Deleting meeting-bot data failed for meeting %s", meeting_id)
            wait = MAX_WAIT_SECONDS
        with _lock:
            if wait is None:
                _due.pop(meeting_id, None)
            else:
                _due[meeting_id] = now + wait


def _attempt(meeting_id: str) -> Optional[float]:
    """Seconds to wait before trying again, or None when finished."""
    record = storage.load_meeting(meeting_id)
    info: Dict[str, Any] = dict(record.get("bot_data") or {})
    if info.get("state") != "pending":
        return None
    info["attempts"] = int(info.get("attempts") or 0) + 1
    info["error"] = None
    try:
        info["state"] = _delete(record)
    except BotProviderError as exc:
        info["error"] = str(exc)
        log.error("Class data for meeting %s is not deleted yet: %s", meeting_id, exc)
    if info["state"] == "deleted":
        info["deleted_at"] = time.time()
    elif info["state"] == "not_found":
        info["error"] = "Attendee doesn't know this bot, so its data could not be checked or deleted."
        log.error("Class data for meeting %s: %s", meeting_id, info["error"])
    storage.save_meeting({**record, "bot_data": info})
    if info["state"] != "pending":
        return None
    return min(FIRST_WAIT_SECONDS * 2 ** min(info["attempts"] - 1, 10), MAX_WAIT_SECONDS)


def _delete(record: Dict[str, Any]) -> str:
    provider = meeting_bot.provider_named(record["provider"])
    bot_id = record["bot_id"]
    state = provider.bot_state(bot_id)
    if state is None:
        return "not_found"  # wrong server or project: never claim it was deleted
    if state == "data_deleted":
        return "deleted"
    if state in ("ended", "fatal_error"):
        provider.delete_data(bot_id)
        return "deleted"
    if state not in ("leaving", "post_processing"):
        provider.leave(bot_id)  # still in the call: the first request to leave didn't work
    return "pending"
