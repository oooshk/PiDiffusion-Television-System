"""Channel 4 must never introduce itself as ETV (reported 2026-12-24)."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import channels
import station_identity
from direct_playout import DirectPlayout
from playout import llm_script

TWO = {"current": 3, "channels": [{"number": 3, "name": "ETV"}, {"number": 4, "name": "Channel 4"}]}


class Names(unittest.TestCase):
    def test_the_other_channels_name_is_not_remembered_for_this_one(self):
        d = Path(tempfile.mkdtemp())
        for n, name in ((3, "ETV"), (4, "Channel 4")):
            (d / f"{n}.json").write_text(json.dumps({"channel_name": name, "channel_short": name}))
        with mock.patch.object(channels, "load", return_value=TWO), \
                mock.patch.object(channels, "config_path", side_effect=lambda f, number=None: d / f"{channels.editing_number()}.json"):
            for _ in range(3):              # well inside the one-second throttle
                with channels.scoped(3):
                    self.assertEqual(station_identity.name(), "ETV")
                with channels.scoped(4):
                    self.assertEqual(station_identity.name(), "Channel 4")


@mock.patch.object(channels, "load", return_value=TWO)
class WrittenLines(unittest.TestCase):
    def test_a_line_is_kept_for_the_channel_it_was_written_for(self, _):
        with mock.patch.dict(llm_script._LINE_CACHE, clear=True):
            with channels.scoped(3):
                llm_script._LINE_CACHE[llm_script._line_key("ident_vo", "Duty Free")] = "Now on ETV, Duty Free."
                self.assertTrue(llm_script.cached_line("ident_vo", "duty free"))
            with channels.scoped(4):
                self.assertIsNone(llm_script.cached_line("ident_vo", "Duty Free"))

    def test_a_line_naming_the_other_channel_is_refused(self, _):
        with channels.scoped(4):
            self.assertEqual(llm_script._names_another_channel("Tune in to ETV for Brookside.", "Brookside"), "ETV")
            self.assertIsNone(llm_script._names_another_channel("Brookside, here on Channel 4.", "Brookside"))
            self.assertIsNone(llm_script._names_another_channel("Next, ETV News.", "ETV News & Continuity"))
        with channels.scoped(3):
            self.assertTrue(llm_script._names_another_channel("Now on channel four, Minder.", "Minder"))


class LeftBehind(unittest.TestCase):
    def test_a_line_finished_after_the_channel_changed_is_dropped(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._channel_gen, p._ident_vo, p._ident_vo_priming = 1, {"key": None, "text": None}, None
        p._planned_line = lambda *a: "Now on ETV, Dramarama."
        speaking, go = threading.Event(), threading.Event()

        def speak(*_a):
            speaking.set()
            go.wait(5)
        with mock.patch("voiceover_config.resolve_voice_audio", side_effect=speak):
            p._prime_ident_vo_async("Dramarama")
            self.assertTrue(speaking.wait(5))
            p._channel_gen = 2                      # over to Channel 4
            go.set()
            for t in threading.enumerate():
                if t.name == "prime-ident-vo":
                    t.join(5)
        self.assertEqual(p._ident_vo, {"key": None, "text": None})


if __name__ == "__main__":
    unittest.main()
