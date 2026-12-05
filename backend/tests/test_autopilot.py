"""Alina's autopilot: classes from her calendar and from course timetables,
joined by herself, once, and left when they are over."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import alina, autopilot, config, storage
from app.autopilot import Autopilot, calendar_classes, parse_timetable, timetable_classes
from app.main import app

from tests.fake_moodle import COURSE_ID
from tests.test_alina import _cleanup, setup  # noqa: F401  (fixture)

client = TestClient(app)
MEET = "https://meet.google.com/abc-defg-hij"
TZ = autopilot.local_tz()
MONDAY = datetime(2026, 12, 7, tzinfo=TZ)  # a Monday


def _ics(*events: str) -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def _event(uid, start, end, summary, extra=""):
    return (
        f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20261201T000000Z\r\n"
        f"DTSTART;TZID=Asia/Kolkata:{start}\r\nDTEND;TZID=Asia/Kolkata:{end}\r\n"
        f"SUMMARY:{summary}\r\n{extra}END:VEVENT\r\n"
    )


WEEKLY = _event(
    "net", "20261207T100000", "20261207T110000", "Computer Networks lecture",
    "RRULE:FREQ=WEEKLY;BYDAY=MO\r\nEXDATE;TZID=Asia/Kolkata:20261214T100000\r\n"
    "X-GOOGLE-CONFERENCE:https://meet.google.com/abc-defg-hij\r\n"
    "DESCRIPTION:Unit 3 [course 2]\r\n",
)


def test_weekly_calendar_class_with_a_cancelled_week():
    slots = calendar_classes(_ics(WEEKLY), MONDAY, MONDAY + timedelta(days=21), [])
    starts = [s.start.strftime("%m-%d %H:%M") for s in slots]
    assert starts == ["12-07 10:00", "12-21 10:00"], "weekly, minus the cancelled 14th"
    assert {s.course_id for s in slots} == {"2"} and slots[0].meeting_url == MEET
    assert slots[0].minutes == 60 and slots[0].source == "calendar"


def test_calendar_events_need_a_meet_link_and_a_course():
    no_link = _event("a", "20261208T090000", "20261208T100000", "Staff meeting [course 2]")
    no_course = _event("b", "20261208T110000", "20261208T120000", "Lunch",
                       "DESCRIPTION:Join with Google Meet: https://meet.google.com/xyz-abcd-efg\r\n")
    by_keyword = _event("c", "20261208T140000", "20261208T150000", "CS302 tutorial",
                        "DESCRIPTION:Join with Google Meet: https://meet.google.com/xyz-abcd-efg\r\n")
    courses = [{"course_id": "2", "calendar_keywords": ["CS302"]}]
    slots = calendar_classes(_ics(no_link, no_course, by_keyword), MONDAY, MONDAY + timedelta(days=2), courses)
    assert [(s.title, s.course_id) for s in slots] == [("CS302 tutorial", "2")]


def test_default_course_for_untagged_events(monkeypatch):
    monkeypatch.setattr(config, "AUTOPILOT_DEFAULT_COURSE", "2")
    untagged = _event("d", "20261208T110000", "20261208T120000", "Networks",
                      "DESCRIPTION:https://meet.google.com/xyz-abcd-efg\r\n")
    assert [s.course_id for s in calendar_classes(_ics(untagged), MONDAY, MONDAY + timedelta(days=2), [])] == ["2"]


def test_timetable_is_checked_and_expanded():
    rows = parse_timetable([{"day": "Monday", "start": "9:05", "minutes": 50}, {"day": "thu", "start": "14:00"}])
    assert rows == [{"day": "mon", "start": "09:05", "minutes": 50}, {"day": "thu", "start": "14:00", "minutes": 60}]
    for bad in ({"day": "funday", "start": "10:00"}, {"day": "mon", "start": "25:00"}, {"day": "mon", "start": "10:00", "minutes": 5}):
        with pytest.raises(ValueError):
            parse_timetable([bad])
    slots = timetable_classes({"course_id": "2", "meet_url": MEET, "timetable": rows}, MONDAY, MONDAY + timedelta(days=7))
    assert [s.start.strftime("%a %H:%M") for s in slots] == ["Mon 09:05", "Thu 14:00"]
    assert timetable_classes({"course_id": "2", "timetable": rows}, MONDAY, MONDAY + timedelta(days=7)) == []


@pytest.fixture
def course_timetable(setup):  # noqa: F811
    storage.save_course_settings(COURSE_ID, {
        "meet_url": MEET, "timetable": [{"day": "mon", "start": "10:00", "minutes": 60}],
    })
    pilot = Autopilot()
    yield pilot
    for record in storage.list_meetings():
        if record.get("course_id") == COURSE_ID:
            _cleanup(record)


def test_joins_a_timetabled_class_once_and_leaves_after_it(course_timetable):
    pilot = course_timetable
    assert pilot.tick(MONDAY.replace(hour=9, minute=50)) == [], "too early"
    actions = pilot.tick(MONDAY.replace(hour=9, minute=59, second=30))  # a minute early is fine
    assert len(actions) == 1 and actions[0].startswith("joined")
    meeting = alina.active_meeting_for_course(COURSE_ID)
    assert meeting["started_by"] == "autopilot" and meeting["meeting_url"] == MEET
    assert pilot.tick(MONDAY.replace(hour=10, minute=20)) == [], "already in"
    assert pilot.tick(MONDAY.replace(hour=11, minute=6)) == [f"left: {meeting['id']}"]
    assert alina.active_meeting_for_course(COURSE_ID) is None
    assert pilot.tick(MONDAY.replace(hour=11, minute=7)) == []


def test_retries_if_she_was_not_let_in_but_not_if_declined(course_timetable):
    pilot = course_timetable
    pilot.tick(MONDAY.replace(hour=10, minute=0))
    first = alina.active_meeting_for_course(COURSE_ID)
    alina._finish(alina.ACTIVE[first["id"]], "failed", "Nobody let Alina in.")
    assert pilot.tick(MONDAY.replace(hour=10, minute=1)) == [], "waits before trying again"
    assert pilot.tick(MONDAY.replace(hour=10, minute=3))[0].startswith("joined")

    second = alina.active_meeting_for_course(COURSE_ID)
    alina._finish(alina.ACTIVE[second["id"]], "failed", "Someone in the meeting declined or removed Alina.")
    assert pilot.tick(MONDAY.replace(hour=10, minute=10)) == [], "not wanted: no more knocking"


def test_a_class_the_teacher_already_started_is_left_alone(course_timetable):
    client.put(f"/lms/courses/{COURSE_ID}/settings", json={"meet_url": MEET})
    started = client.post(f"/lms/courses/{COURSE_ID}/meetings", json={}).json()
    assert course_timetable.tick(MONDAY.replace(hour=10, minute=5)) == []
    assert course_timetable.tick(MONDAY.replace(hour=11, minute=30)) == [], "she only leaves classes she joined herself"
    alina.stop_meeting(started["id"])


def test_settings_api_checks_the_timetable_and_lists_classes(setup):  # noqa: F811
    bad = client.put(f"/lms/courses/{COURSE_ID}/settings", json={"timetable": [{"day": "xyz", "start": "10:00"}]})
    assert bad.status_code == 400
    no_link = client.put(f"/lms/courses/{COURSE_ID}/settings",
                         json={"timetable": [{"day": "mon", "start": "10:00"}]})
    assert no_link.status_code == 400 and "Meet link" in no_link.json()["detail"]
    ok = client.put(f"/lms/courses/{COURSE_ID}/settings", json={
        "meet_url": MEET, "timetable": [{"day": "wed", "start": "11:30", "minutes": 45}], "calendar_keywords": ["CS302"],
    })
    assert ok.status_code == 200 and ok.json()["timetable"][0]["start"] == "11:30"
    overview = client.get("/lms/autopilot").json()
    mine = [c for c in overview["classes"] if c["course_id"] == COURSE_ID]
    assert mine and all(c["source"] == "timetable" for c in mine)
    assert overview["calendar"]["configured"] is False
