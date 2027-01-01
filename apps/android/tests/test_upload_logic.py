#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import itertools
import unittest

from kotlin_contract_runner import load

C = load()
ORIGIN = "https://realminute.example"
OTHER_ORIGIN = "https://other.example"
PRINCIPAL_A = "a" * 64
PRINCIPAL_B = "b" * 64


def scope(origin: str, principal: str) -> str:
    parsed = C["AllowedOrigin"].parse(origin)
    assert parsed is not None
    return C["AccountScope"].derive(parsed, principal, lambda text: hashlib.sha256(text.encode()).hexdigest())


OWNER = scope(ORIGIN, PRINCIPAL_A)
OTHER = scope(ORIGIN, PRINCIPAL_B)
KEY_A = "a" * 32
KEY_B = "b" * 32
ALLOWED_PATHS = {
    "/api/meetings/device-profile",
    "/auth/session",
    "/api/meetings/start",
    "/api/meetings/chunk",
    "/api/meetings/session",
    "/api/meetings/stop",
}


def row(key: str = KEY_A, account: str = OWNER, origin: str = ORIGIN,
        status: str = "ready", session: str | None = None,
        blocked: str | None = None, discard: bool = False) -> object:
    return C["LocalUpload"].Row(key, account, origin, "2026-12-30", 64000, 0, 2,
                                session, status, blocked, discard, False, True)


def queue() -> object:
    return C["UploadQueue"](lambda key: None)


class LogicCheckTest(unittest.TestCase):
    def test_permission_decision_table_has_no_blanks(self):
        upload = C["UploadDecision"]
        cases = []
        for account_scope, origin, epoch in itertools.product(
            (OWNER, OTHER, None), (ORIGIN, OTHER_ORIGIN, None), (True, False),
        ):
            allowed = upload.canSend(OWNER, ORIGIN, account_scope, origin, epoch)
            expected = account_scope == OWNER and origin == ORIGIN and epoch
            self.assertEqual(allowed, expected, (account_scope, origin, epoch))
            cases.append((account_scope, origin, epoch, allowed))
        self.assertEqual(len(cases), 18)

    def test_exhaustive_owner_guard_for_queue_operations(self):
        decisions = C["UploadDecision"]
        for bound_scope, bound_origin, epoch in itertools.product(
            (OWNER, OTHER, None), (ORIGIN, OTHER_ORIGIN, None), (True, False),
        ):
            with self.subTest(scope=bound_scope, origin=bound_origin, epoch=epoch):
                q = queue()
                self.assertTrue(q.add(row()))
                self.assertTrue(q.add(row(KEY_B, OTHER, ORIGIN)))
                owner = bound_scope == OWNER and bound_origin == ORIGIN
                can_send = decisions.canSend(OWNER, ORIGIN, bound_scope, bound_origin, epoch)
                visible = q.visible(bound_scope, bound_origin)
                if owner:
                    self.assertEqual(len(visible), 1)
                    self.assertEqual(visible[0]["key"], KEY_A)
                    self.assertIsNotNone(q.find(KEY_A, bound_scope, bound_origin))
                    self.assertEqual(q.claim(KEY_A, bound_scope, bound_origin)["state"], "uploading")
                else:
                    self.assertFalse(any(item["key"] == KEY_A for item in visible))
                    self.assertEqual(q.claim(KEY_A, bound_scope, bound_origin)["state"], "missing")
                    self.assertIsNone(q.find(KEY_A, bound_scope, bound_origin))
                    self.assertFalse(q.retry(KEY_A, bound_scope, bound_origin))
                    self.assertFalse(q.delete(KEY_A, bound_scope, bound_origin))
                    self.assertFalse(q.begin(KEY_A, bound_scope, bound_origin))
                self.assertFalse(can_send and not owner, "another account's audio must never be transmitted")

    def test_state_transitions_never_lose_or_leak_audio(self):
        q = queue()
        self.assertTrue(q.add(row()))
        states = ("ready", "uploading", "retrying", "blocked", "sent", "discarded")
        events = ("begin", "progress", "transient", "login", "blocked", "complete", "retry", "delete", "revoke")
        for state, event in itertools.product(states, events):
            with self.subTest(state=state, event=event):
                q.revoke()
                self.assertTrue(q.add(row(status=state, session="session-a" if state == "sent" else None)))
                if event == "begin":
                    q.begin(KEY_A, OWNER, ORIGIN)
                elif event == "progress":
                    q.progress(KEY_A, OWNER, ORIGIN, 1, "session-a")
                elif event == "transient":
                    q.finish(KEY_A, OWNER, ORIGIN, "retrying", None)
                elif event == "login":
                    q.finish(KEY_A, OWNER, ORIGIN, "retrying", "login")
                elif event == "blocked":
                    q.finish(KEY_A, OWNER, ORIGIN, "blocked", "device-account")
                elif event == "complete":
                    q.finish(KEY_A, OWNER, ORIGIN, "sent", None)
                elif event == "retry":
                    q.retry(KEY_A, OWNER, ORIGIN)
                elif event == "delete":
                    q.delete(KEY_A, OWNER, ORIGIN)
                elif event == "revoke":
                    q.revoke()
                rows = q.visible(OWNER, ORIGIN)
                if event == "delete" or event == "revoke" or state == "discarded":
                    self.assertTrue(len(rows) == 0 or rows[0]["status"] == "discarded")
                else:
                    self.assertEqual(len(rows), 1, f"audio lost on {state}/{event}")
                if event == "revoke":
                    self.assertEqual(q.visible(OWNER, ORIGIN), [])
                    self.assertEqual(q.claim(KEY_A, OWNER, ORIGIN)["state"], "missing")
                    self.assertFalse(C["UploadDecision"].canSend(OWNER, ORIGIN, OWNER, ORIGIN, False))

    def test_outbound_allowlist(self):
        self.assertEqual(set(C["UploadDecision"].allowedPaths()), ALLOWED_PATHS)
        for path in ALLOWED_PATHS:
            self.assertTrue(C["UploadDecision"].isAllowedPath(path))
        for bad in ("/api/meetings/upload", "/logout", "https://evil.example/api/meetings/chunk", ""):
            self.assertFalse(C["UploadDecision"].isAllowedPath(bad))

    def test_http_outcome_mapping(self):
        decision = C["UploadDecision"]
        matrix = [
            (200, None, "advance"),
            (401, None, "login"),
            (302, None, "login"),
            (403, "csrf-stale", "renew"),
            (403, "device-account", "blocked"),
            (407, None, "blocked"),
            (409, "chunk-gap", "gap"),
            (410, None, "blocked"),
            (503, None, "retry"),
            (None, "network", "retry"),
        ]
        for status, block, expected in matrix:
            with self.subTest(status=status, block=block):
                self.assertEqual(decision.outcome(status, block), expected)

    def test_request_validation_for_stage_two_actions(self):
        parse = C["BridgeRequest"].parse
        self.assertEqual(parse({"id": "rm-1", "action": "listRecordings"}).action, "listRecordings")
        for action in ("retryUpload", "deleteRecording"):
            self.assertIsNone(parse({"id": "rm-1", "action": action}))
            self.assertIsNone(parse({"id": "rm-1", "action": action, "key": "x" * 36}))
            self.assertIsNone(parse({"id": "rm-1", "action": action, "key": "A" * 32}))
            self.assertEqual(parse({"id": "rm-1", "action": action, "key": KEY_A}).action, action)

    def test_core_check_fails_when_disabled(self):
        decision = C["UploadDecision"]
        original = decision.canSend
        try:
            decision.canSend = lambda *args: True
            q = queue()
            q.add(row())
            q.visible = lambda scope, origin: [C["LocalUpload"].rowMap(row())]
            with self.assertRaises(AssertionError):
                may_send = decision.canSend(OWNER, ORIGIN, OTHER, ORIGIN, True) and len(q.visible(OTHER, ORIGIN)) > 0
                self.assertFalse(may_send, "another account's queued audio must never be visible or sent")
        finally:
            decision.canSend = original


if __name__ == "__main__":
    unittest.main()
