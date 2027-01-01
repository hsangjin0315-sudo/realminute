from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from threading import Event
from unittest.mock import patch

import pytest

from realminute.accounts import AccountStore


def overlapping_writes(first_store, first, second_store, second):
    ready = Event()
    competing = Event()
    commit = first_store._tx_commit

    def wait_for_competitor():
        ready.set()
        assert competing.wait(5), "Second writer never attempted its transaction"
        commit()

    def observe_begin(sql):
        if sql.startswith("BEGIN"):
            competing.set()

    with ThreadPoolExecutor(max_workers=1) as pool, patch.object(first_store, "_tx_commit", wait_for_competitor):
        pending = pool.submit(first)
        if not ready.wait(5):
            pending.result()
            pytest.fail("First writer never reached commit")
        second_store._conn.set_trace_callback(observe_begin)
        try:
            result = second()
        finally:
            second_store._conn.set_trace_callback(None)
        return pending.result(), result


@pytest.mark.parametrize("action", ["logout", "suspend"])
@pytest.mark.parametrize("renew_first", [True, False], ids=["renew-first", "renew-last"])
def test_renewal_overlaps_session_removal(tmp_path, action, renew_first):
    directory = tmp_path / "auth"
    with closing(AccountStore(directory)) as store, closing(AccountStore(directory)) as other:
        admin = store.bootstrap_admin("admin@example.com", "Admin", "SyntheticStrongPass1!")
        _, invite = store.create_invite(admin["id"], groups=["user"])
        user = store.signup_with_invite(invite, "member@example.com", "Member", "SyntheticStrongPass2!")
        session, token = store.create_session(user, ttl_sec=600)
        _, sibling = store.create_session(user)
        renew = partial(store.renew_session, token)
        if action == "logout":
            remove = partial(other.revoke_session, token)
        else:
            remove = partial(other.suspend_user, admin["id"], user["id"])

        if renew_first:
            renewed, removed = overlapping_writes(store, renew, other, remove)
            assert renewed[1]["id"] == session["id"]
            assert renewed[1]["expires_at"] > session["expires_at"]
        else:
            removed, renewed = overlapping_writes(other, remove, store, renew)
            assert renewed is None

        assert store.resolve_session(token) is None
        assert other.renew_session(token) is None
        assert store._conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session["id"],)).fetchone() is None
        if action == "logout":
            assert removed == (user["id"], session["id"])
            assert store.user_by_id(user["id"])["status"] == "active"
            assert store.resolve_session(sibling) is not None
        else:
            assert removed["status"] == "suspended"
            assert store.user_by_id(user["id"])["status"] == "suspended"
            assert store.resolve_session(sibling) is None
            other.reactivate_user(admin["id"], user["id"])
            assert store.resolve_session(token) is None
            assert store.resolve_session(sibling) is None
