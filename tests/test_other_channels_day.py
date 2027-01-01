"""A channel set to keep off what the others are showing that day, and what
adding a channel leaves alone."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import channels
import duration_cache
import schedule_generator as sg
from playout.advert_planner import AdvertBag

P = "/nas/Programmes/"
MINDER1, MINDER2 = P + "ITV/Minder/a.mp4", P + "ITV/Minder/b.mp4"
BREAD, FILM, FILM2 = P + "Channel 4/Bread/a.mp4", "/nas/Movies/Heat (1995)/h.mkv", "/nas/Movies/Annie/a.mkv"
TOON1, TOON2 = P + "Both/Childrens/Looney Tunes/1.mp4", P + "Both/Childrens/Looney Tunes/2.mp4"
LEN = {MINDER1: 3000, MINDER2: 3000, BREAD: 1800, FILM: 9000, FILM2: 7000, TOON1: 420, TOON2: 430}
ALL = [{"path": p, "filename": p, "metadata": {}} for p in LEN]


class KeepsOffTheOthers(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for n, day in {3: [{"media": MINDER1, "type": "program"}, {"media": FILM, "type": "films"},
                           {"media": TOON1, "type": "program"}, {"media": BREAD, "type": "adverts"}],
                       5: [{"media": BREAD, "type": "program"}]}.items():
            (self.dir / str(n)).mkdir()
            (self.dir / str(n) / "schedule.json").write_text(json.dumps({"monday": day}))
        self.on = {"avoid_other_channels": True}
        for p in (mock.patch.object(channels, "list_channels", return_value=[{"number": 3}, {"number": 5}]),
                  mock.patch.object(channels, "editing_number", return_value=5),
                  mock.patch.object(channels, "own_config_path", side_effect=lambda f, n: self.dir / str(n) / f),
                  mock.patch.object(channels, "split_folders", return_value=frozenset({"itv", "channel 4", "both"})),
                  mock.patch.object(sg, "_source_root_for",
                                    side_effect=lambda p: P if p.startswith(P) else "/nas/Movies"),
                  mock.patch.object(duration_cache, "get_duration", side_effect=lambda p, probe=True: LEN.get(p)),
                  mock.patch("auto_schedule.load_auto_generate_config", side_effect=lambda: self.on)):
            p.start()
            self.addCleanup(p.stop)
        self.g = sg.TVScheduleGenerator(None)
        self.g._other_copies = lambda p: set()

    def left(self, day="monday"):
        self.g._elsewhere = self.g._other_channels_day(day, date(2027, 1, 4))
        return {m["path"] for m in self.g._not_elsewhere(ALL)}

    def test_the_film_and_the_whole_show_go_but_only_that_cartoon(self):
        self.assertEqual(self.left(), {BREAD, FILM2, TOON2})

    def test_another_day_is_free(self):
        self.assertEqual(self.left("tuesday"), set(LEN))

    def test_off_unless_asked(self):
        self.on = {}
        self.assertEqual(self.left(), set(LEN))

    def test_a_one_off_day_is_what_counts(self):
        (self.dir / "3" / "dated_schedules.json").write_text(json.dumps(
            {"dates": {"2027-01-04": {"programs": [{"media": FILM2, "type": "films"}]}}}))
        self.assertEqual(self.left(), set(LEN) - {FILM2})

    def test_never_leaves_nothing(self):
        self.left()
        only = [m for m in ALL if m["path"] == MINDER2]
        self.assertEqual(self.g._not_elsewhere(only), only)

    def test_a_fixed_slot_passes_it_over(self):
        self.left()
        self.g._anchor_now_min = 20 * 60
        self.g._watershed_violation = lambda meta, now: None
        self.assertFalse(self.g._slot_allows({"path": MINDER2}))
        self.assertTrue(self.g._slot_allows({"path": BREAD}))


class AddingAChannel(unittest.TestCase):
    def test_a_channel_without_the_source_is_not_given_it(self):
        root = Path(tempfile.mkdtemp())
        cfg = {"sources": [{"name": n, "path": str(root / n), "recursive": True} for n in channels._FURNITURE_SOURCES]}
        new = {"id": "new", "number": 5, "sources": None, "folders": {}}
        whole = {"id": "a", "number": 1, "sources": None}
        has = {"id": "b", "number": 2, "sources": ["idents"], "folders": {}}
        without = {"id": "c", "number": 3, "sources": ["films"], "folders": {}}
        with mock.patch.object(channels, "_load_media_sources", return_value=cfg):
            channels._seed_furniture_folders({"channels": [whole, has, without, new]}, new)
        self.assertEqual(new["folders"]["idents"], ["new"])
        self.assertEqual(whole["folders"]["idents"], [""])
        self.assertEqual(has["folders"], {"idents": [""]})
        self.assertEqual(without["folders"], {})


class TheOpening(unittest.TestCase):
    def test_the_first_programme_has_no_break_booked_before_it(self):
        g = sg.TVScheduleGenerator(None, hours=(9, 24))
        g._day_advert_bag, g._gen_day_name = AdvertBag([], set()), "monday"
        slots = [{"time": "09:00", "duration": 30, "type": "programs", "media": None},
                 {"time": "09:30", "duration": 30, "type": "programs", "media": None}]
        with mock.patch("saved_sequences.sequence_for_moment",
                        side_effect=lambda moment, at=None: {"steps": []} if moment == "startup" else None), \
                mock.patch.object(duration_cache, "get_duration", return_value=1500.0):
            g._resolve_day_adverts(slots)
        self.assertEqual(slots[0]["junction_adverts"], [])
        self.assertNotIn("junction_adverts", slots[1])


if __name__ == "__main__":
    unittest.main()
