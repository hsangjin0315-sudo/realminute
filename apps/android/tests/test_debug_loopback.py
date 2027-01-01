#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import itertools
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from kotlin_contract_runner import load

ROOT = Path(__file__).resolve().parents[3]
ANDROID = ROOT / "apps/android/app"
MAIN_CONFIG = ANDROID / "src/main/res/xml/network_security_config.xml"
DEBUG_CONFIG = ANDROID / "src/debug/res/xml/network_security_config.xml"
GRADLE = ANDROID / "build.gradle.kts"
ACTIVITY = ANDROID / "src/main/kotlin/com/realminute/android/MainActivity.kt"
UPLOADER = ANDROID / "src/main/kotlin/com/realminute/android/UploadService.kt"

C = load()
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
DEBUG_ORIGIN = "http://127.0.0.1:18999"
HTTPS_ORIGIN = "https://realminute.example"
PRINCIPAL_A = "a" * 64
PRINCIPAL_B = "b" * 64


def parse(raw: str, debug: bool):
    policy = C.get("OriginPolicy")
    if policy is None:
        return C["AllowedOrigin"].parse(raw)
    return C["AllowedOrigin"].parse(raw, policy.allowDebugLoopback(debug))


def server_allows(raw: str, debug: bool) -> bool:
    policy = C.get("OriginPolicy")
    if policy is None:
        return C["ServerSettings"].isAllowed(raw)
    return C["ServerSettings"].isAllowed(raw, policy.allowDebugLoopback(debug))


def decide(raw: str, method: str, origin_url: str, main: bool, debug: bool) -> str:
    origin = parse(origin_url, debug)
    if origin is None:
        return "cancel"
    policy = C.get("OriginPolicy")
    if policy is None:
        return C["Navigation"].decide(raw, method, origin, main)
    return C["Navigation"].decide(raw, method, origin, main, policy.allowDebugLoopback(debug))


def decision_table():
    rows = []
    for debug, scheme, host, port in itertools.product(
        (False, True), ("https", "http"),
        ("127.0.0.1", "localhost", "example.com", "10.0.2.2", "[::1]"),
        (443, 18999),
    ):
        raw = f"{scheme}://{host}:{port}"
        allowed = parse(raw, debug) is not None
        expected = scheme == "https" or (debug and host in LOOPBACK_HOSTS)
        rows.append((debug, raw, allowed, expected))
    return rows


def cleartext_nodes(root: ET.Element) -> list[ET.Element]:
    return [node for node in root.iter() if node.get("cleartextTrafficPermitted") == "true"]


class DebugLoopbackTest(unittest.TestCase):
    def test_release_rejects_every_plain_http_origin(self):
        rows = decision_table()
        self.assertEqual(len(rows), 40)
        for debug, raw, allowed, expected in rows:
            if debug:
                continue
            with self.subTest(url=raw):
                self.assertEqual(allowed, expected, raw)
                self.assertEqual(server_allows(raw, debug), expected, raw)
                if raw.startswith("http://"):
                    self.assertEqual(decide(raw, "GET", HTTPS_ORIGIN, True, debug), "cancel", raw)

    def test_debug_allows_only_loopback_plain_http(self):
        for debug, raw, allowed, expected in decision_table():
            if not debug:
                continue
            with self.subTest(url=raw):
                self.assertEqual(allowed, expected, raw)
                self.assertEqual(server_allows(raw, debug), expected, raw)
                decision = decide(raw, "GET", raw, True, debug)
                self.assertEqual(decision, "allowWithBridge" if expected else "cancel", raw)
        self.assertIsNotNone(parse(DEBUG_ORIGIN, True))
        self.assertIsNone(parse("http://example.com:18999", True))
        self.assertIsNone(parse("http://10.0.2.2:18999", True))
        self.assertIsNone(parse("http://127.0.0.1.evil.example:18999", True))

    def test_debug_loopback_keeps_account_scope_and_cookie_rules(self):
        self.assertTrue("OriginPolicy" in C, "OriginPolicy missing from BridgeContract.kt")
        self.assertTrue(C["OriginPolicy"].allowDebugLoopback(True))
        self.assertFalse(C["OriginPolicy"].allowDebugLoopback(False))
        origin = parse(DEBUG_ORIGIN, True)
        https = parse(HTTPS_ORIGIN, True)
        self.assertIsNotNone(origin)
        self.assertIsNotNone(https)
        self.assertEqual(C["AllowedOrigin"].url(origin), DEBUG_ORIGIN)
        sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
        debug_a = C["AccountScope"].derive(origin, PRINCIPAL_A, sha)
        debug_b = C["AccountScope"].derive(origin, PRINCIPAL_B, sha)
        https_a = C["AccountScope"].derive(https, PRINCIPAL_A, sha)
        self.assertIsNotNone(debug_a)
        self.assertNotEqual(debug_a, debug_b)
        self.assertNotEqual(debug_a, https_a)
        self.assertTrue(C["CookieMatch"].survivesLogout("rm_device"))
        self.assertTrue(C["CookieMatch"].survivesLogout("__Host-rm_device"))
        self.assertFalse(C["CookieMatch"].survivesLogout("session"))
        self.assertTrue(C["Navigation"].isWebLogout(DEBUG_ORIGIN + "/logout", "POST", origin, True))
        self.assertTrue(C["Navigation"].isWebLogout(DEBUG_ORIGIN + "/cdn-cgi/access/logout", "GET", origin, True))
        self.assertIn("Secure; HttpOnly; SameSite=Strict", ACTIVITY.read_text())

    def test_main_config_keeps_cleartext_disabled_for_every_host(self):
        root = ET.parse(MAIN_CONFIG).getroot()
        self.assertEqual(root.tag, "network-security-config")
        self.assertEqual(root.find("base-config").get("cleartextTrafficPermitted"), "false")
        self.assertEqual(cleartext_nodes(root), [])
        self.assertIsNone(root.find("debug-overrides"))
        self.assertIsNone(root.find(".//trust-anchors"))

    def test_debug_config_permits_cleartext_only_on_loopback_domains(self):
        root = ET.parse(DEBUG_CONFIG).getroot()
        self.assertEqual(root.tag, "network-security-config")
        self.assertEqual(root.find("base-config").get("cleartextTrafficPermitted"), "false")
        nodes = cleartext_nodes(root)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].tag, "domain-config")
        domains = nodes[0].findall("domain")
        self.assertEqual({node.text for node in domains}, set(LOOPBACK_HOSTS))
        self.assertTrue(all(node.get("includeSubdomains") == "false" for node in domains))
        self.assertIsNone(root.find("debug-overrides"))
        self.assertIsNone(root.find(".//trust-anchors"))

    def test_gradle_and_transport_wiring(self):
        self.assertIn("buildConfig = true", GRADLE.read_text())
        activity = ACTIVITY.read_text()
        uploader = UPLOADER.read_text()
        self.assertGreaterEqual(activity.count("OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG)"), 3)
        self.assertGreaterEqual(uploader.count("OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG)"), 2)
        self.assertIn("URL(endpoint).openConnection() as HttpURLConnection", activity)
        self.assertIn("url.openConnection() as HttpURLConnection", uploader)
        self.assertNotIn("as HttpsURLConnection", activity + uploader)
        self.assertIn("handler?.cancel()", activity)
        self.assertRegex(activity, r"instanceFollowRedirects = false")
        self.assertRegex(uploader, r"instanceFollowRedirects = false")

    def test_core_check_fails_when_disabled(self):
        self.assertTrue("OriginPolicy" in C, "OriginPolicy missing from BridgeContract.kt")
        policy = C["OriginPolicy"]
        original = policy.isAllowed
        try:
            policy.isAllowed = lambda scheme, host, debug: True
            with self.assertRaises(AssertionError):
                for _, raw, allowed, expected in decision_table():
                    self.assertEqual(allowed, expected, raw)
        finally:
            policy.isAllowed = original


class DebugOriginRegressionTest(unittest.TestCase):
    def test_connection_types_match_the_transport(self):
        for path in (ACTIVITY, UPLOADER):
            with self.subTest(file=path.name):
                source = path.read_text()
                self.assertIn("import java.net.HttpURLConnection", source)
                declared = re.findall(r"var connection: (\w+)\? = null", source)
                assigned = re.findall(r"connection = .*\.openConnection\(\) as (\w+)", source)
                self.assertEqual(declared, assigned)
                self.assertEqual(assigned, ["HttpURLConnection"])

    def test_http_navigation_stays_on_the_selected_origin(self):
        local = (DEBUG_ORIGIN, "http://localhost:18999", "http://127.0.0.1:19000")
        for source, target, main in itertools.product((HTTPS_ORIGIN, *local), local, (False, True)):
            with self.subTest(source=source, target=target, main=main):
                expected = "allowWithBridge" if main else "allowWithoutBridge"
                if source != target:
                    expected = "cancel"
                self.assertEqual(decide(target + "/", "GET", source, main, True), expected)
                logout = "logoutReset" if main and source == target else expected
                self.assertEqual(decide(target + "/logout", "POST", source, main, True), logout)
        self.assertEqual(decide(HTTPS_ORIGIN, "GET", DEBUG_ORIGIN, True, True), "allowWithoutBridge")

    def test_saved_origin_matches_the_browser_and_its_account(self):
        scopes = {}
        for host, scheme, port in itertools.product(LOOPBACK_HOSTS, ("http", "https"), (None, 80, 443, 18999)):
            base = f"{scheme}://{host}"
            default = 80 if scheme == "http" else 443
            raw = base if port is None else f"{base}:{port}"
            browser = base if port in (None, default) else raw
            with self.subTest(url=raw):
                origin = parse(raw, True)
                self.assertIsNotNone(origin)
                self.assertEqual(origin.port, port or default)
                saved = C["AllowedOrigin"].url(origin)
                self.assertEqual(saved, browser)
                self.assertEqual(parse(saved, True), origin)
                self.assertTrue(C["AllowedOrigin"].matchesUrl(origin, browser))
                self.assertEqual(decide(browser + "/", "GET", saved, True, True), "allowWithBridge")
                scope = C["AccountScope"].derive(origin, PRINCIPAL_A, str)
                self.assertEqual(scopes.setdefault(browser, scope), scope)
        self.assertEqual(len(set(scopes.values())), len(scopes))

    def test_only_the_matching_device_cookie_is_restored(self):
        clear = ACTIVITY.read_text().split("private fun clearCookies(")[1].split("\n    }")[0]
        self.assertNotIn('manager.setCookie(url, "$item; Path=/; Secure;', clear)
        self.assertIn('val secure = origin.scheme == "https"', clear)
        self.assertIn("CookieMatch.survivesLogout(name, secure)", clear)
        self.assertRegex(clear, r'val attributes = if \(secure\) "Secure; HttpOnly; SameSite=Strict"'
                                r'\s+else "HttpOnly; SameSite=Strict"')
        self.assertIn('manager.setCookie(url, "$item; Path=/; $attributes")', clear)
        names = ("rm_device", "__Host-rm_device", "rm_session", "__Host-rm_session", "other")
        for secure, device in ((False, "rm_device"), (True, "__Host-rm_device")):
            kept = [name for name in names if C["CookieMatch"].survivesLogout(name, secure)]
            self.assertEqual(kept, [device])


if __name__ == "__main__":
    unittest.main()
