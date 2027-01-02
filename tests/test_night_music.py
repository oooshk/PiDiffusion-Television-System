"""Music by the trackful: teletext, the openings, and fetching it."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import direct_playout
import download_queue
from direct_playout import DirectPlayout
from playout import opening


class Teletext(unittest.TestCase):
    def player(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._scanner = mock.Mock()
        p._scanner.get_eligible.return_value = [{"path": f"/m/{n}.mp3"} for n in "abcd"] + [{"path": None}]
        p._channel_allows = lambda f: f != "/m/d.mp3"
        p._safe_exists = lambda f: f != "/m/c.mp3"
        p.mpv = mock.Mock()
        return p

    def test_the_rest_of_the_folder_follows(self):
        self.assertEqual(self.player()._other_tracks("music", "/m/a.mp3"), ["/m/b.mp3"])

    def test_the_folder_chosen_is_enough(self):
        """Whizzbang's was not one of the channel's own sources, and it was silent (2 January 2027)."""
        p = self.player()
        p._ensure_deps = lambda: None
        self.assertIn(p._night_track("music")["path"], ["/m/a.mp3", "/m/b.mp3", "/m/c.mp3"], "only those it draws from, if there are any")
        p._channel_allows = lambda f: False
        self.assertEqual(sorted(p._night_music("music")), [f"/m/{n}.mp3" for n in "abcd"])
        self.assertEqual(sorted(p._other_tracks("music", "/m/a.mp3")), ["/m/b.mp3", "/m/d.mp3"])
        p._scanner.get_eligible.return_value = []
        self.assertIsNone(p._night_track("music"))

    def test_the_moment_between_two_tracks_is_not_the_end(self):
        p = self.player()
        with mock.patch.object(direct_playout.time, "sleep"):
            p.mpv.get.side_effect = [None, "/m/b.mp3"]
            self.assertFalse(p._music_gone(["/m/b.mp3"]))
            p.mpv.get.side_effect = [None, None]
            self.assertTrue(p._music_gone(["/m/b.mp3"]))
            p.mpv.get.side_effect = [None]
            self.assertTrue(p._music_gone([]))


class OnThePage(unittest.TestCase):
    def test_it_says_which_folders_are_not_the_channel_s_own(self):
        import app
        import channels
        with mock.patch.object(app, "media_scanner") as scanner, mock.patch.object(channels, "sources_for") as own:
            scanner.sources = {"films": {}, "background music": {}}
            for ours, want in ((["films"], ["background music"]), (None, [])):
                own.return_value = ours
                with app.app.test_request_context("/api/teletext/config"):
                    self.assertEqual(app.api_get_teletext_config().get_json()["music_not_ours"], want)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_a_track_is_listed_once_however_often_it_is_asked_for(self):
        """Opening a saved junction filled the list twice at once (2 January 2027)."""
        js = (Path(__file__).resolve().parent.parent / "static/script.js").read_text(encoding="utf-8")
        fill = re.search(r"^async function fillSeqMusicTracks\(.*?^}", js, re.S | re.M).group(0)
        src = """
let _seqTracksAsked = 0; const SEQ_OWN_MUSIC = '*own';
const sel = { kids: [], value: '', set innerHTML(h) { this.kids = []; }, appendChild(o) { this.kids.push(o.value); if (o.selected) this.value = o.value; }, add() { this.kids.push('lost'); } };
const document = { getElementById: () => sel, createElement: () => ({}) };
const api = (u) => new Promise(done => setTimeout(done, 5, { media: [{ path: '/m/a.mp3' }, { path: '/m/b.mp3' }] }));
""" + fill + """
Promise.all([fillSeqMusicTracks('music', '/m/b.mp3'), fillSeqMusicTracks('music', '/m/b.mp3')]).then(() => console.log(JSON.stringify([sel.kids, sel.value])));"""
        out = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=20)
        self.assertEqual(json.loads(out.stdout or "null"), [["/m/a.mp3", "/m/b.mp3"], "/m/b.mp3"], out.stderr)


class Opening(unittest.TestCase):
    def test_a_short_track_comes_round_again(self):
        run = mock.Mock(return_value="/x.wav")
        p = DirectPlayout.__new__(DirectPlayout)
        p._opening_run = run
        with mock.patch.object(opening.duration_cache, "get_duration", return_value=180.0):
            p._opening_sound(("/m/a.mp3", 0.0, -6.0), 210.0, 15.0)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[cmd.index("-ss") + 1], "30.00")
        self.assertIn("-stream_loop", cmd)


class Links(unittest.TestCase):
    def test_one_video_opened_from_a_mix_is_one_video(self):
        for given, want in (
                ("https://m.youtube.com/watch?v=ApPCXX7R0Cc&list=RDApPCXX7R0Cc&start_radio=1&pp=oAcB",
                 "https://m.youtube.com/watch?v=ApPCXX7R0Cc"),
                ("https://youtu.be/4yrng06pkP8?list=RD4yrng06pkP8&t=5", "https://youtu.be/4yrng06pkP8?t=5")):
            self.assertEqual(download_queue.without_mix(given), want)

    def test_a_real_playlist_is_left_alone(self):
        for u in ("https://www.youtube.com/playlist?list=PLabc", "https://www.youtube.com/watch?v=x&list=PLabc",
                  "https://example.com/watch?v=x&list=RDx"):
            self.assertEqual(download_queue.without_mix(u), u)
