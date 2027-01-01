"""Films at 25 frames a second: the picture, the lengths and the positions agree."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codec_cache
import duration_cache
import film_speed
import inserted_breaks

FILM, RATE = 6778.272, 23.976
SPEED = 25.0 / RATE


class Film(unittest.TestCase):
    def setUp(self):
        self.rates = {"/m/film.mkv": RATE, "/m/tv.mkv": 25.0, "/m/advert.mp4": RATE, "/m/us.mkv": 29.97}
        self.secs = {"/m/film.mkv": FILM, "/m/tv.mkv": 1500.0, "/m/advert.mp4": 30.0, "/m/us.mkv": 1500.0, "/m/new.mkv": 5000.0}
        self.on = True
        for obj, what, to in ((film_speed, "enabled", lambda: self.on),
                              (codec_cache, "get_frame_rate", lambda p, probe=True: self.rates.get(p)),
                              (duration_cache, "_file_duration", lambda p, probe=True: self.secs.get(p))):
            m = mock.patch.object(obj, what, to)
            m.start()
            self.addCleanup(m.stop)

    def test_only_films_and_only_when_switched_on(self):
        self.assertAlmostEqual(film_speed.speed_of("/m/film.mkv"), SPEED)
        for p in ("/m/tv.mkv", "/m/advert.mp4", "/m/us.mkv", "/m/new.mkv", "", None):
            self.assertEqual(film_speed.speed_of(p), 1.0, p)
        self.on = False
        self.assertEqual(film_speed.speed_of("/m/film.mkv"), 1.0)

    def test_the_schedule_counts_it_shorter_and_the_player_does_not(self):
        self.assertAlmostEqual(duration_cache.get_duration("/m/film.mkv"), FILM / SPEED)
        self.assertEqual(duration_cache.get_duration("/m/film.mkv", raw=True), FILM)
        self.assertEqual(duration_cache.get_duration("/m/tv.mkv"), 1500.0)

    def test_air_time_and_file_time(self):
        cm = inserted_breaks.content_map("/m/film.mkv")
        self.assertTrue(cm)
        self.assertAlmostEqual(cm.from_file(FILM), duration_cache.get_duration("/m/film.mkv"))
        self.assertAlmostEqual(cm.to_file(1000), 1000 * SPEED)
        self.assertAlmostEqual(cm.from_file(cm.to_file(1234, "until")), 1234)
        self.assertFalse(inserted_breaks.content_map("/m/tv.mkv"))
        self.assertAlmostEqual(inserted_breaks.content_break_points("/m/film.mkv", [SPEED * 600], FILM)[0], 600, 1)

    def test_with_another_channels_adverts_left_out(self):
        cm = inserted_breaks.ContentMap([(642.0, 837.0), (1652.0, 1808.0)], SPEED)
        self.assertAlmostEqual(cm.from_file(642), 642 / SPEED)
        self.assertAlmostEqual(cm.to_file(642 / SPEED, "until"), 642)
        self.assertAlmostEqual(cm.to_file(642 / SPEED, "resume"), 837)
        self.assertAlmostEqual(cm.from_file(1808), (1808 - 195 - 156) / SPEED)
        for c in (0, 300, 641, 900, 1390):
            self.assertAlmostEqual(cm.from_file(cm.to_file(c)), c)

    def test_the_player_is_told(self):
        import direct_playout
        player = direct_playout.MpvIPC.__new__(direct_playout.MpvIPC)
        sent = []
        player.command = lambda *a: sent.append(a) or {"error": "success"}
        for crop, path, want in ((None, "/m/film.mkv", film_speed.MPV_OPTION), (None, "/m/tv.mkv", None),
                                 ("700x576", "/m/film.mkv", film_speed.MPV_OPTION + ",video-crop=700x576")):
            sent.clear()
            with mock.patch("picture_box.crop_for", return_value=crop), \
                    mock.patch.object(direct_playout, "_is_generated_clip", return_value=False):
                try:
                    player.loadfile(path)
                except AttributeError:
                    pass            # what loadfile does after the load needs a real player
            load = next(a for a in sent if a[0] == "loadfile")
            self.assertEqual(load[4] if len(load) > 4 else None, want)


    def played(self, path, first_offset=0, plan=None):
        """What reaches the player: [(from, to) in the file], and the breaks taken."""
        import direct_playout as dp
        d = dp.DirectPlayout.__new__(dp.DirectPlayout)
        d._stop, d._hold_files, d._now = mock.Mock(is_set=lambda: False), None, {}
        d.mpv = mock.Mock()
        d.mpv.get.return_value = None
        parts, breaks = [], []
        d._play_hopping = lambda p, a, b, n, t, c, part=True: parts.append((round(a, 1), round(b, 1) if b else b)) or True
        d._play_slot = lambda files, at, n, programme=False: parts.append((at, None))
        d._play_break = lambda i, *a, **k: breaks.append(i)
        for quiet in ("_arm_aston", "_warm_poster", "_set_dog", "_log_air", "_wait_playing", "_seek_when_ready"):
            setattr(d, quiet, lambda *a, **k: None)
        d._media_replaced = lambda *a: False
        d._real_break_points = lambda p: []
        with mock.patch.object(dp, "_now_secs", lambda: 0), \
                mock.patch.object(dp, "_load_advert_rules", return_value={"min_part_minutes": 5}), \
                mock.patch.object(duration_cache, "file_fingerprint", return_value=(1, 1)):
            d._play_programme_with_breaks(path, first_offset, 80000, "Film", path, break_plan=plan, no_breaks=not plan)
        return parts, breaks

    def test_a_showing_is_cut_and_joined_at_the_right_frame(self):
        air = FILM / SPEED
        plan = [{"at": 2000.0, "target": 150, "adverts": ["/a.mp4"]}, {"at": air, "target": 150, "adverts": ["/b.mp4"]}]
        parts, breaks = self.played("/m/film.mkv", plan=plan)
        self.assertEqual(parts, [(0.0, round(2000 * SPEED, 1)), (round(2000 * SPEED, 1), round(FILM, 1))])
        self.assertEqual(breaks, [1, 2])
        # Joined 40 minutes in: 2,400 s of clock, less the break, is 2,250 s of film time.
        parts, breaks = self.played("/m/film.mkv", first_offset=2400, plan=plan)
        self.assertEqual(parts, [(round(2250 * SPEED, 1), round(FILM, 1))])
        self.assertEqual(breaks, [2])

    def test_an_ordinary_programme_is_played_as_it_always_was(self):
        parts, _ = self.played("/m/tv.mkv", plan=[{"at": 700.0, "target": 150, "adverts": ["/a.mp4"]}])
        self.assertEqual(parts, [(0.0, 700.0), (700.0, None)])


class Rates(unittest.TestCase):
    """The frame rate is kept with the codec, and outlives a sleeping share."""
    def test_read_once_and_kept(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "film.mkv")
            f.write_bytes(b"x")
            st = f.stat()
            entry = {"stamp": f"{st.st_mtime_ns}:{st.st_size}", "codec": "h264", "acodec": "aac", "pix_fmt": "yuv420p"}
            with mock.patch.object(codec_cache, "_cache", {str(f): entry}), \
                    mock.patch.object(codec_cache, "_save"), \
                    mock.patch("playout.asset_pipeline.probe_frame_rate", return_value=23.976) as probe:
                self.assertIsNone(codec_cache.get_frame_rate(str(f), probe=False))
                self.assertEqual(codec_cache.get_frame_rate(str(f)), 23.976)
                self.assertEqual(codec_cache.get_frame_rate(str(f), probe=False), 23.976)
                self.assertEqual(codec_cache.get_video_codec(str(f), probe=False), "h264")
                self.assertEqual(probe.call_count, 1)
                with mock.patch.object(duration_cache, "memo_stat", return_value=None):
                    self.assertEqual(codec_cache.get_frame_rate(str(f), probe=False), 23.976)

    def test_ffprobes_answer(self):
        from playout import asset_pipeline
        for out, want in (('{"streams":[{"avg_frame_rate":"24000/1001"}]}', 23.976), ('{"streams":[{"avg_frame_rate":"0/0"}]}', 0.0),
                          ('{"streams":[]}', 0.0)):
            with mock.patch.object(asset_pipeline.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=out)):
                self.assertEqual(asset_pipeline.probe_frame_rate("/m/x"), want)
        with mock.patch.object(asset_pipeline.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertIsNone(asset_pipeline.probe_frame_rate("/m/x"))

    def test_the_switch(self):
        import hdmi_output
        with tempfile.TemporaryDirectory() as d, mock.patch.object(hdmi_output, "_CONFIG_PATH", Path(d, "h.json")), \
                mock.patch.object(film_speed, "_enabled", None):
            self.assertFalse(film_speed.enabled())
            hdmi_output._CONFIG_PATH.write_text(json.dumps({"film_speed": True}))
            self.assertTrue(film_speed.enabled())


if __name__ == "__main__":
    unittest.main()
