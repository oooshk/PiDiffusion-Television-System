#!/usr/bin/env bash
# Back up / restore THIS install's settings from the command line.
#
# A thin wrapper around settings_backup.py, which is also what the web UI's
# Settings backup panel calls — one implementation, so the two cannot drift.
# See that module for why restore treats every archive as hostile.
#
#   ./scripts/settings_backup.sh backup [--with-metadata]
#   ./scripts/settings_backup.sh list
#   ./scripts/settings_backup.sh show <archive.tar.gz>
#   ./scripts/settings_backup.sh restore <archive.tar.gz>
#
# Your settings are the config/*.json files, which are gitignored — so
# upgrading in place with `git pull` already leaves them alone. This is for a
# fresh clone, a move to another machine, or a dead card.

set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

PY="$ROOT/venv/bin/python3"
[ -x "$PY" ] || PY="$(command -v python3)"

exec "$PY" -m settings_backup "$@"
