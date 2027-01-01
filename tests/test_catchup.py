"""Catch-up: the progress bar, and its adverts (off, skippable or locked)."""
import threading
import time
import unittest
from unittest import mock

import guide_config
from direct_playout import DirectPlayout
from playout import catchup
from playout.catchup_bar import clock, left, render_bar

FILM, CARD = "/films/film.mp4", "/cards/card.mp4"


class FastPlayer:
    """mpv with a clock that runs 500 times too fast."""
    SPEED = 500.0

    def __init__(self, lengths):
        self.lengths, self.path, self.played = lengths, None, []
        self.base, self.t0, self.paused, self.overlays = 0.0, 0.0, False, []

    def _pos(self):
        run = 0 if self.paused else (time.monotonic() - self.t0) * self.SPEED
        return min(self.base + run, self.lengths[self.path])

    def loadfile(self, path):
        self.path, self.base, self.t0 = path, 0.0, time.monotonic()
        self.played.append(path)

    def get(self, name):
        if name == "path":
            return self.path
        if name == "pause":
            return self.paused
        if name == "osd-width":
            return 1280
        if name == "osd-height":
            return 720
        if self.path is None:
            return None
        return {"time-pos": self._pos(), "duration": self.lengths[self.path],
                "eof-reached": self._pos() >= self.lengths[self.path]}.get(name)

    def command(self, *a):
        if a[0] == "seek":
            self.base, self.t0 = float(a[1]), time.monotonic()
        elif a[:2] == ("set_property", "pause"):
            self.base, self.t0, self.paused = self._pos(), time.monotonic(), bool(a[2])
        elif a[0].startswith("overlay"):
            self.overlays.append(a[0])

    def seek_abs(self, s):
        self.command("seek", s, "absolute")


class Catchup(unittest.TestCase):
    def setUp(self):
        self.ads = [f"/ads/{i}.mp4" for i in range(20)]
        self.cfg = {**guide_config.DEFAULTS}
        lengths = {FILM: 1000.0, CARD: 5.0, **{a: 30.0 for a in self.ads}}
        self.p = p = DirectPlayout.__new__(DirectPlayout)
        p.mpv = FastPlayer(lengths)
        p.__dict__.update(
            _stop=threading.Event(), _hold_changed=threading.Event(), _hold_gen=1,
            _hold_files=[CARD, FILM], _hold_label="Highway", _hold_segments=None,
            _hold_freeze=False, _hold_then="guide", _pre_guide=None, _tape_paused=False,
            _log_step_air=lambda *a, **k: None, _set_dog=lambda *a, **k: None,
            _safe_exists=lambda f: True, epg_on=lambda: False, tapes_on=lambda: False,
            _seek_when_ready=p.mpv.seek_abs, _overlay_bytes=lambda path, data: str(path),
            predict_break_offsets=lambda *a, **k: [300.0, 600.0])
        queue = list(self.ads)
        p._pick_break_adverts = lambda rules, cap, by_hand=False: [queue.pop(0), queue.pop(0)] if len(queue) > 1 else []
        for target, name, new in ((guide_config, "load", lambda: dict(self.cfg)),
                                  (catchup.duration_cache, "get_duration", lambda f, **k: lengths.get(f)),
                                  (catchup, "_POLL", 0.005)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)
        self.addCleanup(self.stop)
        self.t = None

    def start(self, mode="off", at=0.0, info=None):
        self.cfg["catchup_adverts"] = mode
        self.done = []
        self.t = threading.Thread(target=lambda: self.done.append(
            self.p._play_catchup(list(self.p._hold_files), 1, at, info)), daemon=True)
        self.t.start()

    def stop(self):
        self.p._stop.set()
        if self.t:
            self.t.join(3)

    def until(self, test):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if test():
                return
            time.sleep(0.002)
        self.fail("never happened")

    def finish(self):
        self.t.join(20)
        self.assertEqual(self.done, [True])

    def in_film(self):
        st = self.p._catchup_now()
        return bool(st and st["up"])

    def skip(self, secs):
        return self.p.seek_relative(secs)

    def ads_played(self):
        return [f for f in self.p.mpv.played if f in self.ads]

    def test_without_adverts_it_is_the_card_and_the_programme(self):
        self.start("off")
        self.finish()
        self.assertEqual(self.p.mpv.played, [CARD, FILM])

    def test_adverts_before_and_at_each_break_once(self):
        self.start("locked")
        self.finish()
        a = self.ads
        self.assertEqual(self.p.mpv.played, [CARD, a[0], a[1], FILM, a[2], a[3], FILM, a[4], a[5], FILM])

    def test_locked_adverts_cannot_be_skipped(self):
        self.start("locked")
        self.until(lambda: self.p.transport_state()["adverts"])
        self.assertEqual(self.p.transport_state()["adverts"], "locked")
        for secs in (30, 300, -10):
            self.assertEqual(self.skip(secs)["status"], "ignored")
        self.finish()
        self.assertEqual(len(self.ads_played()), 6)

    def test_skipping_past_locked_breaks_plays_one_then_lands_where_asked(self):
        self.start("locked")
        self.until(self.in_film)
        self.assertTrue(self.skip(700)["adverts"])
        self.until(lambda: self.p.mpv.played.count(FILM) == 2)
        self.until(self.in_film)
        self.assertGreaterEqual(self.p.mpv._pos(), 700)
        self.assertEqual(len(self.ads_played()), 4)      # two before, two at the skip
        self.skip(-650)                                 # back over both: neither again
        self.finish()
        self.assertEqual(len(self.ads_played()), 4)

    def test_skippable_adverts_are_skipped(self):
        self.start("skippable")
        self.until(lambda: self.p.transport_state()["adverts"])
        self.assertEqual(self.skip(300)["status"], "ok")
        self.until(self.in_film)
        self.assertLessEqual(len(self.ads_played()), 1)
        self.assertFalse(self.skip(700)["adverts"])     # past both breaks, no adverts
        self.finish()
        self.assertLessEqual(len(self.ads_played()), 1)

    def test_the_guide_brings_it_back_with_the_adverts_still_owed(self):
        self.start("locked")
        self.until(lambda: len(self.ads_played()) == 3)   # part way through the 300s break
        self.p._snapshot_before_guide()
        snap = self.p._pre_guide
        self.assertAlmostEqual(snap["at"], 300, delta=60)
        self.assertEqual(snap["catchup"]["done"], [0.0])
        self.stop()
        self.p._stop.clear()
        self.p.mpv.played.clear()
        self.start("locked", at=snap["at"], info=snap["catchup"])
        self.finish()
        self.assertEqual(self.p.mpv.played[-1], FILM)
        self.assertNotIn(CARD, self.p.mpv.played)
        self.assertEqual(len(self.ads_played()), 4)

    def test_the_bar_goes_up_for_skips_and_stays_while_paused(self):
        self.start("off")
        self.until(self.in_film)
        self.skip(30)
        self.assertEqual(self.p.mpv.overlays[-1], "overlay-add")
        with mock.patch.object(catchup.threading, "Timer") as timer:
            self.p.hold_transport("pause")
            self.assertEqual(self.p.mpv.overlays[-1], "overlay-add")
            timer.assert_not_called()
            self.p.hold_transport("play")
            timer.assert_called_once()

    def test_a_key_during_the_card_does_nothing(self):
        self.start("off")
        self.assertEqual(self.skip(30)["status"], "ignored")


class Bar(unittest.TestCase):
    def test_words(self):
        self.assertEqual((clock(65), clock(3725)), ("1:05", "1:02:05"))
        self.assertEqual((left(20), left(1500), left(5400)),
                         ("less than a minute left", "25 min left", "1 hr 30 min left"))

    def test_draws_whatever_it_is_given(self):
        for state in ("play", "pause", "ff", "rew", "ads"):
            for pos, dur in ((0, 0), (0, 100), (100, 100), (500, 100)):
                self.assertGreater(render_bar(state, "A very long title " * 9, pos, dur, [50]).width, 900)


class Settings(unittest.TestCase):
    def test_off_unless_chosen_and_nonsense_is_off(self):
        self.assertEqual(guide_config.DEFAULTS["catchup_adverts"], "off")
        with mock.patch.object(guide_config, "_PATH") as path:
            path.read_text.return_value = '{"catchup_adverts": "always", "catchup_advert_seconds": 9999}'
            cfg = guide_config.load()
        self.assertEqual((cfg["catchup_adverts"], cfg["catchup_advert_seconds"]), ("off", 180))
