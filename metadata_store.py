"""Per-file metadata sidecars — the single source of truth for rating, tags,
break points, watershed, sequencing and branding hints (blueprint section 3.2).

Sidecars are NOT written next to the source media (which may live on a
read-only/network share) — they're mirrored locally under `root_dir`, keyed by
source name + the file's path relative to that source's configured directory.
This keeps the NAS untouched (same principle as the asset normalize cache) and
makes the mirror human-browsable (it shadows the source's folder structure).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# How long a folder's resolved (symlink-free) path is reused. See _real_file.
_DIR_REAL_TTL = 300.0
# Sidecar reads in flight at once when listing a source. They are network
# round trips (this machine's root filesystem is NFS), so they overlap well.
_LIST_WORKERS = 8

DEFAULT_WATERSHED = "any_time"

# Normalize media_sources.json "type" values to the blueprint's taxonomy.
_TYPE_ALIASES = {
    "program": "programme", "programs": "programme", "programme": "programme",
    "film": "film", "films": "film",
    "advert": "advert", "adverts": "advert",
    "ident": "ident", "idents": "ident",
    "bumper": "bumper", "bumpers": "bumper",
    "vo": "vo",
}


def normalize_type(t: Optional[str]) -> str:
    return _TYPE_ALIASES.get((t or "").lower(), t or "programme")


# Resolved library roots, briefly remembered. Resolving one is an lstat per
# path component over the NAS, and find_source_for_path did it for EVERY
# source on EVERY call: 947 lstats (~1-4s under load) for one Rundown. The
# roots are fixed config folders, so ten minutes is plenty fresh.
_ROOT_TTL = 600.0
_resolved_roots: Dict[str, tuple] = {}


def _resolved_root(root: str) -> Path:
    import time as _t
    hit = _resolved_roots.get(root)
    if hit and _t.monotonic() - hit[0] < _ROOT_TTL:
        return hit[1]
    real = Path(root).resolve()
    _resolved_roots[root] = (_t.monotonic(), real)
    return real


def find_source_for_path(sources: Dict[str, Dict[str, Any]], file_path: str) -> Optional[tuple]:
    """Reverse-lookup: given a file's absolute path and a MediaScanner-style
    sources dict, find which configured source it lives under. Returns
    (source_name, source_root) or None. Used where playout only has a bare
    file path and needs to find that file's metadata sidecar."""
    # Fast path, no I/O: a plain absolute path that sits textually under a
    # configured root (as every scheduled programme's does). Only a path that
    # matches nothing — a symlink, a relative path, a differently-spelt mount
    # — pays for resolving over the NAS.
    plain = os.path.normpath(os.path.abspath(str(file_path)))
    best = None
    for name, cfg in sources.items():
        root = cfg.get("path")
        if not root:
            continue
        r = os.path.normpath(str(root))
        if plain == r or plain.startswith(r.rstrip(os.sep) + os.sep):
            if best is None or len(root) > len(best[1]):
                best = (name, root)
    if best is not None:
        return best
    try:
        resolved = Path(file_path).resolve()
    except Exception:  # noqa: BLE001
        return None
    for name, cfg in sources.items():
        root = cfg.get("path")
        if not root:
            continue
        try:
            resolved.relative_to(_resolved_root(root))
        except (ValueError, OSError):
            continue
        if best is None or len(root) > len(best[1]):  # prefer the most specific match
            best = (name, root)
    return best


class MetadataStore:
    def __init__(self, root_dir: str = "metadata"):
        self.root_dir = Path(root_dir)
        # ("real"|"ls", folder) -> (when, value). See _real_file.
        self._dir_real: Dict[tuple, tuple] = {}
        self._dir_seen: Dict[str, int] = {}
        self._dir_lock = threading.Lock()     # guards _key_locks only, never held over I/O
        self._key_locks: Dict[tuple, threading.Lock] = {}

    # --- resolving paths cheaply -------------------------------------------
    # The sidecar for a file is keyed on its path RESOLVED (symlinks followed)
    # relative to its source's resolved root. Path.resolve() lstat()s every
    # component of a path, and each of those is a network round trip here: 29
    # of the 34 seconds it took to open a 2,132-file source in the Library. The
    # helpers below give exactly the same answer from cached folder listings.
    # Checked against Path.resolve() for all 3,604 files in the library on
    # 2026-12-11: identical. Anything they can't vouch for (a symlink, a name
    # the listing didn't have, '..') falls back to Path.resolve().

    def _cached(self, key: tuple, make):
        hit = self._dir_real.get(key)
        if hit is None or time.monotonic() - hit[0] > _DIR_REAL_TTL:
            # One filler per folder: ensure_for_list reads in parallel, and
            # without this every worker that reached a new folder at the same
            # moment listed and resolved it again for itself. Per folder, not
            # one lock for all, so a stalled mount only holds up threads that
            # wanted that same folder, never playout reading another source.
            with self._dir_lock:
                lock = self._key_locks.setdefault(key, threading.Lock())
            with lock:
                hit = self._dir_real.get(key)
                if hit is None or time.monotonic() - hit[0] > _DIR_REAL_TTL:
                    hit = (time.monotonic(), make())
                    self._dir_real[key] = hit
        return hit[1]

    def _listing(self, folder: str):
        """(names, symlink names) in a folder, or None if it can't be listed."""
        def make():
            try:
                with os.scandir(folder) as it:
                    names, links = set(), set()
                    for e in it:
                        names.add(e.name)
                        if e.is_symlink():
                            links.add(e.name)
                    return names, links
            except OSError:
                return None
        return self._cached(("ls", folder), make)

    def _real_dir(self, folder: str) -> Path:
        return self._cached(("real", folder), lambda: self._resolve_folder(folder))

    def _resolve_folder(self, folder: str) -> Path:
        """A folder resolves to its parent's resolved path plus its name, unless
        it is itself a symlink, which the parent's listing says."""
        parent, name = os.path.split(folder)
        if not name or parent == folder or name in (".", ".."):
            return Path(folder).resolve()
        ls = self._listing(parent)
        if ls is None or name not in ls[0] or name in ls[1]:
            return Path(folder).resolve()
        return self._real_dir(parent) / name

    def _is_link(self, folder: str, name: str, full: str) -> bool:
        """Is this file a symlink? A film library keeps one film per folder, so
        listing a folder for the sake of one file costs more than one lstat:
        list it only from the second file asked about in it."""
        if self._dir_real.get(("ls", folder)) is None:
            seen = self._dir_seen.get(folder, 0)
            self._dir_seen[folder] = seen + 1
            if not seen:
                return os.path.islink(full)
        ls = self._listing(folder)
        if ls is None or name not in ls[0]:
            return os.path.islink(full)
        return name in ls[1]

    def _real_file(self, file_path: str) -> Path:
        """Path(file_path).resolve(), from the caches above."""
        p = os.path.abspath(file_path)
        folder, name = os.path.split(p)
        if not name or name in (".", "..") or ".." in Path(str(file_path)).parts:
            return Path(file_path).resolve()
        if self._is_link(folder, name, p):
            return Path(file_path).resolve()
        return self._real_dir(folder) / name

    def _sidecar_path(self, source_name: str, source_root: str, file_path: str) -> Path:
        try:
            rel = self._real_file(file_path).relative_to(self._real_dir(source_root))
        except ValueError:
            # File isn't under the configured source root (e.g. moved/relative
            # test paths) — fall back to a flat name. Collisions are rare.
            rel = Path(Path(file_path).name)
        return self.root_dir / source_name / rel.with_suffix(rel.suffix + ".json")

    def delete(self, source_name: str, source_root: str, file_path: str) -> None:
        """Remove an item's metadata sidecar (when its media file is deleted or
        moved out of the source). Best-effort."""
        p = self._sidecar_path(source_name, source_root, file_path)
        try:
            p.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not delete sidecar %s: %s", p, e)

    def load(self, source_name: str, source_root: str, file_path: str) -> Optional[Dict[str, Any]]:
        """Return the sidecar dict, or None if it doesn't exist yet."""
        p = self._sidecar_path(source_name, source_root, file_path)
        # Read and catch, rather than exists() then read: on a network
        # filesystem that is one round trip per file instead of two.
        try:
            return json.loads(p.read_text())
        except (FileNotFoundError, NotADirectoryError):
            return None
        except Exception as e:  # noqa: BLE001
            logger.warning("Bad metadata sidecar %s: %s", p, e)
            return None

    def save(self, source_name: str, source_root: str, file_path: str, data: Dict[str, Any]) -> bool:
        p = self._sidecar_path(source_name, source_root, file_path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            data = dict(data)
            data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            p.write_text(json.dumps(data, indent=2))
            return True
        except Exception as e:  # noqa: BLE001
            logger.error("Failed to save metadata sidecar %s: %s", p, e)
            return False

    def default_metadata(self, item: Dict[str, Any], source_type: str) -> Dict[str, Any]:
        """Build a fresh sidecar for a scanned item. Cheap — no ffprobe here,
        so creating defaults for a whole library scan stays fast; duration is
        filled in lazily elsewhere (schedule generation, normalize) and can be
        backfilled into the sidecar later via update()."""
        from playout.schedule_builder import clean_title  # lazy: avoid import cycles
        from series_info import parse_episode_info
        episode_info = parse_episode_info(item.get("filename", ""), item.get("path")) or {}
        return {
            "title": clean_title(item.get("filename", "")),
            "type": normalize_type(source_type),
            "rating": None,            # U / PG / 12 / 15 / 18, or None = unrated
            "watershed": DEFAULT_WATERSHED,
            "tags": [],
            "duration": item.get("duration"),
            "break_points": [],       # high-confidence detected break times (seconds)
            "break_points_detail": [],  # full detection output: [{time, confidence, kind}, ...]
            # TECHNICAL LEADER at the head of the file — a VT clock, colour
            # bars, a line-up card: engineering material that was never
            # transmitted and should not be now. `leader_end` is the END OF THE
            # FIRST BLACK, never "where the programme starts": on a real Channel A
            # tape the black is followed by the station's own rainbow ident,
            # which WAS transmitted and is the whole point of this station.
            #
            # Nothing is trimmed until `leader_confirmed` — break_detection
            # cannot tell a VT clock from a film's silent distributor card, and
            # a wrong trim makes a programme start late for ever with no
            # visible cause. `leader_scan_done` is the "we have looked" flag,
            # the same bookkeeping as break_scan_done: a file with no leader
            # must not be re-scanned on every tick.
            "leader_end": None,        # seconds to skip, once confirmed
            "leader_detail": None,     # full detector output: {end, kind, confidence, …}
            "leader_confirmed": False,  # a human has seen the frames and said yes
            "leader_scan_done": False,  # a leader scan has been ATTEMPTED
            # Seconds into THIS file a voice-over overlaid onto it should start
            # speaking (e.g. after an ident's music intro) — None = use the
            # playout default. Only meaningful for idents/bumpers/promos, but
            # not restricted to those types. See asset_pipeline.normalize_asset's
            # voiceover_start_offset / advert_planner._voiceover_cue.
            "voiceover_cue_seconds": None,
            # "always" forces subtitles on for this programme — for foreign-
            # language films, where the audio track can't be swapped because the
            # file only ships one. None/"auto" leaves the channel's own
            # subtitle setting alone, which is off by default.
            "subtitles": None,
            # One-line synopsis, from OMDb where enrichment could find one.
            # This is what stops continuity announcing a programme it knows
            # nothing about: given only a title, the LLM invents a premise —
            # "French Fields" became a tour of French vineyards, "Sarah
            # Millican: Home Bird" became bird-watching. Both models tried on
            # this station did it, so it is a grounding problem, not a model
            # size one. See playout/llm_script.programme_context.
            "plot": "",
            "thumbnail": None,
            "sequence": {},
            "branding": {},
            "notes": "",
            # Auto-detected from the filename (SxxEyy etc.) — None if this
            # doesn't look like part of a series. Editable, since detection
            # isn't perfect on messy torrent filenames.
            "series": episode_info.get("series"),
            "season": episode_info.get("season"),
            "episode": episode_info.get("episode"),
        }

    def get_or_create(self, source_name: str, source_root: str, item: Dict[str, Any],
                       source_type: str) -> Dict[str, Any]:
        """Load the sidecar for an item, creating it with defaults if missing.
        Never overwrites an existing sidecar — user/auto edits are preserved."""
        existing = self.load(source_name, source_root, item["path"])
        if existing is not None:
            return existing
        defaults = self.default_metadata(item, source_type)
        self.save(source_name, source_root, item["path"], defaults)
        return defaults

    def update(self, source_name: str, source_root: str, file_path: str,
               updates: Dict[str, Any]) -> Dict[str, Any]:
        """Shallow-merge `updates` into the existing (or default-empty) sidecar.

        Tags are folded onto the canonical taxonomy on the way in (see
        tag_taxonomy) so every write path — enrichment, hand edits, imports —
        lands consistent names, which is what makes browse/filter/scheduling by
        tag reliable. Bespoke tags that match nothing known pass through
        trimmed/lower-cased, so a series name or `itv_archive` is untouched."""
        if "tags" in updates:
            import tag_taxonomy
            tags = updates["tags"]
            updates = {**updates, "tags": tag_taxonomy.normalize_tags(
                tags if isinstance(tags, list) else [tags])}
        current = self.load(source_name, source_root, file_path) or {}
        current.update(updates)
        self.save(source_name, source_root, file_path, current)
        return current

    def ensure_for_list(self, source_name: str, source_root: str, source_type: str,
                        items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ensure every scanned item has a sidecar; return items merged with
        their metadata under an embedded 'metadata' key."""
        # In parallel: each sidecar is a separate network read, and one after
        # another they took seconds for a big source. Order is kept (map).
        def one(item):
            return {**item, "metadata": self.get_or_create(source_name, source_root, item, source_type)}
        if len(items) < 32:
            return [one(it) for it in items]
        with ThreadPoolExecutor(max_workers=_LIST_WORKERS) as pool:
            return list(pool.map(one, items))

    def ensure_thumbnail(self, source_name: str, source_root: str, file_path: str,
                         force: bool = False) -> Optional[str]:
        """Generate (if missing, or if `force`) a thumbnail for one file and
        record its path in the sidecar. Returns the thumbnail path (relative,
        suitable for serving) or None on failure."""
        from thumbnails import generate_thumbnail, thumbnail_path

        from thumbnails import THUMBNAIL_FRACTION

        out = thumbnail_path(source_name, source_root, file_path)
        if force or not out.exists():
            entry = self.load(source_name, source_root, file_path) or {}
            # Honour a frame the operator picked by hand. Without this, any
            # forced regenerate — a re-scan, a "refresh thumbnail" — quietly
            # threw the choice away and went back to the 10% grab that was
            # rejected in the first place.
            try:
                fraction = float(entry.get("chosen_thumbnail_fraction", THUMBNAIL_FRACTION))
            except (TypeError, ValueError):
                fraction = THUMBNAIL_FRACTION
            if not generate_thumbnail(file_path, out, duration=entry.get("duration"),
                                      fraction=fraction):
                return None
        rel = str(out)
        self.update(source_name, source_root, file_path, {"thumbnail": rel})
        return rel

    # --- multi-episode files ------------------------------------------------
    # One recording holding several episodes. The windows live here beside
    # everything else about the file; see episode_markers for the model and
    # why they are windows rather than synthetic paths.

    def mark_multi_episode(self, source_name: str, source_root: str, file_path: str,
                           expected_minutes: float) -> Dict[str, Any]:
        """Flag a file as holding several episodes of roughly `expected_minutes`
        each. Puts it in the queue for detection; changes nothing schedulable."""
        import episode_markers as em
        block = {
            "state": em.STATE_NEEDS_SCAN,
            "expected_minutes": float(expected_minutes),
            "source": source_name,
            "path": file_path,
            "marked_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.update(source_name, source_root, file_path, {"multi_episode": block})
        em.invalidate()
        return block

    def save_episode_proposal(self, source_name: str, source_root: str, file_path: str,
                              episodes: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Record proposed windows and put the file in the REVIEW queue.
        Deliberately does not confirm: a proposal has never been looked at, and
        scheduling from one would put a guess on air."""
        import episode_markers as em
        meta = self.load(source_name, source_root, file_path) or {}
        block = dict(meta.get("multi_episode") or {})
        block.update({"state": em.STATE_PROPOSED, "source": source_name, "path": file_path,
                      "detected_at": datetime.now().isoformat(timespec="seconds")})
        self.update(source_name, source_root, file_path,
                    {"multi_episode": block, "episodes": list(episodes)})
        em.invalidate()
        return block

    def confirm_episodes(self, source_name: str, source_root: str, file_path: str,
                         episodes: Optional[List[Dict[str, Any]]] = None,
                         duration: Optional[float] = None) -> List[str]:
        """Approve the windows (optionally replacing them with the operator's
        edits). Returns a list of problems — non-empty means NOTHING was
        confirmed, because these become schedulable items and an overlapping or
        zero-length one is a fault a viewer sees."""
        import episode_markers as em
        meta = self.load(source_name, source_root, file_path) or {}
        eps = list(episodes if episodes is not None else (meta.get("episodes") or []))
        problems = em.validate(eps, duration or meta.get("duration"))
        if problems:
            return problems
        block = dict(meta.get("multi_episode") or {})
        block.update({"state": em.STATE_CONFIRMED, "source": source_name, "path": file_path,
                      "confirmed_at": datetime.now().isoformat(timespec="seconds")})
        self.update(source_name, source_root, file_path,
                    {"multi_episode": block, "episodes": eps})
        em.invalidate()
        return []

    def clear_multi_episode(self, source_name: str, source_root: str, file_path: str) -> None:
        """Forget it is multi-episode — back to an ordinary single file."""
        self.update(source_name, source_root, file_path,
                    {"multi_episode": None, "episodes": []})
        import episode_markers as em
        em.invalidate()

    # --- technical leaders (VT clock / bars / line-up card) -----------------
    # Detection is a SUGGESTION; these three write what playout is allowed to
    # act on. See metadata defaults above and break_detection.detect_leader.

    def save_leader_scan(self, source_name: str, source_root: str, file_path: str,
                         result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Record what a leader scan found (or that it found nothing).

        Deliberately never writes `leader_confirmed`: that field belongs to the
        operator alone, and a re-scan must not be able to un-confirm — or worse
        confirm — a boundary behind their back."""
        import break_detection as bd
        updates: Dict[str, Any] = {"leader_scan_done": True}
        if result:
            detail = dict(result)
            # Carried so the review queue can name the file without the shares
            # — same trick as multi_episode's own source/path.
            detail.update({"source": source_name, "path": file_path,
                           "detected_at": datetime.now().isoformat(timespec="seconds")})
            updates["leader_end"] = float(result.get("end") or 0.0)
            updates["leader_detail"] = detail
        else:
            updates["leader_end"] = None
            updates["leader_detail"] = None
        self.update(source_name, source_root, file_path, updates)
        bd.invalidate_leader_queue()
        return updates

    def confirm_leader(self, source_name: str, source_root: str, file_path: str,
                       end: Optional[float] = None) -> Optional[str]:
        """Approve a leader boundary so playout actually trims to it. Returns a
        problem in words, or None on success — nothing is written on a problem,
        because this is the one field that changes what goes on air."""
        import break_detection as bd
        meta = self.load(source_name, source_root, file_path) or {}
        try:
            value = float(end if end is not None else (meta.get("leader_end") or 0.0))
        except (TypeError, ValueError):
            return "That is not a number of seconds."
        if value <= 0:
            return "There is no detected leader on this file to confirm."
        if value > bd.LEADER_MAX_SECONDS:
            return (f"{value:.0f}s is past the {bd.LEADER_MAX_SECONDS:.0f}s a leader can "
                    "run to — that would cut into the programme.")
        duration = meta.get("duration")
        try:
            duration = float(duration) if duration else 0.0
        except (TypeError, ValueError):
            duration = 0.0
        if duration and value >= duration - 60:
            return "That is at (or past) the end of the file, not a leader at its head."
        self.update(source_name, source_root, file_path, {
            "leader_end": round(value, 2), "leader_confirmed": True,
            "leader_confirmed_at": datetime.now().isoformat(timespec="seconds"),
        })
        bd.invalidate_leader_queue()
        return None

    def reject_leader(self, source_name: str, source_root: str, file_path: str) -> None:
        """"That is not a leader" — nothing is trimmed, and the file leaves the
        review queue without becoming a candidate for re-scanning (the scan
        would find the same black and ask again)."""
        import break_detection as bd
        self.update(source_name, source_root, file_path, {
            "leader_end": None, "leader_confirmed": False,
            "leader_rejected": True, "leader_scan_done": True,
        })
        bd.invalidate_leader_queue()

    def thumbnail_candidates(self, source_name: str, source_root: str, file_path: str,
                             force: bool = False):
        """The frames on offer for one file — [(fraction, relative path), …].
        Generates them if they aren't already sitting there. Records nothing:
        looking is not choosing."""
        from thumbnails import generate_candidates, thumbnail_path

        base = thumbnail_path(source_name, source_root, file_path)
        duration = (self.load(source_name, source_root, file_path) or {}).get("duration")
        return [(f, str(p)) for f, p in
                generate_candidates(file_path, base, duration=duration, force=force)]

    def choose_thumbnail(self, source_name: str, source_root: str, file_path: str,
                         fraction: float) -> Optional[str]:
        """Commit one of the offered frames as this file's thumbnail.

        The chosen frame is re-grabbed at FULL width rather than promoting the
        chooser's 320px copy — that copy is sized for a strip, and the promo
        card's poster panel would show it soft. `chosen_thumbnail_fraction` is
        recorded so a later re-scan can reproduce the operator's choice instead
        of silently reverting to 10%."""
        from thumbnails import clear_candidates, generate_thumbnail, thumbnail_path

        out = thumbnail_path(source_name, source_root, file_path)
        duration = (self.load(source_name, source_root, file_path) or {}).get("duration")
        if not generate_thumbnail(file_path, out, duration=duration, fraction=fraction):
            return None
        clear_candidates(out)
        rel = str(out)
        self.update(source_name, source_root, file_path,
                    {"thumbnail": rel, "chosen_thumbnail_fraction": round(float(fraction), 4)})
        return rel
