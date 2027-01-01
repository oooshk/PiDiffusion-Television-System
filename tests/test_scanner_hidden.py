import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media_scanner


class HiddenFilesSkipped(unittest.TestCase):
    def test_converter_partials_and_hidden_folders_are_not_listed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "Film (1980)").mkdir()
            (root / "Film (1980)" / "Film.mkv").write_bytes(b"x")
            (root / "Film (1980)" / ".Film.transcoding.mp4").write_bytes(b"x")
            (root / ".Other.transcoding.mp4").write_bytes(b"x")
            (root / ".trash").mkdir()
            (root / ".trash" / "Gone.mp4").write_bytes(b"x")
            sc = media_scanner.MediaScanner.__new__(media_scanner.MediaScanner)
            sc.sources = {"films": {"name": "films", "path": str(root), "type": "film"}}
            sc.media_cache = {}
            with mock.patch.object(sc, "_source_readable", return_value=True, create=True), \
                 mock.patch.object(sc, "_save_scan_cache", create=True), \
                 mock.patch.object(sc, "_get_media_info", create=True,
                                   side_effect=lambda p, s: {"path": str(p)}):
                got = sc.scan_source("films", force=True)
        self.assertEqual([Path(x["path"]).name for x in got], ["Film.mkv"])


if __name__ == "__main__":
    unittest.main()
