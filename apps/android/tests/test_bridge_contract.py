#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "scripts"))

import export_public  # noqa: E402
from kotlin_contract_runner import load  # noqa: E402

C = load()

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
PRINCIPAL_A = "a" * 64
PRINCIPAL_B = "b" * 64
ORIGIN = "https://realminute.example"
PORT_ORIGIN = "https://realminute.example:8443"


def scope(origin: str, principal: str) -> str:
    parsed = C["AllowedOrigin"].parse(origin)
    assert parsed is not None
    return C["AccountScope"].derive(parsed, principal, lambda text: hashlib.sha256(text.encode()).hexdigest())


def request(action: str, **fields) -> dict:
    return {"id": "rm-1", "action": action, **fields}


class BridgeContractTest(unittest.TestCase):
    def test_allowed_origin_and_server_settings(self):
        origin = C["AllowedOrigin"].parse(ORIGIN)
        self.assertEqual((origin.scheme, origin.host, origin.port), ("https", "realminute.example", 443))
        self.assertEqual(C["AllowedOrigin"].url(origin), ORIGIN)
        custom = C["AllowedOrigin"].parse(PORT_ORIGIN)
        self.assertEqual(C["AllowedOrigin"].url(custom), PORT_ORIGIN)
        cases = {
            "http": "http://realminute.example",
            "userinfo": "https://user@realminute.example",
            "query": "https://realminute.example?x=1",
            "fragment": "https://realminute.example/#a",
            "subpath": "https://realminute.example/meetings",
            "empty": "   ",
            "port zero": "https://realminute.example:0",
            "port huge": "https://realminute.example:65536",
            "space host": "https://real minute.example",
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(C["AllowedOrigin"].parse(raw), name)
        self.assertTrue(C["ServerSettings"].isAllowed(ORIGIN))
        self.assertFalse(C["ServerSettings"].isAllowed("http://realminute.example"))

    def test_notification_permission_outcomes(self):
        self.assertIsNotNone(C["BridgeRequest"].parse(request("requestNotifications")))
        permission = C["NotificationPermission"]
        matrix = [
            (True, False, "granted"),
            (False, False, "denied"),
            (True, True, "failed"),
            (False, True, "failed"),
        ]
        for granted, error, expected in matrix:
            with self.subTest(granted=granted, error=error):
                self.assertEqual(permission.outcome(granted, error), expected)

    def test_show_notification_tag_and_destination_validation(self):
        good = request("showNotification", title="회의록 작성 완료", body="알림을 누르면 해당 회의를 엽니다.",
                       tag="demo-job:done")
        parsed = C["BridgeRequest"].parse(good)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.action, "showNotification")
        for name, tag in [("empty", ""), ("unsafe slash", "a/b"), ("unsafe space", "a b"),
                          ("long", "a" * 65), ("unicode", "회의")]:
            with self.subTest(tag=name):
                self.assertIsNone(C["BridgeRequest"].parse(request("showNotification", title="제목", body="", tag=tag)))
        self.assertIsNone(C["BridgeRequest"].parse(request("showNotification", title="", body="", tag="rm-1")))
        self.assertIsNone(C["BridgeRequest"].parse(request("showNotification", title="제목", body="b" * 501, tag="rm-1")))
        destinations = ["회의.1", "meeting-123", "20261230_105955_예시회의", "가" * 128]
        rejected = ["", ".", "-meeting", "a/b", "https://realminute.example", "a?b", "x\n", "a" * 129]
        for sid in destinations:
            with self.subTest(valid=sid[:20]):
                self.assertTrue(C["BridgeRequest"].isValidDestination(sid))
                self.assertIsNotNone(C["BridgeRequest"].parse(request(
                    "showNotification", title="제목", body="", tag="rm-1", sessionId=sid, principal=PRINCIPAL_A)))
        for sid in rejected:
            with self.subTest(rejected=sid[:20]):
                self.assertFalse(C["BridgeRequest"].isValidDestination(sid))
                self.assertIsNone(C["BridgeRequest"].parse(request(
                    "showNotification", title="제목", body="", tag="rm-1", sessionId=sid, principal=PRINCIPAL_A)))
        self.assertIsNone(C["BridgeRequest"].parse(request(
            "showNotification", title="제목", body="", tag="rm-1", sessionId="meeting-1")))

    def test_account_scope_binding(self):
        account = C["AccountScope"]
        self.assertEqual(scope(ORIGIN, PRINCIPAL_A), scope(ORIGIN, PRINCIPAL_A))
        self.assertNotEqual(scope(ORIGIN, PRINCIPAL_A), scope(ORIGIN, PRINCIPAL_B))
        self.assertNotEqual(scope(ORIGIN, PRINCIPAL_A), scope(PORT_ORIGIN, PRINCIPAL_A))
        for bad in [EMPTY_SHA256, "A" * 64, "a" * 63, "g" * 64, ""]:
            with self.subTest(principal=bad[:12]):
                self.assertFalse(account.isPrincipal(bad))
                self.assertIsNone(account.derive(C["AllowedOrigin"].parse(ORIGIN), bad,
                                                 lambda text: hashlib.sha256(text.encode()).hexdigest()))

    def test_notification_taps_route_only_to_the_bound_account(self):
        bound = scope(ORIGIN, PRINCIPAL_A)
        other_user = scope(ORIGIN, PRINCIPAL_B)
        other_port = scope(PORT_ORIGIN, PRINCIPAL_A)
        removed: list[str] = []
        routes = C["NotificationRoutes"](lambda ids: removed.extend(ids))
        routes.bind(bound)
        first = routes.register("회의.1", "uuid-1")
        second = routes.register("meeting-2", "uuid-2")
        silent = routes.register(None, "uuid-3")
        self.assertTrue(first.startswith("realminute.") and second.startswith("realminute."))
        self.assertNotEqual(first, second)
        self.assertFalse(routes.tap(silent, "default"))
        self.assertFalse(routes.tap("realminute.rm-1", "default"))
        self.assertFalse(routes.tap(first, "dismiss"))
        self.assertTrue(routes.tap(second, "default"))
        self.assertFalse(routes.tap(second, "default"))
        self.assertTrue(routes.tap(first, "default"))
        self.assertTrue(routes.hasPendingTap())
        self.assertEqual(routes.next(bound).sessionId, "meeting-2")
        self.assertIsNone(routes.next(other_user))
        self.assertTrue(routes.consume(second, bound))
        self.assertFalse(routes.tap(second, "default"))
        self.assertEqual(routes.next(bound).sessionId, "회의.1")
        routes.bind(other_user)
        self.assertFalse(routes.tap(first, "default"))
        self.assertIsNone(routes.next(other_user))
        routes.bind(bound)

        for owner in (other_user, other_port):
            retired = routes.register("retired", "uuid-5")
            self.assertTrue(routes.tap(retired, "default"))
            waiting = routes.register("waiting", "uuid-6")
            routes = C["NotificationRoutes"](lambda ids: None)
            routes.bind(owner)
            self.assertIsNone(routes.next(owner))
            self.assertFalse(routes.contains(retired))
            self.assertFalse(routes.contains(waiting))
            self.assertFalse(routes.complete(retired, True))
            fresh = routes.register("new", "uuid-7")
            self.assertTrue(routes.tap(fresh, "default"))
            self.assertEqual(routes.next(owner).sessionId, "new")
            routes.bind(bound)
            self.assertFalse(routes.tap(retired, "default"))
            self.assertIsNone(routes.next(bound))

    def test_expiry_recovery_and_logout_revoke(self):
        bound = scope(ORIGIN, PRINCIPAL_A)
        other_user = scope(ORIGIN, PRINCIPAL_B)
        other_port = scope(PORT_ORIGIN, PRINCIPAL_A)
        routes = C["NotificationRoutes"](lambda ids: None)
        routes.bind(bound)
        stale = routes.register("old", "uuid-1")
        before_expiry = routes.generation
        routes.sync(before_expiry, None, bound, 401, None)
        self.assertIsNone(routes.register("blocked", "uuid-2"))
        routes.sync(before_expiry, bound, bound, 200, None)
        routes.sync(routes.generation, None, bound, 503, None)
        self.assertIsNone(routes.register("stale", "uuid-2"))
        routes.sync(routes.generation, bound, bound, 200, None)
        fresh = routes.register("fresh", "uuid-3")
        self.assertTrue(routes.complete(fresh, True))
        self.assertTrue(routes.tap(fresh, "default"))
        self.assertTrue(routes.consume(fresh, bound))
        self.assertFalse(routes.complete(stale, True))
        for owner in (other_user, other_port):
            routes.sync(routes.generation, None, bound, 401, None)
            routes.sync(routes.generation, owner, bound, 200, None)
            self.assertIsNone(routes.register("wrong-scope", "uuid-4"))
            routes.pageReplaced()
            routes.sync(routes.generation, bound, bound, 200, None)
            self.assertIsNotNone(routes.register("new-page", "uuid-5"))
        routes.revoke()
        routes.sync(routes.generation, None, bound, 401, None)
        routes.sync(routes.generation, bound, bound, 200, None)
        self.assertIsNone(routes.register("signed-out", "uuid-6"))

    def test_account_switch_is_blocked_until_verified(self):
        decide = C["SyncDecision"]
        self.assertTrue(decide.isLoginExpired(401, None))
        self.assertTrue(decide.isLoginExpired(200, None))
        self.assertTrue(decide.isLoginExpired(None, "authRequired"))
        self.assertFalse(decide.isLoginExpired(503, "network"))
        matrix = [
            (None, False, 200, None, PRINCIPAL_A, "bindNew"),
            (scope(ORIGIN, PRINCIPAL_A), False, 200, None, PRINCIPAL_A, "keepActive"),
            (scope(ORIGIN, PRINCIPAL_A), False, 200, None, PRINCIPAL_B, "bindNew"),
            (scope(ORIGIN, PRINCIPAL_A), False, 401, None, None, "resetAndStop"),
            (scope(ORIGIN, PRINCIPAL_A), True, 401, None, None, "keepRecordingLoginExpired"),
            (scope(ORIGIN, PRINCIPAL_A), True, None, "certificate", None, "keepActiveCertificateError"),
            (scope(ORIGIN, PRINCIPAL_A), True, 503, "network", None, "keepActive"),
            (scope(ORIGIN, PRINCIPAL_A), True, 403, None, None, "resetAndStop"),
        ]
        derived = {row[4]: scope(ORIGIN, row[4]) if row[4] else None for row in matrix}
        for current_scope, recording, status, failure, principal, expected in matrix:
            with self.subTest(expected=expected, status=status, recording=recording):
                self.assertEqual(decide.classify(current_scope, recording, status, failure,
                                                 derived[principal]), expected)

    def test_recording_state_and_permission_denied_fallback(self):
        handoff = C["RecordingHandoff"]()
        self.assertEqual(handoff.handOver(None)["active"], False)
        handoff.shownOnCurrentPage()
        handoff.pageReplaced()
        result = {"ok": True, "saved": True, "recordingKey": "abc"}
        handoff.ended(result)
        self.assertEqual(handoff.handOver(None)["finished"], result)
        self.assertEqual(handoff.handOver(None)["active"], False)
        self.assertEqual(handoff.handOver(None)["active"], False)
        handoff.forget()
        self.assertNotIn("finished", handoff.handOver(None))
        prompt = C["SignInPrompt"]()
        self.assertTrue(prompt.expired(False, False))
        self.assertFalse(prompt.expired(False, False))
        self.assertFalse(prompt.expired(True, True))
        self.assertTrue(prompt.recordingStopped())
        prompt.signedIn()
        self.assertFalse(prompt.recordingStopped())
        self.assertEqual(C["RecordingPermission"].fallback(False), "permission_denied")
        self.assertEqual(C["RecordingPermission"].fallback(True), "ready")

    def test_navigation_and_logout_cookie_isolation(self):
        origin = C["AllowedOrigin"].parse(ORIGIN)
        nav = C["Navigation"]
        self.assertEqual(nav.decide("https://realminute.example/", "GET", origin, True), "allowWithBridge")
        self.assertEqual(nav.decide("https://realminute.example/app.js", "GET", origin, False), "allowWithoutBridge")
        self.assertEqual(nav.decide("https://docs.example/", "GET", origin, True), "allowWithoutBridge")
        self.assertEqual(nav.decide("http://realminute.example/", "GET", origin, True), "cancel")
        self.assertEqual(nav.decide("javascript:void(0)", "GET", origin, True), "cancel")
        self.assertEqual(nav.decide("https://realminute.example/logout", "POST", origin, True), "logoutReset")
        self.assertEqual(nav.decide("https://realminute.example/cdn-cgi/access/logout", "GET", origin, True), "logoutReset")
        cookie = C["CookieMatch"]
        self.assertTrue(cookie.survivesLogout("rm_device"))
        self.assertTrue(cookie.survivesLogout("__Host-rm_device"))
        self.assertFalse(cookie.survivesLogout("session"))
        self.assertTrue(cookie.matchesDomain(".realminute.example", "realminute.example"))
        self.assertTrue(cookie.matchesDomain("realminute.example", "app.realminute.example") is False)
        self.assertTrue(cookie.matchesPath("/", "/api/meetings/device-profile"))
        self.assertTrue(cookie.matchesPath("/api", "/api/meetings/device-profile"))
        self.assertFalse(cookie.matchesPath("/api", "/apiv2/meetings"))

    def test_cold_start_waits_for_verified_binding(self):
        bound = scope(ORIGIN, PRINCIPAL_A)
        routes = C["NotificationRoutes"](lambda ids: None)
        routes.bind(bound)
        first = routes.register("회의.1", "uuid-cold")
        self.assertTrue(routes.tap(first, "default"))
        cold = C["NotificationRoutes"](lambda ids: None)
        cold.restore(routes.entriesSnapshot())
        self.assertTrue(cold.hasPendingTap())
        self.assertIsNone(cold.next(bound))
        cold.bind(bound)
        self.assertEqual(cold.next(bound).sessionId, "회의.1")
        self.assertTrue(cold.consume(first, bound))
        self.assertIsNone(cold.next(bound))

    def test_core_check_fails_when_disabled(self):
        routes = C["NotificationRoutes"](lambda ids: None)
        with self.assertRaises(AssertionError):
            routes.bind(scope(ORIGIN, PRINCIPAL_A))
            other = scope(ORIGIN, PRINCIPAL_B)
            routes.bind(other)
            self.assertIsNone(routes.register("other-account", "uuid-x"))


class PublicExportTest(unittest.TestCase):
    def test_android_files_are_classified_for_public_export(self):
        tracked = export_public.tracked_files(ROOT)
        include = set(export_public.read_list(export_public.INCLUDE))
        exclude = export_public.read_list(export_public.EXCLUDE)
        android = sorted(path for path in tracked if path.startswith("apps/android/"))
        self.assertTrue(android, "Android skeleton must be tracked")
        unclassified = [path for path in android if path not in include
                        and not any(export_public._matches(rule, path) for rule in exclude)]
        self.assertEqual(unclassified, [], f"unclassified Android files: {unclassified}")
        listed_android = sorted(path for path in include if path.startswith("apps/android/"))
        self.assertEqual(listed_android, android, "include list must not contain stale Android entries")
        selected = export_public.select(tracked, export_public.read_list(export_public.INCLUDE),
                                        exclude, export_public.intent_to_add_files(ROOT), export_public.REPLACEMENTS)
        self.assertEqual(selected, sorted(selected))

    def test_no_unmanifested_data_files_under_android(self):
        manifest = export_public.ROOT / "data-manifest.txt"
        detected = subprocess.run([sys.executable, str(ROOT / "scripts/leak_check.py"), "manifest",
                                   "--manifest", str(manifest), "--tree", str(ROOT / "apps/android")],
                                  capture_output=True, text=True)
        self.assertEqual(detected.returncode, 0, detected.stdout + detected.stderr)


if __name__ == "__main__":
    unittest.main()
