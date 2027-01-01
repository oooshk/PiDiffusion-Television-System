"""Logging in with the figures from an authenticator app (auth.py, qr.py)."""
import base64
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auth
import qr

_TMP = Path(tempfile.mkdtemp())
auth.PATH = _TMP / "auth.json"
import app as station                 # noqa: E402

LAN = {"REMOTE_ADDR": "192.168.1.50"}
NOW = 1_800_000_000.0


class Codes(unittest.TestCase):
    def test_the_standards_own_examples(self):
        """RFC 6238, appendix B, cut to six figures."""
        key = base64.b32encode(b"12345678901234567890").decode()
        for at, want in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
                         (1234567890, "005924"), (2000000000, "279037"), (20000000000, "353130")):
            self.assertEqual(auth.totp_code(key, at // 30), want)


class LogIn(unittest.TestCase):
    def setUp(self):
        auth.PATH = _TMP / "auth.json"
        auth.PATH.unlink(missing_ok=True)
        auth._fails.clear()
        auth._totp_wrong.clear()
        auth._totp_new.clear()
        auth._totp_last = 0
        self.clock = [NOW]
        p = mock.patch.object(auth.time, "time", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: auth.PATH.unlink(missing_ok=True))
        self.c = station.app.test_client()

    def post(self, path, client=None, **body):
        return (client or self.c).post(path, json=body, environ_base=LAN)

    def code(self, steps=0):
        return auth.totp_code(auth._load()["totp"], int(self.clock[0]) // 30 + steps)

    def set_up(self):
        self.post("/api/auth/password", password="secret1")
        r = self.post("/api/auth/totp/start", current="secret1")
        self.assertEqual(r.status_code, 200)
        key = r.get_json()["key"]
        self.assertFalse(auth.totp_on())             # shown is not yet set up
        r = self.post("/api/auth/totp/confirm", code=auth.totp_code(key, int(NOW) // 30))
        self.assertEqual(r.status_code, 200)
        self.clock[0] += 60
        return key

    def test_a_code_lets_a_new_browser_in(self):
        self.set_up()
        other = station.app.test_client()
        self.assertEqual(other.get("/api/channels", environ_base=LAN).status_code, 401)
        self.assertEqual(self.post("/api/auth/login", other, code=self.code()).status_code, 200)
        self.assertEqual(other.get("/api/channels", environ_base=LAN).status_code, 200)

    def test_the_password_still_works(self):
        self.set_up()
        self.assertEqual(self.post("/api/auth/login", station.app.test_client(), password="secret1").status_code, 200)

    def test_each_code_works_once(self):
        self.set_up()
        code = self.code()
        self.assertEqual(self.post("/api/auth/login", code=code).status_code, 200)
        self.assertEqual(self.post("/api/auth/login", code=code).status_code, 401)

    def test_half_a_minute_out_is_let_off_and_more_is_not(self):
        self.set_up()
        self.assertFalse(auth.check_totp(self.code(-2)))
        self.assertFalse(auth.check_totp(self.code(+2)))
        self.assertTrue(auth.check_totp(self.code(-1)))
        self.assertTrue(auth.check_totp(" ".join((self.code(+1)[:3], self.code(+1)[3:]))))

    def test_nonsense_is_not_a_code(self):
        self.set_up()
        for bad in ("", None, "12345", "1234567", "abcdef", "١٢٣٤٥٦", 123456, ["1"], {}):
            self.assertFalse(auth.check_totp(bad), bad)
        self.assertEqual(self.post("/api/auth/login", code=None).status_code, 401)

    def test_it_needs_a_password_first(self):
        self.assertEqual(self.post("/api/auth/totp/start", current="").status_code, 400)
        self.assertFalse(auth.check_totp("000000"))

    def test_setting_up_or_removing_needs_the_password_even_when_logged_in(self):
        self.set_up()
        for what in ("start", "remove"):
            self.assertEqual(self.post(f"/api/auth/totp/{what}", current="nope").status_code, 403)
        self.assertTrue(auth.totp_on())

    def test_a_stranger_cannot_reach_the_setting_up(self):
        self.set_up()
        for what in ("start", "confirm", "remove"):
            self.assertEqual(self.post(f"/api/auth/totp/{what}", station.app.test_client(),
                                       current="secret1").status_code, 401)

    def test_an_unconfirmed_key_goes_stale(self):
        self.post("/api/auth/password", password="secret1")
        key = self.post("/api/auth/totp/start", current="secret1").get_json()["key"]
        self.clock[0] += 601
        self.assertFalse(auth.totp_confirm(auth.totp_code(key, int(self.clock[0]) // 30)))

    def test_wrong_codes_from_many_addresses_close_that_way_in(self):
        self.set_up()
        for i in range(auth.TOTP_WRONG_A_DAY):
            self.c.post("/api/auth/login", json={"code": "12345"}, environ_base={"REMOTE_ADDR": f"10.0.0.{i}"})
        self.assertEqual(self.post("/api/auth/login", code=self.code()).status_code, 429)
        self.assertEqual(self.post("/api/auth/login", password="secret1").status_code, 200)     # opens it again
        self.assertEqual(self.post("/api/auth/login", code=self.code()).status_code, 200)

    def test_removing_it_ends_other_logins_but_not_this_one(self):
        self.set_up()
        other = station.app.test_client()
        self.post("/api/auth/login", other, code=self.code())
        self.assertEqual(self.post("/api/auth/totp/remove", current="secret1").status_code, 200)
        self.assertEqual(other.get("/api/channels", environ_base=LAN).status_code, 401)
        self.assertEqual(self.c.get("/api/channels", environ_base=LAN).status_code, 200)
        self.assertFalse(auth.totp_on())

    def test_turning_the_login_off_forgets_it(self):
        self.set_up()
        auth.disable()
        self.assertNotIn("totp", auth._load())

    def test_the_login_page_asks_for_what_works(self):
        self.post("/api/auth/password", password="secret1")
        page = station.app.test_client().get("/login", environ_base=LAN).get_data(as_text=True)
        self.assertIn('id="byCode" hidden', page)
        self.assertNotIn('id="swap"', page)
        self.set_up()
        page = station.app.test_client().get("/login", environ_base=LAN).get_data(as_text=True)
        self.assertIn('id="byPw" hidden', page)
        self.assertIn('id="swap"', page)

    def test_the_link_always_fits_its_square(self):
        link = auth.totp_start()["link"]
        self.assertLessEqual(len(link), qr.LONGEST)
        self.assertRegex(link, r"^otpauth://totp/PiDiffusion:Control%20panel\?secret=[A-Z2-7]{32}&issuer=PiDiffusion$")


class Square(unittest.TestCase):
    def test_a_known_square(self):
        """One a barcode reader has read, so a later change cannot spoil it unseen."""
        import hashlib
        m = qr.matrix("http://192.168.1.10/remote?pair=123456")
        self.assertEqual((len(m), hashlib.sha256(str(m).encode()).hexdigest()[:16]), (29, "c427096571b3faf5"))

    def test_too_long_is_refused(self):
        self.assertEqual(len(qr.matrix("x" * qr.LONGEST)), 37)
        self.assertRaises(ValueError, qr.matrix, "x" * (qr.LONGEST + 1))

    def test_pairing_a_phone_shows_one(self):
        r = station.app.test_client().post("/api/auth/pair/new").get_json()
        self.assertTrue(re.match(r"<svg .*</svg>$", r["qr_svg"]))


if __name__ == "__main__":
    unittest.main()
