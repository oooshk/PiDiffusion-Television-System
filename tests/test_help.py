"""The handbook: every link in it, and every ❓ button that opens it, lands on a
page and a heading that exist. Chapters get renamed and headings get reworded,
and a dead help link is only ever found by somebody who already needed help."""

import re
import unittest
from pathlib import Path

import app as station

HELP = Path("docs/help")
SCRIPT = Path("static/script.js").read_text(encoding="utf-8")
PAGE = Path("templates/schedule_editor.html").read_text(encoding="utf-8")


def _ids(html):
    return set(re.findall(r'id="([^"]+)"', html))


class Handbook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = station.app.test_client()
        cls.slugs = [p.stem for p in HELP.glob("*.md")] + list(station._HELP_EXTRA)
        cls.pages = {}
        for slug in cls.slugs:
            r = cls.client.get(f"/help/{slug}")
            assert r.status_code == 200, slug
            cls.pages[slug] = r.get_data(as_text=True)

    def _check(self, target, where):
        slug, _, anchor = target.partition("#")
        self.assertIn(slug or "index", self.pages, f"{where}: no page {target}")
        if anchor:
            self.assertIn(anchor, _ids(self.pages[slug or "index"]), f"{where}: no heading {target}")

    def test_every_help_button_lands_on_a_heading(self):
        block = SCRIPT[SCRIPT.index("const HELP_DOC = {"):]
        block = block[:block.index("};")]
        targets = dict(re.findall(r"(\w+): '([^']+)'", block))
        for tab, target in targets.items():
            self._check(target, f"the {tab} page's Help button")
        tabs = set(re.findall(r'class="tab[^"]*"[^>]*data-tab="(\w+)"', PAGE))
        self.assertTrue(tabs)
        self.assertEqual(tabs - set(targets), set(), "pages with no chapter")

    def test_every_link_and_picture_in_the_handbook_works(self):
        for slug, html in self.pages.items():
            for attr, url in re.findall(r'(href|src)="([^"]+)"', html):
                if url.startswith("#"):
                    self.assertIn(url[1:], _ids(html), f"{slug}: {url}")
                elif url.startswith("/help/"):
                    self._check(url[len("/help/"):], slug)
                elif url.startswith("/static/"):
                    self.assertTrue(Path(url[1:]).is_file(), f"{slug}: {url}")
                elif not re.match(r"https?:|/", url):
                    self.fail(f"{slug}: {url} is not served from here")

    def test_links_work_as_plain_files_too(self):
        """As read on GitHub."""
        for p in [*HELP.glob("*.md"), Path("README.md")]:
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", p.read_text(encoding="utf-8")):
                if not re.match(r"[a-z]+:", target):
                    self.assertTrue((p.parent / target).exists(), f"{p}: {target}")

    def test_every_page_of_the_panel_is_in_the_map(self):
        text = (HELP / "15-menu-map.md").read_text(encoding="utf-8")
        for name in re.findall(r'class="tab[^"]*"[^>]*data-tab="\w+"[^>]*>([^<]+)<', PAGE):
            name = name.strip().replace("&amp;", "&")
            self.assertTrue(f"[{name}]" in text, f"{name} is not in the menu map")

    def test_old_chapter_names_still_open(self):
        for old, new in station._HELP_MOVED.items():
            r = self.client.get(f"/help/{old}")
            self.assertEqual((r.status_code, r.headers["Location"]), (302, f"/help/{new}"))
            self.assertIn(new, self.pages)

    def test_only_known_pages_are_served(self):
        for bad in ("nope", "..%2F..%2Fapp", "README"):
            self.assertEqual(self.client.get(f"/help/{bad}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
