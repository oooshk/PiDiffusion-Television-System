"""How an announcer sounds: pitch, jumpiness, echo (voice_style.py)."""
import tempfile
import unittest
import wave
from datetime import datetime
from pathlib import Path
from unittest import mock

import numpy as np

import continuity_tts
import voice_style
import voiceover_config
import weather_fragments

RATE = 24000
TONE = 0.4 * np.sin(2 * np.pi * 200 * np.arange(2 * RATE) / RATE)


def pitch(x):
    g = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return np.fft.rfftfreq(len(x), 1 / RATE)[g.argmax()]


class Style(unittest.TestCase):
    def test_nonsense_is_dropped_and_limits_hold(self):
        self.assertEqual(voice_style.clean({"pitch": 99, "jumpy": "x", "echo": 0, "rude": 1}), {"pitch": 8})
        for bad in (None, [], "silly", {"pitch": float("nan")}, {"pitch": None}):
            self.assertEqual(voice_style.clean(bad), {}, bad)

    def test_raised_and_as_long_as_it_was(self):
        for up in (5, -5):
            y = voice_style.apply(TONE, RATE, {"pitch": up})
            self.assertAlmostEqual(pitch(y), 200 * 2 ** (up / 12), delta=1)
            self.assertAlmostEqual(voice_style.engine_speed({"pitch": up}, 1.0) * len(TONE) / len(y), 1.0, delta=0.01)

    def test_jumpy_leaps_and_is_the_same_each_time(self):
        a, b = (voice_style.apply(TONE, RATE, {"jumpy": 8}, "Now, cartoons") for _ in range(2))
        self.assertTrue(np.array_equal(a, b))
        parts = [pitch(a[i:i + 2400]) for i in range(0, len(a) - 2400, 1200)]
        self.assertGreater(max(parts) / min(parts), 1.3)
        self.assertAlmostEqual(len(a) / len(TONE), 1.0, delta=0.1)

    def test_echo_rings_on_and_nothing_clips(self):
        y = voice_style.apply(TONE * 2.4, RATE, {"echo": 10})
        self.assertGreater(len(y), len(TONE))
        self.assertLessEqual(float(np.abs(y).max()), 0.971)

    def test_very_short_or_silent_lines(self):
        for x in (np.zeros(0), np.zeros(50), np.zeros(RATE)):
            voice_style.apply(x, RATE, {"pitch": 3, "jumpy": 9, "echo": 4})

    def test_a_finished_recording(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.wav"
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
                w.writeframes((TONE * 32767).astype("<i2").tobytes())
            voice_style.apply_to_wav(p, {"pitch": 5}, "x")
            with wave.open(str(p)) as w:
                self.assertAlmostEqual(pitch(np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768), 267, delta=1)


class Announcers(unittest.TestCase):
    CFG = {"provider": "kokoro", "voice": "bf_emma", "speaking_rate": 1.0, "voice_styles": {"bm_fable": {"pitch": 4, "jumpy": 8}},
           "vo_shifts": [{"from": "06:00", "to": "09:00", "voice": "bm_fable"}]}

    def tts(self, d, **kw):
        return continuity_tts.ContinuityTTS(cache_dir=d, tts_provider="kokoro", voice="bm_fable", speaking_rate=1.1, **kw)

    def test_lines_already_made_are_kept_and_a_new_manner_makes_new_ones(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            was = hashlib.md5("kokoro|bm_fable|1.1|Hello".encode()).hexdigest()
            self.assertEqual({self.tts(d).cache_key_for("Hello"), self.tts(d, style={"pitch": 0}).cache_key_for("Hello")}, {was})
            self.assertNotEqual(self.tts(d, style={"pitch": 1}).cache_key_for("Hello"), was)

    def test_the_engine_is_asked_for_a_slower_line_and_it_is_raised(self):
        asked = []

        class Engine:
            def create(self, text, voice, lang, speed):
                asked.append(speed)
                return TONE.astype(np.float32), RATE
        sound = mock.MagicMock()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(continuity_tts.ContinuityTTS, "_get_kokoro", return_value=Engine()), \
                mock.patch.object(continuity_tts.ContinuityTTS, "_lower_synthesis_priority"), mock.patch.dict("sys.modules", soundfile=sound):
            self.tts(d, style={"pitch": 5})._generate_kokoro_tts("Hello")
        self.assertAlmostEqual(asked[0], 1.1 / 2 ** (5 / 12))
        self.assertAlmostEqual(pitch(sound.write.call_args[0][1]), 267, delta=1)

    def test_each_keeps_their_own_round_the_rota(self):
        for hour, want in ((7, {"pitch": 4, "jumpy": 8}), (12, {})):
            voice = voiceover_config.active_voice(self.CFG, datetime(2026, 12, 31, hour))
            self.assertEqual(voiceover_config.style_of(self.CFG, voice), want)
        self.assertEqual(voiceover_config.style_of({"voice_styles": None}, "bf_emma"), {})

    def test_saving_one_announcer_leaves_the_others(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(voiceover_config, "_resolved_config_path", return_value=Path(d) / "v.json"), \
                mock.patch.object(voiceover_config, "_write_config_path", return_value=Path(d) / "v.json"):
            voiceover_config.save_voiceover_config({"voice_styles": {"a": {"pitch": 2}, "b": {"echo": 3}}})
            got = voiceover_config.save_voiceover_config({"voice_styles": {"a": {"pitch": 0}, "c": {"jumpy": 50}}})
            self.assertEqual(got["voice_styles"], {"b": {"echo": 3}, "c": {"jumpy": 10}})

    def test_weather_in_pieces_is_only_for_a_voice_as_recorded(self):
        with mock.patch.object(voiceover_config, "load_voiceover_config", return_value=self.CFG):
            self.assertEqual([v for _p, v, _r in weather_fragments.voice_targets({})], ["bf_emma"])


if __name__ == "__main__":
    unittest.main()
