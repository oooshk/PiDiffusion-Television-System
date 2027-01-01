#!/bin/bash
# Install the NAS mount self-healing.
#
# Two independent changes, both needing root:
#
#   1. StartLimitIntervalSec=0 drop-ins on every NAS mount AND automount unit.
#      This is the actual bug fix. Without it, five mount retries inside ten
#      seconds — which one SMB blip produces by itself — put the automount in
#      `failed` for good, and systemd never retries. That is how the station
#      lost its whole library on 2026-11-04 and did not get it back for six
#      days. A mount retry storm is harmless; a permanently dead automount is
#      not.
#
#   2. nas-heal.timer, which checks every 5 minutes and recovers a unit that
#      has failed for any other reason (see scripts/nas-heal.sh).
#
# Safe to re-run. Does NOT restart any mount, so it cannot interrupt playout:
# the drop-ins change how the units behave on their NEXT failure, and
# daemon-reload does not touch an active mount.
#
#   sudo scripts/install-nas-heal.sh      (from the station's folder)
#
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run me with sudo: sudo $0" >&2
    exit 1
fi

HERE="$(cd "$(dirname "$0")" && pwd)"

# Every network share in /etc/fstab that holds one of the station's media
# folders — see scripts/nas-mounts.py. Nothing about a particular NAS is typed
# in here.
STATION_DIR="$(cd "$HERE/.." && pwd)"
mapfile -t MOUNTPOINTS < <(python3 "$HERE/nas-mounts.py" "$STATION_DIR" | cut -d'|' -f1)
if [ "${#MOUNTPOINTS[@]}" -eq 0 ]; then
    echo "No network share in /etc/fstab holds the station's library — nothing to protect."
    echo "(Add the NAS in the panel first, or check config/media_sources.json.)"
    exit 0
fi
echo "Protecting: ${MOUNTPOINTS[*]}"

echo "== 1. Removing the start-rate limit from the NAS mount units =="
for mp in "${MOUNTPOINTS[@]}"; do
    base="$(systemd-escape --path "$mp")"
    for unit in "${base}.mount" "${base}.automount"; do
        dir="/etc/systemd/system/${unit}.d"
        mkdir -p "$dir"
        cat > "$dir/override.conf" <<'EOF'
# Installed by retro-tv-station/scripts/install-nas-heal.sh
# A momentary SMB drop makes the kernel retry the mount several times within
# one second, tripping systemd's default start limit (5 starts / 10s). The
# automount unit then stays `failed` for ever — systemd does not retry it —
# and the share is gone until a human runs reset-failed. That cost the station
# six days of schedules on 2026-11-04. Retrying a mount is cheap; losing the
# library is not.
[Unit]
StartLimitIntervalSec=0
EOF
        echo "  wrote $dir/override.conf"
    done
done

echo "== 2. Installing the heal timer =="
sed "s#@STATION_DIR@#${STATION_DIR}#" "$HERE/nas-heal.sh" > /usr/local/bin/tvstation-nas-heal.sh
chmod 0755 /usr/local/bin/tvstation-nas-heal.sh
install -m 0755 "$HERE/nas-mounts.py" /usr/local/bin/tvstation-nas-mounts.py
# Point the unit at the installed copy rather than the checkout, so a git
# operation on the repo can never leave root running a half-written script.
sed 's#^ExecStart=.*#ExecStart=/usr/local/bin/tvstation-nas-heal.sh#' \
    "$HERE/systemd/nas-heal.service" > /etc/systemd/system/nas-heal.service
install -m 0644 "$HERE/systemd/nas-heal.timer" /etc/systemd/system/nas-heal.timer
echo "  installed /usr/local/bin/tvstation-nas-heal.sh, nas-heal.service, nas-heal.timer"

echo "== 3. Reloading systemd and enabling the timer =="
systemctl daemon-reload
systemctl enable --now nas-heal.timer

echo
echo "== Verifying =="
for mp in "${MOUNTPOINTS[@]}"; do
    base="$(systemd-escape --path "$mp")"
    for unit in "${base}.mount" "${base}.automount"; do
        printf '  %-36s StartLimitIntervalUSec=%s\n' \
            "$unit" "$(systemctl show -p StartLimitIntervalUSec --value "$unit")"
    done
done
systemctl list-timers nas-heal.timer --no-pager || true
echo
echo "Done. A one-off check can be run with: sudo systemctl start nas-heal.service"
echo "Its output goes to the journal:        journalctl -u nas-heal.service"
