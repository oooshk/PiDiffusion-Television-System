#!/bin/bash
# Bring a NAS automount back by itself.
#
# WHY THIS EXISTS. systemd's automount units have a start-rate limit (default:
# 5 starts in 10s). A momentary SMB drop makes the kernel retry the mount
# several times in well under a second, which trips that limit, and the
# automount unit then goes to `failed` PERMANENTLY — systemd never retries it,
# even once the NAS is answering again. The share is simply gone until a human
# runs `systemctl reset-failed`.
#
# That happened for real: a NAS blipped at 3am, the automount hit
# mount-start-limit-hit, and both the film and programme libraries stayed
# invisible for six days while the nightly schedule rebuild kept running
# against the hole.
#
# The companion fix is the StartLimitIntervalSec=0 drop-in (see
# scripts/systemd/) which stops the limit being reached at all. This script is
# the belt to that braces: it catches a unit that has failed for any other
# reason too.
#
# Run from nas-heal.timer every few minutes as root. Install with
# scripts/install-nas-heal.sh.
set -uo pipefail

# Which mounts: every network share in /etc/fstab that holds one of the
# station's media folders (scripts/nas-mounts.py). Worked out each run, so
# moving the library or adding a NAS needs no edit here — and a share the
# operator keeps for their own documents, which nothing on air reads, is left
# alone. STATION_DIR is filled in by install-nas-heal.sh.
STATION_DIR="${STATION_DIR:-@STATION_DIR@}"
HERE="$(cd "$(dirname "$0")" && pwd)"
MOUNTS_HELPER=/usr/local/bin/tvstation-nas-mounts.py
[ -x "$MOUNTS_HELPER" ] || MOUNTS_HELPER="$HERE/nas-mounts.py"
case "$STATION_DIR" in @*) STATION_DIR="$(cd "$HERE/.." && pwd)" ;; esac
mapfile -t NAS_PAIRS < <(python3 "$MOUNTS_HELPER" "$STATION_DIR")

# The repair: clear a failed unit pair, restart the automount, then touch the
# path — an automount only mounts on ACCESS, so a restart alone does not
# remount it. The same steps as the panel's "Reconnect NAS" button.
heal() {
    local mountpoint="$1" unit_path
    unit_path="$(systemd-escape --path "$mountpoint")"
    systemctl reset-failed "${unit_path}.automount" "${unit_path}.mount" 2>/dev/null || true
    systemctl restart "${unit_path}.automount" || return 1
    timeout 10 stat -t -- "$mountpoint" >/dev/null 2>&1 || true
}

log() { echo "nas-heal: $*"; }

[ "${#NAS_PAIRS[@]}" -gt 0 ] || { log "no network share holds the station's library — nothing to watch"; exit 0; }

for pair in "${NAS_PAIRS[@]}"; do
    IFS='|' read -r mountpoint server <<<"$pair"
    unit_path="$(systemd-escape --path "$mountpoint")"
    automount="${unit_path}.automount"
    mount_unit="${unit_path}.mount"

    # Is the server even there? If the NAS is genuinely switched off, there is
    # nothing to heal and restarting units in a loop just fills the journal.
    # Do nothing and wait for it to come back.
    if ! ping -c1 -W2 "$server" >/dev/null 2>&1; then
        log "$server is not answering — leaving $mountpoint alone"
        continue
    fi

    am_state="$(systemctl show -p ActiveState --value "$automount" 2>/dev/null)"
    mt_result="$(systemctl show -p Result --value "$mount_unit" 2>/dev/null)"

    # Clear a failed unit first: while either half is `failed`, nothing —
    # including an access — will ever trigger a mount.
    if [ "$am_state" = "failed" ] || [ "$am_state" = "inactive" ] \
       || [ "$mt_result" = "mount-start-limit-hit" ]; then
        log "$automount is $am_state (mount result: $mt_result) while $server is up — healing"
        heal "$mountpoint" && log "healed $mountpoint" || log "FAILED to heal $mountpoint"
        continue
    fi

    # The automount looks healthy. That is not the same as the share WORKING
    # (systemd can report `active` over a stale handle), so test it by touching
    # the path. On an idle automount this lookup is also what triggers the
    # mount, so the probe doubles as the repair for the ordinary case.
    #
    # A single stat, NOT a directory listing. `ls` enumerates the share: on
    # this station that measured 9 seconds on a mount that was perfectly
    # healthy and merely busy with an rsync, which would have had this script
    # "healing" a working mount every five minutes. The probe must be cheaper
    # than the thing it is testing for.
    #
    # And it must fail TWICE. Healing restarts the automount, so a false
    # positive is not free — it can interrupt reads while a programme is on
    # air. One slow moment under load is not a fault; still being unreachable
    # five seconds later is.
    probe() { timeout 20 stat -t -- "$mountpoint" >/dev/null 2>&1; }
    if ! probe; then
        sleep 5
        if ! probe; then
            log "$mountpoint failed two stat probes though $automount is $am_state and $server is up — healing"
            heal "$mountpoint" && log "healed $mountpoint" || log "FAILED to heal $mountpoint"
        else
            log "$mountpoint was slow to answer but recovered on its own — left alone"
        fi
    fi
done
