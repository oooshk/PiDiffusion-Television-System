"""Cards are made from a still while a programme is on.

On 25 December 2026 that cost the picture on air more frames than everything
else put together: every frame of the card unpacked the still again, at the
same priority as the film."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import producer
from playout import title_card


class Cards(unittest.TestCase):
    def commands(self):
        seen = []

        def run(cmd, **_kw):
            seen.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch("subprocess.run", run):
            for secs, fades in ((3.5, True), (3.5, False), (0, True)):
                self.assertTrue(producer._encode_held_clip(Path("a.png"), Path("a.mp4"), secs, fades=fades))
            self.assertTrue(title_card._render_held_clip(Path("a.png"), Path("a.mp4"), 3.5))
        return seen

    def test_behind_the_film_and_the_still_is_read_once(self):
        seen = self.commands()
        self.assertEqual(len(seen), 4)
        for cmd in seen:
            self.assertEqual(cmd[:4], ["nice", "-n", "10", "ffmpeg"])
            self.assertNotIn("-loop", cmd)
            vf = cmd[cmd.index("-vf") + 1]
            self.assertTrue(vf.startswith("format=yuv420p,loop=loop=-1:size=1:start=0,"), vf)
            self.assertIn("-t", cmd, "a held still never ends by itself")

    def test_fades_only_where_they_were(self):
        faded = ["fade=" in c[c.index("-vf") + 1] for c in self.commands()]
        self.assertEqual(faded, [True, False, False, True])


if __name__ == "__main__":
    unittest.main()
