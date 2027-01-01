"""A channel about something: understanding it, suggesting, and the planner keeping to it."""
from collections import Counter

import pytest

import channel_theme as ct
import duration_cache
import schedule_generator as sg


@pytest.mark.parametrize("text,labels,years,words", [
    ("The 1980s Channel", [], [1980, 1989], []), ("the 80's", [], [1980, 1989], []),
    ("early eighties comedy", ["comedy"], [1980, 1983], []), ("1979-1985", [], [1979, 1985], []),
    ("pop music", ["music"], None, []), ("70s cop shows", ["crime"], [1970, 1979], []),
    ("60s and 70s westerns", ["western"], [1960, 1979], []), ("trains", [], None, ["trains"]), ("the", [], None, [])])
def test_what_was_typed(text, labels, years, words):
    assert ct.understand(text) == {"labels": labels, "years": years, "words": words}


def show(name="Show", files=4, tags=(), years=(), run=None, film=False, plot="", titles=()):
    return {"key": name.lower().replace(" ", ""), "name": name, "files": files, "secs": 9000, "film": film, "run": run,
            "tags": Counter({t: files for t in tags}), "years": Counter(years), "plot": plot, "titles": list(titles) or [name]}


def verdict(g, text, kinds=None):
    return ct.judge(g, ct.understand(text), kinds)[0]


def test_years():
    assert verdict(show(years=[1983, 1985]), "1980s") == "yes"
    assert verdict(show(years=[1983, 1995]), "1980s") == "yes"          # its 1983 ones: the planner drops the rest
    assert verdict(show(years=[1995]), "1980s") == "no"
    assert verdict(show(run=[1981, 1988]), "1980s") == "yes"
    assert verdict(show(run=[1978, 1992]), "1980s") == "maybe"
    assert verdict(show(), "1980s") == "no"


def test_labels_and_both_together():
    assert verdict(show(tags=["war"]), "history") == "yes"
    assert verdict(show(tags=["comedy"], years=[1995]), "80s comedy") == "no"
    assert verdict(show(tags=["music"]), "music", {"show": "quiz or game show"}) == "maybe"
    assert verdict(show("Songs", tags=["comedy"]), "music") == "no"


def test_kinds_joined_by_and_are_alternatives():
    for text in ("sci-fi and history", "Sci-Fi & History", "history or science fiction", "sci-fi, history"):
        assert sorted(ct.understand(text)["either"]) == ["history", "sci-fi"], text
        assert verdict(show(tags=["sci-fi"]), text) == verdict(show(tags=["war"]), text) == "yes"
        assert verdict(show(tags=["comedy"]), text) == "no"
    assert sorted(ct.understand("sci-fi, horror and history")["either"]) == ["history", "horror", "sci-fi"]
    films = "1960s sci-fi and history films"
    assert verdict(show(tags=["history"], years=[1965], film=True), films) == "yes"
    assert verdict(show(tags=["history"], years=[1965]), films) == "no"
    assert verdict(show(tags=["history"], years=[1985], film=True), films) == "no"
    # Doubtful as one kind, certain as the other.
    assert verdict(show(tags=["history", "sci-fi"]), "sci-fi and history", {"show": "sitcom"}) == "yes"
    assert "either" not in ct.understand("comedy films") and "either" not in ct.understand("rock and roll")


def test_words():
    assert verdict(show("Great Train Journeys"), "trains") == "yes"
    assert verdict(show(plot="A signalman and his trains."), "trains") == "maybe"
    assert verdict(show(plot="In training."), "rail") == "no"


def test_settings_are_made_safe():
    t = ct.tidy({"on": True, "shows": {}, "years": [1990, 1980], "from": "7pm", "days": ["friday", "someday"]})
    assert (t["on"], t["years"], t["from"], t["days"]) == (False, None, "", ["friday"])


def test_when_it_is_on():
    t = ct.tidy({"on": True, "shows": {"a": "A"}, "from": "20:00", "to": "01:00", "days": ["friday"]})
    assert not ct.all_day(t)
    assert [ct.applies(t, *w) for w in (("friday", 20 * 60), ("friday", 30), ("friday", 60), ("friday", 19 * 60), ("monday", 21 * 60))] == \
        [True, True, False, False, False]


LENGTHS = {"/short.mp4": 400}


def item(path, series):
    return {"path": path, "filename": path[1:], "metadata": {"series": series}}


ITEMS = [item("/A 1984.mp4", "A"), item("/A 1996.mp4", "A"), item("/B.mp4", "B"), item("/short.mp4", "C")]


@pytest.fixture
def gen(monkeypatch):
    monkeypatch.setattr(duration_cache, "get_duration", lambda p, **k: LENGTHS.get(p, 1500))
    g = object.__new__(sg.TVScheduleGenerator)

    def make(**theme):
        g._theme_now = ct.tidy({"on": True, "text": "x", **theme})
        return g
    return make


def test_the_planner_keeps_to_it(gen):
    g = gen(shows={"a": "A"}, years=[1980, 1989])
    assert [m["path"] for m in g._on_theme(ITEMS, "programs")] == ["/A 1984.mp4", "/short.mp4"]


def test_the_channels_own_folder_is_on_it(gen, monkeypatch, tmp_path):
    import channels
    import wish_list
    (tmp_path / ct.FILENAME).write_text('{"on": true, "text": "x", "own_folder": true, "shows": {}}')
    monkeypatch.setattr(channels, "config_path", lambda f, n=None: tmp_path / f)
    monkeypatch.setattr(wish_list, "base_of", lambda n=None: "/Coast")
    g = gen(shows={})
    g._theme_now = ct.load(5)
    mine, not_mine = item("/Coast/Sci-fi/UFO/1.mp4", "UFO"), item("/Coast 2/1.mp4", "Other")
    assert g._theme_now["on"] and g._on_theme([mine, not_mine], "programs") == [mine]
    # Saved, but the folder is gone from the settings: the source is not emptied.
    monkeypatch.setattr(wish_list, "base_of", lambda n=None: "")
    g._theme_now = ct.load(5)
    assert g._on_theme([mine, not_mine], "programs") == [mine, not_mine]


def test_a_theme_does_not_empty_a_source(gen):
    assert gen(shows={"z": "Z"})._on_theme(ITEMS, "films") == ITEMS


class Scanner:
    sources = {"programs": {"type": "program", "path": "/"}}

    def get_items_with_metadata(self, name, **k):
        return EPISODES

    scan_source = get_items_with_metadata


EPISODES = [item("/Bread/Bread S01E01.mp4", "Bread"), item("/Bread/Bread S01E02.mp4", "Bread"),
            item("/Sorry/Sorry S01E01.mp4", "Sorry")]


def test_a_regular_programme_off_the_theme_rests(gen, monkeypatch):
    monkeypatch.setattr(sg.TVScheduleGenerator, "_get_media_with_metadata", lambda s, n: s._on_theme(EPISODES, n))
    monkeypatch.setattr("series_info.mark_aired", lambda *a: None)
    monkeypatch.setattr("series_info.load_progress", lambda: {})
    g = sg.TVScheduleGenerator(Scanner())
    g._theme_now = ct.tidy({"on": True, "shows": {"bread": "Bread"}})
    assert g._pick_next_episode_of_series("Sorry", "programs") is None
    assert g._pick_next_episode_of_series("Bread", "programs")["path"] == "/Bread/Bread S01E01.mp4"
    slots = [{"series": "Sorry"}, {"directory": "/Bread"}, {"directory": "/Sorry", "then": ["/Bread"]}, {"tag": "film"}]
    monkeypatch.setattr(sg, "load_recurring_slots", lambda: slots)
    monkeypatch.setattr("channels.filter_sources", lambda s, n: s)
    monkeypatch.setattr("channels.filter_items", lambda i, s, n: i)
    assert ct.regulars_off(g._theme_now, Scanner()) == ["Sorry"]
