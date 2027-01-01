"""The wish list: the list itself, the channel's own folder, and what is owned."""
import json

import pytest

import channels
import media_scanner as ms
import schedule_generator as sg
import wish_list as wl


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Two channels sharing one programme source, split by folder."""
    root = tmp_path / "nas" / "Programmes"
    for f in ("Channel 4/UFO/UFO S01E01.mp4", "Channel 4/Bread/Bread S01E01.mp4", "ITV/The War Game.mp4"):
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_bytes(b"0" * 10)
    cfg = tmp_path / "config"
    (cfg / "channels" / "coast").mkdir(parents=True)
    (cfg / "media_sources.json").write_text(json.dumps({"sources": [
        {"name": "Programming", "path": str(root), "type": "program", "recursive": True, "enabled": True},
        {"name": "adverts", "path": str(tmp_path), "type": "advert", "recursive": False, "enabled": True}]}))
    (cfg / "channels.json").write_text(json.dumps({"current": 3, "channels": [
        {"number": 3, "id": "main", "name": "ETV", "sources": ["Programming"], "folders": {"Programming": ["ITV"]}},
        {"number": 5, "id": "coast", "name": "Channel Coast", "sources": ["Programming"], "folders": {"Programming": ["Channel 4"]}}]}))
    monkeypatch.setattr(channels, "CONFIG_DIR", cfg)
    monkeypatch.setattr(channels, "_CHANNELS_PATH", cfg / "channels.json")
    monkeypatch.setattr(channels, "_CHANNEL_CONFIG_DIR", cfg / "channels")
    monkeypatch.setattr(channels, "_MEDIA_SOURCES_PATH", cfg / "media_sources.json")
    monkeypatch.setitem(channels._SPLIT_CACHE, "at", 0.0)
    monkeypatch.chdir(tmp_path)
    s = ms.MediaScanner(str(cfg / "media_sources.json"))
    yield root, s
    channels._SPLIT_CACHE.update(at=0.0)


def test_titles_are_added_changed_and_taken_off(box):
    assert [t["id"] for t in wl.put({"name": "Blake's 7", "type": "Sci-fi"}, 5)["titles"]] == ["blake-s-7"]
    assert "error" in wl.put({"name": "blakes 7"}, 5) and "error" in wl.put({"name": " / "}, 5)
    t = wl.put({"id": "blake-s-7", "name": "Blake's Seven", "type": "../x", "kind": "odd"}, 5)["titles"][0]
    assert (t["id"], t["name"], t["type"], t["kind"], t["search"]) == ("blake-s-7", "Blake's Seven", "x", "both", "Blake's Seven")
    assert wl.load(3)["titles"] == []           # the other channel's is its own
    assert wl.drop("blake-s-7", 5)["titles"] == [] and "error" in wl.drop("blake-s-7", 5)


def test_a_list_that_cannot_be_read_is_not_written_over(box):
    p = channels.config_write_path(wl.FILENAME, 5)
    p.write_text("{broken")
    assert wl.load(5)["titles"] == []
    with pytest.raises(ValueError):
        wl.put({"name": "UFO"}, 5)
    assert p.read_text() == "{broken"


@pytest.mark.parametrize("sent,kept", [
    ({"min_mins": "40", "max_mins": 60, "count": "5"}, (40, 60, 5)),
    ({"min_mins": "2.5", "max_mins": "", "count": None}, (2.5, None, None)),
    ({"min_mins": 60, "max_mins": 40, "count": 0.5}, (40, 60, 1)),
    ({"min_mins": -1, "max_mins": "lots", "count": -3}, (None, None, None)),
    ({"min_mins": float("nan"), "max_mins": float("inf"), "count": 1e9}, (None, None, None)), ({}, (None, None, None))])
def test_a_titles_limits(box, sent, kept):
    wl.put({"name": "Time Team", **sent}, 5)
    t = wl.load(5)["titles"][0]
    assert (t["min_mins"], t["max_mins"], t["count"]) == kept


def test_what_has_been_asked_for_is_not_offered_again(monkeypatch):
    import download_queue as dq
    monkeypatch.setattr(dq, "_jobs", [])
    monkeypatch.setattr(dq, "_ensure_worker_locked", lambda: None)
    url = "https://www.youtube.com/watch?v="
    dq.enqueue("urls", urls=[url + c * 11 for c in "abcd"], titles=["A", "B", "C", "D"], dest="/lib/UFO")
    for it, status in zip(dq._jobs[0]["items"], ("waiting", "done", "error", "skipped")):
        it["status"] = status
    assert dq.asked_for() == {c * 11: {"kind": "queued", "path": "/lib/UFO", "name": c.upper()} for c in "ab"}
    dq._jobs[0]["status"] = "cancelled"
    assert list(dq.asked_for()) == ["b" * 11]       # only what arrived


def test_the_ready_made_list(box):
    if not wl.starters():
        pytest.skip("this copy comes without any")
    ready = wl.starters()[0]
    wl.put({"name": "Space 1999", "type": "Mine"}, 5)
    w = wl.add_starter(ready["id"], 5)
    assert len(w["titles"]) == ready["count"]       # Space: 1999 was there already
    assert len(wl.add_starter(ready["id"], 5)["titles"]) == ready["count"]
    assert "error" in wl.add_starter("../../channels", 5)


def test_the_folder(box):
    root, s = box
    assert wl.offer(s.sources, 5) == {"folder": "Channel Coast", "sources": [{"name": "Programming", "path": str(root)}]}
    wl.put({"name": "Space: 1999", "type": "Sci-fi"}, 5)
    w = wl.set_up("Programming", "Channel Coast", s.sources, 5)
    assert (root / "Channel Coast" / "Sci-fi").is_dir()
    assert str(wl.folder_for(w["titles"][0], w, s.sources)) == str(root / "Channel Coast/Sci-fi/Space 1999")
    assert channels.folders_for(5) == {"Programming": ["Channel 4", "Channel Coast"]}
    assert channels.folders_for(3) == {"Programming": ["ITV"]} and wl.also_on(w, s.sources, 5) == []
    assert wl.base_of(5) == str(root / "Channel Coast") and wl.base_of(3) == ""


def test_a_channel_using_the_whole_source_is_not_narrowed(box):
    root, s = box
    reg = channels.load()
    for c in reg["channels"]:
        c["folders"] = {}
    channels.save(reg)
    w = wl.set_up("Programming", "Channel Coast", s.sources, 5)
    assert channels.folders_for(5) == {} and wl.also_on(w, s.sources, 5) == ["ETV"]


def test_no_folder_on_a_share_that_is_not_there(box):
    root, s = box
    s.sources["Programming"]["path"] = str(root.parent / "gone")
    assert "error" in wl.set_up("Programming", "Channel Coast", s.sources, 5)
    assert not (root.parent / "gone").exists()
    assert "error" in wl.set_up("adverts", "Channel Coast", s.sources, 5)
    assert channels.folders_for(5) == {"Programming": ["Channel 4"]}


def test_each_programme_in_the_folder_is_a_show_of_its_own(box, monkeypatch):
    root, s = box
    monkeypatch.setattr(sg, "_source_root_for", lambda p: str(root))
    key = sg.TVScheduleGenerator._show_key
    a, b = f"{root}/Channel Coast/Sci-fi/UFO/a.mp4", f"{root}/Channel Coast/Sci-fi/Star Cops/a.mp4"
    assert key(a) == key(b)                         # why this matters: one show, by its first folder
    wl.put({"name": "UFO", "type": "Sci-fi"}, 5)
    wl.set_up("Programming", "Channel Coast", s.sources, 5)
    assert (key(a), key(b)) == ("ufo", "star cops")


def test_a_folder_for_a_kind_is_not_a_show(monkeypatch):
    monkeypatch.setattr(sg, "_source_root_for", lambda p: "/lib")
    key = lambda p: sg.TVScheduleGenerator._show_key("/lib/" + p)
    assert key("Comedy/Hi-de-Hi!/S01E01.mp4") == "hi-de-hi!"
    assert key("Horror/Dracula (1958).mp4") != key("Horror/The Mummy (1959).mp4")
    for soap in ("Soap/Season 1/a.mp4", "Soap/S01E01.mp4", "Soap/Soap S01E02.mp4"):
        assert key(soap) == "soap"                  # that is its name


def test_what_is_filed_there_gets_its_tag(box):
    root, s = box
    wl.put({"name": "UFO", "type": "Sci-fi"}, 5)
    wl.set_up("Programming", "Channel Coast", s.sources, 5)
    folder = f"{root}/Channel Coast/Sci-fi/UFO"
    s.set_folder_tags("Programming", folder, ["cult"])
    wl.label_folder(folder, s, 5)
    wl.label_folder(folder, s, 5)
    wl.label_folder(f"{root}/ITV", s, 5)            # not a title's folder
    assert s.sources["Programming"]["folder_tags"] == [{"path": folder, "tags": ["cult", "sci-fi"]}]


def test_what_is_owned(box):
    root, s = box
    for n in ("UFO", "The Wargame", "Blake's 7"):
        wl.put({"name": n}, 5)
    assert wl.owned(wl.load(5), s, 5) == {"ufo": {"files": 1, "here": 1}, "the-wargame": {"files": 1, "here": 0},
                                         "blake-s-7": {"files": 0, "here": 0}}


@pytest.mark.parametrize("name,path,is_it", [
    ("Contact", "/Contact (1997)/Contact.1997.1080p.mkv", True), ("UFO", "/UFO Hunters S01E01.mp4", False),
    ("Space: 1999", "/Space： 1999 S01E02 [abcdefghijk].mp4", True), ("The Queen", "/Queen - Live Aid.mp4", False),
    ("One Step Beyond", "/One Step Beyond - The Dead Part.mp4", True),
    ("Buck Rogers", "/Buck Rogers in the 25th Century/x.avi", True)])
def test_names(box, name, path, is_it):
    class Scanner:
        sources = {"p": {"path": "/lib", "type": "program"}}
        scan_source = staticmethod(lambda n: [{"path": "/lib" + path}])
    w = wl.tidy({"titles": [{"name": name}]})
    assert (list(wl.owned(w, Scanner, 5).values())[0]["files"] == 1) is is_it


def test_the_pages_calls(box, monkeypatch):
    import app as station
    import youtube_archive
    root, s = box
    monkeypatch.setattr(station, "media_scanner", s)
    monkeypatch.setattr("auth.enabled", lambda *a: False, raising=False)
    c, h = station.app.test_client(), {"X-Channel": "5"}
    assert c.get("/api/wish-list", headers=h).get_json()["titles"] == []
    r = c.post("/api/wish-list/title", json={"name": "UFO", "type": "Sci-fi"}, headers=h).get_json()
    assert (r["titles"][0]["files"], r["titles"][0]["dest"], r["ready"]) == (1, "", False)
    r = c.post("/api/wish-list/folder", json={"source": "Programming", "folder": "Channel Coast"}, headers=h).get_json()
    assert r["ready"] and r["free"] > 0 and r["titles"][0]["dest"] == str(root / "Channel Coast/Sci-fi/UFO")
    assert c.post("/api/wish-list/title", json={}, headers=h).status_code == 400
    assert c.post("/api/wish-list/nothing", json={}, headers=h).status_code == 404

    queued = []
    monkeypatch.setattr("download_queue.enqueue", lambda kind, **k: queued.append(k) or {"id": 1})
    c.post("/api/downloads/fetch-many", json={"urls": ["https://youtu.be/x"], "dest": r["titles"][0]["dest"]}, headers=h)
    assert queued and s.sources["Programming"]["folder_tags"][0]["tags"] == ["sci-fi"]

    listed = {"title": "All", "total": 700, "entries": [{"id": "abcdefghijk", "title": "UFO 1", "duration": 3000}]}
    monkeypatch.setattr(youtube_archive, "list_playlist", lambda url: listed)
    monkeypatch.setattr("library_index.get", lambda *a, **k: type("I", (), {"match": lambda *a: None})())
    r = c.get("/api/downloads/playlist?url=https://www.youtube.com/playlist?list=PL1").get_json()
    assert r["total"] == 700 and r["videos"][0]["url"].endswith("v=abcdefghijk") and r["videos"][0]["duration_str"] == "50:00"
    for bad in ("http://192.168.1.1/", "https://notyoutube.com/x", "file:///etc/passwd", ""):
        assert c.get("/api/downloads/playlist", query_string={"url": bad}).status_code == 400
