"""The national anthem in a window at closedown."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import producer
from direct_playout import DirectPlayout
from playout import film_window as fw


class Ending(unittest.TestCase):
    CROP = "x crop=1920:1080:0:0\nx crop=1440:1080:240:0\n"

    def test_words_over_the_black_are_kept(self):
        """TVS, 1985: "don't forget to switch off the set", over a black screen."""
        log = self.CROP + "black_start:54.5 black_end:69.75 black_duration:15.25\n"
        self.assertEqual(fw.look(log, 70.0, 64.4), ("1440:1080:240:0", 64.4))

    def test_silence_over_the_black_is_not(self):
        log = "black_start:54.5 black_end:69.75\nsilence_start: 48.2\nsilence_end: 64.4 | silence_duration: 16.2"
        self.assertEqual(fw.look(log, 70.0, 64.4)[1], 54.5)
        self.assertEqual(fw.look("black_start:54.5 black_end:70\nsilence_start: 48.2\n", 70.0, 70.0)[1], 54.5)

    def test_a_dark_scene_or_no_black_changes_nothing(self):
        self.assertEqual(fw.look("black_start:51 black_end:51.7", 70.0, 70.0)[1], 70.0)
        self.assertEqual(fw.look("", 70.0, 0.0), (None, 70.0))


class Design(unittest.TestCase):
    def test_the_window_is_four_by_three_and_even(self):
        for style in ("blue", "bars"):
            x, y, w, h, fit = fw._window(fw.design(style), 1280, 720)
            self.assertAlmostEqual(w / h, 4 / 3, delta=0.02)
            self.assertFalse((x | y | w | h) & 1)
            self.assertEqual(fit, "cover")

    def test_a_window_off_the_edge_is_brought_in(self):
        t = {"elements": [{"type": "image", "source": "film", "x_frac": 0.8, "y_frac": 0.5, "w_frac": 0.5, "h_frac": 0.9}]}
        x, y, w, h, _ = fw._window(t, 1280, 720)
        self.assertLessEqual((x + w, y + h), (1280, 720))
        self.assertIsNone(fw._window({"elements": []}, 1280, 720))

    def test_the_kind_is_known_and_never_drawn_at_random(self):
        self.assertIn(fw.KIND, producer.CARD_KIND_LABELS)
        self.assertEqual(producer.template_pool({"kinds": [fw.KIND]}), "furniture")

    def test_the_design_draws(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(producer, "_load_registry", return_value=[]):
            out = producer.render_still(fw.KIND, {"station_name": "ETV"}, fw.design(), Path(d) / "a.png")
            from PIL import Image
            with Image.open(out) as im:
                self.assertEqual(im.convert("RGB").getpixel((im.width // 2, im.height // 3)), (0, 0, 0))


class Step(unittest.TestCase):
    def files(self, made, **step):
        p = DirectPlayout.__new__(DirectPlayout)
        p._safe_exists = lambda f: True
        p._with_silent_audio = lambda f: f
        with mock.patch.object(fw, "ensure", return_value=made) as ensure:
            return p._build_sequence_step_raw({"type": "bumper", "path": "/film.mp4", **step}), ensure

    def test_in_a_window_when_asked(self):
        got, _ = self.files("/framed.mp4", window=True)
        self.assertEqual(got, ["/framed.mp4"])

    def test_as_it_is_when_that_fails_or_is_not_asked(self):
        self.assertEqual(self.files(None, window=True)[0], ["/film.mp4"])
        got, ensure = self.files("/framed.mp4")
        self.assertEqual(got, ["/film.mp4"])
        ensure.assert_not_called()

    def test_a_failure_making_it_is_not_fatal(self):
        with mock.patch.object(fw, "_template", return_value=fw.design()), \
                mock.patch.object(fw.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertIsNone(fw.ensure(__file__))


class Lists(unittest.TestCase):
    def rows(self, words):
        """Where each line of a list starts."""
        import numpy as np
        el = {"type": "text", "text": words, "x_frac": 0, "y_frac": 0, "w_frac": 1, "h_frac": 1, "align": "left",
              "valign": "top", "color": "#ffffff", "font_file": "fonts/FiraSans-Bold.ttf", "font_size": 40}
        lit = np.asarray(producer._render_frame({"type": "color", "color1": "#000000", "color2": "#000000",
                                                 "frame": False},
                                                [el]).convert("L")).max(axis=1) > 128
        return [i for i in range(1, len(lit)) if lit[i] and not lit[i - 1]]

    def test_the_letters_in_a_line_do_not_move_the_next(self):
        self.assertEqual(self.rows("Hg\nHm\nHm\nHm"), self.rows("Hm\nHm\nHm\nHm"))
