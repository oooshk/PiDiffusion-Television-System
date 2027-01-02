"""YouTube refuses a connection that has asked for too much (2 January 2027: "Sign in to
confirm you're not a bot", after 274 videos in two days). The list waits and is tried again
hours later; nothing is marked as failed, and it is not asked twice. Nothing here goes near
YouTube: yt-dlp is the real one, with a site of our own in place of it."""
import json
import time

import pytest
import yt_dlp
from yt_dlp.extractor.common import InfoExtractor

import download_queue as dq
import youtube_download as yd

NO = "Sign in to confirm you\u2019re not a bot. Use --cookies-from-browser or --cookies for the authentication"
V = "https://www.youtube.com/watch?v=vid0000000"
LIST = "https://www.youtube.com/playlist?list=PLx"
OTHER = "https://archive.org/details/clip"


class Site:
    """What the pretend YouTube was asked for, and how many it answers before it refuses."""
    def __init__(self):
        self.asked, self.answers, self.refusal = [], 99, NO


@pytest.fixture
def site(monkeypatch):
    s = Site()

    class YoutubeIE(InfoExtractor):
        _VALID_URL = r"https://www\.youtube\.com/watch\?v=(?P<id>.{11})"
        IE_NAME = "youtube"
        _RETURN_TYPE = "video"                   # as the real one says

        def _real_extract(self, url):
            vid = self._match_id(url)
            s.asked.append(vid)
            if len(s.asked) > s.answers:
                raise yt_dlp.utils.ExtractorError(s.refusal, expected=True, video_id=vid, ie=self.IE_NAME)
            return {"id": vid, "title": "Clip " + vid[-1], "url": "http://127.0.0.1:9/x.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "aac"}

    class ListIE(InfoExtractor):
        _VALID_URL = r"https://www\.youtube\.com/playlist\?list=(?P<id>\w+)"
        IE_NAME = "youtube:tab"

        def _real_extract(self, url):
            return self.playlist_result([self.url_result(V + c, YoutubeIE, V[-10:] + c) for c in "abcde"], "PLx", "A list")

    class Real(yt_dlp.YoutubeDL):
        def __init__(self, opts):
            super().__init__({**opts, "retries": 0}, auto_init=False)
            self.add_info_extractor(YoutubeIE())
            self.add_info_extractor(ListIE())

        def dl(self, name, info, subtitle=False, test=False):
            with open(name, "wb") as f:
                f.write(b"x")
            for h in self.params["progress_hooks"]:
                h({"status": "finished", "filename": name, "info_dict": info})
            return True, True
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Real)
    monkeypatch.setattr(yd, "_REST_SECS", (0, 0))
    monkeypatch.setattr(yd, "_last_youtube", None)
    monkeypatch.setitem(yd._BASE_YDL_OPTS, "sleep_interval_requests", 0)
    return s


@pytest.fixture
def queue(tmp_path, monkeypatch):
    for name, value in (("_jobs", []), ("_store", None), ("_hold", None), ("_resume_at", 0.0), ("on_arrival", None), ("_ensure_worker_locked", lambda: None)):
        monkeypatch.setattr(dq, name, value)
    monkeypatch.setattr(dq.os, "nice", lambda n: 0)
    dq.resume(tmp_path / "q.json")
    monkeypatch.setattr(dq, "_resume_at", 0.0)
    return tmp_path / "q.json"


def work(monkeypatch):
    """The worker, until everything left is waiting for something."""
    class Idle(Exception):
        pass

    def idle(secs):
        if secs == dq._RECHECK_SECS:
            raise Idle
    monkeypatch.setattr(dq.time, "sleep", idle)
    try:
        dq._run_worker()
    except Idle:
        pass


def files(d):
    return sorted(p.name[:6] for p in d.glob("*.mp4"))


def statuses(job=0):
    return [i["status"] for i in dq.list_jobs()[job]["items"]]


def test_a_playlist_stops_at_the_first_refusal(site, tmp_path):
    site.answers = 2
    with pytest.raises(yd.Refused) as e:
        yd.download_url(LIST, dest_dir=str(tmp_path))
    assert len(site.asked) == 3, "not the other two, and the third only once"
    assert e.value.arrived == 2 and files(tmp_path) == ["Clip a", "Clip b"]


def test_the_real_youtube_part_lets_us_ask_before_each_video():
    with yt_dlp.YoutubeDL({"quiet": True}) as y:
        assert y.get_info_extractor("Youtube").is_single_video(V + "a")


def test_what_a_playlist_already_brought_is_not_looked_up_again(site, tmp_path):
    site.answers = 2
    with pytest.raises(yd.Refused):
        yd.download_url(LIST, dest_dir=str(tmp_path))
    site.asked, site.answers = [], 99
    got = yd.download_url(LIST, dest_dir=str(tmp_path))
    assert [v[-1] for v in site.asked] == ["c", "d", "e"]
    assert (got["downloaded"], got["errors"], len(files(tmp_path))) == (3, [], 5)


@pytest.mark.parametrize("said, refused", [
    (NO, True), ("Unable to download API page: HTTP Error 429: Too Many Requests", True),
    ("This content isn't available, try again later. The current session has been rate-limited by YouTube for up to an hour", True),
    ("Sign in to confirm your age. This video may be inappropriate for some users", False),
    ("Private video. Sign in if you've been granted access to this video", False),
    ("Video unavailable", False)])
def test_only_a_refusal_counts_as_one(site, tmp_path, said, refused):
    site.answers, site.refusal = 0, said
    if refused:
        with pytest.raises(yd.Refused):
            yd.download_urls([V + "a", V + "b"], dest_dir=str(tmp_path))
        assert len(site.asked) == 1
    else:
        assert len(yd.download_urls([V + "a", V + "b"], dest_dir=str(tmp_path))["errors"]) == 2


def test_the_list_waits_and_nothing_is_lost(site, queue, tmp_path, monkeypatch):
    found = []
    monkeypatch.setattr(dq, "on_arrival", found.append)
    site.answers = 1
    d = tmp_path / "d"
    dq.enqueue("urls", urls=[V + c for c in "abc"], titles=list("ABC"), dest=str(d))
    dq.enqueue("url", url=V + "d", dest=str(d))
    work(monkeypatch)
    assert len(site.asked) == 2, "the one it refused once, and nothing after it"
    assert statuses() == ["done", "waiting", "waiting"]
    assert [(j["status"], j["held"], j["error"]) for j in dq.list_jobs()] == [("queued", True, None)] * 2
    assert 2.9 * 3600 < dq.hold()["until"] - time.time() <= 3 * 3600
    assert found == [str(d)], "what did come is in the library meanwhile"
    work(monkeypatch)
    assert len(site.asked) == 2
    site.answers = 99
    dq._hold["until"] = time.time() - 1
    work(monkeypatch)
    assert statuses(-1) == ["done"] * 3 and {j["status"] for j in dq.list_jobs()} == {"done"}
    assert len(files(d)) == 4 and dq.hold() is None and dq._hold is None
    assert dq.list_jobs()[-1]["summary"]["downloaded"] == 3


def test_it_waits_longer_each_time_and_starts_afresh_after_one_has_come(site, queue, tmp_path, monkeypatch):
    dq.enqueue("urls", urls=[V + c for c in "ab"], dest=str(tmp_path / "d"))
    site.answers, waits = 0, []
    for _ in range(5):
        work(monkeypatch)
        waits.append(round((dq.hold()["until"] - time.time()) / 3600))
        assert dq.go_now() and dq.hold() is None
    assert waits == [3, 6, 12, 24, 24] and len(site.asked) == 5
    site.answers = 6
    work(monkeypatch)
    assert statuses() == ["done", "waiting"]
    assert round((dq.hold()["until"] - time.time()) / 3600) == 3
    assert dq.go_now() and not dq.go_now()


def test_the_wait_is_still_there_after_a_restart(site, queue, tmp_path, monkeypatch):
    site.answers = 0
    dq.enqueue("urls", urls=[V + c for c in "ab"], dest=str(tmp_path / "d"))
    work(monkeypatch)
    until = dq.hold()["until"]
    dq._jobs, dq._store, dq._hold = [], None, None
    dq.resume(queue)
    monkeypatch.setattr(dq, "_resume_at", 0.0)
    assert dq.hold()["until"] == until and statuses() == ["waiting", "waiting"]
    work(monkeypatch)
    assert len(site.asked) == 1
    saved = json.loads(queue.read_text())
    for bad, most in (("x", None), ({"since": 1}, None), ({"since": 1, "until": 9e12, "times": 2}, 24)):
        queue.write_text(json.dumps({**saved, "hold": bad}))
        dq._jobs, dq._hold = [], None
        assert dq.resume(queue) == 1
        assert (dq.hold() is None) if most is None else dq.hold()["until"] <= time.time() + most * 3600 + 5


def test_other_sites_carry_on(site, queue, tmp_path, monkeypatch):
    site.answers = 0
    dq.enqueue("url", url=V + "a", dest=str(tmp_path / "d"))
    dq.enqueue("url", url=OTHER, dest=str(tmp_path / "d"))
    real, others = yd.download_url, []

    def one(url, **k):
        if url != OTHER:
            return real(url, **k)
        others.append(url)
        return {"downloaded": 1, "requested": 1, "errors": []}
    monkeypatch.setattr(yd, "download_url", one)
    work(monkeypatch)
    assert others == [OTHER]
    assert {j["url"]: (j["status"], j["held"]) for j in dq.list_jobs()} == {V + "a": ("queued", True), OTHER: ("done", False)}
    assert dq.hold(), "and its success says nothing about YouTube"


def test_one_can_be_taken_out_while_it_waits(site, queue, tmp_path, monkeypatch):
    site.answers = 0
    job = dq.enqueue("urls", urls=[V + c for c in "ab"], dest=str(tmp_path / "d"))
    work(monkeypatch)
    dq.skip_item(job["id"], 0)
    assert statuses() == ["skipped", "waiting"]
    dq.cancel(job["id"])
    assert dq.list_jobs()[0]["status"] == "cancelled"


def test_there_is_a_rest_between_two_from_youtube(site, tmp_path, monkeypatch):
    now, slept, told = [1000.0], [], []

    def sleep(s):
        slept.append(s)
        now[0] += s
    monkeypatch.setattr(yd.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(yd.time, "sleep", sleep)
    monkeypatch.setattr(yd, "_REST_SECS", (40, 40))
    yd.download_urls([V + c for c in "abc"], dest_dir=str(tmp_path / "1"), progress=lambda p: told.append(p["status"]))
    assert sum(slept) == pytest.approx(80) and max(slept) <= 1, "none before the first, and it can be stopped at any second"
    assert told.count("resting") == 2
    slept.clear()
    yd.download_url(V + "d", dest_dir=str(tmp_path / "2"))
    assert sum(slept) == pytest.approx(40), "from one job to the next as well"
    slept.clear()
    yd.download_url(LIST, dest_dir=str(tmp_path / "3"))
    assert sum(slept) >= 40 * 5 - 1, "and between those of a playlist"
    slept.clear()
    yd._rest(OTHER, lambda: False)
    assert not slept


def test_a_rest_ends_when_it_is_cancelled_or_skipped(site, tmp_path, monkeypatch):
    monkeypatch.setattr(yd, "_REST_SECS", (40, 40))
    slept = []
    monkeypatch.setattr(yd.time, "sleep", slept.append)
    seen = []
    with pytest.raises(yt_dlp.utils.DownloadCancelled):
        yd.download_urls([V + "a", V + "b"], dest_dir=str(tmp_path / "1"), should_cancel=lambda: len(slept) > 2)
    assert len(site.asked) == 1 and len(slept) == 3
    slept.clear()
    monkeypatch.setattr(yd, "_last_youtube", None)
    yd.download_urls([V + "a", V + "b"], dest_dir=str(tmp_path / "2"), should_skip=lambda i: i == 1 and len(slept) > 2,
                     on_item=lambda i, s, **k: seen.append((i, s)))
    assert seen[-1] == (1, "skipped") and len(site.asked) == 2


def test_the_page_is_told(queue, monkeypatch):
    import app
    c = app.app.test_client()
    monkeypatch.setattr(dq, "_hold", {"since": 1.0, "until": time.time() + 100, "times": 1})
    got = c.get("/api/downloads/queue")
    if got.status_code == 401:
        pytest.skip("signed in only")
    assert got.get_json()["hold"]["times"] == 1
    assert c.post("/api/downloads/queue/go").status_code == 200
    assert c.get("/api/downloads/queue").get_json()["hold"] is None
    assert c.post("/api/downloads/queue/go").status_code == 409
