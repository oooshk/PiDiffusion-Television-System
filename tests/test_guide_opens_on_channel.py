"""The guide opens on the channel being watched, not the first row."""
import unittest
from unittest import mock

from playout import epg


class OpensOnWatchedChannelTests(unittest.TestCase):
    def test_row_and_page_follow_the_watched_channel(self):
        chans = [{"number": n, "name": f"C{n}"} for n in range(1, 13)]
        r = epg.render_epg(None, on_air=10, focus_channel=10, channels_override=chans)
        self.assertGreater(r["pages"], 1)
        self.assertEqual(r["page"] * r["per_page"] + r["focus_row"], 9)

    def test_without_it_the_old_default_stands(self):
        chans = [{"number": n, "name": f"C{n}"} for n in range(1, 4)]
        r = epg.render_epg(None, on_air=3, channels_override=chans)
        self.assertEqual((r["page"], r["focus_row"]), (0, 0))


class GuideKeyOpensOnWatchedChannelTests(unittest.TestCase):
    """The Guide key opens through toggle_epg, which passes page=0 — the
    first version of this only worked when no page was given at all."""

    def _opened_with(self, page):
        from direct_playout import DirectPlayout
        p = DirectPlayout.__new__(DirectPlayout)
        p._channel_number = 4
        p._epg_confirm = None
        p._epg_state = None
        p.epg_on = lambda: False
        seen = {}
        with mock.patch("playout.epg.render_epg",
                        side_effect=lambda *_a, **kw: seen.update(kw)):
            p._show_epg_locked(page, 0, 0, 0, 0, 0)
        return seen.get("focus_channel")

    def test_toggle_open_starts_on_the_watched_channel(self):
        self.assertEqual(self._opened_with(0), 4)
        self.assertEqual(self._opened_with(None), 4)

    def test_asking_for_a_later_page_is_respected(self):
        self.assertIsNone(self._opened_with(2))


if __name__ == "__main__":
    unittest.main()
