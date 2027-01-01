"""Station > Output > Sound output: which socket the sound leaves by.

Run:
    venv/bin/python -m unittest tests.test_sound_output -v

Built on a pretend Pi (sound cards, HDMI ports, ALSA files) in a temp folder,
laid out like this station's: the plain tee plays to HDMI 1 and a second file
covers HDMI 0, the other way round from the files in docs/stream.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hdmi_output  # noqa: E402
import sound_output as so  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CARDS = """ 0 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones
                      bcm2835 Headphones
 1 [Device         ]: USB-Audio - USB Composite Device
                      XING WEI
 2 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0
                      vc4-hdmi-0
 3 [vc4hdmi1       ]: vc4-hdmi - vc4-hdmi-1
                      vc4-hdmi-1
10 [Loopback       ]: Loopback - Loopback
                      Loopback 1
"""


def tee_file(tee: str, card: str) -> str:
    return (f'# a comment naming slaves.tv.pcm "hdmi:CARD=wrong,DEV=0"\n'
            f'pcm.{tee} {{\n    type plug\n}}\npcm.split_{tee} {{\n'
            f'    slaves.tv.pcm "hdmi:CARD={card},DEV=0"\n'
            f'    slaves.net.pcm "hw:CARD=Loopback,DEV=0"\n}}\n')


class PretendPi(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.drm, self.snd, self.alsa = (self.root / n for n in ("drm", "asound", "alsa"))
        for d in (self.drm, self.snd, self.alsa):
            d.mkdir()
        (self.snd / "cards").write_text(CARDS)
        for f, t, c in (("60-tvstream.conf", "tvstream_tee", "vc4hdmi1"),
                        ("61-tvstream-jack.conf", "tvstream_tee_jack", "Headphones"),
                        ("62-tvstream-hdmi0.conf", "tvstream_tee_hdmi0", "vc4hdmi0")):
            (self.alsa / f).write_text(tee_file(t, c))
        self.ports(hdmi0=False, hdmi1=True)
        real = {n: getattr(so, n) for n in ("cards", "tees", "plugged", "running", "follow_picture")}
        for name, fn in (("cards", lambda root=None: real["cards"](self.snd)),
                         ("tees", lambda dirs=None: real["tees"]((str(self.alsa),))),
                         ("plugged", lambda s, root=None: real["plugged"](s, self.drm)),
                         ("running", lambda s, root=None: real["running"](s, self.snd)),
                         ("follow_picture", lambda c="auto", b=None, root=None:
                             real["follow_picture"](c, b, self.drm))):
            p = mock.patch.object(so, name, fn)
            p.start()
            self.addCleanup(p.stop)
        booted = mock.patch.object(so.video_output, "booted_output", lambda root=None: self.booted)
        booted.start()
        self.addCleanup(booted.stop)
        self.booted = "hdmi"

    def ports(self, enabled=None, **plugged):
        for name, conn in (("hdmi0", "HDMI-A-1"), ("hdmi1", "HDMI-A-2")):
            d = self.drm / f"card1-{conn}"
            d.mkdir(exist_ok=True)
            on = plugged[name]
            (d / "status").write_text(("connected" if on else "disconnected") + "\n")
            (d / "enabled").write_text(("enabled" if (enabled == name or (enabled is None and on))
                                        else "disabled") + "\n")

    def play_on(self, card):
        d = self.snd / f"card{card}" / "pcm0p" / "sub0"
        d.mkdir(parents=True)
        (d / "status").write_text("state: RUNNING\n")


class Automatic(PretendPi):
    def test_nothing_saved_is_never_the_headphone_jack(self):
        """The fault of 26 Dec 2026: "Default" left the sound on the jack."""
        self.assertEqual(so.resolve({"audio_device": ""}), "alsa/tvstream_tee")
        self.assertEqual(so.resolve({}), "alsa/tvstream_tee")

    def test_moving_the_cable_moves_the_sound(self):
        self.ports(hdmi0=True, hdmi1=False)
        self.assertEqual(so.resolve({}), "alsa/tvstream_tee_hdmi0")
        self.ports(hdmi0=False, hdmi1=True)
        self.assertEqual(so.resolve({}), "alsa/tvstream_tee")

    def test_two_screens_uses_the_one_with_the_picture(self):
        self.ports(enabled="hdmi1", hdmi0=True, hdmi1=True)
        self.assertEqual(so.follow_picture(), "hdmi1")
        self.ports(enabled="hdmi0", hdmi0=True, hdmi1=True)
        self.assertEqual(so.follow_picture(), "hdmi0")

    def test_a_named_port_wins(self):
        self.assertEqual(so.target({"connector": "HDMI-A-1"}), "hdmi0")

    def test_composite_means_the_jack_whatever_hdmi_was_saved(self):
        self.booted = "composite"
        for saved in ("", "alsa/tvstream_tee", "alsa/tvstream_tee_hdmi0",
                      "alsa/plughw:CARD=vc4hdmi1,DEV=0"):
            self.assertEqual(so.resolve({"audio_device": saved}), "alsa/tvstream_tee_jack", saved)


class Choosing(PretendPi):
    def test_round_trip(self):
        for c in so.CHOICES:
            self.assertEqual(so.choice_of(so.saved_value(c)), c)
        with self.assertRaises(ValueError):
            so.saved_value("scart")

    def test_old_saved_values_are_understood(self):
        self.assertEqual(so.choice_of("alsa/plughw:CARD=vc4hdmi0,DEV=0"), "hdmi0")
        self.assertEqual(so.choice_of("alsa/hdmi:CARD=vc4hdmi1,DEV=0"), "hdmi1")
        self.assertEqual(so.choice_of("alsa/plughw:CARD=Headphones,DEV=0"), "jack")

    def test_old_plain_device_gains_the_stream_copy(self):
        self.assertEqual(so.resolve({"audio_device": "alsa/plughw:CARD=vc4hdmi1,DEV=0"}),
                         "alsa/tvstream_tee")

    def test_the_file_says_which_port_a_tee_is_for(self):
        (self.alsa / "60-tvstream.conf").write_text(tee_file("tvstream_tee", "vc4hdmi0"))
        (self.alsa / "62-tvstream-hdmi0.conf").unlink()
        self.assertEqual(so.choice_of("alsa/tvstream_tee"), "hdmi0")
        self.assertEqual(so.device("hdmi1"), "alsa/plughw:CARD=vc4hdmi1,DEV=0")

    def test_missing_tee_file_or_loopback(self):
        (self.snd / "cards").write_text(CARDS.split("10 [")[0])
        self.assertEqual(so.device("hdmi1"), "alsa/plughw:CARD=vc4hdmi1,DEV=0")
        for f in self.alsa.iterdir():
            f.unlink()
        self.assertEqual(so.choice_of("alsa/tvstream_tee"), "auto")
        self.assertEqual(so.resolve({"audio_device": "alsa/tvstream_tee"}),
                         "alsa/plughw:CARD=vc4hdmi1,DEV=0")

    def test_a_usb_card_is_left_alone(self):
        usb = {"audio_device": "alsa/plughw:CARD=Device,DEV=0"}
        self.assertEqual(so.choice_of(usb["audio_device"]), "other")
        self.assertEqual(so.resolve(usb), usb["audio_device"])

    def test_not_a_pi(self):
        (self.snd / "cards").write_text(" 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n")
        self.assertEqual(so.resolve({}), "")
        self.assertEqual(so.resolve({"audio_device": "pulse"}), "pulse")


class Status(PretendPi):
    def test_says_when_the_chosen_port_is_empty(self):
        st = so.status({"audio_device": "alsa/tvstream_tee_hdmi0"})
        self.assertIn("Nothing is plugged into HDMI 0", st["warning"])
        self.assertIn("HDMI 1", st["warning"])
        self.assertEqual((st["target"], st["follows"]), ("hdmi0", "hdmi1"))
        self.assertIsNone(so.status({})["warning"])

    def test_where_it_is_really_playing(self):
        self.play_on(0)
        st = so.status({})
        self.assertEqual([s["id"] for s in st["sockets"] if s["playing"]], ["jack"])
        self.assertIsNone(next(s for s in st["sockets"] if s["id"] == "jack")["plugged"])

    def test_composite_has_no_hdmi_sockets(self):
        self.booted = "composite"
        st = so.status({})
        self.assertEqual([s["id"] for s in st["sockets"] if s["available"]], ["jack"])
        self.assertEqual(st["target"], "jack")

    def test_saving_and_the_wizard_list(self):
        cfg = self.root / "hdmi_config.json"
        cfg.write_text(json.dumps({"audio_delay": -0.2, "audio_device": ""}))
        with mock.patch.object(hdmi_output, "_CONFIG_PATH", cfg):
            self.assertEqual(hdmi_output.save_sound("jack"), "alsa/tvstream_tee_jack")
            self.assertEqual(json.loads(cfg.read_text())["audio_delay"], -0.2)
            devs = hdmi_output.list_audio_devices()
            self.assertEqual([d["label"] for d in devs if d["selected"]], ["Headphone / AV socket"])
            # the empty port says so, whatever its sound card remembers
            self.assertEqual([d["label"] for d in devs if not d["connected"]], ["HDMI 0"])
            self.assertEqual(hdmi_output.save_sound("auto"), "alsa/tvstream_tee")
            self.assertEqual(json.loads(cfg.read_text())["audio_device"], "")


class Wiring(unittest.TestCase):
    def test_the_player_asks_this_module(self):
        for f in ("direct_playout.py", "hdmi_output.py"):
            self.assertIn("sound_output.resolve(cfg)", (REPO / f).read_text())

    def test_display_save_no_longer_carries_the_sound(self):
        js = (REPO / "static/script.js").read_text()
        body = js.split("async function applyHdmiSettings", 1)[1].split("api('/api/hdmi/settings'", 1)[0]
        self.assertNotIn("audio_device", body)

    def player(self, **props):
        import direct_playout
        dp = direct_playout.DirectPlayout.__new__(direct_playout.DirectPlayout)
        dp.mpv = mock.Mock()
        dp.mpv.get.side_effect = props.get
        dp.mpv.command.return_value = {"error": "success"}
        return dp

    def sent(self, dp):
        return [c.args[1:] for c in dp.mpv.command.call_args_list]

    def test_live_move_reselects_the_soundtrack(self):
        """Without this the sound was missing for 16 seconds after a move."""
        dp = self.player(**{"audio-device": "alsa/old", "aid": 2})
        self.assertTrue(dp.set_sound_device("alsa/x"))
        self.assertEqual(self.sent(dp), [("aid", "no"), ("audio-device", "alsa/x"), ("aid", 2)])

    def test_nothing_happens_when_it_is_there_already(self):
        dp = self.player(**{"audio-device": "alsa/x", "aid": 1})
        self.assertTrue(dp.set_sound_device("alsa/x"))
        self.assertEqual(self.sent(dp), [])

    def test_no_soundtrack_is_not_given_one(self):
        for aid in (None, False, "no"):
            dp = self.player(**{"audio-device": "alsa/old", "aid": aid})
            self.assertTrue(dp.set_sound_device("alsa/x"))
            self.assertEqual(self.sent(dp), [("audio-device", "alsa/x")])

    def test_a_refused_move_still_puts_the_soundtrack_back(self):
        dp = self.player(**{"audio-device": "alsa/old", "aid": 1})
        dp.mpv.command.return_value = None
        self.assertFalse(dp.set_sound_device("alsa/x"))
        self.assertEqual(self.sent(dp)[-1], ("aid", 1))


if __name__ == "__main__":
    unittest.main()
