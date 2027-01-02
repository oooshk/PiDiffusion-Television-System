"""The YouTube login for downloads: kept to the station alone, used for YouTube only."""
import json
import logging
import stat
import tempfile
from pathlib import Path

import pytest
import yt_dlp
from yt_dlp.extractor.common import InfoExtractor

import auth

auth.PATH = Path(tempfile.mkdtemp()) / "auth.json"        # keep the login off and out of config/

import download_queue as dq  # noqa: E402
import settings_backup  # noqa: E402
import youtube_download as yd  # noqa: E402
import youtube_login as yl  # noqa: E402

V = "https://www.youtube.com/watch?v=vid0000000"
SECRET = "s3cret-value"
LATER = "2000000000"


def jar(*names, host=".youtube.com", sep="\t", value=SECRET):
    return "# Netscape HTTP Cookie File\n" + "".join(sep.join([host, "TRUE", "/", "TRUE", LATER, n, value]) + "\n" for n in names)


GOOD = jar("LOGIN_INFO", "__Secure-3PAPISID")


@pytest.fixture(autouse=True)
def kept(tmp_path, monkeypatch):
    monkeypatch.setattr(yl, "PATH", tmp_path / "config" / "youtube_login.json")
    monkeypatch.setattr(yd, "_REST_SECS", (0, 0))
    return yl.PATH


@pytest.fixture
def site(monkeypatch):
    """The real yt-dlp, with a site of our own for YouTube: what it was signed in with."""
    seen = {"with": [], "renew": None, "ended": False}

    class YoutubeIE(InfoExtractor):
        _VALID_URL = r"https://(?:www\.youtube\.com/watch\?v=|other\.example/)(?P<id>\w+)"
        IE_NAME = "youtube"

        def _real_extract(self, url):
            got = {n: c.value for n, c in self._get_cookies("https://www.youtube.com").items()}
            seen["with"].append(got)
            if seen["renew"]:
                self._set_cookie(".youtube.com", "LOGIN_INFO", seen["renew"])
            if seen["ended"]:
                self.report_warning("The provided YouTube account cookies are no longer valid. They have likely been rotated")
            raise yt_dlp.utils.ExtractorError("Video unavailable", expected=True)

    class Real(yt_dlp.YoutubeDL):
        def __init__(self, opts):
            super().__init__(opts, auto_init=False)
            self.add_info_extractor(YoutubeIE())
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Real)
    monkeypatch.setitem(yd._BASE_YDL_OPTS, "sleep_interval_requests", 0)
    return seen


def test_only_youtubes_cookies_are_kept_and_only_the_station_can_read_them(kept):
    yl.save(GOOD + jar("SID", host=".google.com", value="mail") + jar("x", host=".notyoutube.com", value="bank"))
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    text = kept.read_text()
    assert SECRET in text and "mail" not in text and "bank" not in text
    assert set(yl.public()) == {"set", "added_at", "ended"} and SECRET not in json.dumps(yl.public())


def test_it_is_in_no_backup():
    assert "youtube_login.json" in settings_backup._PRIVATE_FILES


@pytest.mark.parametrize("what, says", [
    ("", "Choose"), (None, "Choose"), ("me@example.com\nhunter2", "name and password"), ('[{"name": "LOGIN_INFO"}]', "JSON"),
    (jar("SID", host=".google.com"), "no YouTube cookies"), (jar("PREF", "VISITOR_INFO1_LIVE"), "not signed in"), ("x" * 2_000_001, "too big")])
def test_what_will_not_do_is_said_plainly_and_the_old_one_stays(kept, what, says):
    yl.save(GOOD)
    before = kept.read_text()
    with pytest.raises(ValueError, match=says):
        yl.save(what)
    assert kept.read_text() == before


def test_pasted_with_spaces_or_marked_http_only_is_fine(kept):
    yl.save(jar("LOGIN_INFO", sep="   ") + "#HttpOnly_" + jar("SAPISID").splitlines()[1])
    assert yl.public()["set"]


def test_it_is_used_for_youtube_and_for_nothing_else(site, tmp_path):
    yd.download_url(V + "a", dest_dir=str(tmp_path / "d"))
    assert site["with"][-1] == {}
    yl.save(GOOD)
    yd.download_url(V + "a", dest_dir=str(tmp_path / "d"))
    assert site["with"][-1] == {"LOGIN_INFO": SECRET, "__Secure-3PAPISID": SECRET}
    yd.download_urls([V + "a"], dest_dir=str(tmp_path / "d"))
    assert site["with"][-1]["LOGIN_INFO"] == SECRET
    yd.download_url("https://other.example/clip", dest_dir=str(tmp_path / "d"))
    assert site["with"][-1] == {}


def test_what_youtube_renews_is_kept_for_next_time(site, kept, tmp_path):
    yl.save(GOOD)
    site["renew"] = "newer"
    yd.download_url(V + "a", dest_dir=str(tmp_path / "d"))
    site["renew"] = None
    yd.download_url(V + "a", dest_dir=str(tmp_path / "d"))
    assert site["with"][-1] == {"LOGIN_INFO": "newer", "__Secure-3PAPISID": SECRET}
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600


def test_one_that_youtube_has_ended_is_said_and_not_used_again(site, tmp_path):
    yl.save(GOOD)
    site["ended"] = True
    yd.download_url(V + "a", dest_dir=str(tmp_path / "d"))
    assert yl.public()["ended"]
    yd.download_url(V + "a", dest_dir=str(tmp_path / "d"))
    assert site["with"][-1] == {}
    yl.save(GOOD)
    assert not yl.public()["ended"]


def test_one_removed_or_changed_during_a_download_stays_so():
    yl.save(GOOD)
    lent = yl.lend()
    yl.remove()
    lent.give_back()
    assert yl.public() == {"set": False, "added_at": None, "ended": False}
    yl.save(GOOD)
    lent = yl.lend()
    yl.save(jar("LOGIN_INFO", "SAPISID", value="another"))
    lent.ended = True
    lent.give_back()
    assert not yl.public()["ended"] and "another" in yl.lend().file.getvalue()


def test_the_page_can_put_one_in_and_take_it_out_but_never_read_it(kept, monkeypatch, caplog):
    import time
    import app
    c = app.app.test_client()
    monkeypatch.setattr(dq, "_hold", {"since": 1.0, "until": time.time() + 100, "times": 1})
    with caplog.at_level(logging.DEBUG):
        r = c.post("/api/downloads/youtube-login", json={"cookies": GOOD})
        assert r.status_code == 200 and r.get_json()["trying"], "what was held back is tried with it"
        assert dq.hold() is None
        seen = [r, c.get("/api/downloads/youtube-login"), c.get("/api/downloads/queue")]
        assert c.post("/api/downloads/youtube-login", json={"cookies": "no " + SECRET}).status_code == 400
        assert c.post("/api/downloads/youtube-login", data="x").status_code == 400
    assert all(SECRET not in x.get_data(as_text=True) for x in seen) and SECRET not in caplog.text
    assert seen[2].get_json()["login"]["set"]
    assert c.delete("/api/downloads/youtube-login").get_json()["set"] is False and not kept.exists()
