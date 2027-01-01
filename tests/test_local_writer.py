"""The AI writer on this machine (1 January 2027): what is fetched, what is kept, and who uses it."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

import local_writer as lw
import script_writers as sw

ROOT = Path(__file__).resolve().parent.parent
BODY = b"GGUF" + bytes(range(256)) * 9000
WHAT = {"id": "small", "name": "Small", "size": len(BODY), "url": "https://huggingface.co/a/b/resolve/main/small.gguf", "sha256": hashlib.sha256(BODY).hexdigest()}


class Answer:
    """What a download server says."""
    def __init__(self, body=BODY, start=0, status=None):
        self.body, self.status_code = body[start:], status or (206 if start else 200)
        self.headers = {"Content-Length": str(len(self.body))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def iter_content(self, n):
        for i in range(0, len(self.body), 100000):
            yield self.body[i:i + 100000]


class Box(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.run = {"state": "off", "port": None, "model": None, "why": ""}
        for name, to in (("HOME", self.dir / "ai"), ("CONFIG", self.dir / "config/local_writer.json"), ("_job", {}), ("_run", self.run), ("_SPARE", 0),
                         ("ENGINES", {lw.platform.machine(): {"url": "x", "size": 1, "sha256": "0"}})):
            p = mock.patch.object(lw, name, to)
            p.start()
            self.addCleanup(p.stop)

    def put(self, *ids, engine=True):
        (lw.HOME / "models").mkdir(parents=True, exist_ok=True)
        for i in ids:
            (lw.HOME / "models" / f"{i}.gguf").write_bytes(BODY)
        if engine:
            f = lw.HOME / "engine" / f"llama-{lw.BUILD}" / "llama-server"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.touch()


class Fetching(Box):
    def to(self):
        return lw._path("small")

    def test_it_goes_into_place_whole(self):
        with mock.patch("requests.get", return_value=Answer()):
            lw._fetch(WHAT, self.to())
        self.assertEqual([p.name for p in self.to().parent.iterdir()], ["small.gguf"])

    def test_one_that_was_cut_off_carries_on(self):
        part = self.to().with_name("small.gguf.part")
        part.parent.mkdir(parents=True)
        part.write_bytes(BODY[:5000])
        with mock.patch("requests.get", return_value=Answer(start=5000)) as got:
            lw._fetch(WHAT, self.to())
        self.assertEqual(got.call_args.kwargs["headers"], {"Range": "bytes=5000-"})
        self.assertEqual(self.to().read_bytes(), BODY)

    def test_a_server_that_starts_again_is_believed(self):
        part = self.to().with_name("small.gguf.part")
        part.parent.mkdir(parents=True)
        part.write_bytes(b"old")
        with mock.patch("requests.get", return_value=Answer()):
            lw._fetch(WHAT, self.to())
        self.assertEqual(self.to().read_bytes(), BODY)

    def test_the_wrong_file_is_thrown_away(self):
        with mock.patch("requests.get", return_value=Answer(body=b"GGUF something else")), self.assertRaisesRegex(ValueError, "did not arrive whole"):
            lw._fetch(WHAT, self.to())
        self.assertEqual(list(self.to().parent.iterdir()), [])

    def test_it_is_not_begun_without_room(self):
        with mock.patch.object(lw.shutil, "disk_usage", return_value=mock.Mock(free=10)), mock.patch("requests.get") as got, self.assertRaisesRegex(ValueError, "room"):
            lw._fetch(WHAT, self.to())
        got.assert_not_called()

    def test_the_first_model_is_the_one_used_and_the_next_is_not(self):
        with mock.patch.object(lw, "_get_engine"), mock.patch("requests.get", side_effect=lambda *a, **k: Answer()):
            lw._get(WHAT)
            lw._get({**WHAT, "id": "other"})
        self.assertEqual((lw.config()["model"], lw.config()["on"], len(lw.models())), ("small", False, 2))

    def test_what_is_offered_is_fixed_and_has_fingerprints(self):
        for m in lw.MODELS + list(json.loads(json.dumps(lw.MODELS))):
            self.assertRegex(m["sha256"], "^[0-9a-f]{64}$")
            self.assertRegex(m["url"], r"/resolve/[0-9a-f]{40}/")
            self.assertEqual(m["url"].rsplit("/", 1)[1], m["id"] + ".gguf")


class AnAddress(unittest.TestCase):
    def look(self, url, status=302, **headers):
        r = mock.Mock(status_code=status, headers={"X-Linked-Size": "123", "X-Linked-ETag": '"' + "a" * 64 + '"', **headers})
        with mock.patch("requests.head", return_value=r) as head:
            return lw.look_up(url), head

    def test_a_models_page_or_its_download_will_do(self):
        for way in ("blob", "resolve"):
            got, head = self.look(f"https://huggingface.co/who/What-GGUF/{way}/main/What-Q4_K_M.gguf?download=true")
            self.assertEqual((got["id"], got["size"], head.call_args[0][0]), ("What-Q4_K_M", 123, "https://huggingface.co/who/What-GGUF/resolve/main/What-Q4_K_M.gguf"))

    def test_what_will_not_do_is_never_asked_for(self):
        for bad in ("", "http://huggingface.co/a/b/resolve/main/x.gguf", "https://huggingface.co.evil.example/a/b/resolve/main/x.gguf", "https://192.168.1.1/a/b/resolve/main/x.gguf",
                    "https://huggingface.co/a/b", "https://huggingface.co/a/b/resolve/main/x.safetensors", "https://huggingface.co/a/b/resolve/main/..%2Fx.gguf",
                    "https://huggingface.co/a/b/resolve/main/x-00001-of-00003.gguf", "https://huggingface.co/a/b/resolve/main/mmproj-F16.gguf"):
            with mock.patch("requests.head") as head, self.assertRaises(ValueError, msg=bad):
                lw.look_up(bad)
            head.assert_not_called()

    def test_one_that_needs_an_agreement_says_so(self):
        with self.assertRaisesRegex(ValueError, "agreement"):
            self.look("https://huggingface.co/a/b/resolve/main/x.gguf", status=401)


class Keeping(Box):
    def test_only_a_models_own_file_can_be_removed(self):
        self.put("small")
        for bad in ("../../config/auth", "/etc/passwd", "", ".", "small.gguf/.."):
            with self.assertRaises(ValueError):
                lw.remove(bad)
        self.assertEqual(len(lw.models()), 1)

    def test_removing_the_one_in_use_goes_to_another_and_the_last_turns_it_off(self):
        self.put("one", "two")
        lw._save(on=True, model="two")
        self.assertEqual((lw.remove("two")["model"], lw.config()["on"]), ("one", True))
        self.assertEqual((lw.remove("one")["model"], lw.config()["on"]), ("", False))

    def test_it_cannot_be_turned_on_with_nothing_there(self):
        with self.assertRaises(ValueError):
            lw.turn(True)
        self.put("byhand")
        with mock.patch.object(lw, "adopt"):
            self.assertEqual(lw.turn(True)["model"], "byhand")

    def test_it_answers_this_machine_alone_and_gives_way(self):
        self.put("one")
        cmd = " ".join(lw._command(lw._path("one"), 8083))
        for part in ("--host 127.0.0.1", "nice -n 15", "--offline", "--sleep-idle-seconds"):
            self.assertIn(part, cmd)


class Advice(unittest.TestCase):
    def on(self, board, gb, cores):
        real = Path.read_text

        def read(p, *a, **k):
            if str(p) == "/proc/device-tree/model":
                if not board:
                    raise OSError
                return board + "\0"
            return f"MemTotal: {int(gb * 1048576)} kB\n" if str(p) == "/proc/meminfo" else real(p, *a, **k)
        with mock.patch.object(Path, "read_text", read), mock.patch.object(lw.os, "cpu_count", return_value=cores), mock.patch.object(lw.platform, "machine", return_value="aarch64"):
            return lw.advice()["level"]

    def test_by_machine(self):
        for board, gb, cores, want in (("Raspberry Pi 4 Model B Rev 1.5", 7.6, 4, "no"), ("Raspberry Pi 3 Model B", 0.9, 4, "no"), ("Raspberry Pi Zero 2 W Rev 1.0", 0.4, 4, "no"),
                                       ("Raspberry Pi 5 Model B Rev 1.0", 3.9, 4, "no"), ("Raspberry Pi 5 Model B Rev 1.0", 7.8, 4, "maybe"), ("Raspberry Pi Compute Module 4", 7.6, 4, "no"),
                                       ("", 3.6, 8, "no"), ("", 7.6, 4, "maybe"), ("", 15.5, 8, "yes")):
            self.assertEqual(self.on(board, gb, cores), want, (board, gb, cores))

    def test_the_setup_script_says_the_same_of_a_pi_4(self):
        text = (ROOT / "install.sh").read_text()
        self.assertRegex(text, r'too_small\(\).*"Raspberry Pi"\*\) return 0')
        self.assertIn("Put one in all the same? [y/N]", text)


class WhoIsAsked(Box):
    HERE = {"name": "Here", "base_url": "http://127.0.0.1:8083", "model": "m", "api": "openai", "key": ""}

    def order(self, cfg, here=True, second=None):
        with mock.patch.object(lw, "writer", return_value=self.HERE if here else {}), mock.patch.object(sw, "second", return_value=second or {}):
            return [w["name"] for w in sw.in_order({"enabled": True, **cfg})]

    def test_a_channel_with_writers_of_its_own_keeps_them_first(self):
        mine = {"name": "Office", "base_url": "http://office:8082"}
        two = {"name": "Two", "base_url": "http://two:1"}
        self.assertEqual(self.order(mine, second=two), ["Office", "Two", "Here"])
        self.assertEqual(self.order(mine, second=two, here=False), ["Office", "Two"])
        self.assertEqual(self.order({**mine, "prefer": "second"}, second=two), ["Two", "Office", "Here"])
        self.assertEqual(self.order({**mine, "fallback": False}), ["Office"])

    def test_one_that_has_only_this_asks_nobody_else(self):
        self.assertEqual(self.order({"prefer": "local", "base_url": "http://localhost:11434"}), ["Here"])
        self.assertEqual(self.order({"prefer": "local", "base_url": "http://localhost:11434"}, here=False), [])

    def test_the_rest_of_the_station_sees_it_only_when_it_is_ready(self):
        self.put("one")
        lw._save(on=True, model="one")
        self.run.update(state="starting", model="one", port=8083)
        self.assertEqual(lw.writer(), {})
        self.run["state"] = "ready"
        self.assertEqual(lw.writer()["base_url"], "http://127.0.0.1:8083")
        lw._save(on=False)
        self.assertEqual(lw.writer(), {})


if __name__ == "__main__":
    unittest.main()
