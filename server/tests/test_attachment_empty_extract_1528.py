from __future__ import annotations

import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from realminute import recording
from realminute.fake_models import FakeAuthoringRunner
from realminute.recording import SessionManager, trigger_meeting_pipeline_integration
from reference_consent_fixture import reference_consent_given

os.environ["MINUTES_VOCAB_PROVIDER"] = "none"

STRICT_DRAWING = "http://purl.oclc.org/ooxml/drawingml/main"


def _empty_paragraphs_pptx() -> bytes:
    slide = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"\n'
        f'       xmlns:a="{STRICT_DRAWING}"><p:cSld><p:spTree><p:sp><p:txBody>'
        "<a:p><a:r><a:t></a:t></a:r></a:p><a:p/>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("ppt/slides/slide1.xml", slide)
    return buf.getvalue()


class EmptyOfficeAttachmentTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)
        self.session = self.mgr.create_session(
            title="합성 첨부 확인",
            meeting_date="2026-09-16",
        )
        self.target = self.session.save_attachment_stream(
            "empty.pptx", io.BytesIO(_empty_paragraphs_pptx())
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_empty_office_attachment_reaches_model_as_original_with_notice(self):
        notices: list[str] = []
        extras = recording._session_extra_inputs(
            self.session, extraction_notices=notices
        )
        self.assertEqual(extras, [self.target.resolve()])
        self.assertEqual(len(notices), 1)
        self.assertIn("empty.pptx", notices[0])

    def test_live_pipeline_reports_empty_attachment_extraction_failure(self):
        self.session.add_note(seconds=10.0, text="합성 발언")
        self.session.stop(duration_seconds=60.0)
        self.session.bundle_path.write_text(
            "# 회의 원시 전사록 및 통합 컨텍스트\n\n합성 발언\n", encoding="utf-8"
        )
        runner = FakeAuthoringRunner()
        result = trigger_meeting_pipeline_integration(
            session=self.session,
            transcription_output="합성 발언",
            dry_run=False,
            authoring_runner=runner,
        )
        argv = runner.calls[0]["argv"]
        copy = self.session.session_dir.resolve() / ".model-work/inputs/attachments/empty.pptx"
        self.assertIn(str(copy), argv)
        self.assertFalse(any(str(self.target.resolve()) in arg for arg in argv))
        self.assertTrue(
            any("empty.pptx" in notice for notice in result["needs_confirmation"])
        )


if __name__ == "__main__":
    unittest.main()
