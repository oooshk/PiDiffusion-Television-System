"""Ad-break point detection — finds where old programmes were originally cut
for commercials, by looking for the black-frame + silence dip that a real
broadcast leaves behind at every junction (blueprint 4.2 / roadmap
"advert auto-detect": scraped programmes often still carry their original
break bumper and go straight back into the next part).

This decodes the WHOLE file (ffmpeg's blackdetect/silencedetect filters have
no shortcut), so it's genuinely slow — minutes for a full-length programme,
not seconds like a thumbnail grab. Callers should run this as a background
job (see app.py's break-detection endpoints), not inline in a request.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def _renice_tree(pgid: int, nice: int) -> None:
    """Raise the niceness (lower the priority) of a whole process group.
    Non-root can only ever RAISE niceness, which is exactly what we want when
    a turbo scan has to get out of live playout's way. Best-effort."""
    try:
        os.setpriority(os.PRIO_PGRP, pgid, nice)
    except Exception:  # noqa: BLE001
        pass

BLACK_MIN_DURATION = 0.3     # seconds of near-black to count as a black-frame window
BLACK_PIXEL_THRESHOLD = 0.97  # fraction of pixels that must be near-black
SILENCE_THRESHOLD_DB = -35    # quieter than this counts as silence
SILENCE_MIN_DURATION = 0.5    # seconds of silence to count

# This whole-file decode is a BACKGROUND chore that must never out-compete live
# playout. Left unrestrained, one scan spins ffmpeg's decoder up across every
# core (~3 cores / 270% CPU observed on the Pi 4) at normal priority, which
# starves mpv and makes the picture judder/black. So by default we (a) cap the
# decoder to a single thread and (b) run the whole process at the gentlest OS
# priority, so it only ever mops up idle CPU. Both are overridable per-call
# (the enrichment config exposes them) for a faster scan on an idle box.
BREAK_SCAN_THREADS = 1   # ffmpeg decoder threads (0 = let ffmpeg decide = greedy)
BREAK_SCAN_NICE = 19     # OS niceness 0..19 — 19 = always yield to playout
CLUSTER_WINDOW = 3.0          # black + silence within this many seconds -> one high-confidence break
HIGH_CONFIDENCE = 0.9         # black-frame AND silence together
MED_CONFIDENCE = 0.6          # black-frame alone
LOW_CONFIDENCE = 0.4          # silence alone (least reliable — could just be a quiet scene)


def detect_breaks(file_path: str, timeout: int = 1800,
                  threads: Optional[int] = None, nice: Optional[int] = None,
                  yield_when: Optional[Callable[[], bool]] = None,
                  cancel_when: Optional[Callable[[], bool]] = None) -> Optional[List[Dict]]:
    """Scan a file for candidate ad-break points. Returns a list of
    {time, confidence, kind} sorted by time, or None if the scan failed/timed
    out/was cancelled. An empty list means it scanned fine and found nothing.

    Runs deliberately throttled so it can't steal the CPU from live playout —
    see BREAK_SCAN_THREADS / BREAK_SCAN_NICE. `threads=0` lets ffmpeg use every
    core (only sensible on a box with no live output); a higher `nice` (0..19)
    is gentler.

    `yield_when` is polled while the scan runs: the first time it returns True
    the ffmpeg is reniced to the gentlest priority (19) — used so a fast
    all-cores TURBO scan started during standby gets out of live playout's way
    the moment content comes back on screen, WITHOUT abandoning the scan (the
    film still gets its break points, just more slowly). It's never killed for
    yielding, only for the hard `timeout`.

    `cancel_when` is polled the same way, but a True kills the ffmpeg
    immediately (like the hard timeout) — used so switching enrichment off
    actually stops an in-progress scan right away, rather than only
    preventing the NEXT file from starting (a full film could otherwise run
    another 20-40 minutes single-threaded after being "disabled"). Distinct
    from a timeout/failure: the caller can tell the two apart by re-checking
    its own cancel condition after a None return, so a user-cancelled scan
    isn't marked as a permanent failure (it'll just be retried later)."""
    threads = BREAK_SCAN_THREADS if threads is None else max(0, int(threads))
    nice = BREAK_SCAN_NICE if nice is None else max(0, min(19, int(nice)))
    # threads>=1 caps both the decoder and the filter graph to that many
    # threads; threads==0 means "let ffmpeg use every core" (only for an idle
    # box — omit the caps entirely so nothing is throttled).
    thread_args = ["-threads", str(threads), "-filter_threads", str(threads)] if threads >= 1 else []
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        *thread_args,
        "-i", str(file_path),
        "-vf", f"blackdetect=d={BLACK_MIN_DURATION}:pic_th={BLACK_PIXEL_THRESHOLD}",
        "-af", f"silencedetect=n={SILENCE_THRESHOLD_DB}dB:d={SILENCE_MIN_DURATION}",
        "-f", "null", "-",
    ]
    # Drop this ffmpeg to a low scheduling priority in the child before exec, so
    # the OS hands CPU to mpv/playout first whenever they want it. Non-root can
    # only raise niceness (lower priority), which is exactly what we want.
    def _lower_priority():
        try:
            os.nice(nice)
        except Exception:  # noqa: BLE001 — best effort; never fail the scan over priority
            pass
    # Start the ffmpeg in its own session (== its own process group) so a
    # renice/kill hits the whole decode, and drive it via a poll loop rather
    # than a blocking run() — that's what lets us renice it mid-scan (yield_when)
    # and still enforce the hard timeout. stderr goes to a temp file so a full
    # pipe buffer can never deadlock the un-drained process while we poll.
    posix = os.name == "posix"
    preexec = _lower_priority if (nice and posix) else None
    try:
        # errors="replace": ffmpeg echoes the input's own metadata tags to
        # stderr, and plenty of scene rips carry Latin-1/CP1252 bytes there
        # (0xc1 and friends). The default UTF-8 text decode raised on errf.read()
        # below, which the poll loop's except turned into a None return -> the
        # film got marked break_scan_done+failed and never retried. We only regex
        # black_start/silence_start out, so replacement chars cost nothing.
        errf = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errf,
                                preexec_fn=preexec,
                                start_new_session=posix)
    except Exception as e:  # noqa: BLE001
        logger.error("Break detection failed to start for %s: %s", file_path, e)
        return None

    deadline = time.time() + timeout
    yielded = False
    try:
        while proc.poll() is None:
            if cancel_when is not None:
                try:
                    should_cancel = cancel_when()
                except Exception:  # noqa: BLE001
                    should_cancel = False
                if should_cancel:
                    if posix:
                        _renice_tree(proc.pid, 19)  # (harmless) in case kill races
                    proc.kill()
                    proc.wait()
                    logger.info("Break detection cancelled for %s", file_path)
                    return None
            if time.time() > deadline:
                if posix:
                    _renice_tree(proc.pid, 19)  # (harmless) in case kill races
                proc.kill()
                proc.wait()
                logger.warning("Break detection timed out (%ds) for %s", timeout, file_path)
                return None
            if not yielded and yield_when is not None:
                try:
                    should_yield = yield_when()
                except Exception:  # noqa: BLE001
                    should_yield = False
                if should_yield and posix:
                    _renice_tree(proc.pid, 19)
                    yielded = True
                    logger.info("Break scan yielding CPU to playout (reniced to 19): %s", file_path)
            time.sleep(0.5)
        errf.seek(0)
        stderr = errf.read()
    except Exception as e:  # noqa: BLE001
        logger.error("Break detection failed for %s: %s", file_path, e)
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        return None
    finally:
        errf.close()

    black_starts = [float(m) for m in re.findall(r"black_start:([\d.]+)", stderr)]
    silence_starts = [float(m) for m in re.findall(r"silence_start:\s*([\d.]+)", stderr)]

    candidates: List[Dict] = []
    for b in black_starts:
        near_silence = any(abs(b - s) <= CLUSTER_WINDOW for s in silence_starts)
        candidates.append({
            "time": round(b, 1),
            "confidence": HIGH_CONFIDENCE if near_silence else MED_CONFIDENCE,
            "kind": "black+silence" if near_silence else "black",
        })
    for s in silence_starts:
        if not any(abs(s - b) <= CLUSTER_WINDOW for b in black_starts):
            candidates.append({"time": round(s, 1), "confidence": LOW_CONFIDENCE, "kind": "silence"})

    candidates.sort(key=lambda c: c["time"])
    logger.info("Break detection on %s: %d candidates (%d black_starts, %d silence_starts)",
                file_path, len(candidates), len(black_starts), len(silence_starts))
    return candidates


# ------------------------------------------------------------------ crossfades
# Archive uploads often butt episodes together with a short CROSSFADE and no
# black or silence at all (e.g. the 1987 Coronation Street months, 2026-12-08),
# so detect_breaks finds nothing to snap a join to. A crossfade frame is a
# blend of the shots either side of it; a hard cut or camera move is not. On a
# tiny greyscale copy that is a cheap least-squares test per frame.
#
# Two patterns show up in practice: a SINGLE crossfade is an episode join; a
# PAIR ~5-15s apart is the mid-episode "End of Part One / Part Two" caption
# going in and out. Pairs are reported below MIN_SNAP_CONFIDENCE so the
# proposer never mistakes an ad-break caption for the end of an episode.
XFADE_FPS = 5
XFADE_W, XFADE_H = 32, 24
XFADE_SPAN = 3            # frames either side (0.6s at 5fps)
XFADE_MIN_CHANGE = 15.0   # mean abs grey difference across the span
XFADE_MIN_SCORE = 1.8     # blend fit vs. nearest-frame fit (a clear crossfade)
XFADE_WEAK_SCORE = 1.8    # = MIN: a fainter tier (1.4) was tried and pulled joins to wrong scenes (2026-12-08)
XFADE_PAIR_WINDOW = 15.0  # two crossfades this close = caption in/out
XFADE_EDGE_IGNORE = 60.0  # opening/closing titles fade about; ignore them


def detect_crossfades(file_path: str, timeout: int = 1800,
                      threads: Optional[int] = None, nice: Optional[int] = None) -> Optional[List[Dict]]:
    """Candidate episode joins from crossfades: [{time, confidence, kind}],
    or None if the decode failed. Throttled like detect_breaks."""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        logger.warning("Crossfade detection needs numpy — skipped")
        return []
    threads = BREAK_SCAN_THREADS if threads is None else max(0, int(threads))
    nice = BREAK_SCAN_NICE if nice is None else max(0, min(19, int(nice)))
    thread_args = ["-threads", str(threads), "-filter_threads", str(threads)] if threads >= 1 else []
    posix = os.name == "posix"

    def _lower_priority():
        try:
            os.nice(nice)
        except Exception:  # noqa: BLE001
            pass
    raw = tempfile.NamedTemporaryFile(suffix=".gray", delete=False)
    raw.close()
    try:
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *thread_args,
               "-i", str(file_path), "-an",
               "-vf", f"fps={XFADE_FPS},scale={XFADE_W}:{XFADE_H},format=gray",
               "-f", "rawvideo", raw.name]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    preexec_fn=_lower_priority if (nice and posix) else None,
                                    start_new_session=posix)
        except Exception as e:  # noqa: BLE001
            logger.error("Crossfade detection failed to start for %s: %s", file_path, e)
            return None
        deadline = time.time() + timeout
        while proc.poll() is None:
            if time.time() > deadline:
                proc.kill(); proc.wait()
                logger.warning("Crossfade detection timed out (%ds) for %s", timeout, file_path)
                return None
            time.sleep(0.5)
        if proc.returncode != 0:
            logger.warning("Crossfade decode failed for %s (rc=%s)", file_path, proc.returncode)
            return None
        a = np.fromfile(raw.name, np.uint8)
    finally:
        try:
            os.unlink(raw.name)
        except OSError:
            pass
    fsize = XFADE_W * XFADE_H
    n = a.size // fsize
    if n < 2 * XFADE_SPAN + 1:
        return []
    a = a[:n * fsize].reshape(n, fsize).astype(np.float32)
    k = XFADE_SPAN
    A, C, X = a[:-2 * k], a[2 * k:], a[k:-k]
    d = A - C
    change = np.abs(d).mean(1)
    alpha = np.clip(((X - C) * d).sum(1) / ((d * d).sum(1) + 1e-6), 0, 1)
    resid = np.abs(X - (alpha[:, None] * A + (1 - alpha[:, None]) * C)).mean(1)
    near = np.minimum(np.abs(X - A).mean(1), np.abs(X - C).mean(1))
    score = near / (resid + 1)
    ok = (change >= XFADE_MIN_CHANGE) & (alpha > 0.2) & (alpha < 0.8) & (score > XFADE_WEAK_SCORE)
    duration = n / XFADE_FPS
    hits: List[List[float]] = []
    for i in np.nonzero(ok)[0]:
        t = (i + k) / XFADE_FPS
        if t < XFADE_EDGE_IGNORE or t > duration - XFADE_EDGE_IGNORE:
            continue
        if hits and t - hits[-1][0] < 5.0:      # one event = local best within 5s
            if score[i] > hits[-1][1]:
                hits[-1] = [t, float(score[i])]
            continue
        hits.append([t, float(score[i])])
    out: List[Dict] = []
    for j, (t, sc) in enumerate(hits):
        paired = any(abs(t - u) <= XFADE_PAIR_WINDOW for u, _ in hits[:j] + hits[j + 1:])
        if paired:
            out.append({"time": round(t, 1), "confidence": 0.3, "kind": "crossfade pair (mid-episode break)"})
        else:
            conf = round(min(0.85, 0.55 + 0.1 * sc), 2) if sc > XFADE_MIN_SCORE else 0.6
            out.append({"time": round(t, 1), "confidence": conf,
                        "kind": "crossfade" if sc > XFADE_MIN_SCORE else "faint crossfade"})
    logger.info("Crossfade detection on %s: %d single, %d paired", file_path,
                sum(1 for c in out if "pair" not in c["kind"]),
                sum(1 for c in out if "pair" in c["kind"]))
    return out


# --------------------------------------------------------------------- leaders
# How far into a file a technical leader can possibly end. A VT clock runs
# ~30s and is followed by a short black; anything claiming to be a "leader"
# well beyond that is almost certainly programme content, and trimming it
# would cut the show.
LEADER_MAX_SECONDS = 120.0
# The leader must actually have something before the black, or there is
# nothing to trim — a file that merely opens on black is not a leader.
LEADER_MIN_SECONDS = 1.0
# A VT clock is tens of seconds of picture, then a real cut. These two floors
# are what stop the test firing on a film that merely opens with a silent
# distributor card and a flash of black.
LEADER_MIN_CONTENT_SECONDS = 5.0     # picture before the black
LEADER_MIN_BLACK_SECONDS = 1.5       # the cut itself
# Where in the black the suggested cut goes: this far BEFORE the black ends,
# never closer than LEADER_CUT_MIN_INTO_BLACK to where it began. The end of the
# black is where the picture is already coming up (the first frames of a fade
# still pass as black), so a cut there opens a fraction into the ident or the
# programme. Measured on the operator's own decisions (2026-12-13): of 9 cuts
# moved by hand out of 52 confirmed, 8 went back exactly 1.0s.
LEADER_CUT_BACK_SECONDS = 1.0
LEADER_CUT_MIN_INTO_BLACK = 0.3


def suggested_cut(black_start: float, black_end: float) -> float:
    """The cut a leader's black window suggests — see LEADER_CUT_BACK_SECONDS."""
    return round(min(black_end, max(black_start + LEADER_CUT_MIN_INTO_BLACK,
                                     black_end - LEADER_CUT_BACK_SECONDS)), 2)


# --- the facility switch ----------------------------------------------------
# One switch for the whole station, deliberately NOT per-channel: a leader is a
# property of the FILE (the tape it was dubbed from), not of who transmits it,
# and the sidecar it is recorded in is shared by every channel too. So this is
# an unqualified config path on purpose — cf. transcode_queue, which IS
# per-channel because "what this channel may put on air" genuinely differs.
#
# OFF by default, and off means off at both ends: nothing is scanned and
# nothing is trimmed. See [[splittable-config-read-unqualified]].
_LEADER_CONFIG_PATH = Path("config/leader_config.json")
LEADER_DEFAULTS = {"enabled": False}


def load_leader_config() -> dict:
    cfg = dict(LEADER_DEFAULTS)
    try:
        data = json.loads(_LEADER_CONFIG_PATH.read_text())
        for k in LEADER_DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001 — absent file = defaults = off
        pass
    cfg["enabled"] = bool(cfg.get("enabled"))
    return cfg


def save_leader_config(patch: dict) -> dict:
    cfg = load_leader_config()
    for k, v in (patch or {}).items():
        if k in LEADER_DEFAULTS:
            cfg[k] = v
    cfg["enabled"] = bool(cfg.get("enabled"))
    try:
        _LEADER_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _LEADER_CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save leader config: %s", e)
    return cfg


def leader_trimming_enabled() -> bool:
    """Whether the station is allowed to look for, or act on, leaders at all."""
    return bool(load_leader_config().get("enabled"))


def confirmed_leader_end(meta: Optional[Dict]) -> float:
    """Seconds to skip at the head of a file, per its metadata sidecar — 0.0
    unless a human has actually confirmed the boundary.

    THE CONFIRMATION IS NOT OPTIONAL. detect_leader cannot tell a VT clock
    from a film's silent distributor card (measured: On Safari's real Channel A
    clock and 4th Man Out's opening logo produce the same black+silence
    signature), and the cost of being wrong is a programme that silently
    starts late for ever, with nothing on screen to say why. So a detection
    is a suggestion and this is the only thing playout reads."""
    meta = meta or {}
    if not meta.get("leader_confirmed"):
        return 0.0
    try:
        end = float(meta.get("leader_end") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    # Same ceiling the detector works to: anything claiming to be a leader
    # beyond it is programme content, whoever confirmed it.
    if not (0.0 < end <= LEADER_MAX_SECONDS):
        return 0.0
    return end


# --- the review queue -------------------------------------------------------
# Same reasoning (and the same 90s cache) as episode_markers.pending_reviews:
# answering means parsing every sidecar in the mirror — thousands of them — and
# the browser polls it. Read from the sidecar mirror, so it answers with the
# shares unplugged.
_LEADER_QUEUE_TTL = 90.0
_leader_queue: Dict[str, object] = {"at": 0.0, "rows": None, "root": None}


def invalidate_leader_queue() -> None:
    """Forget the cached queue — called whenever a file's leader state changes,
    so confirming one removes it from the list at once, not in a minute."""
    _leader_queue["rows"] = None


def pending_leaders(root_dir: str = "metadata", force: bool = False,
                    roots: Optional[Dict[str, str]] = None) -> List[Dict]:
    """Files with a DETECTED but unconfirmed leader — the review queue.

    A detection nobody looks at is worse than none: the file reads as handled
    while still airing its VT clock. Rejected files are excluded (a re-scan
    would find the same black and ask the same question again) and so are
    confirmed ones (they are done)."""
    if (not force and _leader_queue["rows"] is not None and _leader_queue["root"] == root_dir
            and time.time() - float(_leader_queue["at"] or 0) < _LEADER_QUEUE_TTL):
        return _leader_queue["rows"]  # type: ignore[return-value]

    out: List[Dict] = []
    try:
        base = Path(root_dir)
        if not base.exists():
            return []
        for sidecar in base.rglob("*.json"):
            try:
                meta = json.loads(sidecar.read_text())
            except Exception:  # noqa: BLE001 — a corrupt sidecar isn't the queue's problem
                continue
            if not isinstance(meta, dict):
                continue
            detail = meta.get("leader_detail") or {}
            if not isinstance(detail, dict) or not detail.get("end"):
                continue
            if meta.get("leader_confirmed") or meta.get("leader_rejected"):
                continue
            path = detail.get("path")
            if not path:
                continue
            # The file's path is where its sidecar NOW sits, not what the
            # detection wrote down. Files moved together with their sidecars
            # (2026-12, programmes regrouped under Programmes/Channel B/…) kept
            # the old path in leader_detail, so their cards named a file that
            # was gone and every lookup by that path found no sidecar — "No
            # leader has been detected on this file yet" on 151 cards. The
            # sidecar's own position is authoritative (metadata_store keys it by
            # source + path relative to the source root); the stale copy is
            # corrected so frames, Trim and Disable all reach the right file.
            source = detail.get("source")
            try:
                rel = sidecar.relative_to(base)
                src_dir, rel_file = rel.parts[0], Path(*rel.parts[1:])
                root = (roots or {}).get(src_dir)
                if root and rel_file.suffix == ".json":
                    real = str(Path(root) / rel_file.with_suffix(""))
                    if real != path or source != src_dir:
                        logger.info("Leader queue: %s moved — was %s", real, path)
                        detail = {**detail, "path": real, "source": src_dir}
                        meta["leader_detail"] = detail
                        tmp = sidecar.with_name(sidecar.name + ".tmp")
                        tmp.write_text(json.dumps(meta, indent=2))
                        os.replace(tmp, sidecar)
                        path, source = real, src_dir
            except Exception:  # noqa: BLE001 — show the row as it was
                logger.debug("Leader queue: could not re-path %s", sidecar, exc_info=True)
            out.append({
                "source": source,
                "path": path,
                "title": meta.get("title") or Path(str(path)).stem,
                "end": detail.get("end"),
                "leader_seconds": detail.get("leader_seconds"),
                "confidence": detail.get("confidence"),
                "black": detail.get("black"),
                "detected_at": detail.get("detected_at"),
                "disabled": bool(meta.get("disabled")),
            })
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the leader review queue")
    # Longest leader first: a 30-second clock is the most obviously real, and
    # the most worth trimming.
    out.sort(key=lambda r: -(float(r.get("leader_seconds") or 0)))
    _leader_queue.update(at=time.time(), rows=out, root=root_dir)
    return out


def detect_leader(file_path: str, max_seconds: float = LEADER_MAX_SECONDS,
                  timeout: int = 180, threads: Optional[int] = None,
                  nice: Optional[int] = None) -> Optional[Dict]:
    """Where a technical leader (VT clock, colour bars, line-up card) ends.

    Returns {"end": seconds, "kind": "...", "black": [start, end]} or None when
    the file simply starts with its programme.

    THE BOUNDARY IS IN THE FIRST BLACK WINDOW, not "the first thing that looks
    like content" — a second before it ends (suggested_cut), so the kept part
    opens on black rather than on the ident already fading up. Measured on a
    real Channel A tape (On Safari S01E13):

        0.0 - 7.1   VT clock, silent      <- technical, never transmitted
        7.1 - 10.9  black + silence       <- the cut
        10.9 - ~18  Channel A rainbow ident     <- WAS transmitted; keep it
        ~18 -       programme

    Trimming to "where the programme starts" would have thrown the station
    ident away with the clock, and on a station built out of period continuity
    that ident is the point. So everything after the first black survives.

    Only the HEAD of the file is decoded — a leader is by definition at the
    front — so this costs seconds, unlike detect_breaks which has to read the
    whole file.

    Throttled the same way detect_breaks is (`threads` / `nice`, defaulting to
    one decoder thread at the gentlest OS priority). Seconds of ffmpeg is still
    ffmpeg, and this runs on the machine driving the live picture: a background
    job on this box pinned all four cores once already. ffmpeg's own -threads
    is advisory, so the niceness is what actually holds.
    """
    threads = BREAK_SCAN_THREADS if threads is None else max(0, int(threads))
    nice = BREAK_SCAN_NICE if nice is None else max(0, min(19, int(nice)))
    window = max(10.0, min(float(max_seconds), LEADER_MAX_SECONDS))
    cmd = ["ffmpeg", "-hide_banner", "-nostdin",
           "-t", f"{window:.0f}", "-i", file_path,
           "-vf", f"blackdetect=d=0.15:pix_th=0.10",
           "-af", f"silencedetect=n={SILENCE_THRESHOLD_DB}dB:d=0.3",
           "-f", "null", "-"]
    if threads >= 1:
        cmd[3:3] = ["-threads", str(threads), "-filter_threads", str(threads)]

    def _lower_priority():
        try:
            os.nice(nice)
        except Exception:  # noqa: BLE001 — best effort; never fail a scan over priority
            pass

    posix = os.name == "posix"
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              errors="replace",
                              preexec_fn=(_lower_priority if (nice and posix) else None))
    except subprocess.TimeoutExpired:
        logger.warning("Leader scan timed out on %s", file_path)
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("Leader scan failed on %s: %s", file_path, e)
        return None

    blacks = []
    for m in re.finditer(r"black_start:(\d+(?:\.\d+)?)\s+black_end:(\d+(?:\.\d+)?)",
                         proc.stderr or ""):
        blacks.append((float(m.group(1)), float(m.group(2))))
    if not blacks:
        return None
    silences = [float(m.group(1)) for m in
                re.finditer(r"silence_start:\s*(-?\d+(?:\.\d+)?)", proc.stderr or "")]
    # A technical leader is SILENT: the clock carries no sound (or only a cue
    # pip). Requiring silence from the very top is what separates a leader from
    # a programme that merely happens to fade through black early on — a drama
    # cold open does not start in silence.
    starts_silent = any(s <= 0.5 for s in silences)

    for start, end in blacks:
        if start < LEADER_MIN_SECONDS:
            continue              # opens on black: nothing in front to trim
        if end > window:
            break
        if not starts_silent:
            return None
        # A VT clock runs for tens of seconds and is followed by a real cut to
        # black. Without these two floors the test fires on any film that opens
        # with a silent distributor card: measured across ten files with no
        # leader at all, it claimed three — including a 1.25s black flash 1.7s
        # into Elvira, which would have trimmed the opening of the picture.
        if (end - start) < LEADER_MIN_BLACK_SECONDS:
            continue
        if start < LEADER_MIN_CONTENT_SECONDS:
            continue
        # Confidence, not a verdict. Nothing is trimmed on this say-so alone —
        # the operator confirms it against a thumbnail first, because the cost
        # of being wrong is a programme that silently starts late for ever.
        # NOT a claim about WHICH kind of leader this is. Black+silence cannot
        # tell a VT clock from a film's silent distributor card — measured:
        # On Safari's real Channel A clock and 4th Man Out's opening logo produce the
        # same signature, and only the picture tells them apart. Longer means
        # more likely to be a genuine leader, nothing more.
        conf = "high" if start >= 15.0 else "medium"
        return {"end": suggested_cut(start, end), "kind": "leader",
                "confidence": conf,
                "leader_seconds": round(start, 2),
                "black": [round(start, 2), round(end, 2)]}
    return None
