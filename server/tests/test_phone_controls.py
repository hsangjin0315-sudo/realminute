import unittest
from types import SimpleNamespace
from unittest import mock

import test_personal_devices_rm2 as rm2
import test_phone_accounts as accounts
import test_phone_web as web
from realminute import vault


class AccountControls(accounts.DesktopPhones):
    setUp = accounts.AccountPhoneTests.setUp

    def test_only_own_devices_can_be_released_even_by_an_admin(self):
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        self.login("admin")
        other = self._pair_phone()
        for count in (1, 0):
            status, state = self._pc_api("GET", accounts.DEVICES)
            self.assertEqual(status, 200)
            self.assertIs(state.get("can_disable"), False)
            self.assertEqual(len(state["devices"]), count)
            self.assertEqual(self._pc_api("POST", accounts.DEVICES, {"action": "disable"})[0], 403)
            self.assertEqual(self._pc_api("POST", accounts.DEVICES, {
                "action": "revoke", "device_id": phone["device_id"]})[0], 404)
            self.web_session(cookie, self.alpha)
            if count:
                self.assertEqual(self._exchange(other)[0], 200)
                self._revoke(other)
                self.assertEqual(self._exchange(other)[0], 401)


class ListenerControls(unittest.TestCase):
    setUp = web.WebSessionLifetimeTests.setUp
    _open = web.WebSessionLifetimeTests._open

    def test_a_request_from_the_stopped_listener_cannot_resume(self):
        devices = self.devices
        listener = devices.listener = SimpleNamespace(http=object())
        listener.close = lambda: setattr(listener, "http", None)

        def status(server):
            handler = rm2._FakeHandler("GET", headers={
                "Authorization": f"Bearer {self.token}", "X-Device-Id": self.device_id})
            handler.server = server
            devices.route(handler, "/recordings", {})
            return handler.status

        first = listener.http
        self.assertEqual(status(first), 200)
        devices.set_listener_enabled(False)
        self.assertEqual(status(first), 401)
        listener.http = object()
        devices.set_listener_enabled(True)
        self.assertEqual(status(first), 401)
        self.assertEqual(status(listener.http), 200)

    def test_failed_qr_save_closes_only_a_new_listener(self):
        devices = self.devices
        listener = devices.listener = SimpleNamespace(http=object())
        listener.start = lambda: setattr(listener, "http", object())
        listener.close = lambda: setattr(listener, "http", None)
        for running in (True, False):
            devices.set_listener_enabled(running)
            handler = rm2._FakeHandler(body={"action": "qr"})
            with mock.patch("realminute.vault.atomic_write_secret", side_effect=OSError):
                devices.manage(handler)
            self.assertEqual(handler.status, 503)
            self.assertEqual(listener.http is not None, running)
            self.assertEqual(devices.listener_enabled, running)

    def test_failed_changes_keep_the_registration_and_session_until_retry(self):
        devices = self.devices
        devices.backend = rm2._FakeBackend()
        cookie = self._open()[1]
        devices.listener = SimpleNamespace(http=object(), close=lambda: setattr(devices.listener, "http", None))

        def request(body=None):
            handler = rm2._FakeHandler("POST" if body else "GET", body=body)
            devices.manage(handler)
            return handler

        with mock.patch("realminute.vault.atomic_write_secret", side_effect=OSError):
            for action in ({"action": "disable"}, {"action": "revoke", "device_id": self.device_id}):
                self.assertEqual(request(action).status, 503)
                state = request().payload
                self.assertTrue(state["listener_running"])
                self.assertTrue(state["listener_enabled"])
                self.assertEqual(devices.web_session(cookie)[0], self.device_id)
        self.assertIs(request().payload["can_disable"], True)
        self.assertEqual(request({"action": "disable"}).status, 200)
        self.assertFalse(request().payload["listener_running"])
        self.assertIsNone(devices.web_session(cookie)[0])

    def test_failed_revoke_preserves_access_until_durable_retry(self):
        cookie = self._open()[1]
        with mock.patch.object(vault, "atomic_write_secret", side_effect=OSError):
            with self.assertRaises(OSError):
                self.devices.revoke_device(self.device_id)
        self.assertFalse(vault.load(self.devices.data)["devices"][self.device_id]["revoked"])
        self.assertEqual(self.devices.web_session(cookie)[0], self.device_id)
        self.assertTrue(self.devices.revoke_device(self.device_id))
        self.assertIsNone(self.devices.web_session(cookie)[0])
        self.assertTrue(vault.load(self.devices.data)["devices"][self.device_id]["revoked"])
        self.devices.close()
        self.devices = web.PersonalDevices(self.devices.data, None, clock=lambda: self.now)
        self.addCleanup(self.devices.close)
        self.assertEqual(self._open()[0], 401)
