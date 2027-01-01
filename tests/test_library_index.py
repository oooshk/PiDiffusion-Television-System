"""Spotting what the station already has before downloading it again."""
import unittest

import library_index as li


def idx(*names):
    return li.Index([li._entry(f"/lib/{n}", n, "src") for n in names])


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.i = idx("Houseparty： 16.10.81 [MbSr1c7ZIv0].mp4",
                     "A Touch of Frost - S2 Ep.3 ｜ Nothing To Hide ｜ Full Episode [XumiTyzgBDs].mp4",
                     "Coronation Street - Christmas Episode (25th December 1987) [zWHWSll943s].mp4",
                     "Bullseye 1985 [aaaaaaaaaaa].mp4")

    def test_same_video_by_id(self):
        m = self.i.match("MbSr1c7ZIv0", "anything")
        self.assertEqual(m["kind"], "same")

    def test_another_upload_by_title(self):
        m = self.i.match("zzzzzzzzzzz", "A Touch of Frost S2 Ep 3 Nothing To Hide (full episode)")
        self.assertEqual(m["kind"], "similar")

    def test_different_numbers_are_different_programmes(self):
        self.assertIsNone(self.i.match("zzzzzzzzzzz", "Coronation Street - Christmas Episode (26th December 1987)"))
        self.assertIsNone(self.i.match("zzzzzzzzzzz", "A Touch of Frost S2 Ep 4 Nothing To Hide"))

    def test_one_word_titles_and_unrelated_dont_match(self):
        self.assertIsNone(self.i.match("zzzzzzzzzzz", "Bullseye"))
        self.assertIsNone(self.i.match("zzzzzzzzzzz", "Blockbusters 1985 Christmas"))

    def test_id_from_urls(self):
        for u in ("https://www.youtube.com/watch?v=MbSr1c7ZIv0", "https://youtu.be/MbSr1c7ZIv0?t=3",
                  "https://www.youtube.com/shorts/MbSr1c7ZIv0", "https://m.youtube.com/watch?feature=x&v=MbSr1c7ZIv0"):
            self.assertEqual(li.video_id_from_url(u), "MbSr1c7ZIv0", u)
        self.assertIsNone(li.video_id_from_url("https://www.youtube.com/playlist?list=PLxyz"))


if __name__ == "__main__":
    unittest.main()
