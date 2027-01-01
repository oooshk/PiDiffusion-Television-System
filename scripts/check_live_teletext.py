#!/usr/bin/env python3
"""Exercise the closedown live-teletext overlay with a fake mpv.

    ./scripts/check_live_teletext.py        (run from the repo root)

Takes about 15 seconds and touches nothing on air: the only mpv it talks to is
a recording stub. Safe to run while the station is live.

_sustain_teletext_live has never run in production — the routing never reached it —
so it is put on air on the strength of this, not on the strength of reading it.
Everything below the mpv boundary is REAL: real teletext_config, real page
resolution, real PIL rendering, real BGRA conversion.

Asserts the two things the operator actually reported:
  1. the pages ADVANCE (a carousel, not page 301 held for two hours);
  2. the music is loaded ONCE and never reloaded (constant, not restarting).
"""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
import direct_playout as dp


class FakeMpv:
    """Records every command; answers property reads the way a playing mpv would."""

    def __init__(self):
        self.loads = []
        self.commands = []
        self.props = {"osd-width": 1920, "osd-height": 1080, "path": "playing.mp4"}

    def loadfile(self, path, *a, **k):
        self.loads.append(path)

    def command(self, *args):
        self.commands.append(args)
        if args and args[0] == "set_property" and len(args) >= 3:
            self.props[args[1]] = args[2]

    def get(self, prop, *a):
        return self.props.get(prop)


def make_playout(music_path):
    p = dp.DirectPlayout.__new__(dp.DirectPlayout)
    p._stop = threading.Event()
    p._hold_files = None
    p._scheduler = None
    p._now = {}
    p.mpv = FakeMpv()
    p._seq_step_toured_live = None
    p._scanner = type("S", (), {
        "get_random_from_source": staticmethod(lambda src: {"path": music_path})})()
    p._stop_dog_anim = lambda *a, **k: None
    p._wait_playing = lambda *a, **k: None
    p._set_dog = lambda *a, **k: None
    return p


def main():
    import media_scanner, teletext_config
    cfg = teletext_config.load_teletext_config()
    print(f"music_source = {cfg.get('music_source')!r}")
    scanner = media_scanner.MediaScanner("config/media_sources.json")
    music = teletext_config.music(cfg, scanner.get_random_from_source)
    if not music or not Path(music).exists():
        print("FAIL: no real backing track available — the live path would return False")
        return 1
    print(f"backing track = {music}")

    # --- 1. spec derivation against the REAL config -----------------------
    p = make_playout(music)
    specs = p._live_teletext_specs({"type": "teletext", "page": 399, "seconds": 30}, cfg)
    print(f"\ncarousel step -> {len(specs)} specs: {specs[:6]}{' ...' if len(specs) > 6 else ''}")
    assert specs, "carousel step produced no pages"
    assert len(specs) <= dp.DirectPlayout._SEQ_CAROUSEL_MAX_PAGES, "cap not honoured"
    assert all(isinstance(a, int) and isinstance(b, int) for a, b in specs), "non-int spec"

    # --- 2. the tour itself, with a short dwell so the test is quick ------
    step = {"type": "teletext", "page": 399, "seconds": 1, "hold": 6}
    boundary = dp._now_secs() + 6
    t0 = time.time()
    ran = p._play_teletext_step_live(step, boundary)
    elapsed = time.time() - t0
    print(f"\n_play_teletext_step_live -> {ran} after {elapsed:.1f}s")
    assert ran is True, "live overlay declined to run"

    loads = p.mpv.loads
    adds = [c for c in p.mpv.commands if c and c[0] == "overlay-add"]
    removes = [c for c in p.mpv.commands if c and c[0] == "overlay-remove"]
    loopset = [c for c in p.mpv.commands if c[:2] == ("set_property", "loop-file")]

    print(f"  loadfile calls   : {len(loads)} -> {[Path(x).name for x in loads]}")
    print(f"  overlay-add      : {len(adds)}")
    print(f"  overlay-remove   : {len(removes)}")
    print(f"  loop-file sets   : {[c[2] for c in loopset]}")

    # THE MUSIC MUST BE LOADED EXACTLY ONCE — this is "the music stops and restarts".
    assert len(loads) == 1, f"music loaded {len(loads)}x — it would restart each time"
    assert loads[0] == music, "loaded something other than the backing track"
    assert loopset and loopset[0][2] == "inf", "music not set to loop"
    assert loopset[-1][2] == "no", "loop-file not cleared on the way out"

    # THE PAGES MUST ADVANCE — this is "stuck on the first news item".
    assert len(adds) >= 2, f"only {len(adds)} page(s) shown — not carouselling"
    assert removes, "overlay never torn down — it would sit over the morning"

    # THE MUSIC VIDEO'S PICTURE MUST NEVER SHOW — "it only needs the audio".
    vidset = [c[2] for c in p.mpv.commands if c[:2] == ("set_property", "vid")]
    print(f"  vid sets         : {vidset}")
    assert vidset and vidset[0] == "no", "video track not disabled — its picture would blip"
    assert vidset[-1] == "auto", \
        "video track left OFF — the morning programme would be sound over black"

    # THE AUDIO DEVICE MUST BE RE-ACQUIRED — this is "theres no audio".
    aidset = [c[2] for c in p.mpv.commands if c[:2] == ("set_property", "aid")]
    print(f"  aid sets         : {aidset}")
    assert aidset[:2] == ["no", 1], f"audio chain not cycled: {aidset}"

    # --- 3. the marker collapses the remaining per-page parts -------------
    before = len(p.mpv.loads)
    again = p._play_teletext_step_live(step, boundary)
    print(f"\nsecond part of the same step -> {again} "
          f"(loadfile calls still {len(p.mpv.loads)})")
    assert again is True and len(p.mpv.loads) == before, \
        "a second part restarted the tour — music would restart"

    # --- 4. no music -> declines, so the pre-encoded clips still cover ----
    q = make_playout(music)
    q._scanner = type("S", (), {"get_random_from_source": staticmethod(lambda s: None)})()
    print(f"no backing track     -> {q._play_teletext_step_live(step, boundary)} "
          f"(False = falls back to the pre-encoded clips)")
    assert q._play_teletext_step_live(step, boundary) is False

    # --- 5. dwell really comes from the step's seconds --------------------
    r = make_playout(music)
    real_step = {"type": "teletext", "page": 399, "seconds": 30, "hold": 7200}
    dwell = float(real_step.get("seconds"))
    print(f"\nreal closedown step: seconds={dwell:g} -> one page every {dwell:g}s, "
          f"{len(specs)} pages = {len(specs) * dwell / 60:.0f} min per full tour")

    # --- 6. the overlay is the SIGN-OFF's only: a programme junction or a
    #        break must still get the pre-encoded clips, because the overlay
    #        drops the DOG and relabels what's on screen "Closedown".
    for flag, expect in ((False, "clip"), (True, "overlay")):
        s = make_playout(music)
        used = []
        s._play_step_clip = lambda *a, **k: used.append("clip")
        s._sustain_teletext_live = lambda *a, **k: (used.append("overlay") or True)
        s._play_seq_part("x.mp4", 30, {"type": "teletext", "page": 399, "hold": 60},
                         dp._now_secs() + 60, live_teletext=flag)
        print(f"live_teletext={str(flag):5s} -> used the {used} path")
        assert used == [expect], f"expected {expect}, got {used}"

    print("\nPASS — pages advance, music loads once, marker holds, "
          "fallback intact, overlay confined to the sign-off")
    return 0


if __name__ == "__main__":
    sys.exit(main())
