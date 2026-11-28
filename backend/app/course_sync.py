"""Build a course's retrieval index straight from its Moodle page.

One Moodle course becomes one "unit" (id moodle-<course_id>) whose chunks
come from the files and text the teacher already put on the course page:

  - File resources and folders: PDF, PowerPoint, Word, HTML, text
  - Pages (mod_page) and labels (text shown on the course page)
  - Section summaries

Hidden items (not visible to students) are skipped, so unreleased
material such as answer keys never reaches Alina. Each chunk remembers
which section and file it came from.

Re-syncing is cheap when nothing changed: a fingerprint of every file's
URL, size and modified time is compared before anything is downloaded.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

from . import documents, ingestion, storage
from .moodle import MoodleClient, MoodleError

FILE_MODULES = {"resource", "folder", "page"}


@dataclass
class Material:
    section: str
    activity: str
    name: str  # file name, or the activity name for inline text
    kind: str  # "file" | "label" | "section_summary"
    url: Optional[str] = None
    timemodified: int = 0
    filesize: int = 0
    text: Optional[str] = None  # inline text (labels, section summaries)


def course_unit_id(course_id: str) -> str:
    return f"moodle-{course_id}"


def _visible(item: Dict[str, Any]) -> bool:
    return item.get("visible", 1) not in (0, False) and item.get("uservisible", True) is not False


def list_materials(contents: List[Dict[str, Any]]) -> List[Material]:
    """Everything readable on the course page, in course order."""
    materials: List[Material] = []
    for section in contents:
        if not _visible(section):
            continue
        section_name = section.get("name") or f"Section {section.get('section', '')}".strip()
        summary = documents.html_to_text(section.get("summary") or "")
        if summary:
            materials.append(Material(section_name, section_name, "Section summary", "section_summary", text=summary))

        for module in section.get("modules", []):
            if not _visible(module):
                continue
            modname, activity = module.get("modname"), module.get("name") or "Untitled"
            if modname == "label":
                text = documents.html_to_text(module.get("description") or "")
                if text:
                    materials.append(Material(section_name, activity, activity, "label", text=text))
                continue
            if modname not in FILE_MODULES:
                continue  # quizzes, forums, assignments, links: not course notes
            for content in module.get("contents", []):
                filename = content.get("filename") or ""
                if content.get("type") != "file" or not documents.is_supported(filename):
                    continue
                materials.append(
                    Material(
                        section=section_name,
                        activity=activity,
                        name=filename,
                        kind="file",
                        url=content.get("fileurl"),
                        timemodified=int(content.get("timemodified") or 0),
                        filesize=int(content.get("filesize") or 0),
                    )
                )
    return materials


def _fingerprint(materials: List[Material]) -> str:
    key = [
        (m.kind, m.section, m.name, m.url, m.timemodified, m.filesize, m.text)
        for m in materials
    ]
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode("utf-8")).hexdigest()


def sync_course(
    course_id: str,
    course_name: Optional[str] = None,
    client: Optional[MoodleClient] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Pull the course's notes from Moodle and (re)build its unit.

    Returns a summary: unit id, materials used, materials skipped (with the
    reason), chunk count, and whether anything changed."""
    course_id = str(course_id)
    client = client or MoodleClient.from_config()
    materials = list_materials(client.course_contents(course_id))
    fingerprint = _fingerprint(materials)
    unit_id = course_unit_id(course_id)

    if not force and storage.unit_exists(unit_id):
        existing = storage.load_unit(unit_id)
        if existing.get("moodle_fingerprint") == fingerprint:
            return _summary(existing, changed=False)

    texts: List[Tuple[Material, str]] = []
    skipped: List[Dict[str, str]] = []
    for material in materials:
        if material.kind != "file":
            texts.append((material, material.text or ""))
            continue
        try:
            text = documents.extract_text(material.name, client.download(material.url or ""))
        except (MoodleError, documents.UnsupportedDocument) as exc:
            skipped.append({"section": material.section, "name": material.name, "reason": str(exc)})
            continue
        except Exception as exc:  # a corrupt or unusual file must not stop the sync
            skipped.append({"section": material.section, "name": material.name, "reason": f"Could not read file ({exc})"})
            continue
        if text.strip():
            texts.append((material, text))
        else:
            skipped.append(
                {"section": material.section, "name": material.name, "reason": "No text found (scanned image?)"}
            )

    # Chunk each document separately so no chunk mixes two files.
    chunk_texts: List[str] = []
    chunk_sources: List[Dict[str, str]] = []
    used: List[Dict[str, Any]] = []
    for material, text in texts:
        pieces = ingestion.chunk_text(text)
        if not pieces:
            continue
        used.append({**_public(material), "chunks": len(pieces)})
        for piece in pieces:
            chunk_texts.append(piece)
            chunk_sources.append({"section": material.section, "name": material.name})

    if not chunk_texts:
        raise MoodleError("No readable notes were found on this Moodle course page.")

    embeddings = ingestion.embed_texts(chunk_texts)
    unit = {
        "id": unit_id,
        "name": f"{course_name or 'Course ' + course_id} (Moodle notes)",
        "created_at": time.time(),
        "course_id": course_id,
        "created_by": None,
        "source": "moodle",
        "moodle_fingerprint": fingerprint,
        "materials": used,
        "skipped": skipped,
        "chunks": [
            {"id": f"{unit_id}-{i}", "text": text, "embedding": embeddings[i].tolist(), "source": chunk_sources[i]}
            for i, text in enumerate(chunk_texts)
        ],
    }
    storage.save_unit(unit)
    return _summary(unit, changed=True)


def _public(material: Material) -> Dict[str, Any]:
    data = asdict(material)
    data.pop("text", None)
    data.pop("url", None)  # Moodle file URLs aren't needed by callers
    return data


def _summary(unit: Dict[str, Any], changed: bool) -> Dict[str, Any]:
    return {
        "unit_id": unit["id"],
        "name": unit["name"],
        "changed": changed,
        "chunks": len(unit["chunks"]),
        "materials": unit.get("materials", []),
        "skipped": unit.get("skipped", []),
        "synced_at": unit.get("created_at"),
    }


def course_summary(course_id: str) -> Optional[Dict[str, Any]]:
    """The last sync's summary, or None if the course was never synced."""
    unit_id = course_unit_id(str(course_id))
    if not storage.unit_exists(unit_id):
        return None
    return _summary(storage.load_unit(unit_id), changed=False)
