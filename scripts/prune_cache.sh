#!/usr/bin/env bash
# Keep cache/normalized under a size cap WITHOUT ever deleting an asset that's
# currently in use (referenced by an hls_live symlink). Least-recently-modified
# assets are pruned first; anything pruned simply re-normalizes on demand when
# next scheduled. Caps are overridable via env (CACHE_CAP_MB / CACHE_LOW_MB).
set -uo pipefail
# Derived from where this script lives, so a clone anywhere (or under any user)
# prunes its own cache rather than a path baked in on the box it grew up on.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CACHE="$ROOT/cache/normalized"
HLS="$ROOT/hls_live"
CAP_MB="${CACHE_CAP_MB:-10000}"   # start pruning above ~10 GB
LOW_MB="${CACHE_LOW_MB:-8000}"    # prune back down to ~8 GB
[ -d "$CACHE" ] || exit 0
cur=$(du -sm "$CACHE" 2>/dev/null | cut -f1) || exit 0
[ "${cur:-0}" -le "$CAP_MB" ] && exit 0

# protect assets currently served (hls_live symlinks -> their cache dir)
declare -A INUSE
if [ -d "$HLS" ]; then
  for l in "$HLS"/*; do
    [ -e "$l" ] || continue
    t=$(readlink -f "$l" 2>/dev/null) || continue
    INUSE["$(dirname "$t")"]=1
  done
fi

removed=0
while IFS=$'\t' read -r _ d; do
  [ "$cur" -le "$LOW_MB" ] && break
  [ -n "${INUSE[$d]:-}" ] && continue      # never delete an in-use asset
  sz=$(du -sm "$d" 2>/dev/null | cut -f1) || continue
  rm -rf "$d" && cur=$((cur - sz)) && removed=$((removed+1))
done < <(find "$CACHE" -mindepth 1 -maxdepth 1 -type d -printf '%T@\t%p\n' 2>/dev/null | sort -n)
logger -t prune_cache "pruned $removed assets; cache now ~${cur}MB (cap ${CAP_MB}MB)"
