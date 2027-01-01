"""Subtitles on the news. Each half hour has always had its words written beside it, and the
player never looked: a clip the station made itself was taken to have none (1 January 2027)."""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import direct_playout as dp  # noqa: E402


def asked(monkeypatch, tmp_path, where, srt=True):
    monkeypatch.setattr(dp, "_GENERATED_CACHE_DIR", str(tmp_path / "cache") + "/")
    f = tmp_path / "cache" / where
    f.parent.mkdir(parents=True)
    if srt:
        f.with_suffix(".srt").write_text("1")
    m = dp.MpvIPC()
    m.command = mock.Mock()
    m._select_subtitles_for(str(f))
    return [c.args for c in m.command.call_args_list], str(f.with_suffix(".srt"))


def test_the_news_has_its_own_above_the_strip(monkeypatch, tmp_path):
    for n, where in enumerate(("news/ch9/editions/2027-01-01_2300.mkv", "news/carried/ch3/15/2027-01-01_1745.mkv")):
        said, srt = asked(monkeypatch, tmp_path / str(n), where)
        assert ("sub-add", srt, "select") in said
        assert said[0] == ("set_property", "file-local-options/sub-margin-y", dp._NEWS_SUB_MARGIN)


def test_nothing_else_made_here_is_given_any(monkeypatch, tmp_path):
    said, _ = asked(monkeypatch, tmp_path, "cards/a/card.mp4")
    assert said == [("set_property", "sid", "auto")]


def test_news_without_its_words(monkeypatch, tmp_path):
    said, _ = asked(monkeypatch, tmp_path, "news/ch9/cards.mkv", srt=False)
    assert said == [("set_property", "sid", "auto")]


def test_every_part_of_the_news_opens_with_them_there(monkeypatch, tmp_path):
    """After the adverts it is opened again, in the middle."""
    monkeypatch.setattr(dp, "_GENERATED_CACHE_DIR", str(tmp_path) + "/")
    m = dp.MpvIPC()
    said = []
    monkeypatch.setattr(m, "command", lambda *a: said.append(a) or {"error": "success"})
    monkeypatch.setattr(m, "look_apply", lambda *a: None)
    m.loadfile(str(tmp_path / "news/ch9/editions/x.mkv"), start=600)
    assert f"sub-margin-y={dp._NEWS_SUB_MARGIN}" in next(a for a in said if a[0] == "loadfile")[4]
