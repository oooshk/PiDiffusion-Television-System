"""The background enrichment queue and its film matching (December 2026)."""
import pytest

import enrichment as e


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    e._set_aside.clear(); e._series_memo.clear()
    monkeypatch.setattr(e, "_STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(e, "_CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(e, "_ACTION_LOG_PATH", tmp_path / "actions.jsonl")
    monkeypatch.setattr(e, "_station_busy", lambda: True)


class Store:
    def __init__(self, metas): self.m = metas
    def load(self, s, r, p): return dict(self.m.get(p) or {})
    def get_or_create(self, s, r, item, t): return self.load(s, r, item["path"])
    def update(self, s, r, p, u): self.m[p] = {**self.m.get(p, {}), **u}
    def ensure_thumbnail(self, s, r, p):
        if "bad" in p: return None
        self.m.setdefault(p, {})["thumbnail"] = "x"; return "x"


class Scanner:
    def __init__(self, store, sources): self.store, self.sources, self.items = store, {k: v[0] for k, v in sources.items()}, {k: v[1] for k, v in sources.items()}
    def get_items_with_metadata(self, name):
        return [{"path": p, "filename": p, "metadata": self.store.load(name, "", p)} for p in self.items[name]]


def test_ten_hopeless_items_no_longer_hold_up_the_rest(monkeypatch):
    import local_classifier
    monkeypatch.setattr(local_classifier, "classify_item", lambda *a: [])
    e.save_config({"enabled": True, "online_lookup_enabled": False, "fill_subtitles": False})
    dead = [f"dead{i}.mp4" for i in range(10)]
    good = [f"good{i}.mp4" for i in range(5)]
    store = Store({p: {"thumbnail": "x", "omdb_lookup_done": True, "omdb_fields": 4} for p in dead})
    sc = Scanner(store, {"idents": ({"path": "/i", "type": "ident"}, dead),
                         "adverts": ({"path": "/a", "type": "advert"}, good)})
    e.run_one_tick(sc, store)
    assert e.load_status()["processed_this_pass"] == 0      # says what it achieved
    e.run_one_tick(sc, store)
    assert all(store.m[p].get("thumbnail") for p in good)


def test_adverts_are_never_looked_up_as_films():
    cfg = {}
    for kind in ("advert", "ident", "bumper"):
        n = e._needs({"thumbnail": "x", "tags": ["a"]}, kind, cfg, leaders=False)
        assert not (n["rating"] or n["plot"] or n["genres"])
    assert e._needs({}, "program", cfg, leaders=False)["rating"]


@pytest.mark.parametrize("filename,kind,want", [
    ("007 James Bond Goldfinger 1964 1080p BluRay x264 AC3 - Ozlem.mkv", "film", ("Goldfinger", 1964, "movie")),
    ("Paddington.2014.UNSUBBED.HDRip.XVID.AC3.HQ.Hive-CM8.avi", "film", ("Paddington", 2014, "movie")),
    ("Batteries.Not.Included.1987.HDRip.H264-BONE.mkv", "film", ("Batteries Not Included", 1987, "movie")),
    ("Blade.Runner.2049.2017.1080p.mkv", "film", ("Blade Runner 2049", 2017, "movie")),
    ("1941.1979.720p.mkv", "film", ("1941", 1979, "movie")),
    ("Annie 1982 1080p BluRay DDP 5 1 x265-edge2020.mkv", "film", ("Annie", 1982, "movie")),
    ("02 Wishmaster 2 Evil Never Dies - Horror 1999 Eng Subs 720p.mp4", "film", ("Wishmaster 2 Evil Never Dies", 1999, "movie")),
    ("James Bond Die Another Day.mp4", "film", ("Die Another Day", None, "movie")),
    ("French Fields 2x06 Double or Quit [4VsrCpbL6z4].mp4", "film", ("French Fields", None, "series")),
    ("Countdown - 1982-11-03 [Wn_QcT6fPoU].mp4", "program", ("Countdown", 1982, "series")),
])
def test_what_is_asked(filename, kind, want):
    assert e._omdb_question({}, {"filename": filename}, kind) == want


def _omdb(monkeypatch, exact=None, rows=(), full=None):
    asked = []
    def get(key, **p):
        asked.append(p)
        if p.get("t"): return "ok", exact or {"Response": "False"}
        if p.get("s"): return "ok", {"Response": "True", "Search": list(rows)}
        return "ok", full
    monkeypatch.setattr(e, "_omdb_get", get)
    return asked


def _film(title, year, runtime, rated="PG-13"):
    return {"Response": "True", "Title": title, "Year": str(year), "Type": "movie",
            "Rated": rated, "Runtime": runtime, "imdbID": f"tt-{title}-{runtime}"}


def test_a_series_is_not_a_film_of_the_same_name(monkeypatch):
    _omdb(monkeypatch, _film("Countdown", 2019, "90 min"))
    assert e._omdb_lookup("Countdown", "k", kind="series") == ("ok", None)


@pytest.mark.parametrize("title,year,minutes,entry,ours", [
    ("Birdman", 2014, 119, ("Birdman", 2014, "13 min"), False),
    ("Begin Again", 2013, 104, ("Begin Again", 2013, "68 min"), False),
    ("Predestination", 2014, 94, ("Predestination", 2014, "N/A"), False),
    ("Philadelphia", 1993, 120, ("Philadelphia Experiment II", 1993, "97 min"), False),
    ("Restless", 2024, 89, ("In Restless Dreams: The Music of Paul Simon", 2024, "219 min"), False),
    ("Good People", 2014, 90, ("Such Good People", 2014, "97 min"), False),
    ("Lara", None, 60, ("Lara", 2019, "98 min"), False),
    ("Lara", None, 97, ("Lara", 2019, "98 min"), True),
    ("Jaws", 1975, None, ("Jaws", 1975, "124 min"), False),
    ("The Hobbit", 2012, 170, ("The Hobbit: An Unexpected Journey", 2012, "169 min"), True),
    ("The Lord of the Rings The Two Towers", 2002, 235, ("The Lord of the Rings: The Two Towers", 2002, "179 min"), True),
    ("Fast And Furious 6", 2013, 130, ("Fast & Furious 6", 2013, "130 min"), True),
    ("Bridget Jones Diary", 2001, 97, ("Bridget Jones's Diary", 2001, "97 min"), True),
])
def test_which_film_it_is(title, year, minutes, entry, ours):
    assert e._omdb_is_ours(_film(*entry), title, year, "movie", minutes) is ours


def test_the_search_picks_the_namesake_with_the_right_length(monkeypatch):
    short, film = _film("Birdman", 2014, "13 min", "N/A"), _film("Birdman", 2014, "119 min", "R")
    asked = []
    def get(key, **p):
        asked.append(p)
        if p.get("t"): return "ok", short
        if p.get("s"): return "ok", {"Search": [short, film]}
        return "ok", {short["imdbID"]: short, film["imdbID"]: film}[p["i"]]
    monkeypatch.setattr(e, "_omdb_get", get)
    assert e._omdb_lookup("Birdman", "k", year=2014, kind="movie", minutes=119)[1]["rating"] == "15"
    assert len([a for a in asked if a.get("i")]) == 1          # the short is not fetched again


@pytest.mark.parametrize("title,wanted,entry", [
    ("Goldfinger", "Goldfinger", ("Goldfinger", 1964, "110 min", "PG")),
    ("Porkys", "Porky's", ("Porky's", 1982, "94 min", "R")),
    ("ConAir", "Con Air", ("Con Air", 1997, "115 min", "R")),
    ("Fast And Furious 6", "Fast & Furious 6", ("Fast & Furious 6", 2013, "130 min", "PG-13")),
    ("Its a Wonderful Life", "It's a Wonderful Life", ("It's a Wonderful Life", 1946, "130 min", "PG")),
])
def test_found_without_the_year_or_with_its_punctuation_back(monkeypatch, title, wanted, entry):
    film = _film(*entry)
    monkeypatch.setattr(e, "_omdb_get", lambda k, **p: (
        "ok", film if p.get("t") == wanted and not p.get("y") else {"Response": "False"}))
    minutes = int(entry[2].split()[0])
    assert e._omdb_lookup(title, "k", year=entry[1], kind="movie", minutes=minutes)[1]["rating"]
    assert e._omdb_lookup(title, "k", year=entry[1] + 20, kind="movie", minutes=minutes) == ("ok", None)


def test_a_missing_apostrophe_is_found(monkeypatch):
    film = _film("She's All That", 1999, "95 min")
    _omdb(monkeypatch, rows=[film], full=film)
    assert e._omdb_lookup("Shes All That", "k", year=1999, kind="movie", minutes=95)[1]["rating"] == "12"


def _series(title, years, plot):
    return {"Response": "True", "Title": title, "Year": years, "Type": "series", "Plot": plot, "imdbID": years}


def test_the_series_running_when_the_episode_went_out(monkeypatch):
    us, uk = _series("Blind Date", "1999–2006", "American"), _series("Blind Date", "1985–2003", "British")
    asked = []
    def get(key, **p):
        asked.append(p)
        if p.get("t"): return "ok", us
        if p.get("s"): return "ok", {"Search": [us, uk]}
        return "ok", uk if p["i"] == "1985–2003" else us
    monkeypatch.setattr(e, "_omdb_get", get)
    assert e._omdb_lookup("Blind Date", "k", year=1989, kind="series")[1]["plot"] == "British"
    assert e._omdb_lookup("Blind Date", "k", kind="series") == ("ok", None)    # which one? leave it
    before = len(asked)
    e._omdb_lookup("Blind Date", "k", kind="series")
    assert len(asked) == before                                                # and not asked again


def test_no_certificate_is_never_turned_into_one():
    for rated in ("N/A", "Not Rated", "Unrated", ""):
        assert "rating" not in e._omdb_facts({"Rated": rated})


@pytest.mark.parametrize("path,kind,meta,want", [
    ("/P/ITV/Family Fortunes/Family Fortunes-The Evans vs The Brooks.mp4", "program", {}, ("Family Fortunes", None, "series")),
    ("/P/ITV/A Touch of Frost - S2/A Touch of Frost - S2E1.mp4", "program", {}, ("A Touch of Frost", None, "series")),
    ("/M/[WWW.X.NET] Deliver Us From Evil 2014 NEW SOURCE HDCAM.mp4", "film", {"title": "Programme"}, ("Deliver Us From Evil", 2014, "movie")),
    ("/M/Lara Croft Tomb Raider The Cradle of Life (2003) BDrip/Lara.avi", "film", {"title": "Lara"}, ("Lara Croft Tomb Raider The Cradle of Life", 2003, "movie")),
])
def test_names_taken_from_the_folder(path, kind, meta, want):
    assert e._omdb_question(meta, {"path": path, "filename": path.split("/")[-1]}, kind) == want


def test_a_refusal_is_not_an_answer(monkeypatch):
    monkeypatch.setattr(e, "_omdb_get", lambda k, **p: ("quota", {}))
    assert e._omdb_lookup("Jaws", "k", year=1975, kind="movie") == ("quota", None)
