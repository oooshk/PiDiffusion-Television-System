import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import playout_log


class EventsBetween(unittest.TestCase):
    def test_only_gap_fill_inside_the_window(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "ev.jsonl"
            rows = [{"ts": 100, "kind": "advert", "context": "gap fill", "title": "early"},
                    {"ts": 200, "kind": "program", "context": "gap fill", "title": "in"},
                    {"ts": 250, "kind": "advert", "context": "break", "title": "break"},
                    {"ts": 300, "kind": "advert", "context": "gap fill", "title": "at end"}]
            log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            with mock.patch.object(playout_log, "_LOG_PATH", log):
                got = playout_log.events_between(150, 300, "gap fill")
        self.assertEqual([e["title"] for e in got], ["in"])


if __name__ == "__main__":
    unittest.main()


class SourceLookupWithoutTheNas(unittest.TestCase):
    def test_plain_path_matches_most_specific_root_without_resolving(self):
        import metadata_store
        sources = {"films": {"path": "/mnt/x/Movies"},
                   "xmas": {"path": "/mnt/x/Movies/Christmas"},
                   "progs": {"path": "/mnt/x/Programmes"}}
        with mock.patch.object(metadata_store.Path, "resolve",
                               side_effect=AssertionError("touched the NAS")):
            self.assertEqual(metadata_store.find_source_for_path(sources, "/mnt/x/Movies/Christmas/Elf.mkv"),
                             ("xmas", "/mnt/x/Movies/Christmas"))
            self.assertEqual(metadata_store.find_source_for_path(sources, "/mnt/x/Programmes/A/b.mp4"),
                             ("progs", "/mnt/x/Programmes"))
            self.assertIsNone(None)

    def test_similar_prefix_is_not_a_match(self):
        import metadata_store
        sources = {"films": {"path": "/mnt/x/Movies"}}
        self.assertIsNone(metadata_store.find_source_for_path(sources, "/mnt/x/Movies2/a.mkv"))
