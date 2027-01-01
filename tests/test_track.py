"""The stations whose music is cut from a recording of their own."""
import importlib
import unittest

from branding.channel_coast.music import RATE
from branding.track import cut

# Each of them, and its long film.
LONG = {"matinee": "countdown", "channel_coast": "long", "limelight": "long", "nightwave": "long", "pdnn": "titles", "pdsn": "titles"}


class OwnRecordings(unittest.TestCase):
    def test_every_piece_makes_a_sound_from_its_first_moment_and_ends_in_silence(self):
        for pack, long in LONG.items():
            music, film = (importlib.import_module(f"branding.{pack}.{m}") for m in ("music", "film"))
            for what in ("ident", "short", "out", "in", long):
                a = music.PIECES[what]()
                self.assertAlmostEqual(len(a) / RATE, film.FILMS[what][1], 2, (pack, what))
                if what in ("out", "in") and pack not in ("pdnn", "pdsn"):    # nothing is played going to adverts and back
                    self.assertEqual(abs(a).max(), 0, (pack, what))
                    continue
                self.assertGreater(abs(a[:RATE // 5]).max(), 0.03, (pack, what))
                self.assertLess(abs(a[-50:]).max(), 0.01, (pack, what))
                self.assertLess(abs(a).max(), 0.85)

    def test_every_goodnight_is_from_the_stations_own_recording(self):
        """Coast's and Nightwave's were still their older tunes (1 January 2027)."""
        from unittest import mock
        from branding import track
        for pack in LONG:
            music, used = importlib.import_module(f"branding.{pack}.music"), []
            real = track.cut
            with mock.patch.object(track, "cut", side_effect=lambda f, *a, **k: used.append(f.parent.name) or real(f, *a, **k)):
                a = music.PIECES["goodnight"]()
            self.assertEqual(used, [pack])
            self.assertEqual(len(a), 64 * RATE)
            loud = lambda t: float((a[int(t * RATE):int((t + 4) * RATE)] ** 2).mean() ** 0.5)
            self.assertGreater(loud(20), 0.03, pack)
            self.assertLess(loud(60), 0.03, pack)

    def test_a_join_does_not_click(self):
        """Nothing at a join steps further than the music itself does."""
        import numpy as np
        from branding.matinee import music as m
        a = m.startup()
        at = int((m._on(53) - 0.14) * RATE)
        step = lambda x: float(abs(np.diff(x, axis=0)).max())
        self.assertLess(step(a[at - 600:at + 600]), 1.5 * step(a))
        self.assertGreater(float(np.sqrt((a[at - 600:at + 600] ** 2).mean())), 0.01)

    def test_the_mark_lands_when_the_tune_does(self):
        """At an ident's landing the music is louder than just before it."""
        import numpy as np
        for pack in ("limelight", "nightwave"):
            m = importlib.import_module(f"branding.{pack}.music")
            at = m.LANDS if pack == "limelight" else m.LANDS - m.STARTS["ident"] + 0.03
            a = m.PIECES["ident"]()
            loud = lambda t: float(np.sqrt((a[int(t * RATE):int((t + 0.08) * RATE)] ** 2).mean()))
            self.assertGreater(loud(at), 1.15 * loud(at - 0.1), pack)

    def test_only_the_long_film_of_matinee_says_its_name(self):
        """The recording with the word in it is not cut up for the short pieces."""
        from unittest import mock
        from branding.matinee import film, music
        used = {}
        for what in ("ident", "short", "startup", "countdown"):
            with mock.patch.object(music, "cut", side_effect=lambda f, *a, **k: used.update({what: f.name}) or 1.0):
                music.PIECES[what]()
        self.assertEqual({w for w, f in used.items() if f == "countdown.mp3"}, {"countdown"})
        a = music.short()
        loud = lambda t: float((a[int(t * RATE):int((t + 0.08) * RATE)] ** 2).mean() ** 0.5)
        self.assertGreater(loud(music.LANDS), 1.1 * loud(music.LANDS - 0.1))
        self.assertAlmostEqual(music.LANDS, 0.77, 2)        # where film.short lights the screen

    def test_short_recordings_are_filled_out_with_silence(self):
        from branding.matinee.music import _TRACK
        self.assertEqual(len(cut(_TRACK, 3.0, (19.0, 20.0))), 3 * RATE)

    def test_the_long_films_can_be_drawn_all_through(self):
        for pack, what in LONG.items():
            paint, secs = importlib.import_module(f"branding.{pack}.film").FILMS[what]
            for t in (0.0, secs * 0.3, secs * 0.5, secs * 0.65, secs * 0.85, secs - 0.04):
                self.assertEqual(paint(t, "ANOTHER NAME", "").size, (1280, 720))

    def test_coasts_light_becomes_its_mark(self):
        """Its bands leave the lamp, and by the time the name is up they are the mark itself."""
        import numpy as np
        from PIL import ImageChops
        from branding.channel_coast import film, lighthouse
        from branding.channel_coast.art import stripes
        back, front = lighthouse.bands(film.LANDS + 0.75, 0.35, film.LANDS, film.SIZE, film.CX, film.CY)
        mark = stripes(film.SIZE, film.CX, film.CY, t=film.LANDS + 0.75)
        off = np.asarray(ImageChops.difference(front.getchannel("A"), mark.getchannel("A"))) > 128
        self.assertLess(off.sum(), 0.06 * (np.asarray(mark.getchannel("A")) > 128).sum())
        self.assertIsNone(back.getbbox())
        for t in (0.0, 0.4, 1.0, 2.5, 4.0, 5.1, 6.3, 8.96):
            self.assertEqual(film.ident(t, "ANOTHER NAME", "").size, (1280, 720))


if __name__ == "__main__":
    unittest.main()
