"""The Edit window's newer options: a chosen audio track wins over the
automatic choice, 'never a gap filler' keeps a file out of the pool, and the
History section finds past and future airings on every channel."""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import direct_playout
import media_details
from direct_playout import DirectPlayout, MpvIPC


class AudioTrackChoiceTests(unittest.TestCase):
    def tearDown(self):
        direct_playout._AUDIO_AID_OVERRIDE.clear()

    def test_chosen_track_wins_without_a_probe(self):
        m = MpvIPC.__new__(MpvIPC)
        m._apply_audio_aid = mock.Mock()
        direct_playout._AUDIO_AID_OVERRIDE["/films/x.mkv"] = 2
        with mock.patch.object(direct_playout, "_best_audio_aid") as probe:
            m._select_audio_track_for("/films/x.mkv")
        m._apply_audio_aid.assert_called_once_with("/films/x.mkv", 2)
        probe.assert_not_called()


class GapFillerOptOutTests(unittest.TestCase):
    def test_no_filler_files_stay_out_of_the_pool(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._channel_sources = lambda: {"films": {"type": "film", "enabled": True}}
        items = [{"path": "/f/keep.mkv", "metadata": {}},
                 {"path": "/f/never.mkv", "metadata": {"no_filler": True}}]
        p._scanner = mock.Mock(get_items_with_metadata=lambda name: items)
        p._slack_junk = lambda path: False
        p._channel_allows = lambda path: True
        p._watershed_ok_now = lambda meta: True
        with mock.patch.object(direct_playout.inserted_breaks, "accepted_spans", return_value=[]), \
                mock.patch.object(direct_playout.duration_cache, "get_duration", return_value=600.0), \
                mock.patch("rules_engine.exclusive_tags", return_value=set()):
            p._build_slack_pool()
        self.assertEqual([path for _d, path in p._slack_pool], ["/f/keep.mkv"])


class HistoryTests(unittest.TestCase):
    def test_finds_archived_and_upcoming_airings(self):
        d = Path(tempfile.mkdtemp())
        today = date.today()
        day = ("monday", "tuesday", "wednesday", "thursday", "friday",
               "saturday", "sunday")[(today + timedelta(days=1)).weekday()]
        (d / "schedule.json").write_text(json.dumps({day: [{"time": "21:00", "media": "/f/x.mkv"}]}))
        past = today - timedelta(days=2)

        def load(num, on):
            return [{"time": "20:00", "media": "/f/x.mkv"}] if on == past else None

        with mock.patch("channels.list_channels", return_value=[{"number": 4, "name": "Channel B"}]), \
                mock.patch("channels.config_path", return_value=d / "schedule.json"), \
                mock.patch("schedule_history.load", side_effect=load):
            h = media_details.history("/f/x.mkv")
        self.assertEqual([(e["date"], e["time"]) for e in h["aired"]], [(past.isoformat(), "20:00")])
        self.assertEqual(h["upcoming"][0]["date"], (today + timedelta(days=1)).isoformat())
        self.assertEqual(h["upcoming"][0]["channel_name"], "Channel B")


if __name__ == "__main__":
    unittest.main()
