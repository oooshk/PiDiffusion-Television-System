"""Setup wizard progress (setup_state.py) and its small API."""
import json
import tempfile
import unittest
from pathlib import Path

import auth
import setup_state

_TMP = Path(tempfile.mkdtemp())
auth.PATH = _TMP / "auth.json"        # keep the login off and out of config/
import app as station                 # noqa: E402

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}


class SetupState(unittest.TestCase):
    def setUp(self):
        self._path, self._src = setup_state.PATH, setup_state.MEDIA_SOURCES
        d = Path(tempfile.mkdtemp())
        setup_state.PATH = d / "setup.json"
        setup_state.MEDIA_SOURCES = d / "media_sources.json"

    def tearDown(self):
        setup_state.PATH, setup_state.MEDIA_SOURCES = self._path, self._src

    def _sources(self, *items):
        setup_state.MEDIA_SOURCES.write_text(json.dumps({"sources": list(items)}))

    def test_fresh_install_is_first_run(self):
        self._sources({"name": "Films", "type": "film", "path": "/path/to/your/films"})
        st = setup_state.state()
        self.assertFalse(st["complete"])
        self.assertTrue(st["first_run"])
        self.assertFalse(setup_state.PATH.exists())

    def test_box_set_up_before_the_wizard_is_adopted(self):
        self._sources({"name": "Films", "type": "film", "path": "/mnt/nas/films"})
        st = setup_state.state()
        self.assertTrue(st["complete"])
        self.assertTrue(json.loads(setup_state.PATH.read_text())["adopted"])

    def test_steps_resume_finish_and_reopen(self):
        setup_state.mark("welcome")
        setup_state.mark("extras", "skipped")
        st = setup_state.state()
        self.assertFalse(st["complete"])
        self.assertFalse(st["first_run"])           # resumes, not a fresh welcome
        self.assertEqual(st["steps"], {"welcome": "done", "extras": "skipped"})
        self.assertTrue(setup_state.finish()["complete"])
        st = setup_state.reopen()
        self.assertFalse(st["complete"])
        self.assertEqual(st["steps"]["welcome"], "done")   # answers kept
        with self.assertRaises(ValueError):
            setup_state.mark("nonsense")

    def test_checklist_names_what_is_missing(self):
        self._sources({"name": "Programmes", "type": "programs", "path": "/media/progs"},
                      {"name": "Adverts", "type": "advert", "path": "/path/to/your/adverts"})
        got = {c["id"]: c["ok"] for c in setup_state.checklist()}
        self.assertTrue(got["programmes"])
        self.assertFalse(got["adverts"])             # still the example path
        self.assertFalse(got["idents"])


class SetupApi(SetupState):
    def test_api_round_trip(self):
        c = station.app.test_client()
        r = c.get("/api/setup", environ_base=LOCAL)
        self.assertEqual(r.status_code, 200)
        self.assertIn("checklist", r.get_json())
        r = c.post("/api/setup/step", json={"step": "welcome"}, environ_base=LOCAL)
        self.assertEqual(r.get_json()["steps"], {"welcome": "done"})
        r = c.post("/api/setup/step", json={"step": "bogus"}, environ_base=LOCAL)
        self.assertEqual(r.status_code, 400)
        self.assertTrue(c.post("/api/setup/finish", environ_base=LOCAL).get_json()["complete"])
        self.assertFalse(c.post("/api/setup/reopen", environ_base=LOCAL).get_json()["complete"])


if __name__ == "__main__":
    unittest.main()
