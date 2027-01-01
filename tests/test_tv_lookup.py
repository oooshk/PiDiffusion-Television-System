"""Which programme a file is: TVmaze's answers, cut down from the real ones (28 Dec 2026)."""
import pytest

import enrichment as e
import synopsis
import tv_lookup as tv
from test_enrichment_queue import Scanner, Store, _clean  # noqa: F401 — the same tidy start


def show(n, name, began, ended, country, kind="Scripted", genres=(), summary="", imdb=None):
    return {"id": n, "name": name, "premiered": began and f"{began}-01-01", "ended": ended and f"{ended}-12-31",
            "network": {"country": {"code": country}} if country else None, "type": kind, "genres": list(genres),
            "summary": summary, "externals": {"imdb": imdb}}


SHOWS = [
    show(1, "Bergerac", 2025, None, "GB", imdb="tt2"),
    show(2, "Bergerac", 1981, 1991, "GB", genres=["Drama", "Crime"], imdb="tt1",
         summary="<p>Bergerac is a BBC television series shown from 1981.</p><p>DS Jim Bergerac does things his own way.</p>"),
    show(3, "Space Ghost Coast to Coast", 1994, 2008, "US"),
    show(4, "The Real World", 1992, 2017, "US"),
    show(5, "Roseanne", 1988, 2018, "US", genres=["Comedy"], summary="The Conners get by in Illinois."),
    show(6, "Murder, She Wrote", 1984, 1996, "US"),
    show(7, "Blind Date", 1985, 2003, "GB", "Game Show"), show(8, "Blind Date", 1999, 2006, "US"),
    show(9, "Pob's Programme", None, None, "GB", "Animation", ["Children"]),
    show(10, "Twins", 1980, 1982, "GB"), show(11, "Twins", 1986, 1989, "GB"),
    show(12, "Hi-de-Hi!", 1980, 1988, "GB", genres=["Comedy"]),
    show(15, "Watch This Space", 1980, 1980, "GB"),      # a BBC comedy, not ITV's children's one of 1982
    show(13, "Queer As Folk", 1999, 2000, "GB"), show(14, "Queer as Folk", 2000, 2005, "US")]
EPISODES = {4: [("Pilot", 1, 1)], 5: [("The Driver's Seat", 6, 11), ("Pilot", 1, 1)],
            6: [("Double Jeopardy", 9, 14)], 8: [("Episode 1", 1, 1)], 3: [("Elevator", 1, 1)]}


@pytest.fixture(autouse=True)
def maze(monkeypatch):
    def get(path, **p):
        if path == "/search/shows":
            words = tv._squash(p["q"])
            return [{"show": s} for s in SHOWS if words in tv._squash(s["name"]) or tv._squash(s["name"]) in words]
        n = int(path.split("/")[2])
        return [{"name": a, "season": s, "number": k} for a, s, k in EPISODES.get(n, [])]
    monkeypatch.setattr(tv, "_get", get)


@pytest.mark.parametrize("title,year,name,season,episode,want", [
    ("Bergerac", None, "Bergerac-S6 E2.mp4", 6, 2, 2),                      # not the remake
    ("Bergerac", 2025, "Bergerac 2025.mp4", None, None, 1),
    ("Coast to Coast", 1988, "Coast to Coast (TVS) 1988.mp4", None, None, None),
    ("The Real World", None, "The Real World S01E01 [Fk_lFPFyevY].mp4", 1, 1, None),   # TVS's, not MTV's
    ("Roseanne", None, "Roseanne S06E11 The Driver's Seat.mkv", 6, 11, 5),  # the episode proves it
    ("Roseanne", None, "Roseanne.mkv", None, None, None),
    ("Murder She Wrote", None, "Murder.She.Wrote.S09E14.1080p.mp4", 9, 14, 6),
    ("Murder She Wrote", None, "Murder.She.Wrote.S01E14.1080p.mp4", 1, 14, None),
    ("Blind Date", None, "Blind Date S1E4.mp4", 1, 4, 7), ("Blind Date", 1989, "Blind Date 1989.mp4", None, None, 7),
    ("Pobs Programme", 1985, "POB'S PROGRAMME 1985.mp4", None, None, 9),
    ("Twins", None, "Twins.mp4", None, None, None), ("Twins", 1987, "Twins 1987.mp4", None, None, 11),
    ("Hi de Hi", None, "S03E05 - Trouble and Strife.mkv", 3, 5, 12),
    ("Watch this Space", 1982, "Watch this Space 1982.mp4", None, None, None),
    ("Docurama", None, "Docurama Hands Up For More.mp4", None, None, None), ("", None, "", None, None, None),
])
def test_which_programme_it_is(title, year, name, season, episode, want):
    got = tv.find_show(title, year, name, season, episode)
    assert (got or {}).get("id") == want


def test_a_folder_marked_us_is_not_the_british_one():
    ask = lambda folder: (tv.find_show("Queer as Folk", None, "Queer as Folk S04E09.mp4", 4, 9, folder=folder) or {}).get("id")
    assert (ask("Channel 4 / Queer as Folk US / Season 4"), ask("Channel 4 / Queer as Folk")) == (14, 13)


@pytest.mark.parametrize("path,want", [
    ("/p/Channel 4/The Littlest Hobo/Silent Witness \uff5c The Littlest Hobo \uff5c Season 1 \uff5c Episode 6 [uYTOojepPic].mp4", "The Littlest Hobo"),
    ("/p/ITV/Tales of the Unexpected/Anglia - Tales of the Unexpected - Wet Saturday [76m0R8xxxxx].mp4", "Tales of the Unexpected"),
    ("/p/Channel 4/Friday Night Live - Channel 4 - 8th April.mp4", "Friday Night Live - Channel 4 - 8th April"),
])
def test_an_episode_that_names_its_series(path, want):
    assert e._omdb_question({}, {"path": path, "filename": path.split("/")[-1]}, "programme")[0] == want


def test_a_new_episode_takes_the_notes_its_series_has(monkeypatch, tmp_path):
    folder = tmp_path / "Bergerac"; folder.mkdir()
    old, new, other = (folder / n for n in ("Bergerac-S1 E1.mp4", "Bergerac-S6 E2.mp4", "An Interview.mp4"))
    for f in (old, new, other):
        f.touch()
    store = Store({str(other): {"plot": "John Nettles talks."}, str(old): {"plot": "Put right by hand."}})
    ask = lambda t: e._notes_of_its_series(store, "programs", str(tmp_path), str(new), t, "programme")
    assert ask("Bergerac") == "Put right by hand." and ask("Minder") is None


def test_the_notes_leave_out_who_showed_it():
    assert tv.facts(SHOWS[1]) == {"years": [1981, 1991], "plot": "DS Jim Bergerac does things his own way.", "tags": ["drama", "crime"], "imdb": "tt1"}
    assert tv.notes("Juliet Bravo is a British television series, which ran on BBC1 between 1980 and 1985.") == ""
    assert tv.notes("The location is Maplins, a holiday camp.It was written by Jimmy Perry.") == "The location is Maplins, a holiday camp."
    assert tv.notes("Mr. Majeika is a wizard sent to teach.") == "Mr. Majeika is a wizard sent to teach."
    assert tv.notes("C.A.T.S. Eyes was an ITV series. She led it at first. The three women work from an office in Kent.") \
        == "The three women work from an office in Kent."
    assert tv.notes("Families guess the answers (e.g. 'Name something done in the dark?') to win cash prizes (and more).") == ""
    assert tv.facts(SHOWS[6]) == {"years": [1985, 2003], "tags": ["quiz"]}


def _run(monkeypatch, name, omdb, key="k"):
    import local_classifier
    monkeypatch.setattr(local_classifier, "classify_item", lambda *a: [])
    asked = []
    monkeypatch.setattr(e, "_omdb_get", lambda k, **p: (asked.append(p), omdb)[1])
    monkeypatch.setattr(e, "_omdb_block", {"until": 0.0, "reason": None, "key": None})
    e.save_config({"enabled": True, "online_lookup_enabled": True, "omdb_api_key": key, "fill_subtitles": False, "fill_breaks": False})
    store = Store({name: {"thumbnail": "x"}})
    e.run_one_tick(Scanner(store, {"programs": ({"path": "/p", "type": "programme"}, [name])}), store)
    return store.m[name], asked


def test_a_programme_is_filled_in_and_its_certificate_asked_for_by_number(monkeypatch):
    m, asked = _run(monkeypatch, "Bergerac-S6 E2.mp4", ("ok", {"Response": "True", "Rated": "TV-PG", "Plot": "A maverick detective on Jersey.", "Genre": "Action"}))
    assert (m["plot"], m["rating"], m["omdb_lookup_done"]) == ("A maverick detective on Jersey.", "PG", True)
    assert {"drama", "crime"} <= set(m["tags"]) and "action" not in m["tags"]
    assert [a["i"] for a in asked] == ["tt1"] and not any("t" in a or "s" in a for a in asked)


def test_in_doubt_it_stays_blank_and_omdb_is_not_asked_by_name(monkeypatch):
    m, asked = _run(monkeypatch, "Coast to Coast 1988.mp4", ("ok", {"Response": "True", "Title": "Coast to Coast", "Plot": "A film."}))
    assert "plot" not in m and m["omdb_lookup_done"] and asked == []


def test_no_answer_is_asked_again_later(monkeypatch):
    m, _ = _run(monkeypatch, "Bergerac-S6 E2.mp4", ("quota", {}))
    assert not m.get("omdb_lookup_done") and "plot" not in m

    def down(*a, **k): raise OSError("off")
    monkeypatch.setattr(tv, "_get", down)
    assert not _run(monkeypatch, "Bergerac-S6 E2.mp4", ("ok", {}))[0].get("omdb_lookup_done")


def test_without_a_key_television_is_still_looked_up(monkeypatch):
    m, asked = _run(monkeypatch, "Bergerac-S6 E2.mp4", ("ok", {}), key="")
    assert m["plot"].startswith("DS Jim") and asked == []


def test_the_info_card_goes_by_the_same_rules():
    got = synopsis._tvmaze({"series": "Bergerac", "title": "Bergerac", "season": None, "episode": None})
    assert "his own way" in got["text"]
    assert synopsis._tvmaze({"series": "The Real World", "title": "The Real World", "season": 1, "episode": 1}) is None
