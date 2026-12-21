"""Local JSON-file storage for unit material and session logs. No database."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

from . import config

config.UNITS_DIR.mkdir(parents=True, exist_ok=True)
config.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    # On Windows, a sync client (OneDrive) or antivirus can hold the target
    # file open for a moment, and the atomic replace then fails with
    # "Access is denied". Seen in practice with this repo inside OneDrive.
    # Retry briefly rather than crash the request (e.g. a live tick).
    for attempt in range(6):
        try:
            tmp_path.replace(path)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


def _read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# --- Unit concept lists (student_model.py) ---

def concepts_path(unit_id: str) -> Path:
    return config.CONCEPTS_DIR / f"{_safe_id(unit_id)}.json"


def load_concepts(unit_id: str) -> Dict[str, Any]:
    path = concepts_path(unit_id)
    try:
        return _read_json(path) if path.exists() else {}
    except (OSError, ValueError):
        return {}  # a broken cache is just listed again


def save_concepts(unit_id: str, data: Dict[str, Any]) -> None:
    config.CONCEPTS_DIR.mkdir(parents=True, exist_ok=True)
    _write_json(concepts_path(unit_id), data)


# --- Alina's memory across classes (course_memory.py) ---

def memory_path(course_key: str) -> Path:
    return config.MEMORY_DIR / f"{_safe_id(course_key)}.json"


def load_memory(course_key: str) -> Dict[str, Any]:
    path = memory_path(course_key)
    try:
        data = _read_json(path) if path.exists() else {}
    except (OSError, ValueError):
        return {}  # a broken file: Alina starts afresh
    return data if isinstance(data, dict) else {}


def save_memory(course_key: str, data: Dict[str, Any]) -> None:
    config.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    _write_json(memory_path(course_key), data)


# --- Units ---

def unit_path(unit_id: str) -> Path:
    return config.UNITS_DIR / f"{unit_id}.json"


def save_unit(unit: Dict[str, Any]) -> None:
    _write_json(unit_path(unit["id"]), unit)


def load_unit(unit_id: str) -> Dict[str, Any]:
    return _read_json(unit_path(unit_id))


def unit_exists(unit_id: str) -> bool:
    return unit_path(unit_id).exists()


def list_units() -> List[Dict[str, Any]]:
    units = []
    for path in sorted(config.UNITS_DIR.glob("*.json")):
        data = _read_json(path)
        units.append(
            {
                "id": data["id"],
                "name": data["name"],
                "num_chunks": len(data["chunks"]),
                # Moodle course the unit belongs to (None for units made
                # with auth off) — used to scope what each teacher sees.
                "course_id": data.get("course_id"),
            }
        )
    return units


# --- Sessions ---

def session_path(session_id: str) -> Path:
    return config.SESSIONS_DIR / f"{session_id}.json"


def save_session(session: Dict[str, Any]) -> None:
    _write_json(session_path(session["id"]), session)


def load_session(session_id: str) -> Dict[str, Any]:
    return _read_json(session_path(session_id))


def session_exists(session_id: str) -> bool:
    return session_path(session_id).exists()


# --- Course settings (e.g. the course's Google Meet link) ---

def _safe_id(value: str) -> str:
    """Ids become file names: allow only letters, digits, '-' and '_'."""
    value = str(value)
    if not value or not all(ch.isalnum() or ch in "-_" for ch in value):
        raise ValueError(f"Invalid id: {value!r}")
    return value


def course_settings_path(course_id: str) -> Path:
    return config.COURSES_DIR / f"{_safe_id(course_id)}.json"


def load_course_settings(course_id: str) -> Dict[str, Any]:
    path = course_settings_path(course_id)
    return _read_json(path) if path.exists() else {"course_id": str(course_id)}


def save_course_settings(course_id: str, settings: Dict[str, Any]) -> None:
    config.COURSES_DIR.mkdir(parents=True, exist_ok=True)
    _write_json(course_settings_path(course_id), {**settings, "course_id": str(course_id)})


# --- Meetings (Alina's visits to a live class) ---

def meeting_path(meeting_id: str) -> Path:
    return config.MEETINGS_DIR / f"{_safe_id(meeting_id)}.json"


def save_meeting(meeting: Dict[str, Any]) -> None:
    config.MEETINGS_DIR.mkdir(parents=True, exist_ok=True)
    _write_json(meeting_path(meeting["id"]), meeting)


def load_meeting(meeting_id: str) -> Dict[str, Any]:
    return _read_json(meeting_path(meeting_id))


def list_meetings() -> List[Dict[str, Any]]:
    meetings = []
    for path in sorted(config.MEETINGS_DIR.glob("*.json")):
        try:
            meetings.append(_read_json(path))
        except (OSError, ValueError):
            continue  # one unreadable file must not hide the others
    return meetings


def meeting_exists(meeting_id: str) -> bool:
    try:
        return meeting_path(meeting_id).exists()
    except ValueError:
        return False
