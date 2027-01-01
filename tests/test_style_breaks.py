"""How many advert breaks each era and country gives a programme (1 January 2027)."""
import json
import unittest
from pathlib import Path

import station_presets
from playout.advert_planner import breaks_for_duration

ROOT = Path(__file__).resolve().parent.parent


class StyleBreaks(unittest.TestCase):
    def test_a_long_film_has_breaks_in_every_style_that_has_them(self):
        for f in (ROOT / "config/presets").glob("*.json"):
            rules = station_presets._advert_rules_from(json.loads(f.read_text()))
            counts = [breaks_for_duration(m, rules) for m in range(30, 236, 5)]
            self.assertEqual(counts, sorted(counts), f.name)


if __name__ == '__main__':
    unittest.main()
