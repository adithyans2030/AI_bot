"""Turn the files teachers upload to Moodle into plain text for retrieval.

Supported: PDF, PowerPoint (.pptx), Word (.docx), HTML (Moodle pages and
labels), plain text and Markdown. Paragraphs/slides are separated by blank
lines so ingestion.chunk_text() keeps related text together.
"""
from __future__ import annotations

import io
import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import List

SUPPORTED_EXTENSIONS = {".pdf", ".pptx", ".docx", ".html", ".htm", ".txt", ".md"}


class UnsupportedDocument(Exception):
    pass


def is_supported(filename: str) -> bool:
    return PurePosixPath(filename.lower()).suffix in SUPPORTED_EXTENSIONS


def extract_text(filename: str, data: bytes) -> str:
    suffix = PurePosixPath(filename.lower()).suffix
    if suffix == ".pdf":
        text = _pdf_text(data)
    elif suffix == ".pptx":
        text = _pptx_text(data)
    elif suffix == ".docx":
        text = _docx_text(data)
    elif suffix in {".html", ".htm"}:
        text = html_to_text(data.decode("utf-8", errors="replace"))
    elif suffix in {".txt", ".md"}:
        text = data.decode("utf-8", errors="replace")
    else:
        raise UnsupportedDocument(f"Unsupported file type: {suffix or filename}")
    return _tidy(text)


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages)


def _pptx_text(data: bytes) -> str:
    from pptx import Presentation

    slides: List[str] = []
    for slide in Presentation(io.BytesIO(data)).slides:
        parts = [shape.text_frame.text for shape in slide.shapes if shape.has_text_frame and shape.text_frame.text]
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text
            if notes.strip():
                parts.append(notes)
        if parts:
            slides.append("\n".join(parts))
    return "\n\n".join(slides)


def _docx_text(data: bytes) -> str:
    from docx import Document

    document = Document(io.BytesIO(data))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n\n".join(parts)


class _TextExtractor(HTMLParser):
    BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table"}
    SKIP_TAGS = {"script", "style", "noscript"}

    def __init__(self):
        super().__init__()
        self.parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self._skip += 1
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html or "")
    parser.close()
    return _tidy("".join(parser.parts))


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
