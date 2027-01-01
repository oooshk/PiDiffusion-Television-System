import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any
import os

from metadata_store import MetadataStore

logger = logging.getLogger(__name__)

SUPPORTED_VIDEO_FORMATS = {'.mp4', '.mkv', '.avi', '.mov', '.flv', '.wmv', '.webm', '.m4v'}
SUPPORTED_AUDIO_FORMATS = {'.mp3', '.aac', '.wav', '.flac', '.m4a', '.ogg'}

# Scanning a large NAS share recursively over SMB is slow (~tens of seconds), so
# results are cached to disk and reused across restarts until the TTL expires or
# the user forces a rescan ("Scan Media", or a single source's own rescan
# button). There's no cheap way to detect new/removed files without walking
# the tree (the same "slow" work caching exists to avoid), so this is a
# straight time-based tradeoff — short enough that new files don't sit
# unindexed for long, long enough that the Library tab doesn't re-hit a slow
# NAS share on every page view. Was 6 hours; that meant files added to an
# already-scanned source could go unindexed for most of a day.
SCAN_CACHE_DIR = Path('cache/media_scan')
# 2026-12-15: a day. At half an hour the converter (which builds a fresh
# scanner on every 10-minute check) walked the whole film and programme
# library over the NAS ~48 times a day, one of them landing on a junction.
# New files are picked up by the moves that put them there (delete/move/
# split/trim and filing downloads all rescan their source) and by the manual
# Rescan in the Library tab.
SCAN_TTL_SECONDS = 24 * 60 * 60


class MediaScanner:
    """Discovers media files from configured directories with broadcast rule filtering."""

    def __init__(self, media_sources_path: str, metadata_store: Optional[MetadataStore] = None):
        """Initialize media scanner with source config."""
        self.media_sources_path = Path(media_sources_path)
        self.sources = self._load_sources()
        self.media_cache = {}
        self.metadata_store = metadata_store or MetadataStore()
        # Paths marked `disabled` in their metadata (per source), cached so the
        # playout hot path doesn't re-read every sidecar. Invalidated on edit.
        self._disabled_cache: Dict[str, set] = {}
        # source name -> (checked_at, readable). See _source_readable.
        self._readable_cache: Dict[str, tuple] = {}

    def disabled_paths(self, source_name: str) -> set:
        """Set of file paths in `source_name` flagged `disabled` in their
        metadata sidecar — excluded from broadcast. Built once per source
        (reads the sidecars via get_items_with_metadata) then cached; cleared
        by invalidate_disabled when an item is enabled/disabled."""
        if source_name not in self._disabled_cache:
            try:
                self._disabled_cache[source_name] = {
                    it["path"] for it in self.get_items_with_metadata(source_name)
                    if (it.get("metadata") or {}).get("disabled")
                }
            except Exception:  # noqa: BLE001
                self._disabled_cache[source_name] = set()
        return self._disabled_cache[source_name]

    def invalidate_disabled(self, source_name: Optional[str] = None) -> None:
        """Drop the disabled-paths cache (a whole source, or all) after an edit,
        and rebuild it in the background: built cold on demand it cost up to
        35s, and the demand was usually a junction with the screen blank."""
        if source_name is None:
            self._disabled_cache.clear()
        else:
            self._disabled_cache.pop(source_name, None)
        self.warm_disabled_async(None if source_name is None else [source_name])

    def warm_disabled_async(self, names: Optional[List[str]] = None) -> None:
        """Queue sources for a background rebuild of their disabled set.
        ONE worker at a time: each rebuild realpath()s every file over the
        NAS, and a thread per call (229 title edits in a row, 2026-12-08)
        stacked 228 walkers that starved the CIFS mount of credits and
        froze the station. Repeat requests for a queued source coalesce."""
        import threading
        if not hasattr(self, "_warm_lock"):
            self._warm_lock = threading.Lock()
            self._warm_pending: List[str] = []
            self._warm_running = False
        with self._warm_lock:
            for n in (names or list(self.sources)):
                if n not in self._warm_pending:
                    self._warm_pending.append(n)
            if self._warm_running:
                return
            self._warm_running = True

        def _work():
            while True:
                with self._warm_lock:
                    if not self._warm_pending:
                        self._warm_running = False
                        return
                    n = self._warm_pending.pop(0)
                try:
                    self.disabled_paths(n)
                except Exception:  # noqa: BLE001
                    pass
        threading.Thread(target=_work, daemon=True, name="disabled-warm").start()

    def _load_sources(self) -> Dict[str, Dict[str, Any]]:
        """Load media sources configuration."""
        try:
            with open(self.media_sources_path, 'r') as f:
                data = json.load(f)
                return {source['name']: source for source in data.get('sources', [])}
        except Exception as e:
            logger.error(f"Failed to load media sources: {e}")
            return {}

    def scan_all(self, force: bool = False) -> Dict[str, List[Dict[str, Any]]]:
        """Scan all enabled media sources."""
        all_media = {}
        for source_name, source_config in self.sources.items():
            if source_config.get('enabled', True):
                all_media[source_name] = self.scan_source(source_name, force=force)
        return all_media

    def _scan_cache_file(self, source_name: str) -> Path:
        return SCAN_CACHE_DIR / f"{source_name}.json"

    def _load_scan_cache(self, source_name: str, path: str) -> Optional[List[Dict[str, Any]]]:
        f = self._scan_cache_file(source_name)
        if not f.exists():
            return None
        try:
            data = json.loads(f.read_text())
            if data.get('path') != str(path):
                return None
            if time.time() - data.get('scanned_at', 0) > SCAN_TTL_SECONDS:
                return None
            return data.get('files', [])
        except Exception:
            return None

    def _save_scan_cache(self, source_name: str, path: str, files: List[Dict[str, Any]]):
        try:
            SCAN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            self._scan_cache_file(source_name).write_text(
                json.dumps({'path': str(path), 'scanned_at': time.time(), 'files': files}))
        except Exception as e:
            logger.warning(f"Could not write scan cache for {source_name}: {e}")

    # How long a source's "can I read it?" answer is reused. scan_source is on
    # the playout hot path (get_random_from_source, every advert pick), where
    # it used to return from the in-memory cache without touching the share at
    # all. Re-stat'ing the mount on every one of those calls would be a
    # needless cost on a healthy share and a 3-second stall per call on a sick
    # one — the exact failure duration_cache's bounded stat exists to avoid.
    # Short enough that an outage still surfaces within one scan cycle, which
    # is all the alarm needs.
    _READABLE_TTL_SECONDS = 60.0

    def _source_readable(self, source_name: str, path: str, force: bool = False) -> bool:
        """Whether `path` is there right now, from a short-lived memo.

        Only a genuinely MISSING path counts as unavailable. A share that is
        alive but too busy to answer within the bound is still a real library
        and is served normally — refusing to list it would turn "the NAS is
        working hard" into "the station has no programmes", which is the fault
        this check exists to prevent, not to cause. See
        duration_cache.path_state.

        `force` (an operator-driven rescan) always asks the share directly —
        that is someone standing in front of the Library UI wanting the truth,
        not a background caller wanting speed."""
        import duration_cache
        now = time.time()
        if not force:
            seen_at, ok = self._readable_cache.get(source_name, (0.0, None))
            if ok is not None and (now - seen_at) < self._READABLE_TTL_SECONDS:
                return ok
        state = duration_cache.path_state(path)
        if state == "stalled":
            logger.warning(
                "Media source '%s' (%s) did not answer within the stat bound — the "
                "share is alive but slow (busy, or disks spinning up). Treating it as "
                "present; if this persists the mount is worth a look.",
                source_name, path)
        ok = state != "missing"
        self._readable_cache[source_name] = (now, ok)
        return ok

    def unavailable_sources(self, refresh: bool = False) -> List[Dict[str, str]]:
        """Enabled media sources that cannot be read right now, as
        [{"name":..., "path":...}, ...]. Empty is the healthy answer.

        The station had no way to ask this question until 2026-11-10, which is
        how two dead library sources went unnoticed for six days — every
        symptom reached the viewer (compressed listings, filler, an afternoon
        of closedown) before anybody could see the cause.

        `refresh=False` answers from the same short-lived memo scan_source
        uses, so a status endpoint polled every few seconds costs nothing and,
        crucially, cannot block behind a stalled mount. Pass True only from a
        background caller that can afford to wait on the shares."""
        out: List[Dict[str, str]] = []
        for name, src in self.sources.items():
            if not src.get('enabled', True):
                continue
            path = src.get('path') or ''
            if not self._source_readable(name, path, force=refresh):
                out.append({'name': name, 'path': path})
        return out

    def scan_source(self, source_name: str, force: bool = False) -> List[Dict[str, Any]]:
        """Scan a media source directory, using the in-memory/disk cache unless forced."""
        source = self.sources.get(source_name)
        if not source:
            logger.warning(f"Source not found: {source_name}")
            return []

        if not source.get('enabled', True):
            return []

        # IS THE SOURCE ACTUALLY THERE? Asked FIRST, before any cache is
        # served. Until 2026-11-10 this check came last, so when the NAS's
        # automount died on Nov 4 both library sources kept serving their disk
        # scan caches — a full listing of files that could not be opened — to
        # every caller including the nightly rebuild. Six days of schedules
        # were built out of ghosts. A source that cannot be read has no
        # listing, cached or otherwise.
        #
        # Bounded stat, not Path.exists(): a STALLED mount would otherwise hang
        # whichever thread asked, and that includes playout's.
        if not self._source_readable(source_name, source['path'], force=force):
            logger.error(
                "Media source '%s' is unavailable: %s cannot be read. Is the NAS "
                "mounted? Serving NO files for it — a schedule built from a stale "
                "listing of unplayable files is worse than one built without it.",
                source_name, source['path'])
            # The scan cache is deliberately LEFT ON DISK. It is wanted again,
            # intact, the moment the mount comes back; deleting it here would
            # turn a five-minute outage into a full rescan of the library.
            self.media_cache.pop(source_name, None)
            return []

        if not force:
            if source_name in self.media_cache:
                return self.media_cache[source_name]
            cached = self._load_scan_cache(source_name, source['path'])
            if cached is not None:
                logger.info(f"Loaded {source_name} from scan cache ({len(cached)} files)")
                self.media_cache[source_name] = cached
                return cached

        path = Path(source['path'])

        media_list = []
        recursive = source.get('recursive', True)

        try:
            pattern = '**/*' if recursive else '*'

            # Same de-duplication as _count_video_files, and here it matters
            # more than a wrong number on a screen: a listing that re-serves an
            # entry (a loaded CIFS share restarting its enumeration) would put
            # the SAME advert or programme into the library twice, making it
            # twice as likely to be drawn for a break — and the duplicate is
            # then persisted into the scan cache, so it outlives the glitch that
            # caused it. A file is one item however many times the share
            # mentions it.
            seen_paths: set = set()
            duplicates = 0

            for file_path in path.glob(pattern):
                # Hidden names are never library items: the converter writes
                # its half-made output as ".<name>.transcoding.mp4" beside the
                # original, and listing that put an unplayable partial into
                # Films (and had the thumbnailer fail on it every few minutes,
                # 1,125 times on 2026-12-15 alone).
                if any(part.startswith('.') for part in file_path.relative_to(path).parts):
                    continue
                if file_path.is_file():
                    key = str(file_path)
                    if key in seen_paths:
                        duplicates += 1
                        continue
                    seen_paths.add(key)
                    media_item = self._get_media_info(file_path, source)
                    if media_item:
                        media_list.append(media_item)

            if duplicates:
                logger.warning("Scanning %s: the directory listing returned %d repeated entr%s "
                               "— counted once each. This usually means the share was busy; "
                               "if it persists, the mount is worth a look.",
                               source_name, duplicates, "y" if duplicates == 1 else "ies")
            logger.info(f"Scanned {source_name}: found {len(media_list)} files")
            self.media_cache[source_name] = media_list
            self._save_scan_cache(source_name, source['path'], media_list)
            return media_list

        except Exception as e:
            logger.error(f"Error scanning source {source_name}: {e}")
            return []

    @staticmethod
    def _folder_rules(source: Dict[str, Any]) -> List[tuple]:
        """(folder, tags) pairs from a source's `folder_tags`."""
        return [
            (str(e.get('path') or '').rstrip('/'), [t for t in (e.get('tags') or []) if t])
            for e in (source.get('folder_tags') or [])
            if isinstance(e, dict) and e.get('path') and e.get('tags')
        ]

    @classmethod
    def inherited_tags(cls, source: Dict[str, Any], path: str) -> List[str]:
        """The tags a file inherits without its own sidecar saying so: the
        source's own `tags`, plus every `folder_tags` entry whose folder holds
        the file (nested folders accumulate). The ONE place this is worked
        out, so the library listing, the per-item lookup and the bare-path
        lookup cannot disagree about what a file is tagged."""
        out = list(source.get('tags') or [])
        p = str(path or '')
        for base, btags in cls._folder_rules(source):
            if base and p.startswith(base + '/'):
                out += [t for t in btags if t not in out]
        return out

    def get_items_with_metadata(self, source_name: str, force: bool = False) -> List[Dict[str, Any]]:
        """Scanned items for a source, each joined with its metadata sidecar
        (created with defaults on first request). Kept separate from
        scan_source so the playout hot path (get_random_from_source, etc.)
        never pays the sidecar-read cost — only callers that actually need
        metadata (directory browser, schedule generation) do.

        A source's own `tags` (config/media_sources.json) are unioned into
        every item's tags here, at read time — so tagging a whole directory
        (e.g. "local news" -> ["local_news"]) covers every file under it
        without a per-file sidecar edit, and works retroactively for files
        scanned/tagged before the source-level tag was ever set.

        `folder_tags` does the same for SUBFOLDERS of a recursive source —
        [{"path": "<folder>", "tags": [...]}, ...] — so one source holding a
        whole library can still tag "Catchphrase" as a quiz and "Childrens" as
        children without splitting each one out into its own source entry just
        to carry a tag. Every entry whose path contains the file applies, so
        nested folders accumulate rather than overriding one another."""
        source = self.sources.get(source_name)
        if not source:
            return []
        items = self.scan_source(source_name, force=force)
        merged = self.metadata_store.ensure_for_list(
            source_name, source['path'], source.get('type', 'programme'), items)
        if source.get('tags') or self._folder_rules(source):
            for it in merged:
                meta = it.get('metadata') or {}
                tags = list(meta.get('tags') or [])
                extra = self.inherited_tags(source, it.get('path'))
                for t in extra:
                    if t not in tags:
                        tags.append(t)
                meta['tags'] = tags
                it['metadata'] = meta
        return merged

    def _get_media_info(self, file_path: Path, source: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Extract media information from file."""
        suffix = file_path.suffix.lower()

        # Check if file is supported format
        if suffix not in SUPPORTED_VIDEO_FORMATS and suffix not in SUPPORTED_AUDIO_FORMATS:
            return None

        try:
            stat = file_path.stat()
            return {
                'path': str(file_path),
                'filename': file_path.name,
                'source': source['name'],
                'type': source['type'],
                'duration': source.get('duration', None),  # Override if specified in config
                'size': stat.st_size,
                'modified': stat.st_mtime,
                'format': suffix[1:],  # Remove leading dot
            }
        except Exception as e:
            logger.warning(f"Failed to get info for {file_path}: {e}")
            return None

    def is_broadcast_eligible(self, media_item: Dict[str, Any], current_time: datetime = None,
                            current_day: str = None) -> bool:
        """Check if media item is eligible to broadcast based on rules."""
        if current_time is None:
            current_time = datetime.now()
        if current_day is None:
            days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
            current_day = days[current_time.weekday()]

        source_name = media_item.get('source')
        source = self.sources.get(source_name)

        if not source:
            return True  # If source not found, allow playback

        # An item the user has disabled in the Library never airs.
        if media_item.get('path') in self.disabled_paths(source_name):
            return False

        # Seasonal-only content (a season ticked "only air during this
        # season") stays off air outside its dates. (2026-12-02)
        try:
            import seasons
            hidden = seasons.hidden_tags(current_time.date())
            if hidden and (hidden & {t.lower() for t in self._item_tags(source_name, media_item)}):
                return False
        except Exception:  # noqa: BLE001 — never lose the library over this
            pass

        rules = source.get('broadcast_rules', {})

        # Check exclude_dates
        exclude_dates = rules.get('exclude_dates', [])
        date_str = current_time.strftime('%Y-%m-%d')
        if date_str in exclude_dates:
            return False

        # Check day restrictions
        allowed_days = rules.get('days', [])
        if allowed_days and current_day not in allowed_days:
            return False

        # Check time windows
        time_windows = rules.get('time_windows', [])
        if time_windows:
            current_hour = current_time.hour + current_time.minute / 60
            in_window = False
            for window in time_windows:
                try:
                    start, end = window.split('-')
                    start_hour = int(start.split(':')[0]) + int(start.split(':')[1]) / 60
                    end_hour = int(end.split(':')[0]) + int(end.split(':')[1]) / 60
                    if start_hour <= current_hour < end_hour:
                        in_window = True
                        break
                except:
                    continue
            if not in_window:
                return False

        return True

    def get_eligible(self, source_name: str, current_time: datetime = None,
                     current_day: str = None, content_kind: str = None) -> List[Dict[str, Any]]:
        """All broadcast-eligible media from a source right now — the full
        pool a caller can draw from (e.g. to rotate through fairly), as
        opposed to get_random_from_source's single uniform-random pick.

        `content_kind`, if given (one of seasons.ALL_KINDS, e.g. "idents"/
        "adverts"), applies any currently-active seasonal boost (see
        seasons.py) — narrows the pool toward seasonally-tagged items with
        that season's configured strength (e.g. Christmas idents in
        December). A no-op the ~300+ days a year nothing's active, and when
        `content_kind` isn't given at all (existing callers are unaffected)."""
        media_list = self.media_cache.get(source_name, self.scan_source(source_name))
        eligible = [m for m in media_list if self.is_broadcast_eligible(m, current_time, current_day)]
        if content_kind:
            import seasons
            boost_tags, strength = seasons.boost_tags_for(content_kind)
            eligible = self.boost_by_tags(source_name, eligible, boost_tags, strength)
        return eligible

    def _item_tags(self, source_name: str, item: Dict[str, Any]) -> set:
        """Tags for one already-scanned item: its metadata sidecar (if any,
        a single lightweight read — no ensure/create) plus the source's own
        directory-level tags, same union get_items_with_metadata does for a
        whole source list. Used by boost_by_tags, which only needs tags for
        a handful of already-eligible candidates, not the whole library."""
        # Cached: every advert-bag refill and seasonal ident draw asks this
        # for the WHOLE pool, and each answer is a sidecar read over NFS —
        # 549 of them was most of a 7s silent hold at a junction
        # (2026-12-02). Ten minutes is plenty fresh for season targeting.
        key = (source_name, item.get('path', ''))
        now = time.monotonic()
        cache = self.__dict__.setdefault('_tag_cache', {})
        hit = cache.get(key)
        if hit and now - hit[0] < 600:
            return hit[1]
        source = self.sources.get(source_name) or {}
        tags = set(self.inherited_tags(source, item.get('path', '')))
        sidecar = self.metadata_store.load(source_name, source.get('path', ''), item.get('path', ''))
        if sidecar:
            tags.update(sidecar.get('tags') or [])
        cache[key] = (now, tags)
        return tags

    def tags_for_path(self, abs_path: str) -> set:
        """Tags for an arbitrary absolute media path — finds which configured
        source it lives under (by path prefix) and unions that source's own
        tags with the item's metadata sidecar tags. Unlike _item_tags (which
        needs an already-scanned item dict), this works from a bare path, for
        callers that only have the file on disk (e.g. the currently-playing
        programme in direct_playout). Returns an empty set if it doesn't
        match any known source or carries no tags."""
        if not abs_path:
            return set()
        try:
            resolved = Path(abs_path).resolve()
        except Exception:
            return set()
        for name, source in self.sources.items():
            root = source.get('path')
            if not root:
                continue
            try:
                if resolved.is_relative_to(Path(root).resolve()):
                    tags = set(self.inherited_tags(source, abs_path))
                    sidecar = self.metadata_store.load(name, root, abs_path)
                    if sidecar:
                        tags.update(sidecar.get('tags') or [])
                    return tags
            except Exception:
                continue
        return set()

    def boost_by_tags(self, source_name: str, items: List[Dict[str, Any]],
                      boost_tags: List[str], strength: float) -> List[Dict[str, Any]]:
        """Narrow `items` to ones carrying any of `boost_tags`, with
        probability `strength` — same filter-then-choose shape as
        schedule_generator's existing title-bias/genre-mix bias. A no-op
        (returns `items` unchanged) when there's nothing to boost, or when
        narrowing would leave nothing."""
        if not boost_tags or strength <= 0 or not items:
            return items
        wanted = set(boost_tags)
        preferred = [it for it in items if wanted & self._item_tags(source_name, it)]
        if preferred:
            import random
            if random.random() < strength:
                return preferred
        return items

    def seasonal_mix(self, source_name: str, content_kind: str,
                     current_time: datetime = None, share_at_full: float = 0.3) -> List[Dict[str, Any]]:
        """Eligible items from `source_name` PLUS every other source of the
        same type whose own tags match a season active at `current_time`
        (e.g. "Christmas Adverts"), with the seasonal items repeated so they
        make up about share_at_full x strength of draws — a weighted MIX for
        a rotation bag, never only the seasonal items. (2026-12-02)"""
        import seasons
        when = current_time or datetime.now()
        pool = list(self.get_eligible(source_name, when) or [])
        tags, strength = seasons.boost_tags_for(content_kind, when.date())
        if not tags or strength <= 0:
            return pool
        wanted = set(tags)
        stype = (self.sources.get(source_name) or {}).get("type")
        preferred = [i for i in pool if wanted & self._item_tags(source_name, i)]
        seen = {i.get("path") for i in pool}
        for name, src in self.sources.items():
            if name == source_name or not stype or src.get("type") != stype:
                continue
            if not (wanted & set(src.get("tags") or [])):
                continue
            for it in self.get_eligible(name, when) or []:
                if it.get("path") and it.get("path") not in seen:
                    seen.add(it.get("path"))
                    pool.append(it)
                    preferred.append(it)
        n_s, n_o = len(preferred), len(pool) - len(preferred)
        if n_s and n_o:
            share = min(0.6, share_at_full * strength)
            extra = int(round(share * n_o / (1.0 - share) / n_s)) - 1
            if extra > 0:
                pool.extend(preferred * extra)
        return pool

    def get_random_from_source(self, source_name: str, current_time: datetime = None,
                              current_day: str = None, content_kind: str = None) -> Optional[Dict[str, Any]]:
        """Get random eligible media from source. `content_kind` — see
        get_eligible."""
        eligible = self.get_eligible(source_name, current_time, current_day, content_kind)

        if not eligible:
            logger.warning(f"No eligible media in {source_name}")
            return None

        import random
        return random.choice(eligible)

    def get_source_info(self, source_name: str) -> Optional[Dict[str, Any]]:
        """Get source configuration."""
        return self.sources.get(source_name)

    def update_sources(self) -> bool:
        """Reload media sources configuration."""
        self.sources = self._load_sources()
        self.media_cache.clear()
        return bool(self.sources)

    def add_source(self, source_config: Dict[str, Any]) -> bool:
        """Add new media source."""
        name = source_config.get('name')
        if not name:
            return False

        self.sources[name] = source_config

        # Save to file
        try:
            with open(self.media_sources_path, 'r') as f:
                data = json.load(f)

            data['sources'] = list(self.sources.values())

            with open(self.media_sources_path, 'w') as f:
                json.dump(data, f, indent=2)

            return True
        except Exception as e:
            logger.error(f"Failed to save media sources: {e}")
            return False

    def remove_source(self, source_name: str) -> bool:
        """Remove media source."""
        if source_name not in self.sources:
            return False

        del self.sources[source_name]
        if source_name in self.media_cache:
            del self.media_cache[source_name]

        # Save to file
        try:
            with open(self.media_sources_path, 'r') as f:
                data = json.load(f)

            data['sources'] = [s for s in data.get('sources', []) if s['name'] != source_name]

            with open(self.media_sources_path, 'w') as f:
                json.dump(data, f, indent=2)

            logger.info(f"Removed source: {source_name}")
            return True
        except Exception as e:
            logger.error(f"Failed to remove source: {e}")
            return False

    def set_folder_tags(self, source_name: str, folder: str, tags: List[str]) -> bool:
        """Set (or, with no tags, clear) one folder's tags on a source and save.

        Unlike update_source this does NOT drop the scan cache: tags are joined
        at read time (inherited_tags), so nothing needs rescanning, and a full
        rescan of the main library is minutes of NAS reads for a tag change.
        The previous media_sources.json is kept once per day as a backup."""
        source = self.sources.get(source_name)
        if not source:
            return False
        folder = str(folder or '').rstrip('/')
        root = str(source.get('path') or '').rstrip('/')
        if not folder or not (folder == root or folder.startswith(root + '/')):
            return False
        clean: List[str] = []
        for t in tags or []:
            t = str(t).strip()
            if t and t.lower() not in [c.lower() for c in clean]:
                clean.append(t)
        entries = [e for e in (source.get('folder_tags') or [])
                   if not (isinstance(e, dict) and str(e.get('path') or '').rstrip('/') == folder)]
        if clean:
            entries.append({'path': folder, 'tags': clean})
        entries.sort(key=lambda e: str(e.get('path') or '').lower())
        source['folder_tags'] = entries
        try:
            src_path = Path(self.media_sources_path)
            backup = src_path.with_name(src_path.name + '.bak-' + time.strftime('%Y%m%d') + '-foldertags')
            if not backup.exists():
                backup.write_bytes(src_path.read_bytes())
            with open(src_path, 'r') as f:
                data = json.load(f)
            data['sources'] = list(self.sources.values())
            tmp = src_path.with_suffix(src_path.suffix + '.tmp')
            with open(tmp, 'w') as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, src_path)
        except Exception as e:  # noqa: BLE001
            logger.error("Failed to save folder tags for %s: %s", folder, e)
            return False
        self.__dict__.get('_tag_cache', {}).clear()
        logger.info("Folder tags for %s -> %s", folder, clean or "(none)")
        return True

    def update_source(self, source_name: str, updated_config: Dict[str, Any]) -> bool:
        """Update media source configuration."""
        if source_name not in self.sources:
            return False

        # Merge updates with existing config
        self.sources[source_name].update(updated_config)

        # Clear BOTH the in-memory cache and the persisted on-disk scan
        # cache — clearing only the former (the original bug here) left
        # scan_source() free to reload the stale on-disk file straight back
        # into memory on the very next call, silently undoing this "force a
        # rescan" intent for up to SCAN_TTL_SECONDS.
        if source_name in self.media_cache:
            del self.media_cache[source_name]
        self._scan_cache_file(source_name).unlink(missing_ok=True)

        # Save to file
        try:
            with open(self.media_sources_path, 'r') as f:
                data = json.load(f)

            data['sources'] = list(self.sources.values())

            with open(self.media_sources_path, 'w') as f:
                json.dump(data, f, indent=2)

            logger.info(f"Updated source: {source_name}")
            return True
        except Exception as e:
            logger.error(f"Failed to update source: {e}")
            return False

    # Ceiling on how many files one validate/browse pass will look at. The
    # folder picker calls validate_source_path on EVERY folder the operator
    # clicks, and a click on /mnt walks whole multi-terabyte shares — so the
    # walk is bounded rather than leaving the picker spinning on a network
    # mount. Set far above any real video library: nothing here is expected to
    # reach it, and if something does, the count is reported as the floor it is.
    _COUNT_SCAN_CAP = 100_000

    def _count_video_files(self, source_path: Path) -> int:
        """How many DISTINCT video files live under `source_path`.

        Counting into a set is the point. A directory listing can hand back the
        same entry more than once — a CIFS share under heavy write load restarts
        its enumeration mid-scan and re-serves entries it has already given, and
        repeated DIRECTORY entries are worse still, because the walk then
        descends the same subtree again and multiplies everything beneath it.
        Live 2026-08-07: while a download saturated the NAS link, the folder
        picker read a 13-file folder as 1002 files, then 7776, and the operator
        rebooted the Pi believing something was writing thousands of files into
        it. Nothing was: 13 files, 138 MB, the whole time.

        De-duplicating by full path makes a repeat a no-op, so the number shown
        is the number of distinct files whatever the transport does underneath.

        Also walks with os.walk rather than glob('**/*') + is_file(): os.walk
        already separates names from directories, so deciding "is this a video"
        is a suffix test on a string instead of a stat() round trip per entry
        over SMB — which is what made this slow enough to be called during the
        exact I/O storm that corrupted its own answer."""
        seen: set = set()
        examined = 0
        for root, dirnames, filenames in os.walk(source_path, followlinks=False):
            # Dedupe the subdirectory list in place (and drop hidden ones), so a
            # repeated listing can't make the walk descend the same folder twice.
            dirnames[:] = [d for d in dict.fromkeys(dirnames) if not d.startswith('.')]
            for name in filenames:
                examined += 1
                if os.path.splitext(name)[1].lower() in SUPPORTED_VIDEO_FORMATS:
                    seen.add(os.path.join(root, name))
            if examined >= self._COUNT_SCAN_CAP:
                logger.warning("validate_source_path: stopped counting %s after %d entries — "
                               "reporting %d video file(s) as a floor, not a total",
                               source_path, examined, len(seen))
                break
        return len(seen)

    def validate_source_path(self, path: str) -> tuple:
        """Validate that a directory exists and is readable.

        Returns: (is_valid, error_message, file_count)
        """
        try:
            source_path = Path(path)

            if not source_path.exists():
                return False, f"Path does not exist: {path}", 0

            if not source_path.is_dir():
                return False, f"Path is not a directory: {path}", 0

            video_count = self._count_video_files(source_path)

            if video_count == 0:
                return True, f"No video files found (0 files)", 0

            return True, "", video_count

        except PermissionError:
            return False, f"Permission denied: {path}", 0
        except Exception as e:
            return False, f"Error validating path: {str(e)}", 0

    def get_source_media_count(self, source_name: str) -> int:
        """Get total media file count for a source."""
        media_list = self.media_cache.get(source_name, self.scan_source(source_name))
        return len(media_list)
