"""A report's pictures, and how long its newsreader is seen for (2 January 2027)."""
import sys
import wave
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import teletext_feeds  # noqa: E402
from newsroom import pages, studio  # noqa: E402
from newsroom.draw import RATE  # noqa: E402

B = "https://ichef.bbci.co.uk/news/480/cpsprodpb/ab12/live/"
PAGE = f'''<figure><img src="{B}one.jpg.webp" srcset="{B.replace('480', '240')}one.jpg.webp 240w, {B.replace('480', '800')}one.jpg.webp 800w" alt="A snowy road"></figure>
<figure><img alt="A bar chart showing prices" src="{B}two.png.webp"></figure><figure><video></video></figure>
<figure><img alt="A dog" src="{B}three.jpg.webp"></figure><a><img alt="Another story" src="{B}four.jpg"></a>
<figure><img alt="Snow" src="{B}weather_map_uk.png.webp"></figure><figure><img alt="" src="data:image/gif;base64,AA"></figure>'''


def test_an_article_s_photographs_and_not_its_charts():
    want = B.replace("480", "976")
    assert teletext_feeds._extract_pictures(PAGE) == [want + "one.jpg", want + "three.jpg"]


def photo(path, seed, size=(976, 549)):
    small = np.random.default_rng(seed).integers(0, 255, (9, 16, 3), dtype=np.uint8)
    Image.fromarray(small).resize(size, Image.BICUBIC).save(path)
    return str(path)


def test_none_twice_and_nothing_flat_or_tiny(tmp_path):
    a, b = photo(tmp_path / "a.jpg", 1), photo(tmp_path / "b.jpg", 2)
    Image.open(a).crop((10, 5, 960, 540)).save(tmp_path / "again.jpg")
    Image.new("RGB", (976, 549), "white").save(tmp_path / "chart.jpg")
    photo(tmp_path / "stamp.jpg", 3, (240, 135)), photo(tmp_path / "tall.jpg", 4, (700, 1000))
    names = ["again.jpg", "chart.jpg", "stamp.jpg", "tall.jpg", "gone.jpg", "b.jpg"]
    with mock.patch.object(studio, "picture", lambda n, w: w if w and Path(w).exists() else ""), \
            mock.patch.object(teletext_feeds, "article_pictures", lambda link: [str(tmp_path / n) for n in names]):
        s = {"id": "1", "picture": a, "link": "https://x/1"}
        assert studio.pictures(9, s) == [a, b]
        assert studio.pictures(9, {**s, "id": "own-1"}) == [a], "the owner's own has the one it was given"


def recording(path, sentences, rest=0.6):
    hum = lambda secs: (np.sin(np.arange(int(secs * RATE)) * 0.06) * 9000).astype("<i2")  # noqa: E731
    x = np.concatenate([p for secs in sentences for p in (hum(secs), np.zeros(int(rest * RATE), "<i2"))][:-1])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
        w.writeframes(x.tobytes())
    return len(x) / RATE


def seen(tmp_path, *sentences):
    f = tmp_path / "v.wav"
    n = recording(f, sentences)
    said = [[0.45, 2.45, "Head."], [3.05, 3.05 + n, "Story."]]
    secs = round(round((3.05 + n + studio.REST) * 25) / 25, 2)
    return studio._seen("a", [{"path": str(f), "at": 0.45}, {"path": str(f), "at": 3.05}], said, secs), secs


def test_the_newsreader_is_there_for_a_sentence_or_two_and_the_last(tmp_path):
    got, secs = seen(tmp_path, 7, 8, 7, 8, 7, 6)
    assert abs(got["desk"]["secs"] - (3.05 + 7.3)) < 0.1, "it changes between two sentences"
    assert abs(got["back"]["secs"] - (6 + 0.3 + studio.REST)) < 0.1
    assert abs(got["back"]["lines"][0]["at"] + secs - got["back"]["secs"] - 3.05) < 0.03, "the mouth goes with the words"


def test_a_short_one_keeps_its_page(tmp_path):
    got, _ = seen(tmp_path, 4, 3)
    assert got["desk"]["secs"] < 3 and "back" not in got
    got, _ = seen(tmp_path, 7, 8, 5)
    assert got["desk"]["secs"] > 9 and "back" not in got


def test_which_picture_is_up(tmp_path):
    p = [pages._photo(photo(tmp_path / f"{i}.jpg", i)) for i in range(3)]
    order = lambda *a: [[p.index(v[0]) for v in part] for part in pages._shown(*a)]  # noqa: E731
    assert order(p, 10, 34) == [[0, 1], [2, 0, 1], [2]]
    assert order(p[:2], 10, 34) == [[0], [1, 0, 1], [0]]
    assert order(p, 0, 34)[1] == [0, 1, 2], "nobody at the desk"
    near = [v[1] for v in pages._shown(p[:1], 10, 34)[1]]
    assert near[0] == near[2] == 1 < near[1]


def test_it_changes_on_the_page_and_then_stands_still(tmp_path):
    pics = [photo(tmp_path / f"{i}.jpg", i) for i in range(2)]
    paint = pages.painter({"kind": "story", "secs": 24, "section": "BRITAIN", "head": "Snow", "facts": [], "text": "", "picture": pics[0], "pictures": pics, "source": "", "name": "PDNN"})
    at = lambda t: np.asarray(paint(t).convert("RGB"))[160:460, 70:620].astype(int)  # noqa: E731
    assert abs(at(11.5) - at(14)).mean() > 20
    assert abs(at(12.24) - at(14)).mean() > 5, "one comes up through the other"
    assert paint(14) is paint(23)
