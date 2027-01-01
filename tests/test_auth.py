import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auth

_TMP = Path(tempfile.mkdtemp())
auth.PATH = _TMP / "auth.json"        # before app is imported: its secret goes here
import app as station                 # noqa: E402

LAN = {"REMOTE_ADDR": "192.168.1.50"}


class AuthModule(unittest.TestCase):
    def setUp(self):
        auth.PATH.unlink(missing_ok=True)
        auth._fails.clear()
        auth._pending.clear()

    def test_off_by_default(self):
        self.assertFalse(auth.enabled())

    def test_password_rules_and_check(self):
        self.assertIsNotNone(auth.set_password("abc"))
        self.assertIsNone(auth.set_password("secret1"))
        self.assertTrue(auth.enabled())
        self.assertTrue(auth.check_password("secret1"))
        self.assertFalse(auth.check_password("nope"))
        self.assertNotIn("secret1", auth.PATH.read_text())

    def test_pairing_code_works_once(self):
        code = auth.new_pairing_code()["code"]
        tok = auth.claim(code, "Kitchen phone")
        self.assertTrue(tok)
        self.assertIsNone(auth.claim(code, "again"))
        dev = auth.device_for(tok)
        self.assertEqual(dev["name"], "Kitchen phone")
        self.assertNotIn(tok, auth.PATH.read_text())
        self.assertTrue(auth.revoke(dev["id"]))
        self.assertIsNone(auth.device_for(tok))

    def test_expired_code_refused(self):
        code = auth.new_pairing_code()["code"]
        auth._pending[code] = 0
        self.assertIsNone(auth.claim(code))

    def test_guessing_is_slowed(self):
        for _ in range(auth.MAX_FAILURES):
            auth.note_failure("x")
        self.assertGreater(auth.blocked("x"), 0)
        self.assertEqual(auth.blocked("y"), 0)


class Gate(unittest.TestCase):
    def setUp(self):
        auth.PATH.unlink(missing_ok=True)
        auth._fails.clear()
        self.c = station.app.test_client()

    def test_everything_open_while_off(self):
        r = self.c.get("/api/auth/status", environ_base=LAN)
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(self.c.get("/api/auth/devices", environ_base=LAN).status_code, 401)

    def test_on_blocks_the_panel_from_the_lan_but_not_the_pi(self):
        auth.set_password("secret1")
        self.assertEqual(self.c.get("/api/auth/devices", environ_base=LAN).status_code, 401)
        r = self.c.get("/", environ_base=LAN)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        local = {"REMOTE_ADDR": "127.0.0.1"}
        self.assertEqual(self.c.get("/api/auth/devices", environ_base=local).status_code, 200)
        # always open: the login page, the remote page itself, the Android probe
        self.assertEqual(self.c.get("/login", environ_base=LAN).status_code, 200)
        self.assertEqual(self.c.get("/remote", environ_base=LAN).status_code, 200)

    def test_login_then_in(self):
        auth.set_password("secret1")
        bad = self.c.post("/api/auth/login", json={"password": "x"}, environ_base=LAN)
        self.assertEqual(bad.status_code, 401)
        ok = self.c.post("/api/auth/login", json={"password": "secret1"}, environ_base=LAN)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.c.get("/api/auth/devices", environ_base=LAN).status_code, 200)
        # changing the password ends other logins
        other = station.app.test_client()
        other.post("/api/auth/login", json={"password": "secret1"}, environ_base=LAN)
        self.c.post("/api/auth/password", json={"password": "secret2", "current": "secret1"}, environ_base=LAN)
        self.assertEqual(other.get("/api/auth/devices", environ_base=LAN).status_code, 401)
        self.assertEqual(self.c.get("/api/auth/devices", environ_base=LAN).status_code, 200)

    def test_paired_remote_reaches_only_the_remote(self):
        auth.set_password("secret1")
        code = auth.new_pairing_code()["code"]
        r = self.c.post("/api/auth/pair/claim", json={"code": code}, environ_base=LAN)
        self.assertEqual(r.status_code, 200)
        with mock.patch.object(station, "remote_actions", create=True):
            self.assertNotEqual(self.c.post("/api/remote/nothing_real", json={}, environ_base=LAN).status_code, 401)
        self.assertEqual(self.c.get("/api/auth/devices", environ_base=LAN).status_code, 401)

    def test_paired_device_may_watch_the_viewer_but_not_change_it(self):
        auth.set_password("secret1")
        self.assertEqual(self.c.get("/api/viewer/status", environ_base=LAN).status_code, 401)
        key = auth.new_remote_key()
        self.assertEqual(self.c.get(f"/api/viewer/status?k={key}", environ_base=LAN).status_code, 401)
        self.c.post("/api/auth/pair/claim", json={"code": auth.new_pairing_code()["code"]}, environ_base=LAN)
        with mock.patch("remote_viewer._cfg", return_value={"feed_url": "", "slinger_url": "", "max_viewers": 1}):
            self.assertEqual(self.c.get("/api/viewer/status", environ_base=LAN).status_code, 200)
            self.assertEqual(self.c.get("/api/viewer/live.mp4", environ_base=LAN).status_code, 404)
            self.assertEqual(self.c.post("/api/viewer/key", json={"key": "Up"}, environ_base=LAN).status_code, 400)
        self.assertEqual(self.c.get("/api/viewer/settings", environ_base=LAN).status_code, 401)
        self.assertEqual(self.c.post("/api/viewer/settings", json={}, environ_base=LAN).status_code, 401)


class HouseKey(unittest.TestCase):
    """Home Assistant's own key opens what it asks for and nothing more."""

    def setUp(self):
        auth.PATH.unlink(missing_ok=True)
        auth.set_password("secret1")
        self.key = auth.new_house_key()
        self.c = station.app.test_client()

    def tearDown(self):
        auth.PATH.unlink(missing_ok=True)

    def get(self, path, key=None, method="GET"):
        return self.c.open(path, method=method, environ_base=LAN, json={} if method != "GET" else None,
                           headers={"X-Station-Key": key} if key else {}).status_code

    def test_the_channel_list_needs_the_key(self):
        self.assertEqual(self.get("/api/channels"), 401)
        self.assertEqual(self.get("/api/channels", "wrong"), 401)
        self.assertNotEqual(self.get("/api/channels", self.key), 401)

    def test_it_reads_the_list_but_cannot_change_it(self):
        for method in ("POST", "PUT", "DELETE"):
            self.assertEqual(self.get("/api/channels", self.key, method), 401)

    def test_nothing_else_opens(self):
        for path in ("/api/schedule", "/api/channels/folders", "/api/media-sources/config", "/api/auto-generate/config"):
            self.assertEqual(self.get(path, self.key), 401, path)
        self.assertEqual(self.get("/api/channels/switch", self.key, "POST"), 401)
        self.assertEqual(self.get("/", self.key), 302)

    def test_it_may_press_remote_buttons(self):
        self.assertTrue(auth.house_may("/api/remote/channel_up", "POST"))

    def test_the_key_is_not_kept_and_a_new_one_replaces_it(self):
        self.assertNotIn(self.key, auth.PATH.read_text())
        old, new = self.key, auth.new_house_key()
        self.assertFalse(auth.house_key_ok(old))
        self.assertTrue(auth.house_key_ok(new))

    def test_the_key_does_not_work_in_the_address(self):
        self.assertEqual(self.get("/api/channels?k=" + self.key), 401)


if __name__ == "__main__":
    unittest.main()
