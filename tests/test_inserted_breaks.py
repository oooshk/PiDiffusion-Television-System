"""Programme time vs file time for recordings with inserted breaks left out."""

import unittest

from inserted_breaks import ContentMap


# The Blockbusters episode the feature was built from: a Challenge break in
# the middle and Challenge's adverts after the credits, in a 1808 s file.
BB = [(642.0, 837.0), (1652.0, 1808.0)]


class ContentMapTest(unittest.TestCase):
    def test_no_blocks_is_identity(self):
        cm = ContentMap([])
        self.assertFalse(cm)
        for t in (0, 10.5, 999):
            self.assertEqual(cm.to_file(t), t)
            self.assertEqual(cm.to_file(t, "until"), t)
            self.assertEqual(cm.from_file(t), t)
        self.assertEqual(cm.interior_positions(1000), [])

    def test_middle_block(self):
        cm = ContentMap(BB)
        self.assertEqual(cm.to_file(100), 100)
        # Exactly at the cut: stop before the block, resume after it.
        self.assertEqual(cm.to_file(642, "until"), 642)
        self.assertEqual(cm.to_file(642, "resume"), 837)
        self.assertEqual(cm.to_file(700), 837 + 58)
        self.assertEqual(cm.from_file(900), 900 - 195)
        self.assertEqual(cm.from_file(700), 642)          # inside the block
        # Programme length: 1808 less both blocks.
        self.assertEqual(cm.from_file(1808), 1808 - 195 - 156)

    def test_end_block_is_a_trim_not_a_break(self):
        cm = ContentMap(BB)
        self.assertEqual(cm.interior_positions(1808), [642.0])
        end_c = cm.from_file(1808)
        self.assertEqual(cm.to_file(end_c, "until"), 1652)

    def test_block_at_the_start(self):
        cm = ContentMap([(0.0, 60.0)])
        self.assertEqual(cm.to_file(0, "resume"), 60)
        self.assertEqual(cm.to_file(10), 70)
        self.assertEqual(cm.interior_positions(1000), [])

    def test_hops(self):
        cm = ContentMap(BB)
        self.assertEqual(cm.hops_between(0, 1652), [(642.0, 837.0)])
        self.assertEqual(cm.hops_between(0, 642), [])     # stops right at it
        self.assertEqual(cm.hops_between(837, 1652), [])  # starts right after it
        self.assertEqual(cm.hops_between(900, None), [(1652.0, 1808.0)])

    def test_round_trip(self):
        cm = ContentMap(BB)
        for c in (0, 300, 641, 643, 1000, 1450):
            self.assertAlmostEqual(cm.from_file(cm.to_file(c)), c)


if __name__ == "__main__":
    unittest.main()
