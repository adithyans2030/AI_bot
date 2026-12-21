"""API for each subject's page in the LMS, and the meeting-bot webhook.

The subject page (opened from the course in Moodle) uses these to show the
course's notes and meeting link, start the meeting with Alina, and follow
or stop her. A signed-in teacher can only reach their own course; when
auth is off (local development) any course id works.

Note: Moodle's LTI 1.3 launch sends the course id as the context id, so
the course id from sign-in is the same id the Moodle web services use.
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from . import alina, auth, autopilot, config, course_sync, session_manager, storage
from .auth import User, require_teacher
from .moodle import MoodleError

router = APIRouter(tags=["lms"])


class CourseSettingsRequest(BaseModel):
    meet_url: Optional[str] = None
    class_minutes: Optional[int] = Field(default=None, ge=10, le=300)
    # Meet display names of the course's teachers, if the host flag isn't
    # enough to tell them apart (e.g. a co-teacher who isn't the host).
    teacher_names: Optional[List[str]] = None
    # Autopilot: the course's weekly classes, e.g.
    # [{"day": "mon", "start": "10:00", "minutes": 60}] (needs meet_url) ...
    timetable: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=30)
    # ... and words that mark this course's events in Alina's calendar.
    calendar_keywords: Optional[List[str]] = Field(default=None, max_length=10)
    # Common-mistake checks (misconception questions): off unless switched on.
    misconception_questions: Optional[bool] = None


class StartMeetingRequest(BaseModel):
    meet_url: Optional[str] = None  # defaults to the course's saved link
    class_minutes: Optional[int] = Field(default=None, ge=10, le=300)
    # Use this saved unit's notes instead of syncing from Moodle.
    unit_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class SimulateRequest(BaseModel):
    speaker: Literal["teacher", "student"]
    text: str = ""


def _course(course_id: str, user: User) -> str:
    try:
        storage.course_settings_path(course_id)  # validates the id
    except ValueError:
        raise HTTPException(400, "Invalid course id")
    if user.authenticated and user.course_id != course_id:
        raise HTTPException(404, "Course not found")
    return course_id


def _meeting(meeting_id: str, user: User) -> dict:
    record = alina.get_meeting(meeting_id)
    # A class Alina joined by herself (autopilot) belongs to its course's
    # teachers rather than to whoever started it.
    joined_alone = record is not None and record.get("started_by") == "autopilot"
    visible = record is not None and (
        auth.can_see_session(user, record) or (joined_alone and user.course_id == record["course_id"])
    )
    if not visible:
        raise HTTPException(404, "Meeting not found")
    return record


# --- The subject page ---


@router.get("/lms/courses/{course_id}")
def course_page(course_id: str, user: User = Depends(require_teacher)):
    """Everything the subject page shows: notes synced from Moodle, the
    saved meeting link, and whether Alina is in a meeting right now."""
    _course(course_id, user)
    active = alina.active_meeting_for_course(course_id)
    return {
        "course_id": course_id,
        "settings": storage.load_course_settings(course_id),
        "notes": course_sync.course_summary(course_id),
        "active_meeting": alina.public_view(active) if active else None,
        "alina_name": config.ALINA_NAME,
        "moodle_configured": bool(config.MOODLE_URL and config.MOODLE_WS_TOKEN),
        "meeting_bot_provider": config.MEETING_BOT_PROVIDER,
        # Used while the course hasn't chosen (settings.misconception_questions).
        "misconception_questions_default": config.MISCONCEPTION_QUESTIONS,
    }


@router.put("/lms/courses/{course_id}/settings")
def update_course_settings(course_id: str, req: CourseSettingsRequest, user: User = Depends(require_teacher)):
    _course(course_id, user)
    settings = storage.load_course_settings(course_id)
    if req.meet_url is not None:
        try:
            settings["meet_url"] = alina.validate_meeting_url(req.meet_url)
        except alina.MeetingError as exc:
            raise HTTPException(400, str(exc))
    if req.class_minutes is not None:
        settings["class_minutes"] = req.class_minutes
    if req.teacher_names is not None:
        settings["teacher_names"] = [n.strip() for n in req.teacher_names if n.strip()]
    if req.timetable is not None:
        try:
            settings["timetable"] = autopilot.parse_timetable(req.timetable)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc))
        if settings["timetable"] and not settings.get("meet_url"):
            raise HTTPException(400, "Save the course's Google Meet link too: Alina joins the timetable's classes there.")
    if req.calendar_keywords is not None:
        settings["calendar_keywords"] = [k.strip()[:60] for k in req.calendar_keywords if k.strip()]
    if req.misconception_questions is not None:
        settings["misconception_questions"] = req.misconception_questions
    storage.save_course_settings(course_id, settings)
    if req.misconception_questions is not None:
        # Takes effect in a class that is already running, too.
        active = alina.active_meeting_for_course(course_id)
        if active is not None:
            try:
                session_manager.set_misconceptions(active["session_id"], req.misconception_questions)
            except session_manager.SessionNotFound:
                pass
    return settings


@router.get("/lms/autopilot")
def autopilot_overview(user: User = Depends(require_teacher)):
    """The classes Alina will join by herself in the next 7 days (a signed-in
    teacher sees only their own course's)."""
    return autopilot.AUTOPILOT.overview(course_id=user.course_id if user.authenticated else None)


@router.post("/lms/courses/{course_id}/sync")
def sync_course_notes(course_id: str, force: bool = False, user: User = Depends(require_teacher)):
    """Pull the course's notes from its Moodle page now (also done
    automatically when a meeting starts)."""
    _course(course_id, user)
    try:
        return course_sync.sync_course(course_id, user.course_title, force=force)
    except MoodleError as exc:
        raise HTTPException(502, str(exc))


@router.post("/lms/courses/{course_id}/meetings")
def start_meeting(course_id: str, req: StartMeetingRequest, user: User = Depends(require_teacher)):
    """The subject page's "Start meeting": Alina loads the notes from
    Moodle (or the chosen saved unit) and joins the class."""
    _course(course_id, user)
    if req.unit_id:
        # 404 for another course's unit too, so ids can't be probed.
        if not storage.unit_exists(req.unit_id) or not auth.can_see_course_item(
            user, storage.load_unit(req.unit_id).get("course_id")
        ):
            raise HTTPException(404, "Unit not found")
    try:
        record = alina.start_meeting(
            course_id,
            user,
            meeting_url=req.meet_url,
            class_minutes=req.class_minutes,
            course_name=user.course_title,
            unit_id=req.unit_id,
        )
    except alina.MeetingError as exc:
        raise HTTPException(400, str(exc))
    return alina.public_view(record)


@router.get("/lms/meetings/{meeting_id}")
def meeting_status(meeting_id: str, user: User = Depends(require_teacher)):
    return alina.public_view(_meeting(meeting_id, user))


@router.post("/lms/meetings/{meeting_id}/stop")
def stop_meeting(meeting_id: str, user: User = Depends(require_teacher)):
    _meeting(meeting_id, user)
    try:
        return alina.public_view(alina.stop_meeting(meeting_id))
    except alina.MeetingError as exc:
        raise HTTPException(404, str(exc))


@router.post("/lms/meetings/{meeting_id}/ask")
def ask_now(meeting_id: str, user: User = Depends(require_teacher)):
    """The teacher's "Ask now": Alina asks a question straight away."""
    _meeting(meeting_id, user)
    try:
        return alina.public_view(alina.ask_now(meeting_id))
    except alina.MeetingError as exc:
        raise HTTPException(400, str(exc))


@router.post("/lms/meetings/{meeting_id}/simulate")
def simulate_speech(meeting_id: str, req: SimulateRequest, user: User = Depends(require_teacher)):
    """Development only (MEETING_BOT_PROVIDER=simulated): pretend the
    teacher said something, or a student spoke."""
    _meeting(meeting_id, user)
    try:
        return alina.simulate(meeting_id, req.speaker, req.text)
    except alina.MeetingError as exc:
        raise HTTPException(400, str(exc))


# --- Meeting-bot webhook (called by Recall.ai or Attendee, not by browsers) ---


@router.post("/bot/webhook")
async def bot_webhook(request: Request, token: Optional[str] = None):
    """Live transcript, participant and status events from the meeting bot.
    The URL carries a secret token; anything else is rejected."""
    if not alina.check_webhook_token(token):
        raise HTTPException(401, "Invalid webhook token")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "Expected JSON")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Expected a JSON object")
    if not alina.check_webhook_signature(payload, request.headers.get("x-webhook-signature")):
        raise HTTPException(401, "Invalid webhook signature")
    return alina.handle_event(payload)
