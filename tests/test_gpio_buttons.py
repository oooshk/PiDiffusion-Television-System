"""Push buttons wired to the Pi's pins. The pins here are pipes: a 1 is a press, a 0 is letting go."""
import errno
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import app as station
import gpio_buttons as g


class Pins(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.cfg = Path(d.name) / "config/gpio_buttons.json"
        self.ends, self.did, self.taken = {}, [], set()
        for name, value in (("CONFIG_PATH", self.cfg), ("_chip", lambda: os.devnull), ("_watch", self.watch), ("_thread", None), ("_last", None), ("_trouble", ""),
                            ("_used_by", lambda fd, pin: "sound" if pin in self.taken else ""), ("_events", lambda fd: [b == 49 for b in os.read(fd, 64)])):
            p = mock.patch.object(g, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(g.remote_actions, "dispatch", side_effect=lambda a, source="": self.did.append((a, source)))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.end)
        g._problems.clear()

    def end(self):
        g._stop.set()
        g._again()
        if g._thread:
            g._thread.join(3)
        g._stop.clear()
        for w in self.ends.values():
            os.close(w)

    def watch(self, fd, pin):
        if pin in self.taken:
            raise OSError(errno.EBUSY, "busy")
        r, w = os.pipe()
        if pin in self.ends:
            os.close(self.ends[pin])
        self.ends[pin] = w
        return r

    def until(self, what, secs=3.0):
        end = time.monotonic() + secs
        while not what() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(what())

    def push(self, pin, held=0.0):
        os.write(self.ends[pin], b"1")
        time.sleep(held)
        os.write(self.ends[pin], b"0")

    def go(self, **cfg):
        g.save({"enabled": True, **cfg})
        g.start()
        self.until(lambda: len(self.ends) >= len([b for b in g.load()["buttons"] if b["pin"] not in self.taken]))

    def test_off_until_it_is_turned_on(self):
        self.assertFalse(g.load()["enabled"])
        g.start()
        time.sleep(0.1)
        self.assertEqual(self.ends, {})

    def test_a_press_is_one_action(self):
        self.go()
        for pin in (5, 13, 26):
            self.push(pin)
        self.until(lambda: len(self.did) == 3)
        self.assertEqual(self.did, [("volume_up", "Button"), ("channel_up", "Button"), ("standby_toggle", "Button")])
        self.assertEqual(g.status()["last"]["at"], 37)

    def test_volume_goes_on_while_it_is_held_and_channel_does_not(self):
        with mock.patch.object(g, "FIRST", 0.1), mock.patch.object(g, "AGAIN", 0.04):
            self.go()
            self.push(6, held=0.4)
            self.until(lambda: len(self.did) >= 4)
            time.sleep(0.1)
            n = len(self.did)
            time.sleep(0.2)
            self.assertEqual(len(self.did), n, "it went on after it was let go")
            self.push(19, held=0.4)
            time.sleep(0.05)
        self.assertEqual([a for a, _ in self.did[n:]], ["channel_down"])

    def test_one_that_is_stuck_stops_in_the_end(self):
        with mock.patch.object(g, "FIRST", 0.02), mock.patch.object(g, "AGAIN", 0.02), mock.patch.object(g, "MOST", 0.2):
            self.go()
            os.write(self.ends[5], b"1")
            time.sleep(0.5)
            n = len(self.did)
            time.sleep(0.2)
        self.assertGreater(n, 3)
        self.assertEqual(len(self.did), n)

    def test_a_change_is_taken_up_at_once(self):
        self.go()
        g.save({"buttons": [{"action": "mute_toggle", "pin": 21}]})
        self.until(lambda: 21 in self.ends)
        self.push(21)
        self.until(lambda: self.did == [("mute_toggle", "Button")])

    def test_a_pin_somebody_else_has_does_not_stop_the_rest(self):
        self.taken = {19}
        self.go()
        self.push(5)
        self.until(lambda: self.did == [("volume_up", "Button")])
        st = g.status()
        self.assertEqual([p["pin"] for p in st["problems"]], [19])
        self.assertIn("Pin 35", st["problems"][0]["text"])
        self.assertEqual(next(p for p in st["pins"] if p["pin"] == 19)["used"], "sound")

    def test_finding_one_does_nothing_else(self):
        self.taken = {2, 3}
        self.go()
        os.write(self.ends[5], b"")
        import threading
        out = []
        t = threading.Thread(target=lambda: out.append(g.find(3)))
        t.start()
        self.until(lambda: 22 in self.ends)
        time.sleep(0.25)
        self.assertFalse({2, 3, *g.CONSOLE} & set(self.ends), "a pin that isn't free was tried")
        self.push(22)
        t.join(4)
        self.assertEqual((out, self.did), ([22], []))
        self.ends.clear()
        g._again()
        self.until(lambda: 5 in self.ends)      # and it is listening again
        self.push(5)
        self.until(lambda: self.did == [("volume_up", "Button")])

    def test_what_will_not_do(self):
        for bad in ([{"action": "volume_up", "pin": 5}, {"action": "mute_toggle", "pin": 5}], [{"action": "volume_up", "pin": 1}], [{"action": "volume_up", "pin": True}],
                    [{"action": "no_such_thing", "pin": 5}], [{"pin": 5}], ["x"]):
            with self.assertRaises(ValueError):
                g.save({"buttons": bad})
        self.assertFalse(self.cfg.exists())
        self.cfg.parent.mkdir()
        self.cfg.write_text('{"enabled": true, "buttons": [{"action": "gone", "pin": 5}]}')
        self.assertEqual(g.load(), {"enabled": True, "buttons": []})

    def test_the_usual_five_are_allowed_and_apart(self):
        self.assertEqual(g._tidy(g.USUAL), g.USUAL)
        self.assertEqual([g.PINS[b["pin"]] for b in g.USUAL], [29, 31, 33, 35, 37])
        self.assertEqual(len(set(g.PINS.values())), 26)
        self.assertFalse({1, 2, 4, 6, 9, 14, 17, 20, 25, 27, 28, 30, 34, 39} & set(g.PINS.values()), "power, ground or an add-on board's")


class Page(unittest.TestCase):
    def test_a_computer_with_no_pins(self):
        with mock.patch.object(g, "_chip", return_value=None):
            c = station.app.test_client()
            self.assertFalse(c.get("/api/buttons").get_json()["here"])
            r = c.post("/api/buttons/find", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("no Raspberry Pi pins", r.get_json()["error"])

    def test_saving_says_what_is_wrong(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(g, "CONFIG_PATH", Path(d) / "b.json"), mock.patch.object(g, "_chip", return_value=None):
            c = station.app.test_client()
            self.assertEqual(c.post("/api/buttons", json={"buttons": [{"action": "volume_up", "pin": 99}]}).status_code, 400)
            r = c.post("/api/buttons", json={"buttons": [{"action": "volume_up", "pin": 21}]})
            self.assertEqual(r.get_json()["buttons"], [{"action": "volume_up", "pin": 21}])
            self.assertEqual(json.loads((Path(d) / "b.json").read_text())["enabled"], False)
