import itertools
import re
import unittest

from kotlin_contract_runner import CONTRACT, translate
from test_upload_app_bridge import ACTIVITY, RECORDING, UPLOADER, method
from test_upload_logic import ALLOWED_PATHS, C, KEY_A, ORIGIN, OWNER, queue, row


SERVICE = UPLOADER.read_text()
UPLOAD = method(SERVICE, "upload")
SEND = method(SERVICE, "send")
CAPTURE = method(RECORDING, "capture")


class KotlinUploadTypesTest(unittest.TestCase):
    def test_queue_writes_only_mutable_fields(self):
        contract = CONTRACT.read_text()
        fields = contract.split("data class Row(", 1)[1].split(")", 1)[0]
        immutable = set(re.findall(r"val (\w+):", fields))
        assigned = set(re.findall(r"row\.(\w+)\s*=(?!=)", contract))
        self.assertFalse(immutable & assigned, immutable & assigned)

    def test_chunk_bytes_reach_the_output_stream_unchanged(self):
        self.assertIn("): ByteArray", method(SERVICE, "readChunk"))
        self.assertIn("val payload = readChunk(", UPLOAD)
        self.assertIn('seq=$seq", payload)', UPLOAD)
        self.assertIn("body: ByteArray?", SEND.split("): Reply")[0])
        self.assertIn("it.write(body)", SEND)

    def test_stop_uses_the_started_session(self):
        sid = re.search(r'\.put\("session_id", (\w+)\)', UPLOAD)[1]
        self.assertRegex(UPLOAD, rf"val {sid}\b")
        self.assertIn(f"session_id=${{encode({sid})}}", UPLOAD)

    def test_transport_timeouts_resolve(self):
        for name in re.findall(r"connection\.\w+Timeout = (\w+)", SEND):
            with self.subTest(name=name):
                if not name.isdecimal():
                    self.assertRegex(SERVICE, rf"val {name}\s*=\s*[1-9]")

    def test_capture_can_write_its_metadata(self):
        self.assertIn("import org.json.JSONObject", RECORDING)

    def test_capture_has_a_sidecar_file(self):
        self.assertRegex(CAPTURE, r"sidecar: File|val sidecar =")


class UploadLifecycleTest(unittest.TestCase):
    def test_discard_never_marks_remaining_audio_for_upload(self):
        branch = CAPTURE.split("if (deleted) {", 1)[1]
        guard, publish = branch.split("} else if (", 1)[1].split(") {", 1)
        self.assertIn("writeSidecar(sidecar, current, file.length(), true", publish)
        self.assertIn("UploadService.wake(", publish)
        namespace = dict(C)
        exec(translate(f"""object Capture {{
            fun publish(deleted: Boolean, result: String, hasAudio: Boolean): Boolean {{
                return !deleted && ({guard})
            }}
        }}"""), namespace)
        for discard, deleted, audio, failed in itertools.product((True, False), repeat=4):
            result = C["RecordingResult"].outcome(discard, deleted, audio, failed)
            with self.subTest(result=result, audio=audio):
                self.assertEqual(namespace["Capture"].publish(discard and deleted, result, audio), not discard and audio)

    def test_every_response_is_checked_before_the_next_request(self):
        calls = list(re.finditer(r'val (\w+) = send\(binding, origin, "\w+", "([^"]+)"', UPLOAD))
        self.assertEqual({call[2] for call in calls}, ALLOWED_PATHS - {"/auth/session"})
        for call in calls:
            name = call[1]
            with self.subTest(endpoint=call[2]):
                branch = UPLOAD[call.end():].split(f"{name}.text", 1)[0].split("send(", 1)[0]
                self.assertIn(f"UploadDecision.outcome({name}.status, {name}.block)", branch)
                self.assertRegex(branch, r'if \(\w+ != "advance"\) \{\s+hold\([^)]*\)\s+return')

    def test_unauthorized_response_does_not_depend_on_reading_the_error_body(self):
        before_body = SEND.split("connection.responseCode", 1)[1].split("connection.errorStream", 1)[0]
        self.assertRegex(before_body, r"if \(status == (401|HttpURLConnection.HTTP_UNAUTHORIZED)\) return Reply\(status,")

    def test_unauthorized_worker_cannot_rescan_the_finished_file(self):
        hold = method(SERVICE, "hold")
        self.assertIn("if (bound !== binding) return", hold)
        self.assertIn("bound !== binding", method(SERVICE, "scan"))
        q = queue()
        q.add(row())
        self.assertTrue(q.begin(KEY_A, OWNER, ORIGIN))
        kind = C["UploadDecision"].outcome(401, None)
        login = hold.split(f'if (kind == "{kind}") {{', 1)[-1].split("}", 1)[0]
        if "binding.queue.revoke()" in login:
            q.revoke()
        released = "bound = null" in login or ("release()" in login and "bound = null" in method(SERVICE, "release"))
        if not released:
            q.add(row())
        self.assertEqual(q.visible(OWNER, ORIGIN), [])
        self.assertFalse(q.begin(KEY_A, OWNER, ORIGIN))
        self.assertTrue(q.add(row()))
        self.assertTrue(q.begin(KEY_A, OWNER, ORIGIN))

    def test_transient_failure_waits_before_the_next_attempt(self):
        loop = method(SERVICE, "run")
        retry = loop.split("upload(row, binding)", 1)[1] + method(SERVICE, "hold")
        self.assertRegex(retry, r"(wait|sleep)\(BACKOFF_MS\)")

    def test_worker_events_reach_the_webview_on_the_ui_thread(self):
        before_dispatch = method(ACTIVITY, "bindUploads").split("dispatchEvent", 1)[0]
        self.assertIn("runOnUiThread", before_dispatch)
        self.assertIn("accountEpoch == epoch", before_dispatch)
