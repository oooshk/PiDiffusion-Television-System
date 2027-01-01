"""Keep cache/normalized (the render cache direct_playout actually plays
from) under a configured size cap by deleting the oldest entries first once
it's over the limit.

This is a plain size-cap eviction policy, NOT a true LRU: the Pi's root disk
is mounted `noatime` (see /etc/fstab), so the filesystem genuinely doesn't
track last-read time — only last-WRITE (mtime) is available, and a cache HIT
doesn't touch mtime. A weekly-recurring item can legitimately go untouched
for days between airings and still be "in use." To bound that risk:
  - only entries older than `min_age_hours` are ever eligible for eviction
    (default 24h — comfortably past "just built for today"), and
  - eviction is incremental (oldest few at a time, not the whole directory),
    so the worst case if something evicted turns out to be needed again soon
    is a cache-miss rebuild next time it's scheduled (normalize_asset already
    handles a miss transparently — for the common stream-copy path that's a
    fast remux, not a slow re-encode; see asset_pipeline.py), not a live
    disruption of anything currently playing.

The same pass also bounds graphics/producer_dynamic — see
`sweep_producer_dynamic` below for why that directory needs its own cap
rather than being folded into the one above.

Off by default. Runs as a periodic background thread (same pattern as
auto_schedule.py/enrichment.py) plus an on-demand "run now" trigger.
"""

import json
import logging
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)

CACHE_ROOT = Path("cache/normalized")
# Producer's render scratch: one {md5}.mp4 (+ a {md5}.png still) per distinct
# card the Producer templates have ever been asked for. Sits OUTSIDE cache/,
# so the cap above never saw it — it reached 958 MB / 4,006 files before this
# sweep existed (2026-08-06).
DYNAMIC_ROOT = Path("graphics/producer_dynamic")
# A published render is named for its cache key: a bare 32-char md5 hex digest.
# An IN-FLIGHT one is not — _render_and_publish writes "{key}_{uuid}.png" and
# "{key}_raw_{uuid}.mp4" alongside and renames them into place (producer.py).
# Matching the published form only means a sweep can never delete a temp file
# out from under a render that is mid-encode for a junction happening now.
_PUBLISHED_RENDER = re.compile(r"^[0-9a-f]{32}$")

_CONFIG_PATH = Path("config/cache_janitor_config.json")

_DEFAULTS = {
    "enabled": False,
    "max_size_gb": 8.0,
    "min_age_hours": 24,
    "check_interval_minutes": 30,
    "producer_dynamic_max_size_gb": 1.0,
    "producer_dynamic_min_age_hours": 48,
    "producer_dynamic_png_max_age_hours": 6,
    "control_desk_max_age_hours": 168,
}

# Generated junction clips: cards, VO idents (vo_*.mp4 + .json + .srt),
# silenced remuxes, teletext stills. Every one is rebuilt on a miss (the
# voice WAVs in cache/tts are kept, so a VO clip is a quick remux), and a
# reused VO clip has its mtime bumped, so this age rule only takes clips
# nobody has asked for in a week. Never swept before: 36,000 files / 7.7 GB
# by 2026-12-02, in one NFS directory every lookup then had to list.
CONTROL_DESK_ROOT = Path("cache/control_desk")


def sweep_control_desk(cfg: dict = None) -> dict:
    import os
    cfg = cfg or load_config()
    max_age = float(cfg.get("control_desk_max_age_hours", 168)) * 3600
    removed, freed = 0, 0
    if not CONTROL_DESK_ROOT.is_dir() or max_age <= 0:
        return {"removed": 0, "freed_bytes": 0}
    cutoff = time.time() - max_age
    with os.scandir(CONTROL_DESK_ROOT) as it:
        for e in it:
            try:
                if not e.is_file():
                    continue
                # Silenced remuxes of library assets (DirectPlayout's
                # _with_silent_audio) are derived copies the station reuses
                # indefinitely, not one-off Control Desk clips: deleting them
                # left breaks opening on black. Tiny, and one per silent asset.
                if e.name.startswith("silent_"):
                    continue
                st = e.stat()
                if st.st_mtime >= cutoff:
                    continue
                os.unlink(e.path)
                removed += 1
                freed += st.st_size
            except OSError:
                continue
    if removed:
        logger.info("cache_janitor: control_desk — removed %d clip(s) older than %.0fh, freed %.2f GB",
                    removed, max_age / 3600, freed / 1024 ** 3)
    return {"removed": removed, "freed_bytes": freed}


def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        cfg.update(json.loads(_CONFIG_PATH.read_text()))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return cfg


def save_config(updates: dict) -> dict:
    cfg = load_config()
    cfg.update({k: v for k, v in updates.items() if k in _DEFAULTS})
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    return cfg


def _dir_size(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def _entries_oldest_first(min_age_seconds: float) -> list:
    now = time.time()
    entries = []
    if not CACHE_ROOT.is_dir():
        return entries
    for child in CACHE_ROOT.iterdir():
        if not child.is_dir():
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        if now - mtime < min_age_seconds:
            continue  # too recent to touch, regardless of the size cap
        entries.append((mtime, child))
    entries.sort(key=lambda t: t[0])  # oldest first
    return entries


def sweep_producer_dynamic(cfg: dict = None) -> dict:
    """Bound graphics/producer_dynamic: drop stale .png stills, then evict the
    oldest .mp4 renders until the directory is under its own cap.

    This directory is Producer's render scratch, and it is safe to prune in a
    way cache/normalized is not, because a missing entry here is REBUILT, not
    merely missed: render_for_context/render_template_by_id both test
    `raw_path.exists()` and re-render the card when it's gone (producer.py).
    Worst case for deleting something still wanted is one extra still-render
    plus a short ffmpeg encode next time that card comes up — verified
    2026-08-06 by deleting a static template's clip and re-requesting it.

    Two separate leashes, because the two file types are not alike:

    - The .png is a pure INTERMEDIATE. _render_and_publish renders the still to
      a temp path, hands THAT temp to _encode_held_clip, and only then renames
      it to {key}.png — after which nothing in the codebase ever opens it
      again (the Producer template thumbnails the UI shows live in
      graphics/producer, a different directory). It's kept briefly for
      eyeballing what a card actually looked like, hence a short age bound
      rather than a size one. This was 696 MB of the 958 MB.
    - The .mp4 IS read again, by normalize_asset, so it gets the same
      conservative treatment as the normalized cache: never touch anything
      younger than `producer_dynamic_min_age_hours`, and evict oldest-first
      only while over cap.

    One cost worth naming: an .mp4 that still has a live cache/normalized
    entry keys that entry by the source's path+size+mtime (asset_pipeline
    ._cache_key), so re-rendering it produces a new mtime and therefore a new
    key — the old normalized entry is orphaned rather than reused. That's
    wasted space, not a broken card, and the cap above reclaims it. Keeping
    this cap generous relative to the working set is what keeps it rare.
    """
    cfg = cfg or load_config()
    cap_bytes = int(cfg["producer_dynamic_max_size_gb"] * 1024 ** 3)
    min_age_seconds = cfg["producer_dynamic_min_age_hours"] * 3600
    png_max_age = cfg["producer_dynamic_png_max_age_hours"] * 3600
    now = time.time()

    result = {"png_removed": 0, "mp4_evicted": 0, "freed_bytes": 0,
              "size_before": 0, "size_after": 0}
    if not DYNAMIC_ROOT.is_dir():
        return result

    stills, clips = [], []
    size = 0
    for child in DYNAMIC_ROOT.iterdir():
        if not child.is_file() or not _PUBLISHED_RENDER.match(child.stem):
            continue  # in-flight temp, or something we didn't write
        try:
            st = child.stat()
        except OSError:
            continue
        size += st.st_size
        if child.suffix == ".png":
            stills.append((st.st_mtime, st.st_size, child))
        elif child.suffix == ".mp4":
            clips.append((st.st_mtime, st.st_size, child))
    result["size_before"] = size

    for mtime, fsize, path in stills:
        if now - mtime < png_max_age:
            continue
        try:
            path.unlink()
        except OSError as e:
            logger.warning("cache_janitor: failed to remove %s: %s", path, e)
            continue
        size -= fsize
        result["freed_bytes"] += fsize
        result["png_removed"] += 1

    clips.sort(key=lambda t: t[0])  # oldest first
    for mtime, fsize, path in clips:
        if size <= cap_bytes:
            break
        if now - mtime < min_age_seconds:
            continue  # too recent to touch, regardless of the size cap
        try:
            path.unlink()
        except OSError as e:
            logger.warning("cache_janitor: failed to remove %s: %s", path, e)
            continue
        size -= fsize
        result["freed_bytes"] += fsize
        result["mp4_evicted"] += 1
        # The still is only ever a companion to its clip; don't leave it behind.
        still = path.with_suffix(".png")
        try:
            still_size = still.stat().st_size
            still.unlink()
        except OSError:
            pass
        else:
            size -= still_size
            result["freed_bytes"] += still_size
            result["png_removed"] += 1

    result["size_after"] = size
    if result["freed_bytes"]:
        logger.info("cache_janitor: producer_dynamic freed %.2f GB "
                    "(%d clips, %d stills; now %.2f GB, cap %.2f GB)",
                    result["freed_bytes"] / 1024 ** 3, result["mp4_evicted"],
                    result["png_removed"], size / 1024 ** 3,
                    cfg["producer_dynamic_max_size_gb"])
    return result


def status() -> dict:
    """Top-level size/cap keys describe cache/normalized, unchanged — the
    settings panel has read them since this module existed. producer_dynamic's
    own figures hang off their own key rather than being summed into those."""
    cfg = load_config()
    size = _dir_size(CACHE_ROOT) if CACHE_ROOT.is_dir() else 0
    dyn_size = _dir_size(DYNAMIC_ROOT) if DYNAMIC_ROOT.is_dir() else 0
    dyn_cap = int(cfg["producer_dynamic_max_size_gb"] * 1024 ** 3)
    return {
        "config": cfg,
        "current_size_bytes": size,
        "cap_bytes": int(cfg["max_size_gb"] * 1024 ** 3),
        "over_cap": size > cfg["max_size_gb"] * 1024 ** 3,
        "producer_dynamic": {
            "current_size_bytes": dyn_size,
            "cap_bytes": dyn_cap,
            "over_cap": dyn_size > dyn_cap,
        },
    }


def run_once() -> dict:
    """Evict oldest cache/normalized entries until under the cap (or until
    nothing old enough is left to evict), then bound graphics/producer_dynamic.
    Returns a summary for logging/UI.

    `evicted`/`freed_bytes` are TOTALS across both areas, so the "run cleanup
    now" toast reports everything the pass actually reclaimed; `size_before`/
    `size_after` still describe cache/normalized alone, with each area's own
    detail under its own key."""
    import shutil

    cfg = load_config()
    cap_bytes = int(cfg["max_size_gb"] * 1024 ** 3)
    min_age_seconds = cfg["min_age_hours"] * 3600

    size = _dir_size(CACHE_ROOT) if CACHE_ROOT.is_dir() else 0
    evicted = 0
    freed = 0
    if size > cap_bytes:
        candidates = _entries_oldest_first(min_age_seconds)
        for _mtime, entry in candidates:
            if size <= cap_bytes:
                break
            try:
                entry_size = _dir_size(entry)
                shutil.rmtree(entry)
            except OSError as e:
                logger.warning("cache_janitor: failed to remove %s: %s", entry, e)
                continue
            size -= entry_size
            freed += entry_size
            evicted += 1

        logger.info("cache_janitor: evicted %d entries, freed %.2f GB (cache now %.2f GB, cap %.2f GB)",
                    evicted, freed / 1024 ** 3, size / 1024 ** 3, cfg["max_size_gb"])

    # Always runs: producer_dynamic grows on its own schedule, and skipping it
    # whenever cache/normalized happened to be under cap would leave it
    # unbounded on exactly the quiet days it should be tidied.
    dyn = sweep_producer_dynamic(cfg)
    try:
        cd = sweep_control_desk(cfg)
    except Exception:  # noqa: BLE001
        logger.exception("cache_janitor: control_desk sweep failed")
        cd = {"removed": 0, "freed_bytes": 0}

    return {"ran": True,
            "evicted": evicted + dyn["mp4_evicted"] + dyn["png_removed"] + cd["removed"],
            "freed_bytes": freed + dyn["freed_bytes"] + cd["freed_bytes"],
            "control_desk": cd,
            "size_before": size + freed, "size_after": size,
            "normalized": {"evicted": evicted, "freed_bytes": freed,
                           "size_before": size + freed, "size_after": size},
            "producer_dynamic": dyn}


def old_cards(may=lambda: True) -> int:
    """Saved cards, on any channel, that still show a logo which has been drawn again since.
    One at a time, for as long as it `may`: a hundred of them, drawn during a film the evening
    this was first installed, kept the Pi so busy that the film suffered (1 January 2027)."""
    import channels
    import producer
    done = 0
    for c in channels.list_channels():
        with channels.scoped(c["number"]):
            done += producer.draw_again(may)
    return done


def start_background_loop(nobody_watching=lambda: True):
    """Periodic check, same pattern as auto_schedule.py's daemon thread."""
    import threading

    def loop():
        while True:
            cfg = load_config()
            interval = max(5, int(cfg.get("check_interval_minutes", 30))) * 60
            if cfg.get("enabled"):
                try:
                    run_once()
                except Exception:  # noqa: BLE001
                    logger.exception("cache_janitor: background pass failed")
            try:
                if nobody_watching():
                    old_cards(nobody_watching)
            except Exception:  # noqa: BLE001
                logger.exception("cards with an old logo could not be drawn again")
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True).start()
