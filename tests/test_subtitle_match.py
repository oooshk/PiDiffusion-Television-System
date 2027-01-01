"""subtitle_match.measure: a true match stands out, a lucky one does not."""
import unittest

import numpy as np

from subtitle_match import measure


class MeasureTests(unittest.TestCase):
    SUB = 20000

    def _scores(self, *peaks):
        rng = np.random.default_rng(1)
        s = np.convolve(rng.normal(size=60000), np.ones(200) / 200, "same") * 1000
        zero = len(s) - 1 - self.SUB
        for offset, height in peaks:
            s[zero - offset] = height
        s[:zero - 12000] = -np.inf
        s[zero + 12000:] = -np.inf
        return s

    def test_a_clear_match(self):
        m = measure(self._scores((-104, 1000.0)), self.SUB, -104, 1000.0)
        self.assertEqual(m["offset"], -1.04)
        self.assertGreater(m["sure"], 9)
        self.assertGreater(m["sure"] - m["rival"], 4)

    def test_two_places_as_good_as_each_other(self):
        m = measure(self._scores((-9785, 330.0), (0, 320.0)), self.SUB, -9785, 330.0)
        self.assertLess(m["sure"] - m["rival"], 1)
        self.assertEqual(m["stay"], m["rival"], "the rival is where it already was")

    def test_nothing_to_compare_with(self):
        self.assertNotIn("sure", measure(np.zeros(500), 100, 0, 0.0))


if __name__ == "__main__":
    unittest.main()
