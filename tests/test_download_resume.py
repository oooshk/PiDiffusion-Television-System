"""The download queue is still there after a restart."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import download_queue as dq

U = "https://www.youtube.com/watch?v=vid0000000"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(dq, "_jobs", [])
    monkeypatch.setattr(dq, "_store", None)
    monkeypatch.setattr(dq, "_ids", dq._ids)
    monkeypatch.setattr(dq, "_resume_at", 0.0)
    monkeypatch.setattr(dq, "_ensure_worker_locked", lambda: None)
    monkeypatch.setattr(dq.os, "nice", lambda n: 0)
    return tmp_path / "download_queue.json"


def restart(store):
    """As a new process would see it: nothing but the file."""
    dq._jobs = []
    dq._store = None
    dq.resume(store)
    dq._resume_at = 0.0
    return sorted(dq.list_jobs(), key=lambda j: j["id"])


def three(dest="/s"):
    return dq.enqueue("urls", urls=[U + c for c in "abc"], titles=["A", "B", "C"], dest=dest)


def test_nothing_is_saved_until_the_station_asks(store, monkeypatch):
    monkeypatch.chdir(store.parent)
    three()
    assert list(store.parent.iterdir()) == []


def test_what_was_waiting_comes_back_in_order(store):
    dq.resume(store)
    first, second = three("/a"), dq.enqueue("url", url=U + "z", dest="/b")
    back = restart(store)
    assert [(j["id"], j["dest"], j["status"]) for j in back] == [
        (first["id"], "/a", "queued"), (second["id"], "/b", "queued")]
    assert [i["title"] for i in back[0]["items"]] == ["A", "B", "C"]
    assert "cancel" not in back[0] and "resumed" not in back[0]
    assert three()["id"] == second["id"] + 1


def test_only_the_rest_of_a_half_done_job_is_fetched(store, monkeypatch):
    dq.resume(store)
    job = three()
    raw = dq._jobs[0]
    raw["status"] = "running"
    raw["items"][0].update(status="done", files=["a.mp4"])
    raw["items"][1]["status"] = "downloading"
    dq._save()
    assert [i["status"] for i in restart(store)[0]["items"]] == ["done", "waiting", "waiting"]
    asked = []

    def fake(urls, on_item=None, should_skip=None, **k):
        asked.extend(urls)
        assert not should_skip(0)
        on_item(0, "done", files=["b.mp4"])
        on_item(1, "failed", error="gone")
        return {"downloaded": 1, "requested": 2, "errors": ["gone"], "dest": "/s", "staged": False}
    monkeypatch.setattr("youtube_download.download_urls", fake)
    dq._run_worker()
    assert asked == [U + "b", U + "c"]
    j = restart(store)[0]
    assert (j["id"], j["status"]) == (job["id"], "done")
    assert [i["status"] for i in j["items"]] == ["done", "done", "failed"]
    assert (j["summary"]["downloaded"], j["summary"]["requested"]) == (2, 3)


def test_cancelled_and_skipped_stay_that_way(store):
    dq.resume(store)
    a, b = three(), three()
    dq.cancel(a["id"])
    dq.skip_item(b["id"], 1)
    c = three()
    dq._jobs[2]["status"] = "running"
    dq.cancel(c["id"])                     # stopped before the worker noticed
    back = restart(store)
    assert [j["status"] for j in back] == ["cancelled", "queued", "cancelled"]
    assert [i["status"] for i in back[1]["items"]] == ["waiting", "skipped", "waiting"]
    dq.clear_finished()
    assert [j["id"] for j in restart(store)] == [b["id"]]


def test_stopped_between_the_last_video_and_the_end(store):
    dq.resume(store)
    three()
    dq._jobs[0]["status"] = "running"
    for it in dq._jobs[0]["items"]:
        it["status"] = "done"
    dq._save()
    j = restart(store)[0]
    assert (j["status"], j["summary"]["downloaded"]) == ("done", 3)


def test_a_damaged_file_is_kept_and_a_bad_job_left_out(store):
    store.write_text('{"jobs": [{"id"')
    dq.resume(store)
    assert [p.read_text() for p in store.parent.glob("*.unreadable-*")] == ['{"jobs": [{"id"']
    three()
    d = json.loads(store.read_text())
    d["jobs"].insert(0, {"id": 1})
    store.write_text(json.dumps(d))
    assert len(restart(store)) == 1


def test_a_disk_that_will_not_save_does_not_stop_the_download(store):
    dq.resume(store)
    dq._store = store.parent / "nowhere" / "q.json"
    assert three()["status"] == "queued"


def test_the_list_as_the_page_gets_it_can_be_picked_up(store):
    """How the first install carries over a list the old version never saved."""
    three()
    dq.enqueue("url", url=U + "z")
    store.write_text(json.dumps({"jobs": dq.list_jobs()}))
    assert [j["status"] for j in restart(store)] == ["queued", "queued"]


def test_resumed_ones_wait_for_the_picture_and_the_share(store, monkeypatch):
    new, old = {"dest": "/mnt/x/y"}, {"dest": "/mnt/x/y", "resumed": True}
    monkeypatch.setattr(dq, "_folder_is_there", lambda d: True)
    dq._resume_at = time.monotonic() + 60
    assert dq._may_start(new) and not dq._may_start(old)
    dq._resume_at = 0.0
    assert dq._may_start(old)
    monkeypatch.setattr(dq, "_folder_is_there", lambda d: False)
    assert dq._may_start(new) and not dq._may_start(old)


def test_a_share_that_is_not_connected(tmp_path, monkeypatch):
    real = os.scandir
    monkeypatch.setattr(dq.os, "scandir", lambda p: real(tmp_path / Path(p).relative_to("/mnt")))
    assert not dq._folder_is_there("/mnt/nas/Programmes/New")      # no such place
    (tmp_path / "nas").mkdir()
    assert not dq._folder_is_there("/mnt/nas/Programmes/New")      # empty mount point
    (tmp_path / "nas" / "Programmes").mkdir()
    assert dq._folder_is_there("/mnt/nas/Programmes/New")
    assert dq._folder_is_there("") and dq._folder_is_there("/home/pi/x")


def test_killed_without_warning(tmp_path):
    """Two real processes, the first killed in the middle of the second video."""
    code = '''
import sys, time
from pathlib import Path
import download_queue as dq, youtube_download as yd
second = sys.argv[2] == "2"
def fake(urls, on_item=None, **k):
    for i, u in enumerate(urls):
        on_item(i, "downloading")
        if u.endswith("b") and not second:
            print("IN B", flush=True); time.sleep(60)
        print("GOT", u[-1], flush=True)
        on_item(i, "done")
    return {"downloaded": len(urls), "requested": len(urls), "errors": [], "dest": "", "staged": True}
yd.download_urls = fake
dq.RESUME_AFTER_SECS = 0.2; dq._RECHECK_SECS = 0.1
dq.resume(Path(sys.argv[1]))
if not second:
    dq.enqueue("urls", urls=["u/a", "u/b", "u/c"]); dq.enqueue("urls", urls=["u/d"])
end = time.time() + 20
while time.time() < end and any(j["status"] in dq._ACTIVE for j in dq.list_jobs()): time.sleep(0.05)
'''
    args = [sys.executable, "-c", code, str(tmp_path / "q.json")]
    root = str(Path(dq.__file__).parent)
    p = subprocess.Popen(args + ["1"], cwd=root, stdout=subprocess.PIPE, text=True)
    for line in p.stdout:
        if "IN B" in line:
            break
    p.send_signal(signal.SIGKILL)
    p.wait()
    out = subprocess.run(args + ["2"], cwd=root, capture_output=True, text=True, timeout=30).stdout
    assert out.split("\n")[:-1] == ["GOT b", "GOT c", "GOT d"]
    assert {j["status"] for j in json.loads((tmp_path / "q.json").read_text())["jobs"]} == {"done"}


def test_what_failed_can_be_tried_again(store):
    dq.resume(store)
    job = three("/a")
    dq._jobs[0]["status"] = "done"
    for it, st in zip(dq._jobs[0]["items"], ("failed", "done", "failed")):
        it["status"] = st
    with pytest.raises(ValueError):
        dq.retry(job["id"], 1)
    with pytest.raises(KeyError):
        dq.retry(job["id"], 9)
    one = dq.retry(job["id"], 0)
    assert (one["dest"], [i["title"] for i in one["items"]], one["status"]) == ("/a", ["A"], "queued")
    assert [i["url"] for i in dq.retry(job["id"])["items"]] == [U + "c"]     # A is on its way already
    with pytest.raises(ValueError):
        dq.retry(job["id"])
    back = restart(store)
    assert [i["status"] for i in back[0]["items"]] == ["retried", "done", "retried"]
    assert len(back) == 3


def test_one_tried_again_from_a_job_still_going_is_not_fetched_twice(store, monkeypatch):
    dq.resume(store)
    job = three()
    dq._jobs[0]["status"] = "running"
    dq._jobs[0]["items"][0]["status"] = "failed"
    dq.retry(job["id"], 0)
    restart(store)
    asked = []

    def fake(urls, on_item=None, **k):
        asked.extend(urls)
        for i in range(len(urls)):
            on_item(i, "done")
        return {"downloaded": len(urls), "requested": len(urls), "errors": []}
    monkeypatch.setattr("youtube_download.download_urls", fake)
    dq._run_worker()
    assert asked == [U + "b", U + "c", U + "a"]


def test_a_playlist_that_failed_can_be_tried_again_once(store):
    dq.resume(store)
    j = dq.enqueue("url", url=U + "z", dest="/p")
    with pytest.raises(ValueError):
        dq.retry(j["id"])
    dq._jobs[0]["status"] = "error"
    assert (dq.retry(j["id"])["url"], dq.list_jobs()[0]["dest"]) == (U + "z", "/p")
    with pytest.raises(ValueError):
        dq.retry(j["id"])


def test_the_pages_retry_calls(store, monkeypatch):
    import app as station
    monkeypatch.setattr("auth.enabled", lambda *a: False, raising=False)
    job = three()
    c = station.app.test_client()
    assert c.post(f"/api/downloads/queue/{job['id']}/retry").status_code == 409
    assert c.post("/api/downloads/queue/99999/retry").status_code == 404
    dq._jobs[0]["items"][2]["status"] = "failed"
    r = c.post(f"/api/downloads/queue/{job['id']}/items/2/retry")
    assert (r.status_code, r.get_json()["job"]["items"][0]["title"]) == (200, "C")
