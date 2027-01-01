from __future__ import annotations

import itertools
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from realminute import accounts


class AccountsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.auth_dir = Path(tmp.name) / "_auth"
        self.store = accounts.AccountStore(self.auth_dir, admin_group="admin", approver_group="approver")
        self.addCleanup(self.store.close)

    def test_bootstrap_admin_once_and_concurrent(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin User", "CorrectHorseBattery1!")
        self.assertTrue(admin["id"].startswith("local:"))
        self.assertEqual(admin["groups"], ["admin"])
        with self.assertRaises(accounts.ConflictError):
            self.store.bootstrap_admin("admin2@example.com", "Admin Two", "AnotherStrongPass2!")

        other_dir = self.auth_dir.parent / "_auth_race"
        race_store = accounts.AccountStore(other_dir)
        self.addCleanup(race_store.close)
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker(idx: int):
            barrier.wait()
            try:
                race_store.bootstrap_admin(f"a{idx}@example.com", f"Admin {idx}", "StrongRacePassword1!")
                res = "ok"
            except accounts.ConflictError:
                res = "conflict"
            with lock:
                outcomes.append(res)

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        self.assertEqual(sorted(outcomes), ["conflict", "ok"])
        self.assertEqual(race_store.user_count(), 1)

    def test_signup_with_invite_lifecycle_and_race(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        rec, raw = self.store.create_invite(admin["id"], email_hint="u1@example.com", groups=["user"])
        user = self.store.signup_with_invite(raw, "u1@example.com", "User One", "UserOneStrongPass1!")
        self.assertTrue(user["id"].startswith("local:"))
        self.assertEqual(user["groups"], ["user"])
        with self.assertRaises(accounts.InvalidTokenError):
            self.store.signup_with_invite(raw, "u1@example.com", "User One", "UserOneStrongPass1!")

        revoked_rec, revoked_raw = self.store.create_invite(admin["id"])
        self.assertTrue(self.store.revoke_invite(admin["id"], revoked_rec["id"]))
        with self.assertRaises(accounts.InvalidTokenError):
            self.store.signup_with_invite(revoked_raw, "revoked@example.com", "Rev", "RevokedStrongPass1!")

        exp_rec, exp_raw = self.store.create_invite(admin["id"], ttl_sec=60)
        past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(timespec="seconds")
        with self.store._db_lock:
            self.store._conn.execute("UPDATE tokens SET expires_at = ? WHERE id = ?", (past, exp_rec["id"]))
        with self.assertRaises(accounts.InvalidTokenError):
            self.store.signup_with_invite(exp_raw, "exp@example.com", "Exp", "ExpiredStrongPass1!")

        _, race_raw = self.store.create_invite(admin["id"])
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def signup_worker(idx: int):
            barrier.wait()
            try:
                self.store.signup_with_invite(race_raw, f"r{idx}@example.com", f"R{idx}", "RaceUserStrongPass1!")
                res = "ok"
            except accounts.InvalidTokenError:
                res = "invalid"
            with lock:
                outcomes.append(res)

        t1 = threading.Thread(target=signup_worker, args=(1,))
        t2 = threading.Thread(target=signup_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        self.assertEqual(sorted(outcomes), ["invalid", "ok"])

    def test_email_normalization_duplicate_and_resignup_after_delete(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, inv1 = self.store.create_invite(admin["id"])
        u1 = self.store.signup_with_invite(inv1, "  User@" + "Example.COM  ", "User", "UserStrongPassword1!")

        _, inv2 = self.store.create_invite(admin["id"])
        with self.assertRaises(accounts.ConflictError):
            self.store.signup_with_invite(inv2, "user@example.com", "Dup", "DupStrongPassword1!")

        self.store.suspend_user(admin["id"], u1["id"])
        with self.assertRaises(accounts.ConflictError):
            self.store.signup_with_invite(inv2, "user@example.com", "Dup", "DupStrongPassword1!")

        self.store.delete_user(admin["id"], u1["id"])
        u2 = self.store.signup_with_invite(inv2, "USER@example.com", "Rejoined", "RejoinStrongPass1!")
        self.assertNotEqual(u1["id"], u2["id"])
        self.assertTrue(u2["id"].startswith("local:"))

    def test_authenticate_uniform_failure_and_dummy_scrypt(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, inv = self.store.create_invite(admin["id"])
        u = self.store.signup_with_invite(inv, "member@example.com", "Member", "MemberStrongPass1!")

        self.assertIsNotNone(self.store.authenticate("member@example.com", "MemberStrongPass1!"))
        self.assertIsNone(self.store.authenticate("member@example.com", "WrongPassword123!"))

        with mock.patch("realminute.accounts.verify_password", wraps=accounts.verify_password) as spy:
            self.assertIsNone(self.store.authenticate("nobody@example.com", "WrongPassword123!"))
            self.assertEqual(spy.call_count, 1)

        self.store.suspend_user(admin["id"], u["id"])
        self.assertIsNone(self.store.authenticate("member@example.com", "MemberStrongPass1!"))
        self.store.delete_user(admin["id"], u["id"])
        self.assertIsNone(self.store.authenticate("member@example.com", "MemberStrongPass1!"))

    def test_sessions_unique_csrf_restart_and_no_raw_token_on_disk(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        s1, tok1 = self.store.create_session(admin)
        s2, tok2 = self.store.create_session(admin)
        self.assertNotEqual(s1["csrf_token"], s2["csrf_token"])
        self.assertIsNotNone(self.store.resolve_session(tok1))

        db_bytes = self.store.db_path.read_bytes()
        self.assertNotIn(tok1.encode("utf-8"), db_bytes)
        self.assertNotIn(tok2.encode("utf-8"), db_bytes)

        reopened = accounts.AccountStore(self.auth_dir)
        self.addCleanup(reopened.close)
        resolved = reopened.resolve_session(tok1)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved[1]["csrf_token"], s1["csrf_token"])

        with self.store._db_lock:
            self.store._conn.execute("UPDATE users SET session_version = session_version + 1 WHERE id = ?",
                                     (admin["id"],))
        self.assertIsNone(self.store.resolve_session(tok1))

    def test_reset_token_ttl_supersedes_previous_and_invalidates_sessions(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, sess_tok = self.store.create_session(admin)
        rec1, raw1 = self.store.create_reset_token(admin["id"], admin["id"])
        created = datetime.fromisoformat(rec1["created_at"])
        expires = datetime.fromisoformat(rec1["expires_at"])
        self.assertEqual(int((expires - created).total_seconds()), 3600)

        _, raw2 = self.store.create_reset_token(admin["id"], admin["id"])
        with self.assertRaises(accounts.InvalidTokenError):
            self.store.reset_password_with_token(raw1, "NewAdminStrongPass1!")

        uid = self.store.reset_password_with_token(raw2, "NewAdminStrongPass1!")
        self.assertEqual(uid, admin["id"])
        self.assertIsNone(self.store.resolve_session(sess_tok))
        self.assertIsNotNone(self.store.authenticate("admin@example.com", "NewAdminStrongPass1!"))

    PASSWORD, CHANGED = "SyntheticStrongPass1!", "ReplacedStrongPass2!"

    def add_user(self, name, *groups, status="active"):
        _, raw = self.store.create_invite(self.admin["id"], groups=list(groups) or ["user"])
        user = self.store.signup_with_invite(raw, f"{name}@example.com", name, self.PASSWORD)
        if status == "suspended":
            self.store.suspend_user(self.admin["id"], user["id"])
        elif status == "deleted":
            self.store.delete_user(self.admin["id"], user["id"])
        return user

    def make_admin(self):
        self.admin = self.store.bootstrap_admin("admin@example.com", "Admin", self.PASSWORD)
        return self.admin

    def test_opening_the_store_ends_links_that_were_not_mailed(self):
        admin = self.make_admin()
        member = self.add_user("member")
        _, shown = self.store.create_reset_token(admin["id"], member["id"])
        _, _, mailed = self.store.request_reset("admin@example.com")
        for _ in range(2):
            reopened = accounts.AccountStore(self.auth_dir)
            self.addCleanup(reopened.close)
        with self.assertRaises(accounts.InvalidTokenError):
            reopened.reset_password_with_token(shown, self.CHANGED)
        self.assertEqual(reopened.reset_password_with_token(mailed, self.CHANGED), admin["id"])

    def test_a_reset_is_mailed_only_to_an_active_account_and_once_while_it_is_valid(self):
        admin = self.make_admin()
        self.add_user("paused", status="suspended")
        self.add_user("gone", status="deleted")
        for email in ("paused@example.com", "gone@example.com", "nobody@example.com", ""):
            self.assertIsNone(self.store.request_reset(email), email)
        uid, address, first = self.store.request_reset("  ADMIN@example.com ")
        self.assertEqual((uid, address), (admin["id"], "admin@example.com"))
        self.assertIsNone(self.store.request_reset("admin@example.com"))
        self.store.revoke_reset(first)
        _, _, second = self.store.request_reset("admin@example.com")
        with self.assertRaises(accounts.InvalidTokenError):
            self.store.reset_password_with_token(first, self.CHANGED)
        with mock.patch.object(accounts, "_now_utc", return_value=datetime.now(timezone.utc) + timedelta(minutes=61)):
            with self.assertRaises(accounts.InvalidTokenError):
                self.store.reset_password_with_token(second, self.CHANGED)
            self.assertIsNotNone(self.store.request_reset("admin@example.com"))

    def test_changing_the_password_ends_a_mailed_link(self):
        admin = self.make_admin()
        _, _, token = self.store.request_reset("admin@example.com")
        self.store.change_password(admin["id"], self.PASSWORD, self.CHANGED)
        with self.assertRaises(accounts.InvalidTokenError):
            self.store.reset_password_with_token(token, "ThirdSyntheticPass3!")

    def snapshot(self):
        with self.store._db_lock:
            users = {row["id"]: (row["pw_hash"], row["groups_json"], row["status"], row["session_version"])
                     for row in self.store._conn.execute("SELECT * FROM users")}
        return users, self.store.setting("recovery")

    def test_the_recovery_code_follows_its_issuer_and_the_number_of_accounts(self):
        others = ("active", "suspended", "deleted", "guest", "admin")
        crowds = [crowd for size in range(4) for crowd in itertools.combinations_with_replacement(others, size)]
        records = []
        with mock.patch.object(accounts, "hash_password",
                               lambda password, *, salt_hex=None, semaphore=None: (salt_hex or "00", password.encode().hex())):
            for number, (issuer_status, crowd) in enumerate(itertools.product(("active", "suspended", "deleted"), crowds)):
                if issuer_status != "active" and "admin" not in crowd:
                    continue
                self.store = accounts.AccountStore(self.auth_dir.parent / f"_auth_{number}",
                                                   audit_fn=lambda *args, **detail: records.append((args, detail)))
                self.addCleanup(self.store.close)
                issuer = self.make_admin()
                people = [(kind, self.add_user(f"p{i}", *(kind,) if kind in ("guest", "admin") else (),
                                               status=kind if kind in ("suspended", "deleted") else "active"))
                          for i, kind in enumerate(crowd)]
                code = self.store.issue_recovery_code(issuer["id"])
                keeper = next((user["id"] for kind, user in people if kind == "admin"), "")
                if issuer_status == "suspended":
                    self.store.suspend_user(keeper, issuer["id"])
                elif issuer_status == "deleted":
                    self.store.delete_user(keeper, issuer["id"])
                kept = sum(kind != "deleted" for kind in crowd) + (issuer_status != "deleted")

                for kind, email in [("self", "admin@example.com"), ("unknown", "nobody@example.com"),
                                    *((kind, user["email"]) for kind, user in people)]:
                    with self.subTest(issuer=issuer_status, crowd=crowd, promote=kind):
                        before, saved = self.snapshot()
                        records.clear()
                        if issuer_status == "active" and kept >= 2 and kind == "active":
                            uid = self.store.promote_with_recovery_code(code, email)
                            after, left = self.snapshot()
                            self.assertEqual(json.loads(after[uid][1]), ["user", "admin"])
                            self.assertEqual({**after, uid: before[uid]}, before)
                            self.assertEqual(left, "")
                            self.assertEqual(records, [(("recovery-code", "auth/recovery/promote", uid, "ok"),
                                                        {"issuer": issuer["id"]})])
                            with self.assertRaises(accounts.AccountError):
                                self.store.promote_with_recovery_code(code, email)
                            self.store.set_setting("recovery", saved)
                            with self.store._db_lock:
                                self.store._conn.execute("UPDATE users SET groups_json = ? WHERE id = ?",
                                                         (before[uid][1], uid))
                        else:
                            with self.assertRaises(accounts.AccountError):
                                self.store.promote_with_recovery_code(code, email)
                            self.assertEqual((self.snapshot(), records), ((before, saved), []))

                with self.subTest(issuer=issuer_status, crowd=crowd, action="reset"):
                    before, saved = self.snapshot()
                    self.assertEqual(self.store.reset_password_with_unexpiring_code("wrong", self.CHANGED), "")
                    if issuer_status != "active":
                        self.assertEqual(self.store.reset_password_with_unexpiring_code(code, self.CHANGED), "")
                    elif kept >= 2:
                        with self.assertRaises(accounts.ConflictError):
                            self.store.reset_password_with_unexpiring_code(code, self.CHANGED)
                    else:
                        self.assertEqual(self.store.reset_password_with_unexpiring_code(code, self.CHANGED), issuer["id"])
                        after, left = self.snapshot()
                        self.assertEqual({**after, issuer["id"]: before[issuer["id"]]}, before)
                        self.assertNotEqual(after[issuer["id"]][0], before[issuer["id"]][0])
                        self.assertEqual(left, "")
                        continue
                    self.assertEqual(self.snapshot(), (before, saved))

    def test_an_account_added_while_the_password_is_prepared_stops_the_recovery_reset(self):
        admin = self.make_admin()
        code = self.store.issue_recovery_code(admin["id"])
        hashed = accounts.hash_password

        def join_first(*args, **kwargs):
            with mock.patch.object(accounts, "hash_password", hashed):
                self.add_user("late")
            return hashed(*args, **kwargs)

        with mock.patch.object(accounts, "hash_password", join_first), self.assertRaises(accounts.ConflictError):
            self.store.reset_password_with_unexpiring_code(code, self.CHANGED)
        self.assertIsNotNone(self.store.authenticate("admin@example.com", self.PASSWORD))
        self.assertTrue(self.store.setting("recovery"))

    def test_nobody_is_promoted_without_a_record(self):
        admin = self.make_admin()
        self.add_user("member")
        code = self.store.issue_recovery_code(admin["id"])
        before = self.snapshot()
        self.store.audit_fn = mock.Mock(side_effect=OSError("synthetic"))
        with self.assertRaises(OSError):
            self.store.promote_with_recovery_code(code, "member@example.com")
        self.assertEqual(self.snapshot(), before)

    def test_last_active_admin_and_approver_protected(self):
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        with self.assertRaises(accounts.ConflictError):
            self.store.suspend_user(admin["id"], admin["id"])
        with self.assertRaises(accounts.ConflictError):
            self.store.delete_user(admin["id"], admin["id"])

        _, inv = self.store.create_invite(admin["id"], groups=["approver"])
        approver = self.store.signup_with_invite(inv, "ap@example.com", "Approver", "ApproverStrongPass1!")
        with self.assertRaises(accounts.ConflictError):
            self.store.suspend_user(admin["id"], approver["id"])
        with self.assertRaises(accounts.ConflictError):
            self.store.delete_user(admin["id"], approver["id"])

    def test_rate_limiter_no_sleep_and_scrypt_semaphore(self):
        limiter = accounts.RateLimiter(window_sec=900, max_failures=5, backoffs=(5, 30, 300))
        start = time.monotonic()
        for _ in range(4):
            self.assertEqual(limiter.record_failure_retry_after_sec("k", now=100.0), 0)
        self.assertEqual(limiter.record_failure_retry_after_sec("k", now=100.0), 5)
        self.assertEqual(limiter.retry_after_sec("k", now=101.0), 4)
        self.assertLess(time.monotonic() - start, 0.5)
        limiter.reset("k")
        self.assertEqual(limiter.retry_after_sec("k", now=101.0), 0)

        sem = threading.BoundedSemaphore(1)
        sem.acquire()
        try:
            with self.assertRaises(accounts.ScryptBusyError):
                accounts.hash_password("SomeStrongPassword1!", semaphore=sem)
        finally:
            sem.release()

    def test_file_permissions_and_symlink_refusal(self):
        if os.name != "nt":
            mode = stat.S_IMODE(os.stat(self.store.db_path).st_mode)
            self.assertEqual(mode, 0o600)

        target_dir = self.auth_dir.parent / "real_dir"
        target_dir.mkdir()
        link_dir = self.auth_dir.parent / "link_dir"
        link_dir.symlink_to(target_dir)
        with self.assertRaises(ValueError):
            accounts.AccountStore(link_dir)

        db_link_dir = self.auth_dir.parent / "db_link_dir"
        db_link_dir.mkdir()
        real_file = self.auth_dir.parent / "real.sqlite"
        real_file.write_bytes(b"")
        (db_link_dir / "accounts.sqlite").symlink_to(real_file)
        with self.assertRaises(ValueError):
            accounts.AccountStore(db_link_dir)

    def test_invalid_tokens_skip_scrypt(self):
        with mock.patch("realminute.accounts.hash_password", wraps=accounts.hash_password) as spy:
            with self.assertRaises(accounts.InvalidTokenError):
                self.store.signup_with_invite("nonexistent", "x@example.com", "X", "StrongPassword1!")
            with self.assertRaises(accounts.InvalidTokenError):
                self.store.consume_setup_token("nonexistent", "x@example.com", "X", "StrongPassword1!")
            self.assertEqual(spy.call_count, 0)

    def test_concurrent_reset_and_setup_races(self):
        race_dir = self.auth_dir.parent / "_auth_setup_race"
        race_store = accounts.AccountStore(race_dir)
        self.addCleanup(race_store.close)
        _, setup_raw = race_store.issue_setup_token()
        barrier = threading.Barrier(2)
        setup_outcomes: list[str] = []
        lock = threading.Lock()

        def setup_worker(idx: int):
            barrier.wait()
            try:
                race_store.consume_setup_token(setup_raw, f"s{idx}@example.com", f"S{idx}", "SetupStrongPass1!")
                res = "ok"
            except (accounts.InvalidTokenError, accounts.ConflictError):
                res = "rejected"
            with lock:
                setup_outcomes.append(res)

        t1 = threading.Thread(target=setup_worker, args=(1,))
        t2 = threading.Thread(target=setup_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        self.assertEqual(sorted(setup_outcomes), ["ok", "rejected"])

        admin = self.store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, reset_raw = self.store.create_reset_token(admin["id"], admin["id"])
        barrier2 = threading.Barrier(2)
        reset_outcomes: list[str] = []

        def reset_worker(idx: int):
            barrier2.wait()
            try:
                self.store.reset_password_with_token(reset_raw, f"NewResetPass{idx}123!")
                res = "ok"
            except accounts.InvalidTokenError:
                res = "invalid"
            with lock:
                reset_outcomes.append(res)

        t3 = threading.Thread(target=reset_worker, args=(1,))
        t4 = threading.Thread(target=reset_worker, args=(2,))
        t3.start()
        t4.start()
        t3.join(10)
        t4.join(10)
        self.assertEqual(sorted(reset_outcomes), ["invalid", "ok"])

    def test_rate_limiter_lru_cap_and_whitespace_password(self):
        limiter = accounts.RateLimiter(window_sec=900, max_failures=5, backoffs=(5,), max_entries=5)
        for i in range(20):
            limiter.record_failure_retry_after_sec(f"user-{i}", now=100.0)
        self.assertLessEqual(len(limiter._entries), 5)
        self.assertIn("user-19", limiter._entries)
        self.assertNotIn("user-0", limiter._entries)

        with self.assertRaises(accounts.AccountError):
            accounts.validate_password(" " * 12)

    def test_wal_permissions_and_corrupt_db_exit_code(self):
        if os.name != "nt":
            wal_path = self.auth_dir / "accounts.sqlite-wal"
            if wal_path.exists():
                self.assertEqual(stat.S_IMODE(os.stat(wal_path).st_mode), 0o600)

        from realminute import teamserver
        corrupt_root = self.auth_dir.parent / "corrupt_data"
        corrupt_auth = corrupt_root / "_auth"
        corrupt_auth.mkdir(parents=True)
        (corrupt_auth / "accounts.sqlite").write_bytes(b"not a valid sqlite database")
        dist = self.auth_dir.parent / "dist"
        dist.mkdir(exist_ok=True)
        (dist / "meetings-app.js").write_text("// ok", encoding="utf-8")
        with mock.patch.dict("os.environ", {
            "REALMINUTE_AUTH_MODE": "local",
            "REALMINUTE_DATA_DIR": str(corrupt_root),
            "REALMINUTE_WEB_DIR": str(dist),
        }):
            self.assertEqual(teamserver.main(["--port", "0"]), 2)


if __name__ == "__main__":
    unittest.main()
