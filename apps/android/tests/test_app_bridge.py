import itertools
import re
import unittest

from kotlin_contract_runner import CONTRACT
from test_bridge_contract import C, ORIGIN, PORT_ORIGIN, PRINCIPAL_A, PRINCIPAL_B, scope


ACTIVITY = CONTRACT.with_name("MainActivity.kt").read_text()
OWNER = scope(ORIGIN, PRINCIPAL_A)
OTHER = scope(ORIGIN, PRINCIPAL_B)
PORT = scope(PORT_ORIGIN, PRINCIPAL_A)


def method(name):
    return ACTIVITY.split("fun " + name + "(", 1)[1].split("\n    }", 1)[0]


def apply_calls(routes, body, current=None, verified=None):
    for call in re.findall(r"(?:notificationBridge\.)?(resetAccountState|revoke|pageReplaced|sync|bind)\(", body):
        if call == "resetAccountState":
            apply_calls(routes, method(call))
        elif call == "sync":
            routes.sync(routes.currentGeneration(), verified, current, 200, None)
        elif call == "bind":
            routes.bind(verified)
        else:
            getattr(routes, call)()


def open_page(routes):
    apply_calls(routes, method("showWebView").split("val wv =", 1)[0])


def verify(routes, current, verified):
    decision = C["SyncDecision"].classify(current, False, 200, None, verified)
    prefix, cases = method("syncAccount").split("when (decision)")
    branch = cases.split(f'"{decision}" -> {{', 1)[1].split("\n                    }", 1)[0]
    apply_calls(routes, prefix + branch, current, verified)


class AndroidBridgeTest(unittest.TestCase):
    def test_profile_uses_cookies_for_the_exact_https_request(self):
        query = method("queryProfile")
        endpoint = re.search(r'val (\w+) = base \+ "/api/meetings/device-profile"', query)
        self.assertIsNotNone(endpoint, "Profile cookie lookup must include the request path")
        url = endpoint[1]
        self.assertIn(f"URL({url}).openConnection()", query)
        self.assertIn("instanceFollowRedirects = false", query)
        header = re.search(rf"val (\w+) = CookieManager.getInstance\(\).getCookie\({url}\)", query)
        self.assertIsNotNone(header)
        self.assertIn(f'setRequestProperty("Cookie", {header[1]})', query)

    def test_registration_after_first_login_and_switch(self):
        for target in (OWNER, OTHER, PORT):
            with self.subTest(target=target):
                removed = []
                routes = C["NotificationRoutes"](removed.extend)
                open_page(routes)
                current = None
                if target != OWNER:
                    routes.bind(OWNER)
                    old = routes.register("old", "1")
                    waiting = routes.register("waiting", "2")
                    self.assertTrue(routes.tap(old, "default"))
                    current = OWNER
                    if target == PORT:
                        routes.revoke()
                        open_page(routes)
                        current = None
                verify(routes, current, target)
                if target != OWNER:
                    self.assertTrue({old, waiting} <= set(removed))
                    self.assertFalse(routes.hasPendingTap())
                self.assertIsNotNone(routes.register("first", "3"))
                verify(routes, target, target)
                self.assertIsNotNone(routes.register("retry", "4"))

    def test_cold_start_keeps_only_the_verified_owners_destination(self):
        for tapped, target in itertools.product((False, True), (OWNER, OTHER, PORT)):
            with self.subTest(tapped=tapped, target=target):
                original = C["NotificationRoutes"](lambda ids: None)
                original.bind(OWNER)
                key = original.register("meeting", "1")
                if tapped:
                    self.assertTrue(original.tap(key, "default"))
                waiting = original.register("waiting", "2")
                removed = []
                routes = C["NotificationRoutes"](removed.extend)
                routes.restore(original.entriesSnapshot())
                open_page(routes)
                if not tapped:
                    self.assertTrue(routes.tap(key, "default"))
                self.assertTrue(routes.hasPendingTap())
                self.assertIsNone(routes.next(OWNER))
                self.assertIsNone(routes.register("early", "3"))
                verify(routes, None, target)
                if target == OWNER:
                    self.assertEqual(routes.next(target).sessionId, "meeting")
                    self.assertTrue(routes.consume(key, target))
                    self.assertFalse(routes.consume(key, target))
                else:
                    self.assertTrue({key, waiting} <= set(removed))
                    self.assertFalse(routes.tap(waiting, "default"))
                self.assertIsNone(routes.next(target))
                self.assertIsNotNone(routes.register("new", "4"))

    def test_restore_does_not_transfer_an_old_account_to_a_new_owner(self):
        for target in (OTHER, PORT):
            with self.subTest(target=target):
                routes = C["NotificationRoutes"](lambda ids: None)
                routes.bind(OWNER)
                key = routes.register("private", "1")
                cold = C["NotificationRoutes"](lambda ids: None)
                cold.restore(routes.entriesSnapshot())
                self.assertTrue(cold.tap(key, "default"))
                cold.bind(target)
                self.assertIsNone(cold.next(target))
                self.assertFalse(cold.hasPendingTap())

    def test_logout_while_verifying_cannot_reopen_the_route(self):
        routes = C["NotificationRoutes"](lambda ids: None)
        routes.bind(OWNER)
        key = routes.register("private", "1")
        self.assertTrue(routes.tap(key, "default"))
        generation = routes.currentGeneration()
        apply_calls(routes, method("resetAccountState"))
        routes.sync(generation, OWNER, OWNER, 200, None)
        self.assertFalse(routes.hasPendingTap())
        self.assertIsNone(routes.register("late", "2"))
        self.assertFalse(routes.consume(key, OWNER))

    def test_page_replacement_and_transient_failure_wait_for_verification(self):
        routes = C["NotificationRoutes"](lambda ids: None)
        routes.bind(OWNER)
        key = routes.register("meeting", "1")
        self.assertTrue(routes.tap(key, "default"))
        old = routes.currentGeneration()
        routes.pageReplaced()
        routes.sync(old, OWNER, OWNER, 200, None)
        routes.sync(routes.currentGeneration(), None, OWNER, 503, None)
        self.assertTrue(routes.hasPendingTap())
        self.assertIsNone(routes.next(OWNER))
        self.assertIsNone(routes.register("unverified", "2"))
        verify(routes, OWNER, OWNER)
        self.assertTrue(routes.consume(key, OWNER))
        self.assertFalse(routes.consume(key, OWNER))
        before_clear = routes.currentGeneration()
        routes.clear()
        routes.sync(before_clear, OWNER, OWNER, 200, None)
        self.assertFalse(routes.isBound(OWNER))

    def test_recording_finish_reports_written_or_deleted_audio_only(self):
        for discard, deleted, audio, failed in itertools.product((True, False), repeat=4):
            with self.subTest(discard=discard, deleted=deleted, audio=audio, failed=failed):
                outcome = C["RecordingResult"].outcome(discard, deleted, audio, failed)
                self.assertEqual(outcome == "saved", not discard and audio and not failed)
                self.assertEqual(outcome == "partial", not discard and audio and failed)
                self.assertEqual(outcome == "empty_recording", not discard and not audio)
                self.assertEqual(outcome == "discarded", discard and deleted)
                self.assertEqual(outcome == "discard_failed", discard and not deleted)
