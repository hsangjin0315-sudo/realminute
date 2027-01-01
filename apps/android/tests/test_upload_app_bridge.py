#!/usr/bin/env python3
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
KOTLIN = ROOT / "apps/android/app/src/main/kotlin/com/realminute/android"
ACTIVITY = (KOTLIN / "MainActivity.kt").read_text(encoding="utf-8")
RECORDING = (KOTLIN / "RecordingService.kt").read_text(encoding="utf-8")
UPLOADER = KOTLIN / "UploadService.kt"


def method(source: str, name: str) -> str:
    return source.split("fun " + name + "(", 1)[1].split("\n    }", 1)[0]


class AndroidUploadWiringTest(unittest.TestCase):
    def test_capabilities_advertise_server_segment_upload(self):
        caps = method(ACTIVITY, "dispatchBridge")
        self.assertIn('"serverSegmentUpload"', caps)
        self.assertIn('"webFinish"', caps)
        self.assertIn('"recordingUploadQueue"', caps)

    def test_account_reset_revokes_the_upload_queue(self):
        reset = method(ACTIVITY, "resetAccountState")
        self.assertIn("resetRecordingState()", reset)
        recording_reset = method(ACTIVITY, "resetRecordingState")
        self.assertIn("accountEpoch++", recording_reset)
        self.assertIn("UploadService.release()", recording_reset)
        self.assertIn("uploads.revoke()", recording_reset)

    def test_bridge_actions_are_scoped_to_the_bound_account(self):
        dispatch = method(ACTIVITY, "dispatchBridge")
        for action in ('"listRecordings"', '"claimRecording"', '"retryUpload"', '"deleteRecording"'):
            self.assertIn(action, dispatch)
        self.assertIn("notificationBridge.isBound", dispatch)
        self.assertIn("UploadDecision.canSend", dispatch)
        self.assertIn("uploads.visible(", dispatch)
        self.assertIn("uploads.claim(", dispatch)
        self.assertIn("uploads.retry(", dispatch)
        self.assertIn("uploads.delete(", dispatch)

    def test_recording_key_is_a_32_hex_device_key(self):
        self.assertIn('UUID.randomUUID().toString().replace("-", "")', RECORDING)
        self.assertIn(".upload", RECORDING)

    def test_upload_transport_checks_scope_and_path_before_every_request(self):
        self.assertTrue(UPLOADER.exists(), "UploadService.kt must exist")
        source = UPLOADER.read_text(encoding="utf-8")
        self.assertIn("UploadDecision.canSend(", source)
        self.assertIn("UploadDecision.isAllowedPath(", source)
        self.assertIn("AccountScope.derive(", source)
        self.assertIn("instanceFollowRedirects = false", source)
        self.assertIn('setRequestProperty("X-Requested-With", "XMLHttpRequest")', source)
        self.assertIn("CookieManager.getInstance().getCookie(", source)
        for path in ("/api/meetings/device-profile", "/api/meetings/start", "/api/meetings/chunk",
                     "/api/meetings/session", "/api/meetings/stop"):
            self.assertIn('"' + path + '"', source)
        requests = re.findall(r'send\([^,]+,\s*"([^"]+)"', source)
        for path in requests:
            self.assertIn('"' + path + '"', [
                '"/api/meetings/device-profile"', '"/auth/session"', '"/api/meetings/start"',
                '"/api/meetings/chunk"', '"/api/meetings/session"', '"/api/meetings/stop"',
            ])

    def test_login_expiry_holds_uploads_without_another_account(self):
        sync = method(ACTIVITY, "syncAccount")
        self.assertIn('"keepRecordingLoginExpired"', sync)
        self.assertIn('"bindNew"', sync)
        self.assertIn("uploads.revoke()", sync)
        self.assertTrue(UPLOADER.exists())
        source = UPLOADER.read_text(encoding="utf-8")
        self.assertIn('"login"', source)
        self.assertIn('"retrying"', source)
        self.assertIn('"segmentUploadState"', source)


if __name__ == "__main__":
    unittest.main()
