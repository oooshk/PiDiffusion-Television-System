"""Two servers may write the announcer's lines: who is asked, and what is kept to itself."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

import script_writers as sw
import settings_backup
import voiceover_config
from playout import llm_script

CFG = {"enabled": True, "name": "First", "api": "openai", "base_url": "http://first:8082", "model": "small"}
SECOND = {"name": "Second", "base_url": "http://office:8000", "model": "second", "api": "openai", "key": "k-123"}
CTX = {"title": "Porridge"}


def says(text):
    r = mock.Mock()
    r.json.return_value = {"choices": [{"message": {"content": text}}]}
    return r


class Stored(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        p = mock.patch.object(sw, "PATH", self.dir / "script_writers.json")
        p.start()
        self.addCleanup(p.stop)
        llm_script._BREAKER.clear()
        self.addCleanup(llm_script._BREAKER.clear)


class TheKey(Stored):
    def test_it_is_kept_private_and_never_handed_out(self):
        shown = sw.save(SECOND)
        self.assertEqual(stat.S_IMODE(os.stat(sw.PATH).st_mode), 0o600)
        self.assertEqual((shown["key_set"], "k-123" in json.dumps(shown)), (True, False))
        self.assertEqual(sw.second()["key"], "k-123")
        self.assertIn("script_writers.json", settings_backup._PRIVATE_FILES)

    def test_saving_again_keeps_it_but_not_for_another_machine(self):
        sw.save(SECOND)
        sw.save({**SECOND, "key": "", "model": "other"})
        self.assertEqual((sw.second()["key"], sw.second()["model"]), ("k-123", "other"))
        sw.save({**SECOND, "key": "", "base_url": "http://elsewhere:8000"})
        self.assertEqual(sw.second()["key"], "", "a key goes only to the machine it was given for")

    def test_what_will_not_do(self):
        for bad in ({"base_url": "office:8000"}, {"base_url": "file:///etc/passwd"}, {"base_url": "http://a:b@office"},
                    {**SECOND, "api": "x"}, {**SECOND, "key": "two\nlines"}):
            with self.assertRaises(ValueError):
                sw.save(bad)
        sw.save(SECOND)
        sw.save({"base_url": ""})
        self.assertEqual((sw.second(), sw.PATH.exists()), ({}, False))


class TheFirstWritersKey(Stored):
    URL = CFG["base_url"]

    def asked_with(self, **cfg):
        with mock.patch.object(voiceover_config, "load_voiceover_config", return_value={"script_generation": {**CFG, **cfg}}), \
                mock.patch.object(llm_script.requests, "post", return_value=says("Next, it's Porridge.")) as post:
            llm_script.generate_line("coming_up_next", CTX)
        return [c.kwargs["headers"].get("Authorization") for c in post.call_args_list]

    def test_none_is_needed(self):
        self.assertFalse(sw.save_main_key(self.URL, ""))
        self.assertFalse(sw.PATH.exists())
        self.assertEqual(self.asked_with(), [None])

    def test_it_is_kept_private_and_goes_only_to_its_own_machine(self):
        self.assertTrue(sw.save_main_key(self.URL + "/v1", "k-1"))
        self.assertEqual(stat.S_IMODE(os.stat(sw.PATH).st_mode), 0o600)
        self.assertTrue(sw.save_main_key(self.URL, ""), "a blank box keeps it")
        self.assertEqual(self.asked_with(), ["Bearer k-1"])
        self.assertEqual(self.asked_with(base_url="http://elsewhere:8082"), [None])

    def test_the_two_writers_do_not_lose_each_others(self):
        sw.save_main_key(self.URL, "k-1")
        sw.save(SECOND)
        self.assertNotIn("k-1", json.dumps(sw.public()))
        sw.save({"base_url": ""})
        self.assertEqual((sw.second(), sw.main(CFG)["key"]), ({}, "k-1"))
        sw.save(SECOND)
        self.assertFalse(sw.save_main_key(self.URL, "", forget=True))
        self.assertEqual((sw.second()["key"], sw.main(CFG)["key"]), ("k-123", ""))

    def test_what_will_not_do(self):
        for url, key in ((self.URL, "two\nlines"), ("first:8082", "k"), ("http://a:b@first", "k")):
            with self.assertRaises(ValueError):
                sw.save_main_key(url, key)


class WhoIsAsked(Stored):
    def write(self, answers, budget=None, **cfg):
        """The line, and who was asked in turn."""
        asked = []

        def post(url, json=None, headers=None, **kw):
            who = "Second" if "office" in url else "First"
            asked.append((who, json["model"], (headers or {}).get("Authorization")))
            if isinstance(answers[who], Exception):
                raise answers[who]
            return says(answers[who])
        with mock.patch.object(voiceover_config, "load_voiceover_config", return_value={"script_generation": {**CFG, **cfg}}), \
                mock.patch.object(llm_script.requests, "post", side_effect=post):
            return llm_script.generate_line("ident_vo", CTX, budget), asked

    GOOD = {"First": "Next, it's Porridge.", "Second": "Coming up, Porridge."}

    def test_the_preferred_one_and_only_that_one_gets_the_key(self):
        self.assertEqual(self.write(self.GOOD, prefer="second"), ("Next, it's Porridge.", [("First", "small", None)]),
                         "no second is set")
        sw.save(SECOND)
        self.assertEqual(self.write(self.GOOD), ("Next, it's Porridge.", [("First", "small", None)]))
        self.assertEqual(self.write(self.GOOD, prefer="second"),
                         ("Coming up, Porridge.", [("Second", "second", "Bearer k-123")]))

    def test_the_other_steps_in(self):
        sw.save(SECOND)
        for trouble in (requests.ConnectionError("off"), "ETV is not the BBC, so no time is stated here."):
            line, asked = self.write({**self.GOOD, "Second": trouble}, prefer="second")
            self.assertEqual((line, [a[0] for a in asked]), ("Next, it's Porridge.", ["Second", "First"]))
        line, asked = self.write({**self.GOOD, "Second": requests.ConnectionError("off")}, prefer="second", fallback=False)
        self.assertEqual((line, len(asked)), (None, 1))

    def test_one_that_stays_off_is_left_alone_for_a_while(self):
        sw.save(SECOND)
        off = {**self.GOOD, "Second": requests.ConnectionError("off")}
        for _ in range(3):
            self.write(off, prefer="second")
        line, asked = self.write(off, prefer="second")
        self.assertEqual((line, [a[0] for a in asked]), ("Next, it's Porridge.", ["First"]))

    def test_both_together_keep_to_the_time_allowed(self):
        sw.save(SECOND)
        with mock.patch.object(llm_script.time, "monotonic", side_effect=[0.0] + [9.8] * 20):
            self.assertEqual(self.write(self.GOOD, budget=10.0), (None, []))

    def test_trying_one_says_what_is_wrong_and_keeps_nothing(self):
        sw.save(SECOND)
        refused = requests.HTTPError(response=mock.Mock(status_code=401))
        for answer, line, why in ((refused, None, "key"), (requests.ConnectTimeout(), None, "in time"),
                                  ("Next, it's Porridge.", "Next, it's Porridge.", "")):
            r = mock.Mock(side_effect=answer) if isinstance(answer, Exception) else mock.Mock(return_value=says(answer))
            with mock.patch.object(voiceover_config, "load_voiceover_config", return_value={"script_generation": CFG}), \
                    mock.patch.object(llm_script.requests, "post", r):
                before = dict(llm_script._LINE_CACHE)
                got = llm_script.sample("second", CTX)
            self.assertEqual((got["name"], got["line"]), ("Second", line))
            self.assertIn(why, got["why"])
            self.assertEqual((llm_script._LINE_CACHE, llm_script._BREAKER), (before, {}))


class ItsOwnInstructions(Stored):
    def sent(self, kind="now_next", ctx=None, meta=None, picks=None, **cfg):
        """What each server was sent for one line."""
        got = {}
        llm_script._BREAKER.clear()

        def post(url, json=None, **kw):
            got["Second" if "office" in url else "First"] = json
            raise requests.ConnectionError("off")
        with mock.patch.object(voiceover_config, "load_voiceover_config", return_value={"script_generation": {
                **CFG, "system_prompt": "FIRST ONLY for {station}.", "temperature": 1, "prefer": "second", **cfg}}), \
                mock.patch.object(llm_script, "sidecar", return_value=meta or {}), \
                mock.patch.object(llm_script.station_identity, "name", return_value="Channel 4"), \
                mock.patch.object(llm_script.random, "choice", side_effect=picks or (lambda p: p[0])), \
                mock.patch.object(llm_script.requests, "post", side_effect=post):
            llm_script.generate_line(kind, ctx or {**CTX, "time_str": "20:30"})
        return got

    META = {"tags": ["comedy", "kids"], "plot": "Fletcher is back inside. " + "He makes the best of it. " * 30}

    def test_neither_is_sent_the_others(self):
        sw.save(SECOND)
        got = self.sent(meta=self.META)
        roles = [m["role"] for m in got["Second"]["messages"]]
        told = "\n".join(m["content"] for m in got["Second"]["messages"])
        first = got["First"]["messages"][0]["content"]
        self.assertEqual((roles, len(got["First"]["messages"])), (["system", "user"], 1))
        self.assertTrue("FIRST ONLY for Channel 4." in first and "FIRST ONLY" not in told and "Pattern:" not in first)
        self.assertEqual((got["Second"]["temperature"], got["First"]["temperature"]), (0.6, 1.0))
        self.assertNotIn("{station}", told)

    def test_the_facts_are_filled_in(self):
        sw.save(SECOND)
        for kind, (_job, patterns) in llm_script._SECOND_TASKS.items():
            self.assertTrue(any("DETAIL" not in p for p in patterns), kind)
            for n in range(len(patterns)):
                for meta in (self.META, {}):
                    ctx = {"title": "The Magic Roundabout - E22 - Oil Wells", "time_str": "20:30"}
                    told = self.sent(kind, ctx, meta, picks=lambda p: p[n % len(p)])["Second"]["messages"][1]["content"]
                    line = told.split("Pattern: ")[1]
                    self.assertIn("The Magic Roundabout - Oil Wells", line)
                    self.assertNotRegex(told, r"NAME|DETAIL|STATION|\bTIME\b|kids")
                    self.assertEqual("[" in line, "Notes:" in told)
                    self.assertLess(len(told), 700)

    def test_the_regional_news_is_only_named(self):
        sw.save(SECOND)
        meta = {"tags": ["local_news", "news", "comedy"], "plot": "Popular sketch show with the Slobs."}
        told = self.sent("coming_up_next", {"title": "Coast to Coast"}, meta)["Second"]["messages"][1]["content"]
        self.assertTrue("Slobs" not in told and told.endswith("Pattern: Now, it's Coast to Coast."), told)

    def test_a_blank_left_in_the_line_is_not_read_out(self):
        self.assertIsNone(llm_script._sanitize("Tomorrow, [a few words on what it is about], in Minder."))
        self.assertEqual(llm_script._sanitize("Comic goings-on in Hi-De-Hi!."), "Comic goings-on in Hi-De-Hi!")

    def test_its_kind_in_one_phrase(self):
        for tags, want in ((["kids", "cartoon", "family"], "cartoon"), (["comedy", "drama"], "comedy drama"),
                           (["kids", "drama"], "children's drama"), (["family"], ""), (["local_news", "comedy"], "regional news programme")):
            self.assertEqual(llm_script._kind_phrase(tags), want)
        for tags, want in ((["comedy", "family", "music"], "comedy"), (["music"], "musical"), (["music", "family"], ""),
                           (["history"], ""), (["action", "thriller"], "thriller")):
            self.assertEqual(llm_script._kind_phrase(tags, film=True), want, tags)

    def test_saving_them(self):
        shown = sw.save(SECOND)
        self.assertEqual((shown["system_prompt"], shown["temperature"]), (llm_script.SECOND_SYSTEM_PROMPT, 0.6))
        sw.save({**SECOND, "key": "", "system_prompt": shown["system_prompt"].replace("\n", "\r\n") + "\n"})
        self.assertEqual(json.loads(sw.PATH.read_text())["second"]["system_prompt"], "", "the station's own is not stored")
        sw.save({**SECOND, "key": "", "system_prompt": "Be brief.", "temperature": 0.3})
        sw.save({**SECOND, "key": ""})                 # a page that does not send them
        self.assertEqual((sw.second()["system_prompt"], sw.second()["temperature"], sw.second()["key"]), ("Be brief.", 0.3, "k-123"))
        self.assertEqual(sw.save({**SECOND, "system_prompt": ""})["system_prompt"], llm_script.SECOND_SYSTEM_PROMPT)


class Saving(unittest.TestCase):
    def test_a_setting_the_page_does_not_send_is_kept(self):
        f = Path(tempfile.mkdtemp()) / "voiceover_config.json"
        f.write_text(json.dumps({"script_generation": CFG}))
        with mock.patch.object(voiceover_config, "_resolved_config_path", return_value=f), \
                mock.patch.object(voiceover_config, "_write_config_path", return_value=f):
            voiceover_config.save_voiceover_config({"script_generation": {"model": "new"}})
            got = voiceover_config.load_voiceover_config()["script_generation"]
        self.assertEqual((got["api"], got["model"]), ("openai", "new"))


class TheSameForAll(unittest.TestCase):
    """One switch for every station (1 January 2027): each one's own settings wait underneath."""
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.on = 1
        for n, sg in ((1, {"enabled": False}), (2, {"enabled": True, "base_url": "http://upstairs", "name": "G"}), (3, {"enabled": True, "base_url": "http://other"})):
            (self.d / f"{n}.json").write_text(json.dumps({"speaking_rate": n, "script_generation": sg}))
        test = self

        class Scoped:
            def __init__(self, n):
                self.n = n

            def __enter__(self):
                self.was, test.on = test.on, self.n

            def __exit__(self, *a):
                test.on = self.was
        import channels
        here = lambda: self.d / f"{self.on}.json"     # noqa: E731
        for where, name, to in ((voiceover_config, "_CONFIG_PATH", self.d / "voiceover_config.json"), (voiceover_config, "_resolved_config_path", here),
                                (voiceover_config, "_write_config_path", here), (channels, "scoped", Scoped), (channels, "list_channels", lambda: [{"number": n} for n in (1, 2, 3)])):
            p = mock.patch.object(where, name, to)
            p.start()
            self.addCleanup(p.stop)

    def writing(self, n):
        self.on = n
        return voiceover_config.load_voiceover_config()["script_generation"]

    def test_turned_on_from_a_channel_without_ai_it_gives_it_to_that_one_too(self):
        own = [(self.d / f"{n}.json").read_text() for n in (1, 2, 3)]
        voiceover_config.share_writing(True)
        self.assertTrue(voiceover_config.same_for_all())
        self.assertEqual({self.writing(n)["base_url"] for n in (1, 2, 3)}, {"http://upstairs"})
        self.assertTrue(all(self.writing(n)["enabled"] for n in (1, 2, 3)))
        self.assertEqual([(self.d / f"{n}.json").read_text() for n in (1, 2, 3)], own, "no channel's own file is touched")

    def test_what_is_saved_counts_everywhere_and_each_goes_back_to_its_own(self):
        self.on = 3
        voiceover_config.share_writing(True)
        voiceover_config.save_voiceover_config({"speaking_rate": 1.5, "script_generation": {"temperature": 0.4}})
        self.assertEqual([(self.writing(n)["base_url"], self.writing(n)["temperature"]) for n in (1, 2, 3)], [("http://other", 0.4)] * 3)
        self.assertEqual((voiceover_config.load_voiceover_config()["speaking_rate"], self.writing(1) and voiceover_config.load_voiceover_config()["speaking_rate"]), (1.5, 1))
        voiceover_config.share_writing(False)
        self.assertEqual([self.writing(n).get("enabled") for n in (1, 2, 3)], [False, True, True])
        self.assertEqual([self.writing(n).get("base_url") for n in (2, 3)], ["http://upstairs", "http://other"])
        self.assertNotIn("temperature", self.writing(3))
        voiceover_config.share_writing(True)
        self.assertEqual(self.writing(2)["temperature"], 0.4, "as it was last left")

    def test_it_is_not_private_and_is_backed_up(self):
        import settings_backup
        self.assertNotIn(voiceover_config._SHARED, settings_backup._PRIVATE_FILES)


if __name__ == "__main__":
    unittest.main()
