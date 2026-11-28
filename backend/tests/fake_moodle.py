"""A fake Moodle site for tests: answers core_course_get_contents and file
downloads exactly the way Moodle's web services do, with a realistic Data
Structures course (PDF, slides, Word handout, a page, a label, a quiz that
must be ignored, and a hidden answer key that must never be downloaded)."""
from __future__ import annotations

import io
import json
from typing import Dict, List
from urllib.parse import parse_qs

import httpx

BASE = "https://moodle.test"
TOKEN = "ws-token-123"
COURSE_ID = "42"

PDF_TEXT = (
    "Binary search trees keep every key in the left subtree smaller than the node and every key in the "
    "right subtree larger. Search starts at the root and compares the target with each node, going left "
    "when it is smaller and right when it is larger, so a balanced tree is searched in logarithmic time."
)
SLIDE_TEXT = (
    "Deleting a node with two children: find the in-order successor, the smallest key in the right "
    "subtree, copy it into the node, then delete the successor, which has at most one child."
)
SLIDE_NOTES = "Remind students that the successor never has a left child."
DOCX_TEXT = "In-order traversal visits left subtree, node, then right subtree, which prints the keys of a binary search tree in sorted order."
PAGE_HTML = "<h2>Why search is fast</h2><p>Each comparison discards one subtree of the binary search tree.</p><script>alert('x')</script>"
LABEL_HTML = "<p>Read the notes on <b>binary search trees</b> before Thursday's live class.</p>"
ANSWER_KEY_TEXT = "SECRET ANSWER KEY quiz 1 answers"


def make_pdf(text: str) -> bytes:
    """A minimal one-page PDF with real extractable text."""
    stream = f"BT /F1 11 Tf 40 750 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 2000 800] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "BST deletion"
    slide.placeholders[1].text = SLIDE_TEXT
    slide.notes_slide.notes_text_frame.text = SLIDE_NOTES
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def make_docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Traversals", level=1)
    doc.add_paragraph(DOCX_TEXT)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _file(path: str, name: str, modified: int = 1700000000, size: int = 1000) -> Dict:
    return {
        "type": "file",
        "filename": name,
        "fileurl": f"{BASE}/webservice/pluginfile.php/{path}/{name}",
        "timemodified": modified,
        "filesize": size,
    }


class FakeMoodle:
    def __init__(self):
        self.files: Dict[str, bytes] = {
            "bst_notes.pdf": make_pdf(PDF_TEXT),
            "deletion.pptx": make_pptx(),
            "traversals.docx": make_docx(),
            "index.html": PAGE_HTML.encode(),
            "answer_key.pdf": make_pdf(ANSWER_KEY_TEXT),
            "diagram.png": b"\x89PNG not text",
        }
        self.pdf_modified = 1700000000
        self.calls: List[str] = []
        self.downloads: List[str] = []
        self.down = False

    def contents(self) -> List[Dict]:
        return [
            {
                "id": 1, "section": 0, "name": "General", "visible": 1,
                "summary": "<p>Welcome to Data Structures.</p>",
                "modules": [
                    {"id": 10, "name": "Before class", "modname": "label", "visible": 1, "description": LABEL_HTML},
                ],
            },
            {
                "id": 2, "section": 1, "name": "Week 1: Binary Search Trees", "visible": 1, "summary": "",
                "modules": [
                    {"id": 11, "name": "BST notes", "modname": "resource", "visible": 1,
                     "contents": [_file("101/mod_resource/content/1", "bst_notes.pdf", self.pdf_modified)]},
                    {"id": 12, "name": "Deletion slides", "modname": "resource", "visible": 1,
                     "contents": [_file("102/mod_resource/content/1", "deletion.pptx")]},
                    {"id": 13, "name": "Handouts", "modname": "folder", "visible": 1,
                     "contents": [_file("103/mod_folder/content/0", "traversals.docx"),
                                  _file("103/mod_folder/content/0", "diagram.png")]},
                    {"id": 14, "name": "Search explained", "modname": "page", "visible": 1,
                     "contents": [_file("104/mod_page/content/3", "index.html")]},
                    {"id": 15, "name": "Quiz 1", "modname": "quiz", "visible": 1},
                    {"id": 16, "name": "Answer key", "modname": "resource", "visible": 0,
                     "contents": [_file("106/mod_resource/content/1", "answer_key.pdf")]},
                ],
            },
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("Moodle is down")
        path = request.url.path
        if path == "/webservice/rest/server.php":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.calls.append(form.get("wsfunction", ""))
            if form.get("wstoken") != TOKEN:
                return httpx.Response(200, json={"exception": "moodle_exception", "errorcode": "invalidtoken",
                                                 "message": "Invalid token - token not found"})
            if form.get("wsfunction") == "core_course_get_contents":
                if form.get("courseid") != COURSE_ID:
                    return httpx.Response(200, json={"exception": "dml_missing_record_exception",
                                                     "errorcode": "invalidrecord", "message": "Can't find course"})
                return httpx.Response(200, content=json.dumps(self.contents()).encode())
            return httpx.Response(200, json={"exception": "x", "errorcode": "unknownfunction", "message": "?"})
        if path.startswith("/webservice/pluginfile.php/"):
            if request.url.params.get("token") != TOKEN:
                return httpx.Response(200, json={"error": "Invalid token", "errorcode": "invalidtoken"})
            name = path.rsplit("/", 1)[-1]
            self.downloads.append(name)
            return httpx.Response(200, content=self.files[name])
        return httpx.Response(404)

    def client(self):
        from app.moodle import MoodleClient

        return MoodleClient(BASE, TOKEN, http=httpx.Client(transport=httpx.MockTransport(self.handler)))
