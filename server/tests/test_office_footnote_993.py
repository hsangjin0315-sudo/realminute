#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from realminute.context import extract_office_text

NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _para(text: str) -> str:
    return f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>'


def _part(root: str, body: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?><{root} xmlns:w="{NS}">{body}</{root}>'


def _make_docx(parts: dict[str, str]) -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".docx", delete=False)
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w") as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return Path(tmp.name)


def _body_docx() -> dict[str, str]:
    return {
        "word/document.xml": _part(
            "w:document",
            f"<w:body>{_para('Body line')}<w:p><w:r>"
            '<w:footnoteReference w:id="1"/></w:r></w:p></w:body>',
        ),
    }


class DocxFootnoteTextTest(unittest.TestCase):
    def test_footnote_endnote_comment_header_footer_are_kept(self):
        parts = _body_docx()
        parts["word/footnotes.xml"] = _part(
            "w:footnotes",
            '<w:footnote w:id="1">' + _para("Footnote line") + "</w:footnote>",
        )
        parts["word/endnotes.xml"] = _part(
            "w:endnotes",
            '<w:endnote w:id="1">' + _para("Endnote line") + "</w:endnote>",
        )
        parts["word/comments.xml"] = _part(
            "w:comments",
            '<w:comment w:id="1">' + _para("Comment line") + "</w:comment>",
        )
        parts["word/header1.xml"] = _part("w:hdr", _para("Header line"))
        parts["word/footer2.xml"] = _part("w:ftr", _para("Footer line"))
        path = _make_docx(parts)
        try:
            text = extract_office_text(path)
        finally:
            path.unlink()
        for line in ("Body line", "Footnote line", "Endnote line",
                     "Comment line", "Header line", "Footer line"):
            self.assertIn(line, text)
        self.assertLess(text.index("Body line"), text.index("Footnote line"))

    def test_body_only_docx_still_extracts(self):
        path = _make_docx(_body_docx())
        try:
            text = extract_office_text(path)
        finally:
            path.unlink()
        self.assertEqual(text, "Body line")

    def test_broken_footnote_part_keeps_body(self):
        parts = _body_docx()
        parts["word/footnotes.xml"] = "not xml at all"
        path = _make_docx(parts)
        try:
            text = extract_office_text(path)
        finally:
            path.unlink()
        self.assertIn("Body line", text)


if __name__ == "__main__":
    unittest.main()
