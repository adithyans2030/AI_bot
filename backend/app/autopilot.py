"""Alina's autopilot: she joins classes by herself, with nobody clicking
"Start meeting", and leaves when they are over.

Where classes come from (both can be used at once):

1. Alina's Google Calendar. The teacher invites Alina's Google account to
   the class's Calendar event, like inviting a TA. The app reads her calendar
   through its secret iCal address (ALINA_CALENDAR_ICS_URL), so no Google
   API setup is needed. Repeating classes, cancelled single classes and
   moved ones are all handled. The event needs a Google Meet link, and has
   to say which course it is, in this order:
     - a tag in its title or description: "[course 2]"
     - one of a course's calendar keywords (course settings), e.g. "CS302"
     - else AUTOPILOT_DEFAULT_COURSE, if set.
2. A weekly timetable saved in a course's settings, e.g.
   [{"day": "mon", "start": "10:00", "minutes": 60}], with the course's
   saved Meet link.

Every AUTOPILOT_POLL_SECONDS the autopilot looks at the classes on now
(from AUTOPILOT_JOIN_EARLY_SECONDS before the start until the end) and
starts Alina in any that doesn't have her yet. If she couldn't get in, it
tries again a little later, a few times, while the class is still on. It
doesn't try again if someone in the meeting declined or removed her.
She leaves AUTOPILOT_LEAVE_AFTER_END_MINUTES after the class's end time,
or earlier if the call ends or she is left on her own (browser_bot).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any, Dict, List, Optional

import httpx

from . import alina, config, storage
from .auth import User

log = logging.getLogger("autopilot")

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
COURSE_TAG = re.compile(r"\[\s*course[\s:=#]*([A-Za-z0-9_-]{1,64})\s*\]", re.I)
MEET_LINK = re.compile(r"https://meet\.google\.com/[a-z]{3,4}-[a-z]{4}-[a-z]{3,4}", re.I)
# Someone in the meeting chose not to have Alina: don't knock again.
NOT_WANTED = re.compile(r"declined|removed", re.I)


@dataclass
class ClassSlot:
    course_id: str
    meeting_url: str
    start: datetime  # timezone-aware
    end: datetime
    title: str
    source: str  # "calendar" | "timetable"

    @property
    def key(self) -> str:
        return f"{self.source}:{self.course_id}:{self.start.isoformat()}"

    @property
    def minutes(self) -> int:
        return max(10, min(300, int((self.end - self.start).total_seconds() // 60)))


def local_tz() -> tzinfo:
    if config.AUTOPILOT_TIMEZONE:
        from zoneinfo import ZoneInfo

        return ZoneInfo(config.AUTOPILOT_TIMEZONE)
    return datetime.now().astimezone().tzinfo


# --- Courses ---


def all_course_settings() -> List[Dict[str, Any]]:
    if not config.COURSES_DIR.exists():
        return []
    found = []
    for path in sorted(config.COURSES_DIR.glob("*.json")):
        try:
            found.append(storage.load_course_settings(path.stem))
        except (ValueError, OSError):
            continue
    return found


def course_for_event(text: str, courses: List[Dict[str, Any]]) -> Optional[str]:
    tag = COURSE_TAG.search(text)
    if tag:
        return tag.group(1)
    lowered = text.casefold()
    for settings in courses:
        for keyword in settings.get("calendar_keywords") or []:
            if keyword.strip() and keyword.strip().casefold() in lowered:
                return str(settings["course_id"])
    return config.AUTOPILOT_DEFAULT_COURSE or None


# --- Source 1: Alina's calendar ---


def calendar_classes(ics_text: str, window_start: datetime, window_end: datetime,
                     courses: List[Dict[str, Any]]) -> List[ClassSlot]:
    import icalendar
    import recurring_ical_events

    calendar = icalendar.Calendar.from_ical(ics_text)
    slots = []
    for event in recurring_ical_events.of(calendar).between(window_start, window_end):
        if str(event.get("STATUS", "")).upper() == "CANCELLED":
            continue
        start, end = event.get("DTSTART"), event.get("DTEND")
        if start is None or not isinstance(start.dt, datetime):
            continue  # all-day events aren't classes
        start_dt = start.dt if start.dt.tzinfo else start.dt.replace(tzinfo=local_tz())
        if end is not None and isinstance(end.dt, datetime):
            end_dt = end.dt if end.dt.tzinfo else end.dt.replace(tzinfo=local_tz())
        else:
            end_dt = start_dt + timedelta(minutes=config.CLASS_LENGTH_MINUTES)
        title = str(event.get("SUMMARY", "")).strip()
        text = " ".join(str(event.get(k, "")) for k in ("SUMMARY", "DESCRIPTION", "LOCATION", "X-GOOGLE-CONFERENCE"))
        link = MEET_LINK.search(str(event.get("X-GOOGLE-CONFERENCE", ""))) or MEET_LINK.search(text)
        course_id = course_for_event(text, courses)
        if not link or not course_id:
            log.info("Calendar event %r skipped: %s", title, "no Meet link" if not link else "no course")
            continue
        slots.append(ClassSlot(course_id, link.group(0), start_dt, end_dt, title, "calendar"))
    return slots


# --- Source 2: weekly timetables ---


def parse_timetable(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Checks and normalises a timetable; raises ValueError with a reason."""
    clean = []
    for row in rows:
        day = str(row.get("day", "")).strip().lower()[:3]
        if day not in DAYS:
            raise ValueError(f"Unknown day: {row.get('day')!r} (use mon..sun)")
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(row.get("start", "")).strip())
        if not match:
            raise ValueError(f"Start time must look like 10:00, got {row.get('start')!r}")
        minutes = int(row.get("minutes", 60))
        if not 10 <= minutes <= 300:
            raise ValueError("A class must be 10 to 300 minutes long.")
        clean.append({"day": day, "start": f"{int(match.group(1)):02d}:{match.group(2)}", "minutes": minutes})
    return clean


def timetable_classes(settings: Dict[str, Any], window_start: datetime, window_end: datetime) -> List[ClassSlot]:
    rows, link = settings.get("timetable") or [], settings.get("meet_url")
    if not rows or not link:
        return []
    tz = local_tz()
    slots = []
    first: date = window_start.astimezone(tz).date() - timedelta(days=1)
    for offset in range((window_end - window_start).days + 3):
        day = first + timedelta(days=offset)
        for row in rows:
            if DAYS[day.weekday()] != row["day"]:
                continue
            hour, minute = map(int, row["start"].split(":"))
            start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
            end = start + timedelta(minutes=int(row["minutes"]))
            if end > window_start and start < window_end:
                title = f"Course {settings['course_id']} ({row['day']} {row['start']})"
                slots.append(ClassSlot(str(settings["course_id"]), link, start, end, title, "timetable"))
    return slots


# --- The autopilot ---


class Autopilot:
    def __init__(self, http: Optional[httpx.Client] = None):
        self.http = http or httpx.Client(timeout=20, follow_redirects=True)
        self.lock = threading.Lock()
        self.ics_text: Optional[str] = None
        self.ics_fetched_at: Optional[float] = None
        self.ics_error: Optional[str] = None
        self.attempts: Dict[str, Dict[str, Any]] = {}  # slot key -> attempts, meeting id, done
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

    # Calendar, fetched at most every AUTOPILOT_CALENDAR_REFRESH_SECONDS.
    def _calendar_text(self, now: float) -> Optional[str]:
        url = config.ALINA_CALENDAR_ICS_URL
        if not url:
            return None
        fresh = self.ics_fetched_at and now - self.ics_fetched_at < config.AUTOPILOT_CALENDAR_REFRESH_SECONDS
        if not fresh:
            self.ics_fetched_at = now
            try:
                response = self.http.get(url)
                response.raise_for_status()
                self.ics_text, self.ics_error = response.text, None
            except httpx.HTTPError as exc:
                # Keep the last good copy; say what's wrong (never the URL: it's a secret).
                self.ics_error = f"Could not read Alina's calendar ({type(exc).__name__})."
                log.warning(self.ics_error)
        return self.ics_text

    def classes(self, now: datetime, days_ahead: float = 1) -> List[ClassSlot]:
        window_start, window_end = now - timedelta(hours=6), now + timedelta(days=days_ahead)
        courses = all_course_settings()
        slots: List[ClassSlot] = []
        ics = self._calendar_text(now.timestamp())
        if ics:
            try:
                slots += calendar_classes(ics, window_start, window_end, courses)
            except Exception as exc:  # a malformed calendar mustn't stop the timetables
                self.ics_error = f"Alina's calendar could not be read: {exc}"
                log.warning(self.ics_error)
        for settings in courses:
            slots += timetable_classes(settings, window_start, window_end)
        return sorted(slots, key=lambda s: s.start)

    def tick(self, now: Optional[datetime] = None) -> List[str]:
        """One look at the timetable. Returns what it did (for logs and tests)."""
        now = now or datetime.now(local_tz())
        done: List[str] = []
        with self.lock:
            slots = self.classes(now)
            done += self._leave_finished(now)
            for slot in slots:
                joining_opens = slot.start - timedelta(seconds=config.AUTOPILOT_JOIN_EARLY_SECONDS)
                if joining_opens <= now < slot.end:
                    action = self._maybe_join(slot, now)
                    if action:
                        done.append(action)
        return done

    def _maybe_join(self, slot: ClassSlot, now: datetime) -> Optional[str]:
        state = self.attempts.setdefault(slot.key, {"attempts": 0, "last": None, "meeting_id": None, "done": False})
        if state["done"] or alina.active_meeting_for_course(slot.course_id) is not None:
            return None
        if state["meeting_id"]:
            record = alina.get_meeting(state["meeting_id"]) or {}
            if record.get("status") == "ended":
                state["done"] = True  # she was in and the call ended, or she was left alone
                return None
            if NOT_WANTED.search(record.get("error") or ""):
                state["done"] = True
                return None
        if state["attempts"] >= config.AUTOPILOT_MAX_ATTEMPTS:
            return None
        if state["last"] and now.timestamp() - state["last"] < config.AUTOPILOT_RETRY_SECONDS:
            return None
        if now >= slot.end - timedelta(minutes=5):
            return None  # not worth joining for the last few minutes
        state["attempts"] += 1
        state["last"] = now.timestamp()
        user = User(sub="autopilot", name="Alina autopilot", is_staff=True, course_id=slot.course_id,
                    course_title=None, authenticated=False)
        try:
            record = alina.start_meeting(
                slot.course_id, user, meeting_url=slot.meeting_url, class_minutes=slot.minutes,
                started_by="autopilot", class_ends_at=slot.end.timestamp(),
            )
        except alina.MeetingError as exc:
            log.warning("Autopilot could not start Alina for %s: %s", slot.title, exc)
            return f"failed: {slot.key}: {exc}"
        state["meeting_id"] = record["id"]
        log.warning("Autopilot: Alina is joining %s (course %s)", slot.title, slot.course_id)
        return f"joined: {slot.key}"

    def _leave_finished(self, now: datetime) -> List[str]:
        """Alina leaves classes the autopilot started once their time is up."""
        left = []
        grace = config.AUTOPILOT_LEAVE_AFTER_END_MINUTES * 60
        for record in list(alina.live_meetings()):
            ends_at = record.get("class_ends_at")
            if record.get("started_by") == "autopilot" and ends_at and now.timestamp() >= ends_at + grace:
                alina.stop_meeting(record["id"])
                left.append(f"left: {record['id']}")
        return left

    def overview(self, course_id: Optional[str] = None, days_ahead: float = 7) -> Dict[str, Any]:
        now = datetime.now(local_tz())
        with self.lock:
            slots = self.classes(now, days_ahead=days_ahead)
            items = []
            for slot in slots:
                if slot.end < now or (course_id and slot.course_id != course_id):
                    continue
                state = self.attempts.get(slot.key) or {}
                items.append({
                    "course_id": slot.course_id, "title": slot.title, "source": slot.source,
                    "start": slot.start.isoformat(), "end": slot.end.isoformat(),
                    "on_now": slot.start <= now < slot.end,
                    "attempts": state.get("attempts", 0), "meeting_id": state.get("meeting_id"),
                })
        return {
            "enabled": config.AUTOPILOT_ENABLED,
            "calendar": {
                "configured": bool(config.ALINA_CALENDAR_ICS_URL),
                "read_at": self.ics_fetched_at,
                "error": self.ics_error,
            },
            "classes": items[:50],
        }

    # Background loop.
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="alina-autopilot", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        log.warning("Alina's autopilot is on")
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("Autopilot tick failed")
            if self.stop_event.wait(config.AUTOPILOT_POLL_SECONDS):
                return


AUTOPILOT = Autopilot()
