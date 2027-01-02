"""The control panel's pages: everything the scripts reach for is on the page, and a
saved sequence comes back from its window as it went in."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "templates/schedule_editor.html").read_text(encoding="utf-8")
SCRIPT = (ROOT / "static/script.js").read_text(encoding="utf-8")
GUIDED = (ROOT / "static/guided.js").read_text(encoding="utf-8")


class ThePages(unittest.TestCase):
    def test_what_junctions_and_the_producer_use_is_there(self):
        made = PAGE + SCRIPT
        for name in sorted(set(re.findall(r"getElementById\('((?:btnSeq|seq|producer|btnPr)\w*)'\)", SCRIPT))):
            self.assertIn(f'id="{name}"', made, name)

    def test_the_saved_ones_come_before_the_form(self):
        self.assertLess(PAGE.index('id="producerDesigns"'), PAGE.index('id="producerStudio"'))
        junctions = PAGE.index('data-panel="junctions"')
        self.assertLess(junctions, PAGE.index('id="savedSeqList"', junctions))
        self.assertLess(PAGE.index('id="savedSeqList"'), PAGE.index('id="seqGuide"'))

    def test_every_section_of_the_menu_has_a_name(self):
        for panel in re.findall(r'<section class="panel".*?</section>', PAGE, re.S):
            ids = re.findall(r'^ {16}<div class="card" id="(\w+)"[^>]*>\s*<(?!h2|div class="panel-head")(\w+)', panel, re.M)
            self.assertEqual(ids, [], "a card with no heading can't be reached from the menu")

    def test_the_guide_comes_before_what_uses_it(self):
        self.assertLess(PAGE.index("guided.js"), PAGE.index("local_writer.js"))


@unittest.skipUnless(shutil.which("node"), "no node here")
class AName(unittest.TestCase):
    """What a section is called in the menu: its heading without the trimmings."""
    def test_icons_and_brackets_go_and_quotes_stay(self):
        rule = re.search(r"return copy\.textContent(.*?);\n", GUIDED).group(1)
        said = ["▾ 🔖 On-screen logo", "▾“Coming up next” banner", "Online lookups (optional)"]
        out = subprocess.run(["node", "-e", f"console.log(JSON.stringify({json.dumps(said)}.map(t => t{rule})))"],
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), ["On-screen logo", "“Coming up next” banner", "Online lookups"])


@unittest.skipUnless(shutil.which("node"), "no node here")
class Music(unittest.TestCase):
    """A ready-made station's start-up has music that is in no library folder. Saving the
    sequence used to drop it."""
    def test_the_music_it_came_with_is_kept(self):
        body = SCRIPT[SCRIPT.index("const SEQ_OWN_MUSIC"):SCRIPT.index("let _seqMusicFilled")]
        keep = SCRIPT[SCRIPT.index("    const own = src &&"):SCRIPT.index("    const announce = use_at.includes")]
        js = """
        class Option { constructor(t, v) { this.text = t; this.value = v; this.dataset = {}; } remove() { src.options = src.options.filter(o => o !== this); } }
        const pick = () => ({ options: [new Option('None', '')], value: '', innerHTML: '', add(o, at) { this.options.splice(at ?? 99, 0, o); }, appendChild(o) { this.options.push(o); },
            get selectedOptions() { return this.options.filter(o => o.value === this.value); },
            querySelector(q) { return this.options.find(o => q.includes(`"${o.value}"`) && o.value); } });
        const src = pick(), trk = pick(), vol = { value: -12 }, other = { value: '', _wired: true };
        const document = { getElementById: id => ({ seqMusicSource: src, seqMusicTrack: trk, seqMusicVol: vol })[id] || other, querySelectorAll: () => [] };
        vol._wired = true; const initSeqSchedule = () => {}, seqShowStandby = () => {};
        """ + body + "\nconst read = () => {" + keep + """ return music; };
        setSeqSchedule({ music: { source: '', path: '/a/startup.m4a', volume_db: -6 } }); const a = read();
        setSeqSchedule({ music: {} }); const b = read();
        console.log(JSON.stringify([a, b, src.options.length]));"""
        r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [{"source": "", "path": "/a/startup.m4a", "volume_db": -6, "enabled": True}, {}, 1])


if __name__ == "__main__":
    unittest.main()
