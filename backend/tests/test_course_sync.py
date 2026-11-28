"""Course notes straight from Moodle: what gets read, what must never be
read, and that re-syncing only rebuilds when something changed."""
from __future__ import annotations

import httpx
import pytest

from app import course_sync, documents, storage
from app.moodle import MoodleClient, MoodleError

from tests import fake_moodle
from tests.fake_moodle import COURSE_ID, FakeMoodle


@pytest.fixture
def moodle():
    fake = FakeMoodle()
    yield fake
    path = storage.unit_path(course_sync.course_unit_id(COURSE_ID))
    if path.exists():
        path.unlink()


def _unit_text():
    unit = storage.load_unit(course_sync.course_unit_id(COURSE_ID))
    return unit, " ".join(c["text"] for c in unit["chunks"])


def test_sync_reads_every_kind_of_course_material(moodle):
    summary = course_sync.sync_course(COURSE_ID, "Data Structures", client=moodle.client())
    assert summary["changed"] is True and summary["chunks"] >= 5
    unit, text = _unit_text()
    assert unit["course_id"] == COURSE_ID and unit["source"] == "moodle"
    assert unit["name"] == "Data Structures (Moodle notes)"

    assert "logarithmic time" in text  # PDF
    assert "in-order successor" in text and "never has a left child" in text  # slides + speaker notes
    assert "sorted order" in text  # Word handout in a folder
    assert "discards one subtree" in text and "alert" not in text  # Moodle page, scripts stripped
    assert "before Thursday" in text  # label on the course page
    assert "Welcome to Data Structures" in text  # section summary

    sources = {(c["source"]["section"], c["source"]["name"]) for c in unit["chunks"]}
    assert ("Week 1: Binary Search Trees", "bst_notes.pdf") in sources


def test_hidden_material_and_non_notes_are_never_read(moodle):
    course_sync.sync_course(COURSE_ID, client=moodle.client())
    _, text = _unit_text()
    assert "answer_key.pdf" not in moodle.downloads  # hidden from students: not even downloaded
    assert "SECRET ANSWER KEY" not in text
    assert "diagram.png" not in moodle.downloads  # images aren't notes
    assert "Quiz 1" not in text


def test_resync_without_changes_downloads_nothing(moodle):
    course_sync.sync_course(COURSE_ID, client=moodle.client())
    moodle.downloads.clear()
    again = course_sync.sync_course(COURSE_ID, client=moodle.client())
    assert again["changed"] is False
    assert moodle.downloads == []


def test_an_updated_file_triggers_a_rebuild(moodle):
    course_sync.sync_course(COURSE_ID, client=moodle.client())
    moodle.pdf_modified += 60
    moodle.files["bst_notes.pdf"] = fake_moodle.make_pdf("AVL trees rebalance with rotations after every insertion.")
    summary = course_sync.sync_course(COURSE_ID, client=moodle.client())
    assert summary["changed"] is True
    _, text = _unit_text()
    assert "rotations" in text and "logarithmic time" not in text


def test_an_unreadable_file_is_skipped_not_fatal(moodle):
    moodle.files["bst_notes.pdf"] = b"%PDF-1.4 this is not really a pdf"
    summary = course_sync.sync_course(COURSE_ID, client=moodle.client())
    assert summary["chunks"] > 0
    assert any(s["name"] == "bst_notes.pdf" for s in summary["skipped"])


def test_moodle_errors_are_reported_clearly(moodle):
    bad_token = MoodleClient(fake_moodle.BASE, "wrong", http=httpx.Client(transport=httpx.MockTransport(moodle.handler)))
    with pytest.raises(MoodleError, match="invalidtoken"):
        course_sync.sync_course(COURSE_ID, client=bad_token)
    with pytest.raises(MoodleError, match="invalidrecord"):
        course_sync.sync_course("999", client=moodle.client())
    moodle.down = True
    with pytest.raises(MoodleError, match="Could not reach Moodle"):
        course_sync.sync_course(COURSE_ID, client=moodle.client())


def test_downloads_only_from_the_moodle_site(moodle):
    with pytest.raises(MoodleError, match="outside Moodle"):
        moodle.client().download("https://evil.example/webservice/pluginfile.php/1/x.pdf")


def test_plain_pluginfile_urls_are_rewritten_for_web_services(moodle):
    data = moodle.client().download(f"{fake_moodle.BASE}/pluginfile.php/104/mod_page/content/3/index.html")
    assert b"Why search is fast" in data


def test_html_to_text_keeps_blocks_and_drops_scripts():
    text = documents.html_to_text("<p>One</p><p>Two&nbsp;words</p><style>p{}</style><script>x()</script>")
    assert text == "One\n\nTwo words"
