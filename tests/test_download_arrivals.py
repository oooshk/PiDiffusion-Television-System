"""What has been downloaded is found by the station itself, with no page open."""
from types import SimpleNamespace
from unittest import mock

import pytest

import download_queue as dq

U = "https://www.youtube.com/watch?v=vid0000000"


@pytest.fixture
def told(monkeypatch):
    for k, v in {"_jobs": [], "_store": None, "_resume_at": 0.0, "_ensure_worker_locked": lambda: None}.items():
        monkeypatch.setattr(dq, k, v)
    monkeypatch.setattr(dq.os, "nice", lambda n: 0)
    seen = []
    monkeypatch.setattr(dq, "on_arrival", lambda dest: seen.append((dest, dq.list_jobs()[-1]["status"])))
    return seen


def run(monkeypatch, download):
    import youtube_download
    monkeypatch.setattr(youtube_download, "download_urls", download)
    dq.enqueue("urls", urls=[U + "a", U + "b"], titles=["A", "B"], dest="/lib/Quiz")
    dq._run_worker()
    return dq.list_jobs()[-1]["status"]


def test_told_before_the_job_is_called_done(told, monkeypatch):
    assert run(monkeypatch, lambda urls, **k: {"downloaded": 2, "errors": []}) == "done"
    assert told == [("/lib/Quiz", "running")]


def test_not_told_when_nothing_came(told, monkeypatch):
    assert run(monkeypatch, lambda urls, **k: {"downloaded": 0, "errors": ["403"]}) == "error"
    assert told == []


def test_told_of_what_came_before_it_broke_off(told, monkeypatch):
    def half(urls, on_item=None, **k):
        on_item(0, "done")
        raise RuntimeError("the line went")
    assert run(monkeypatch, half) == "error"
    assert told == [("/lib/Quiz", "running")]


def test_a_library_that_cannot_look_does_not_cost_the_download(told, monkeypatch):
    monkeypatch.setattr(dq, "on_arrival", mock.Mock(side_effect=OSError("away")))
    assert run(monkeypatch, lambda urls, **k: {"downloaded": 1, "errors": []}) == "done"


@pytest.mark.parametrize("folder,scanned", [("/nas/Programmes/ITV/Quiz", "Programming"), ("/nas/Programmes", "Programming"),
                                            ("/nas/Programmes/Cartoons/Tom", "Cartoons"), ("/nas/Programmes2/x", None),
                                            ("/home/pi/staging", None)])
def test_only_the_source_it_is_in_is_looked_at(monkeypatch, folder, scanned):
    import app
    looked = []
    monkeypatch.setattr(app, "direct_player", None)
    monkeypatch.setattr(app, "media_scanner", SimpleNamespace(
        sources={"Programming": {"path": "/nas/Programmes"}, "Cartoons": {"path": "/nas/Programmes/Cartoons/"}},
        scan_source=lambda name, force: looked.append(name)))
    app._look_for_arrivals(folder)
    assert looked == ([scanned] if scanned else [])
