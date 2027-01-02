"""Clock faces, and panels cut away around the clock."""
import re
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path

import producer
from playout import clock_faces, clock_ident

CLOCK = {"type": "clock", "color": "#ffffff", "x_frac": 0.35, "y_frac": 0.2, "w_frac": 0.3, "h_frac": 0.5}
BLUE = {"type": "color", "color1": "#0000ff", "color2": "#0000ff", "frame": False}
BAND = {"type": "rect", "x_frac": 0, "y_frac": 0.4, "w_frac": 1, "h_frac": 0.1, "fill_color": "#ff0000",
        "clock_gap": True}


def draw(elements, at=datetime(2026, 1, 1, 10, 9, 30), **k):
    return producer._render_frame(BLUE, elements, context={"clock_dt": at, "clock_show_seconds": True}, **k)


class Faces(unittest.TestCase):
    def test_every_face_draws_and_moves(self):
        for face in clock_faces.FACES:
            with self.subTest(face=face):
                a, b = draw([{**CLOCK, "face": face}]), draw([{**CLOCK, "face": face}],
                                                            datetime(2026, 1, 1, 10, 9, 45))
                self.assertNotEqual(a.tobytes(), draw([]).tobytes())
                self.assertNotEqual(a.tobytes(), b.tobytes())
                self.assertEqual(a.getpixel((5, 5)), (0, 0, 255))

    def test_an_old_design_or_an_unknown_face_has_the_regional_one(self):
        self.assertEqual(draw([CLOCK]).tobytes(), draw([{**CLOCK, "face": "regional"}]).tobytes())
        self.assertEqual(draw([CLOCK]).tobytes(), draw([{**CLOCK, "face": "gone"}]).tobytes())

    def test_an_edited_design_still_ticks_on_air(self):
        self.assertEqual(draw([{**CLOCK, "show_seconds": False}]).tobytes(), draw([CLOCK]).tobytes())

    def test_the_editor_offers_every_face(self):
        import app
        page = app.app.test_client().get("/").get_data(as_text=True)
        block = page[page.index('id="prEditFace"'):]
        self.assertEqual(re.findall(r'<option value="(\w+)">([^<]+)<', block[:block.index("</select>")]),
                         [(k, f.label) for k, f in clock_faces.FACES.items()])


class Gap(unittest.TestCase):
    def test_a_band_stops_at_a_round_gap_around_the_clock(self):
        img = draw([BAND, {**CLOCK, "color": "#0000ff"}])
        cx, cy, r = 640, 324, 180
        self.assertEqual(img.getpixel((cx, cy)), (0, 0, 255))
        self.assertEqual(img.getpixel((cx - r + 4, cy)), (0, 0, 255))
        self.assertEqual(img.getpixel((cx - r - 4, cy)), (255, 0, 0))
        # and round: less of it is cut away above the middle
        tall = draw([{**BAND, "y_frac": 0.2, "h_frac": 0.5}, {**CLOCK, "color": "#0000ff"}])
        self.assertEqual(tall.getpixel((500, 200)), (255, 0, 0))
        self.assertEqual(tall.getpixel((500, cy)), (0, 0, 255))

    def test_no_clock_no_gap(self):
        self.assertEqual(draw([BAND]).getpixel((640, 324)), (255, 0, 0))

    def test_the_picture_behind_a_reel_has_the_gap_too(self):
        """The reel draws everything but the clock once, and then the hands."""
        whole = [BAND, CLOCK]
        self.assertEqual(draw([BAND], layout=whole).getpixel((640, 324)), (0, 0, 255))
        with unittest.mock.patch.object(producer, "_load_registry", return_value=[
                {"id": "x", "background": BLUE, "elements": whole}]):
            at = datetime(2026, 1, 1, 10, 9, 30)
            self.assertEqual(clock_ident.frame_painter(template_id="x")(at).tobytes(), draw(whole, at).tobytes())

    def test_round_and_see_through(self):
        el = {"type": "rect", "shape": "round", "x_frac": 0.25, "y_frac": 0.25, "w_frac": 0.5, "h_frac": 0.5,
              "fill_color": "#ff0000", "opacity": 0.5, "border_color": "#00ff00", "border_width": 6}
        img = draw([el])
        self.assertEqual(img.getpixel((322, 182)), (0, 0, 255))
        self.assertAlmostEqual(img.getpixel((640, 360))[0], 127, delta=2)
        self.assertEqual(img.getpixel((640, 183)), (0, 255, 0))
        clear = producer._render_frame({"type": "transparent"}, [el], context={})
        self.assertEqual((clear.getpixel((322, 182))[3], clear.getpixel((640, 183))), (0, (0, 255, 0, 255)))
