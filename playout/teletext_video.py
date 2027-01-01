"""Rotate the real teletext pages into a short looping clip for closedown —
matching how real ETV stations displayed rotating Oracle/teletext pages
overnight, rather than just colour bars (playout/testcard.py builds the
plain bars+tone alternative these interleave with in advert_planner.py).
"""

from __future__ import annotations

import datetime
import logging
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from .asset_pipeline import COLOR_ARGS, AssetManifest, normalize_asset

logger = logging.getLogger(__name__)

_CLIP_DIR = Path("graphics/teletext_loop")
_SECONDS_PER_PAGE = 8
# Minimum overall length of the overnight loop clip; the page rotation repeats
# to reach it so mpv's seamless loop (and its backing music) turns over only
# every few minutes rather than every ~48s. See build_teletext_loop.
_MIN_LOOP_SECONDS = 180


def _name_for(cfg: dict) -> str:
    """Part of a clip's file name: this channel, and its service as it is set
    now. Two channels sharing one clip would show each other's pages."""
    import hashlib
    import json
    try:
        import channels
        number = channels.editing_number()
    except Exception:  # noqa: BLE001
        number = 0
    return f"c{number}_{hashlib.md5(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:8]}"


def _expand_night_specs(specs: List[Tuple[int, int]], scheduler=None) -> List[Tuple[int, int]]:
    """Expand the configured overnight page list into every page actually worth
    showing: a page of headlines is followed by ALL of its stories, however many
    there are tonight, and any page in several parts by each of them. A page
    this channel does not have is left out. De-duplicated, order preserved, so a
    config that still lists 301/302 explicitly doesn't double them up."""
    import teletext
    import teletext_config
    import teletext_feeds
    import teletext_sections

    cfg = teletext_config.load_teletext_config()
    out: List[Tuple[int, int]] = []
    seen = set()

    def add(page: int, sub: int):
        if (page, sub) not in seen:
            seen.add((page, sub))
            out.append((page, sub))

    def add_all(page: int):
        """`page` and every one of its subpages. One that cannot be made just
        now goes in as itself; one there is no such thing as does not."""
        try:
            data = teletext.resolve_page(page, 1, scheduler=scheduler)
            if data is None:
                return
        except Exception:  # noqa: BLE001
            data = None
        try:
            total = max(1, int((data or {}).get("total_subpages") or 1))
        except (TypeError, ValueError):
            total = 1
        for s in range(1, total + 1):
            add(page, s)

    # Operator, 2026-11-16: "ensure it rotates both through the pages, but
    # also each pages sub pages". Every page now gets all of its subpages --
    # not just Listings 200 / Weather 400 as before. That also brings in the
    # News INDEX's own later subpages (300 paginates once there are more
    # headlines than fit one screen), which the old (300, 1) never showed.
    # An entry naming a specific subpage above 1 still means just that one.
    for page, sub in specs:
        here = teletext_sections.at(page, cfg)
        if here and here["kind"] == "feed" and page == here["page"]:
            add_all(page)
            try:
                count = len(teletext_feeds.items(here))
            except Exception:  # noqa: BLE001
                count = 0
            for n in range(1, count + 1):
                # Each story is a full, multi-subpage article — rotate through
                # every one of its subpages, not just the first.
                add_all(page + n)
        elif (sub or 1) <= 1:
            add_all(page)
        else:
            add(page, sub)
    return out


def build_teletext_loop(cache_root: Path, scheduler=None,
                        channel_short: Optional[str] = None, media_scanner=None,
                        seconds_per_page: Optional[float] = None) -> Optional[AssetManifest]:
    """A short video cycling through whichever pages are configured for
    overnight display (teletext_config's "night_pages"), optionally with a
    looping backing track ("music_source") under it. Keyed by a 15-minute time
    bucket (not just the date), so the overnight closedown can rebuild it every
    so often (direct_playout._sustain_step_to) and keep the pages' clock and
    headlines reasonably current through the night, instead of freezing on the
    first build. Within a bucket the same clip is reused (cheap, cached).

    `seconds_per_page` sets how long each page is held (the sequence step's
    "seconds per page"); default _SECONDS_PER_PAGE."""
    import teletext
    import teletext_config

    cfg = teletext_config.load_teletext_config()
    page_specs = _expand_night_specs(teletext_config.night_pages(cfg), scheduler)
    if not page_specs:
        return None
    spp = float(seconds_per_page) if seconds_per_page and float(seconds_per_page) > 0 else float(_SECONDS_PER_PAGE)

    _CLIP_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now()
    # Cache key includes the per-page dwell so changing it yields a fresh clip.
    bucket = f"{now.date().isoformat()}_{now.hour:02d}{(now.minute // 15) * 15:02d}_p{spp:g}_{_name_for(cfg)}"
    raw = _CLIP_DIR / f"{bucket}.mp4"

    if not raw.exists():
        png_paths = []
        for i, (page_num, subpage) in enumerate(page_specs):
            data = teletext.resolve_page(page_num, subpage, scheduler=scheduler)
            if not data:
                continue
            img = teletext.render_page(page_num, data["title"], data["rows"], subpage=subpage,
                                        total_subpages=data["total_subpages"], fastext=data["fastext"],
                                        fastext_labels=data.get("fastext_labels"),
                                        reveal=False)
            png_path = _CLIP_DIR / f"_frame_{i}.png"
            img.save(png_path)
            png_paths.append(png_path)
        if not png_paths:
            return None

        # Repeat the page rotation until the clip is at least a couple of
        # minutes long. mpv loops this whole file seamlessly overnight, and the
        # backing music restarts each time round — a longer clip means that
        # happens every few minutes rather than every ~48s, so the music
        # sounds continuous. The frames are just a handful of stills, so x264
        # (veryfast) encodes the extra length almost for free.
        reps = max(1, int(-(-_MIN_LOOP_SECONDS // (len(png_paths) * spp))))
        rotation = png_paths * reps
        concat_path = _CLIP_DIR / "_concat.txt"
        with open(concat_path, "w") as f:
            for p in rotation:
                f.write(f"file '{p.resolve()}'\n")
                f.write(f"duration {spp:g}\n")
            f.write(f"file '{rotation[-1].resolve()}'\n")  # ffmpeg concat quirk: last duration is ignored

        video_seconds = len(rotation) * spp
        audio_cmd = _music_input_args(cfg, media_scanner, video_seconds)

        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat_path),
            *audio_cmd,
            "-shortest",
            "-vf", "fps=25,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k",
            str(raw),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        for p in png_paths:
            p.unlink(missing_ok=True)
        concat_path.unlink(missing_ok=True)
        if result.returncode != 0:
            logger.error("Teletext loop clip generation failed: %s", result.stderr.strip())
            return None
        # A fresh clip exists for today — yesterday's is no longer needed.
        for old in _CLIP_DIR.glob("*.mp4"):
            if old != raw:
                old.unlink(missing_ok=True)

    # kind="gap_filler" (not "testcard"): keeps this OUT of CRT-scanline burn-in,
    # whose overlay filter fails to (re)initialise on these concat-of-images
    # clips — "Error reinitializing filters" — which was breaking the overnight
    # teletext loop entirely whenever CRT effects were enabled. Teletext doesn't
    # need baked-in scanlines anyway.
    return normalize_asset(raw, "gap_filler", cache_root, title="Teletext", channel_short=channel_short)


# A still picture does not need twenty-five identical frames a second. These
# cards are a single PNG held for N seconds, and encoding them at full rate was
# most of what a card cost to build. Measured on this box, a 65-second still:
# 25fps 31.9s, 5fps 5.9s, 1fps 2.6s — same duration to the millisecond, same
# picture. 5 keeps a comfortable margin for anything that samples frames while
# still cutting the cost by five, and is only ever used where there is no fade
# to render.
STILL_FPS = 5


def build_teletext_page_clip(page_num: int, cache_root: Path, subpage: int = 1,
                             seconds: float = 15.0, scheduler=None,
                             channel_short: Optional[str] = None,
                             media_scanner=None) -> Optional[AssetManifest]:
    """A SINGLE teletext page held as a clip for `seconds` — for building a
    bespoke closedown page rotation in the sequencer (one step per page, each
    with its own dwell time), rather than the fixed night_pages loop. Backing
    music (teletext_config music_source) plays under it if configured. Cached
    per page/subpage/seconds/day (page content can change through the day)."""
    import teletext
    import teletext_config

    seconds = max(1.0, float(seconds))
    cfg = teletext_config.load_teletext_config()
    data = teletext.resolve_page(page_num, subpage, scheduler=scheduler)
    if not data:
        logger.warning("Teletext page %s/%s could not be resolved", page_num, subpage)
        return None
    img = teletext.render_page(page_num, data["title"], data["rows"], subpage=subpage,
                               total_subpages=data["total_subpages"], fastext=data["fastext"],
                               fastext_labels=data.get("fastext_labels"),
                               reveal=False)

    _CLIP_DIR.mkdir(parents=True, exist_ok=True)
    key = f"page_{page_num}_{subpage}_{int(seconds)}_{datetime.date.today().isoformat()}_{_name_for(cfg)}"
    raw = _CLIP_DIR / f"{key}.mp4"
    png_path = _CLIP_DIR / f"{key}.png"
    if not raw.exists():
        img.save(png_path)
        audio_cmd = _music_input_args(cfg, media_scanner, seconds)
        # A single still held for exactly `seconds` (-framerate on the input so
        # the output isn't frame-doubled), with backing music/silence under it.
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", str(STILL_FPS), "-t", f"{seconds:.2f}", "-i", str(png_path),
            *audio_cmd,
            "-shortest",
            "-vf", "format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k",
            str(raw),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        png_path.unlink(missing_ok=True)
        if result.returncode != 0:
            logger.error("Teletext page clip generation failed: %s", result.stderr.strip())
            return None
    # kind="gap_filler" to skip CRT burn-in (see build_teletext_loop note).
    return normalize_asset(raw, "gap_filler", cache_root, title=f"Teletext P{page_num}",
                           channel_short=channel_short)


def _music_input_args(cfg: dict, media_scanner, video_seconds: float) -> List[str]:
    """ffmpeg input+filter args for the loop's audio track: the channel's teletext
    music (teletext_config.music), looped and volume-adjusted to cover the whole
    clip, or silence."""
    import teletext_config
    track = teletext_config.music(cfg, media_scanner.get_random_from_source if media_scanner is not None else lambda _s: None)
    if track:
        return ["-stream_loop", "-1", "-i", track, "-filter:a", f"volume={cfg.get('music_volume_db', -6.0)}dB"]
    return ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
