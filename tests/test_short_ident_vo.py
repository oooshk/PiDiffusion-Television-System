"""Short idents: the announcer waits for the jingle (or ducks only its last second).

    venv/bin/python -m unittest tests.test_short_ident_vo -v

The placement tests are pure. The render tests build a synthetic short ident
(6.3s, music 0.7s-5.6s like the Channel A Christmas ident) and a 3s "voice", run them
through the real DirectPlayout._clip_with_voiceover in a temp folder, and
measure where the music and the voice actually sit in the mix. Nothing touches
the live station, its config or its cache.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playout import vo_timing  # noqa: E402

LEAD = 1.0


class PlacementTests(unittest.TestCase):
    def test_xmas_ident_after(self):
        p = vo_timing.place_voiceover(clip_secs=6.29, music_end=5.61, vo_secs=3.0, lead=LEAD)
        self.assertTrue(p.short)
        self.assertAlmostEqual(p.vo_at, 5.86, places=2)

    def test_xmas_ident_last_second(self):
        p = vo_timing.place_voiceover(clip_secs=6.29, music_end=5.61, vo_secs=3.0,
                                      lead=LEAD, mode="last_second")
        self.assertTrue(p.short)
        self.assertAlmostEqual(p.vo_at, 4.61, places=2)

    def test_off_keeps_old_placement(self):
        p = vo_timing.place_voiceover(clip_secs=6.29, music_end=5.61, vo_secs=3.0,
                                      lead=LEAD, mode="off")
        self.assertFalse(p.short)
        self.assertEqual(p.vo_at, LEAD)

    def test_regular_ident_unchanged(self):
        # Station-Version1-1987: 10.05s. A normal line leaves its music alone.
        p = vo_timing.place_voiceover(clip_secs=10.05, music_end=5.47, vo_secs=3.0, lead=LEAD)
        self.assertFalse(p.short)
        self.assertEqual(p.vo_at, LEAD)

    def test_long_line_makes_mid_length_ident_short(self):
        # 8.1s ident, 5.5s line: 1.0 + 5.5 leaves 1.6s of music clear (< 2s).
        self.assertTrue(vo_timing.is_short_ident(8.1, 5.5, LEAD))
        self.assertFalse(vo_timing.is_short_ident(8.1, 3.0, LEAD))

    def test_threshold_setting(self):
        self.assertFalse(vo_timing.is_short_ident(6.3, 2.0, LEAD, short_ident_seconds=6.0))
        self.assertTrue(vo_timing.is_short_ident(6.3, 2.0, LEAD, short_ident_seconds=6.5))

    def test_unmeasured_music_uses_clip_end(self):
        p = vo_timing.place_voiceover(clip_secs=6.0, music_end=None, vo_secs=3.0, lead=LEAD)
        self.assertAlmostEqual(p.vo_at, 6.25, places=2)

    def test_never_earlier_than_lead(self):
        p = vo_timing.place_voiceover(clip_secs=1.5, music_end=1.2, vo_secs=3.0,
                                      lead=LEAD, mode="last_second")
        self.assertEqual(p.vo_at, LEAD)

    def test_unknown_mode_falls_back_to_default(self):
        p = vo_timing.place_voiceover(clip_secs=6.29, music_end=5.61, vo_secs=3.0,
                                      lead=LEAD, mode="nonsense")
        self.assertEqual(p.mode, vo_timing.DEFAULT_MODE)


class ParseMusicEndTests(unittest.TestCase):
    # The real Christmas ident at -40dB.
    XMAS = ("[silencedetect @ 0x1] silence_start: 0\n"
            "[silencedetect @ 0x1] silence_end: 0.730794 | silence_duration: 0.730794\n"
            "[silencedetect @ 0x1] silence_start: 5.609274\n"
            "[silencedetect @ 0x1] silence_end: 6.292608 | silence_duration: 0.683333\n")

    def test_trailing_silence(self):
        self.assertAlmostEqual(vo_timing.parse_music_end(self.XMAS, 6.287), 5.609, places=3)

    def test_music_runs_to_end(self):
        log = ("silence_start: 0.421905\n"
               "silence_end: 0.65898 | silence_duration: 0.237075\n")
        self.assertIsNone(vo_timing.parse_music_end(log, 8.19))

    def test_no_silence(self):
        self.assertIsNone(vo_timing.parse_music_end("", 8.0))

    def test_all_silent(self):
        self.assertIsNone(vo_timing.parse_music_end("silence_start: 0\nsilence_end: 6.0 |", 6.0))


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


def _rms_db(path: str, start: float, end: float, channel_hz: int) -> float:
    """RMS level (dB) of the band around `channel_hz` in [start, end)."""
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start}", "-to", f"{end}", "-i", path,
         "-vn", "-af", f"bandpass=f={channel_hz}:width_type=q:w=8,astats=metadata=0",
         "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"RMS level dB:\s*(-?[\d.]+|-inf)", r.stderr)
    vals = [float(v) for v in m if v != "-inf"]
    return max(vals) if vals else -120.0


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RenderTests(unittest.TestCase):
    MUSIC_HZ = 440     # the "jingle"
    VOICE_HZ = 1800    # the "announcer"

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="short_ident_vo_"))
        cls.ident = str(cls.tmp / "short_ident.mp4")
        cls.long_ident = str(cls.tmp / "long_ident.mp4")
        cls.voice = str(cls.tmp / "voice.wav")
        # Short ident: 6.3s picture, music from 0.7s to 5.6s then silence.
        _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=320x240:r=25:d=6.3",
                "-f", "lavfi", "-i", f"sine=f={cls.MUSIC_HZ}:d=6.3:sample_rate=48000",
                "-af", "volume=enable='lt(t,0.7)+gt(t,5.6)':volume=0",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", cls.ident)
        # Regular ident: 10s, music all the way.
        _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=320x240:r=25:d=10",
                "-f", "lavfi", "-i", f"sine=f={cls.MUSIC_HZ}:d=10:sample_rate=48000",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", cls.long_ident)
        _ffmpeg("-f", "lavfi", "-i", f"sine=f={cls.VOICE_HZ}:d=3:sample_rate=48000", cls.voice)
        import direct_playout
        cls.dp = direct_playout

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _render(self, clip, mode, ident=True, text="Coming up next, a test."):
        out_dir = self.tmp / f"out_{mode}_{int(ident)}_{Path(clip).stem}"
        # The choice is the IDENT's own now (Library > Edit > "Announcer over
        # this ident"); "off" here means unmarked, the normal placement.
        cfg = {"overlay_duck_db": -38.0}
        stub = mock.Mock()
        stub._ident_vo_choice = lambda _f: None if mode == "off" else mode
        stub._VO_LEAD_SECONDS = self.dp.DirectPlayout._VO_LEAD_SECONDS
        stub._MAX_HELD_CLIP_SECS = self.dp.DirectPlayout._MAX_HELD_CLIP_SECS
        stub._safe_exists = lambda p: os.path.exists(p)
        with mock.patch.object(self.dp, "_CD_STANDALONE_DIR", out_dir), \
             mock.patch("voiceover_config.resolve_voice_audio", return_value=Path(self.voice)), \
             mock.patch("voiceover_config.load_voiceover_config", return_value=cfg):
            out = self.dp.DirectPlayout._clip_with_voiceover(stub, clip, text, ident=ident)
        self.assertTrue(out and out.startswith(str(out_dir)), out)
        return out

    def _dur(self, path):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True)
        return float(r.stdout.strip())

    def test_after_plays_music_out_then_speaks(self):
        out = self._render(self.ident, "after")
        # Music at full level through what used to be the ducked stretch
        # (within 3dB: the mix itself sits ~1dB under a mono source after its
        # stereo upmix and AAC, ducked or not; a duck here is 38dB).
        full = _rms_db(self.ident, 2.0, 4.0, self.MUSIC_HZ)
        self.assertGreater(_rms_db(out, 2.0, 4.0, self.MUSIC_HZ), full - 3.0)
        # No voice while the music plays; the voice arrives after ~5.6s.
        self.assertLess(_rms_db(out, 1.0, 5.4, self.VOICE_HZ), -50)
        self.assertGreater(_rms_db(out, 6.2, 8.5, self.VOICE_HZ), -30)
        # Held long enough for the whole line after the music.
        self.assertGreater(self._dur(out), 5.6 + 3.0 + 0.5)

    def test_last_second_ducks_only_at_the_end(self):
        out = self._render(self.ident, "last_second")
        full = _rms_db(self.ident, 2.0, 4.0, self.MUSIC_HZ)
        self.assertGreater(_rms_db(out, 1.0, 4.2, self.MUSIC_HZ), full - 3.0)
        self.assertLess(_rms_db(out, 1.0, 4.2, self.VOICE_HZ), -50)
        # Ducked (by ~38dB) in the jingle's last second, under the voice.
        self.assertLess(_rms_db(out, 4.8, 5.5, self.MUSIC_HZ), full - 20)
        self.assertGreater(_rms_db(out, 4.8, 5.5, self.VOICE_HZ), -30)

    def test_off_is_the_old_mix(self):
        out = self._render(self.ident, "off")
        full = _rms_db(self.ident, 2.0, 4.0, self.MUSIC_HZ)
        self.assertLess(_rms_db(out, 2.0, 3.8, self.MUSIC_HZ), full - 20)
        self.assertGreater(_rms_db(out, 1.2, 3.8, self.VOICE_HZ), -30)

    def test_marked_long_ident_plays_out_first(self):
        # Marked "after", a full-length ident is moved too: its length no
        # longer decides (the Channel B Xmas ident is 8.6s).
        out = self._render(self.long_ident, "after")
        full = _rms_db(self.long_ident, 2.0, 4.0, self.MUSIC_HZ)
        self.assertGreater(_rms_db(out, 2.0, 4.0, self.MUSIC_HZ), full - 3.0)
        self.assertLess(_rms_db(out, 1.0, 9.0, self.VOICE_HZ), -50)

    def test_regular_ident_unchanged(self):
        out = self._render(self.long_ident, "off")
        # Voice one beat in, music ducked under it: exactly as before.
        self.assertGreater(_rms_db(out, 1.2, 3.8, self.VOICE_HZ), -30)
        full = _rms_db(self.long_ident, 2.0, 4.0, self.MUSIC_HZ)
        self.assertLess(_rms_db(out, 1.5, 3.8, self.MUSIC_HZ), full - 20)
        self.assertGreater(_rms_db(out, 5.0, 9.0, self.MUSIC_HZ), full - 3.0)

    def test_card_never_moved(self):
        # Same short clip, but not flagged as an ident (a card/bumper).
        out = self._render(self.ident, "after", ident=False)
        self.assertGreater(_rms_db(out, 1.2, 3.8, self.VOICE_HZ), -30)


if __name__ == "__main__":
    unittest.main()
