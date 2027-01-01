#!/usr/bin/env python3
"""Render an ident + voice-over three ways (off / after / last_second) to compare.

    venv/bin/python scripts/render_short_ident_vo.py IDENT.mp4 VOICE.wav OUT_DIR

Runs the real DirectPlayout._clip_with_voiceover with the voice file standing in
for the synthesiser and OUT_DIR standing in for the station's cache, so it
touches nothing live. Prints where the line landed and the clip lengths.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    if len(sys.argv) != 4:
        print(__doc__)
        return 2
    ident, voice, out_dir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    out_dir.mkdir(parents=True, exist_ok=True)
    import logging
    logging.basicConfig(level=logging.INFO, format="  %(message)s")
    import direct_playout
    from playout import vo_timing
    stub = mock.Mock()
    stub._VO_LEAD_SECONDS = direct_playout.DirectPlayout._VO_LEAD_SECONDS
    stub._MAX_HELD_CLIP_SECS = direct_playout.DirectPlayout._MAX_HELD_CLIP_SECS
    stub._safe_exists = os.path.exists
    for mode in ("off", "after", "last_second"):
        cfg = {"overlay_duck_db": float(os.environ.get("DUCK_DB", -38)),
               "short_ident_vo": mode, "short_ident_seconds": 7.0}
        sub = out_dir / mode
        with mock.patch.object(direct_playout, "_CD_STANDALONE_DIR", sub), \
             mock.patch("voiceover_config.resolve_voice_audio", return_value=Path(voice)), \
             mock.patch("voiceover_config.load_voiceover_config", return_value=cfg):
            vo_timing._music_end_cache.clear()
            out = direct_playout.DirectPlayout._clip_with_voiceover(
                stub, ident, f"render {mode}", ident=True)
        final = out_dir / f"{mode}.mp4"
        if out and Path(out).exists() and Path(out) != final:
            os.replace(out, final)
        dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", str(final)], capture_output=True, text=True)
        print(f"{mode:12s} -> {final}  ({float(dur.stdout or 0):.2f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
