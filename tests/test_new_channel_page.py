"""What the add-a-channel page asks for: folders with their kind, and a voice to hear."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auth

auth.PATH = Path(tempfile.mkdtemp()) / "auth.json"        # keep the login off and out of config/
import app as station                                     # noqa: E402
import channels                                           # noqa: E402
import continuity_tts                                     # noqa: E402
import picture_guard                                      # noqa: E402
import station_presets                                    # noqa: E402

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}


class Folders(unittest.TestCase):
    def test_a_folder_says_what_kind_it_holds(self):
        src = {"path": "/lib", "folder_tags": [{"path": "/lib/ITV/Tiswas", "tags": ["kids", "itv_archive"]}]}
        for rel, kinds in (("ITV/Childrens", ["kids"]), ("Both/cartoons", ["cartoon"]), ("ITV", []), ("ITV/Tiswas", ["kids"])):
            self.assertEqual(station._folder_kinds(src, rel), kinds, rel)

    def test_a_format_says_what_kinds_it_is_made_of(self):
        got = {p["id"]: p["kinds"] for p in station_presets.list_presets()}
        self.assertLessEqual({"kids", "cartoon"}, set(got["whizzbang-format"]))
        self.assertNotIn("comedy", got["whizzbang-format"])

    def test_the_folders_chosen_are_all_it_may_show(self):
        with tempfile.TemporaryDirectory() as d:
            reg = {"current": 1, "channels": [{"number": 1, "id": "one", "name": "One", "sources": None, "folders": {}},
                                              {"number": 6, "id": "six", "name": "Six", "sources": None, "folders": {"idents": ["six"]}}]}
            with mock.patch.object(channels, "_CHANNELS_PATH", Path(d) / "channels.json"):
                channels.save(reg)
                r = station.app.test_client().post("/api/channels/6", environ_base=LOCAL, json={
                    "sources": ["Programming", "idents"], "folders": {"Programming": ["Both/Childrens"], "idents": ["six"]}})
                self.assertEqual(r.status_code, 200, r.get_json())
                self.assertEqual(channels.folders_for(6), {"Programming": ["Both/Childrens"], "idents": ["six"]})
                self.assertEqual(channels.sources_for(6), ["Programming", "idents"])
                self.assertEqual(channels.folders_for(1), {})


class HearIt(unittest.TestCase):
    def ask(self, film_on, made=False, **body):
        asked = []

        def make(tts, text):
            asked.append(continuity_tts._current_request()[0])
            return Path("cache/tts_test/x.wav")
        with mock.patch.object(picture_guard, "no_room", return_value=picture_guard.BIG if film_on else ""), \
                mock.patch.object(continuity_tts.ContinuityTTS, "is_made", return_value=made), \
                mock.patch.object(continuity_tts.ContinuityTTS, "generate_from_text", make):
            r = station.app.test_client().post("/api/voiceover/test", environ_base=LOCAL, json={"provider": "mock", **body})
        return r.get_json()["status"], asked

    def test_during_a_big_film_it_says_so_at_once(self):
        self.assertEqual(self.ask(True), ("held", []))

    def test_it_can_be_had_anyway_and_does_not_wait_its_turn(self):
        self.assertEqual(self.ask(True, now=True), ("ok", [continuity_tts.PRIORITY_ASKED]))
        self.assertLess(continuity_tts.PRIORITY_ASKED, continuity_tts.PRIORITY_BACKGROUND)
        self.assertGreater(continuity_tts.PRIORITY_ASKED, continuity_tts.PRIORITY_ON_AIR)

    def test_one_made_before_or_with_nothing_on_plays(self):
        self.assertEqual(self.ask(True, made=True)[0], "ok")
        self.assertEqual(self.ask(False)[0], "ok")


class IdentsListed(unittest.TestCase):
    def test_a_pack_put_on_brings_the_list_of_idents_up_to_date(self):
        seen = []
        srcs = {"films": {"type": "film"}, "idents": {"type": "ident"}, "C4 Bumpers": {"type": "bumpers"}}
        with mock.patch.object(station, "media_scanner") as scanner:
            scanner.sources = srcs
            scanner.scan_source.side_effect = lambda name, force: seen.append((name, force))
            station._list_idents_again()
        self.assertEqual(seen, [("idents", True), ("C4 Bumpers", True)])

    def test_it_is_done_before_the_page_is_told_it_is_ready(self):
        import time
        from branding import packs
        at = []
        with mock.patch.object(packs, "apply", return_value={"channel": 2}):
            packs.start("whizzbang", 2, after=lambda: at.append(dict(packs.state())))
            for _ in range(100):
                if not packs.state().get("running"):
                    break
                time.sleep(0.01)
        self.assertTrue(at and at[0]["running"] and "done" not in at[0])
        self.assertEqual(packs.state()["done"], {"channel": 2})


if __name__ == "__main__":
    unittest.main()
