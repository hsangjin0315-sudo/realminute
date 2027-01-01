#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from realminute.context import extract_office_text

NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

DOC_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:document xmlns:w="{NS}"><w:body>'
    '<w:p><w:r><w:t>Body line.</w:t></w:r></w:p>'
    '<w:p>'
    '<w:del w:id="0" w:author="kim"><w:r><w:t>Deleted run.</w:t></w:r></w:del>'
    '<w:r><w:t>Replacement run.</w:t></w:r>'
    "</w:p>"
    '<w:p><w:ins w:id="1" w:author="kim"><w:r><w:t>Inserted run.</w:t></w:r></w:ins></w:p>'
    "</w:body></w:document>"
)

MOVE_XML = DOC_XML.replace(
    '<w:del w:id="0" w:author="kim"><w:r><w:t>Deleted run.</w:t></w:r></w:del>',
    '<w:moveFrom w:id="2"><w:r><w:t>Moved run.</w:t></w:r></w:moveFrom>',
)


def _make_docx(document_xml: str) -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".docx", delete=False)
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w") as zf:
        zf.writestr("word/document.xml", document_xml)
    return Path(tmp.name)


class DocxTrackedChangeTextTest(unittest.TestCase):
    def test_deleted_runs_are_skipped_inserted_runs_are_kept(self):
        path = _make_docx(DOC_XML)
        try:
            text = extract_office_text(path)
        finally:
            path.unlink()
        self.assertEqual(
            text, "Body line.\nReplacement run.\nInserted run."
        )

    def test_move_from_runs_are_skipped(self):
        path = _make_docx(MOVE_XML)
        try:
            text = extract_office_text(path)
        finally:
            path.unlink()
        self.assertEqual(
            text, "Body line.\nReplacement run.\nInserted run."
        )
        self.assertNotIn("Moved run.", text)


if __name__ == "__main__":
    unittest.main()
