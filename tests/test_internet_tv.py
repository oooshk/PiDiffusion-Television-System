"""Internet TV: a channel that shows a live feed (internet_tv.py)."""
import functools
import http.server
import json
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import auth

auth.PATH = Path(tempfile.mkdtemp()) / "auth.json"
import app as station                                     # noqa: E402
import channel_share                                      # noqa: E402
import channels                                           # noqa: E402
import direct_playout as dp                               # noqa: E402
import internet_tv                                        # noqa: E402
import teletext_config                                    # noqa: E402
import vcr                                                # noqa: E402
from playout import epg                                   # noqa: E402

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
FEED = "rtsp://someone:secret@feeds.example/one"


class Box(unittest.TestCase):
    """A station with one ordinary channel and, on 12, a feed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        home = self.dir / "channels"
        for what in (mock.patch.object(channels, "_CHANNELS_PATH", self.dir / "channels.json"),
                     mock.patch.object(channels, "CONFIG_DIR", self.dir),
                     mock.patch.object(channels, "_CHANNEL_CONFIG_DIR", home),
                     mock.patch.object(internet_tv, "make_card", return_value="card.mp4")):
            what.start()
            self.addCleanup(what.stop)
        (home / "world").mkdir(parents=True)
        channels.save({"current": 1, "channels": [{"number": 1, "id": "main", "name": "One"},
                                                  {"number": 12, "id": "world", "name": "World", "sources": []}]})
        internet_tv.save(12, {"url": FEED})
        self.web = station.app.test_client()

    def ask(self, how, page, **body):
        r = self.web.open(page, method=how, environ_base=LOCAL, json=body if how == "POST" else None)
        return r.status_code, r.get_json()


class Kept(Box):
    def test_it_is_what_makes_a_channel_one(self):
        self.assertTrue(internet_tv.on(12))
        self.assertFalse(internet_tv.on(1))
        self.assertEqual(internet_tv.load(12), {"url": FEED, "title": "Internet TV", "logo": False})
        self.assertEqual({c["number"]: c["internet"] for c in self.ask("GET", "/api/channels")[1]["channels"]}, {1: False, 12: True})

    def test_a_password_in_the_address_is_kept_to_itself(self):
        path = internet_tv._path(12)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        said = self.ask("GET", "/api/channels/12/internet")[1]
        self.assertEqual(said["url"], "rtsp://****@feeds.example/one")
        self.assertNotIn("secret", json.dumps(self.ask("GET", "/api/channels")[1]))
        # Saved as it was shown, the login it has stays.
        self.assertEqual(self.ask("POST", "/api/channels/12/internet", url=said["url"], title="World News", logo=True)[0], 200)
        self.assertEqual(internet_tv.load(12), {"url": FEED, "title": "World News", "logo": True})
        self.assertIn("msg-level", internet_tv.options(FEED))
        self.assertNotIn("msg-level", internet_tv.options("https://feeds.example/one.m3u8"))

    def test_only_the_network(self):
        for url in ("/etc/passwd", "file:///etc/passwd", "", "ytdl://x", "edl://x", "http://a b"):
            self.assertEqual(self.ask("POST", "/api/channels/12/internet", url=url)[0], 400, url)
        self.assertEqual(internet_tv.load(12)["url"], FEED)
        allowed = internet_tv.options(FEED).split("protocol_whitelist=[")[1].split("]")[0].split(",")
        self.assertFalse({"file", "data", "concat", "pipe", "subfile"} & set(allowed))
        self.assertIn("ytdl=%2%no", internet_tv.options(FEED))

    def test_adding_one(self):
        self.assertEqual(self.ask("POST", "/api/channels", name="Bad", number=13, internet={"url": "nonsense"})[0], 400)
        self.assertFalse(channels.exists(13), "nothing is left behind")
        code, r = self.ask("POST", "/api/channels", name="Space", number=13, sources=[], internet={"url": "https://feeds.example/s.m3u8", "title": "Live from space"})
        self.assertEqual(code, 200, r)
        self.assertTrue(internet_tv.on(13))

    def test_an_ordinary_station_is_not_turned_into_one(self):
        self.assertEqual(self.ask("POST", "/api/channels/1/internet", url="http://x/y")[0], 409)
        with self.assertRaises(ValueError):
            internet_tv.save(1, {"url": "http://x/y"})


class Around(Box):
    def test_the_guide_has_one_entry_that_stays_put(self):
        now = datetime(2027, 1, 2, 14, 10)
        a = epg.programmes_between(12, now - timedelta(hours=8), now + timedelta(hours=1))
        b = epg.programmes_between(12, now - timedelta(hours=6), now + timedelta(hours=3))
        self.assertEqual([(p["title"], p["media"]) for p in a], [("Internet TV", None)])
        self.assertEqual(a, b)
        self.assertEqual(len(epg.programmes_between(12, now, now + timedelta(days=1))), 2)
        self.assertIsNotNone(epg.render_info_banner("Internet TV", "", *(a[0][k] for k in ("start", "end")), now, "World", live=True))

    def test_ok_on_the_guide_goes_to_it_whatever_day_it_is_on(self):
        p = mock.Mock(_epg_lock=threading.Lock(), _epg_state={"focused": {"channel": 12, "title": "Internet TV", "ended": False, "airing": False}})
        p._same_number.return_value = False
        dp.DirectPlayout.epg_select(p)
        p.switch_channel.assert_called_once_with(12)

    def test_what_it_does_without(self):
        with channels.scoped(12):
            self.assertFalse(teletext_config.enabled())
        with channels.scoped(1):
            self.assertTrue(teletext_config.enabled({}))
        when = datetime.now() + timedelta(hours=1)
        self.assertIn("recorded", vcr.set_timer(12, when.isoformat(), (when + timedelta(hours=1)).isoformat())["error"])
        for who, to in ((12, 1), (1, 12)):
            self.assertIn("error", channel_share.put(who, {"with": to, "times": [{"days": ["monday"], "from": "18:00", "to": "20:00"}]}))
        self.assertEqual(self.ask("POST", "/api/channels/12/first-week")[0], 409)


class Player:
    """What play() needs of the station, with a feed that does as it is told."""
    def __init__(self, *goes):
        self._stop, self._hold_files, self._channel_gen, self._channel_number = threading.Event(), None, 1, 12
        self.goes, self.log, self.mpv, self._feed = list(goes), [], self, None
        self.state, self.began = {}, time.time()

    def get(self, what):
        v = self.state.get(what)
        return v() if callable(v) else v

    def loadfeed(self, url, options):
        self.log.append("feed")
        go = self.goes.pop(0) if self.goes else "runs"
        self.state = {"runs": {"time-pos": time.time}, "ends": {"time-pos": 5.0, "eof-reached": True},
                      "shut": {"idle-active": True}, "stuck": {"time-pos": 7.0}, "silent": {}}[go]
        if go == "runs":
            threading.Timer(0.4, self.leave).start()

    def showing_last(self):
        return True

    def leave(self):
        self._hold_files = ["snow"]

    def loadfile(self, path):
        self.log.append(path)

    def command(self, *a):
        pass
    _clear_hold_playback_state = _dog_off = _no_signal = command

    def _set_dog(self, programme=False):
        self.log.append(dict(self._feed))


class Playing(Box):
    def play(self, *goes, answers=True):
        p = Player(*goes)
        with mock.patch.multiple(internet_tv, WAITS=(0.1,), START=0.8, STALL=0.8), \
                mock.patch.object(internet_tv, "ask", side_effect=(lambda *a: {"height": 1}) if answers is True else answers) as ask:
            internet_tv.play(p)
        return p, ask

    def test_it_runs_until_something_else_is_wanted(self):
        p, _ = self.play()
        self.assertEqual(p.log, ["feed", {"logo": False, "up": True}])
        self.assertEqual(p._now, {"title": "Internet TV", "type": "internet"})
        self.assertIsNone(p._feed)

    def test_when_it_stops_a_card_is_up_until_it_answers(self):
        for how in ("ends", "shut", "stuck", "silent"):
            p, ask = self.play(how, "runs", answers=[{}, {}, {"height": 1}])
            self.assertEqual([x for x in p.log if isinstance(x, str)], ["feed", "card.mp4", "feed"], how)
            self.assertEqual(ask.call_count, 3, "it is asked, not tried in the player: that would be black each time")

    def test_a_new_address_is_taken_up_by_itself(self):
        p, gone = Player("runs"), []
        p.leave = lambda: None
        threading.Timer(0.3, lambda: internet_tv.save(12, {"url": "http://feeds.example/two"})).start()
        t = threading.Thread(target=lambda: (internet_tv.play(p), gone.append(1)), daemon=True)
        t.start()
        t.join(6)
        self.assertEqual(gone, [1])

    def test_the_run_loop_goes_to_it_and_to_nothing_else(self):
        p = mock.Mock(_hold_files=None, _pending_junction=None, _channel_number=12, _channel_gen=4)
        p._hand_over_now.return_value = False
        p._stop.is_set.side_effect = [False, True]
        with mock.patch.object(internet_tv, "play") as play:
            dp.DirectPlayout._run_schedule_loop(p)
        play.assert_called_once_with(p)
        p._library_is_gone.assert_not_called()      # it needs no library
        p._running_order.assert_not_called()

    def test_what_the_station_says_is_on_never_has_the_address(self):
        m = dp.MpvIPC.__new__(dp.MpvIPC)
        m.loads, m.sent, m.path = 0, [], "/films/last.mkv"
        m.command = lambda *a: m.sent.append(a)
        m.get = lambda what: m.path
        m.look_apply = lambda f: None
        m.loadfeed(FEED, "x=1")
        self.assertEqual(m.sent[-1], ("loadfile", FEED, "replace", -1, "x=1"))
        self.assertNotIn("secret", m.last_file)
        self.assertFalse(m.showing_last(), "the last channel's film is still up")
        m.path = FEED
        self.assertTrue(m.showing_last())


class RealFeed(Box):
    """Asked for over the network, as a feed is."""
    @classmethod
    def setUpClass(cls):
        d = cls.at_dir = tempfile.mkdtemp()
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=2", "-f", "lavfi", "-i", "sine=d=2",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "hls", "-hls_time", "1",
                        "-hls_list_size", "0", f"{d}/live.m3u8"], check=True)
        (Path(d) / "bad.m3u8").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nfile:///etc/hostname\n#EXT-X-ENDLIST\n")
        (Path(d) / "page.html").write_text("<html><body>Watch live</body></html>")

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=d))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.at = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_the_test_button(self):
        code, r = self.ask("POST", "/api/internet-tv/test", url=self.at + "live.m3u8")
        self.assertEqual((code, r["ok"]), (200, True), r)
        self.assertEqual(r["say"], "It works: 320×180, 25 pictures a second, H.264, with sound.")
        self.assertTrue(r["picture"].startswith("data:image/jpeg;base64,/9j/"))
        self.assertEqual(r["warning"], "")
        (Path(self.at_dir) / "list.m3u").write_text(f"#EXTM3U\n#EXTINF:-1,One\n{self.at}live.m3u8\n")
        for bad in ("page.html", "none.m3u8", "bad.m3u8", "list.m3u"):
            self.assertFalse(self.ask("POST", "/api/internet-tv/test", url=self.at + bad)[1]["ok"], bad)
        self.assertEqual(self.ask("POST", "/api/internet-tv/test", url="file:///etc/passwd")[0], 400)

    def test_asking_stops_when_the_channel_is_changed(self):
        began = time.time()
        self.assertEqual(internet_tv.ask("http://127.0.0.1:9/x", still=lambda: False), {})
        self.assertLess(time.time() - began, 2)

    def test_what_is_too_much_for_a_pi(self):
        say = lambda codec, height, fps: bool(internet_tv.too_much({"codec": codec, "height": height, "fps": fps}))  # noqa: E731
        self.assertEqual([say("h264", 1080, 25), say("h264", 720, 50), say("hevc", 2160, 25), say("mpeg2video", 576, 25)], [False] * 4)
        self.assertEqual([say("h264", 2160, 25), say("h264", 1080, 50), say("av1", 1080, 25)], [True] * 3)


if __name__ == "__main__":
    unittest.main()
