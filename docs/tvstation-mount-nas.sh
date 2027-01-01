#!/bin/bash
# Generic, safety-scoped NAS mount manager for the station. Only ever touches a
# fixed set of pre-reserved mount points (/mnt/nas-slot-2 .. -4; slot 1 is
# the existing /mnt/nas-storage, already mounted, never re-provisioned here) —
# never an arbitrary path — so granting `pi` NOPASSWD sudo for this one
# script with a wildcard arg list can't be used to mount over anything
# sensitive. Every input is validated before touching fstab/mount, regardless
# of what sudo's wildcard let through.
set -euo pipefail

ACTION="${1:-}"
SLOT="${2:-}"

valid_slot() {
    case "$1" in
        2|3|4) return 0 ;;
        *) return 1 ;;
    esac
}

mount_point_for() {
    echo "/mnt/nas-slot-$1"
}

unit_for() {
    systemd-escape --path "$(mount_point_for "$1")"
}

case "$ACTION" in
    mount)
        HOST="${3:-}"; SHARE="${4:-}"; AUTH="${5:-}"
        if ! valid_slot "$SLOT"; then echo "bad slot (must be 2, 3, or 4)" >&2; exit 1; fi
        if ! [[ "$HOST" =~ ^[A-Za-z0-9.-]+$ ]]; then echo "bad host" >&2; exit 1; fi
        if ! [[ "$SHARE" =~ ^[A-Za-z0-9._\ -]+$ ]]; then echo "bad share" >&2; exit 1; fi
        MP="$(mount_point_for "$SLOT")"
        mkdir -p "$MP"
        case "$AUTH" in
            guest)
                OPTS="guest,uid=1000,gid=1000,iocharset=utf8,vers=3.0,nofail,x-systemd.automount,_netdev"
                ;;
            credentials)
                CREDFILE="${HOME}/.smb-nas-slot${SLOT}"
                if [ ! -f "$CREDFILE" ]; then echo "credentials file missing: $CREDFILE" >&2; exit 1; fi
                OPTS="credentials=${CREDFILE},uid=1000,gid=1000,iocharset=utf8,vers=3.0,nofail,x-systemd.automount,_netdev"
                ;;
            *) echo "bad auth mode (must be guest or credentials)" >&2; exit 1 ;;
        esac
        LINE="//${HOST}/${SHARE} ${MP} cifs ${OPTS} 0 0"
        # Remove any existing line for this exact mount point (re-running
        # updates it rather than duplicating), then add the new one.
        grep -vF " ${MP} " /etc/fstab > /etc/fstab.tmp || true
        mv /etc/fstab.tmp /etc/fstab
        echo "$LINE" >> /etc/fstab
        systemctl daemon-reload
        UNIT="$(unit_for "$SLOT")"
        systemctl reset-failed "${UNIT}.automount" "${UNIT}.mount" 2>/dev/null || true
        systemctl restart "${UNIT}.automount"
        timeout 10 ls "$MP/" >/dev/null 2>&1 || true
        ;;
    reconnect)
        if ! valid_slot "$SLOT"; then echo "bad slot (must be 2, 3, or 4)" >&2; exit 1; fi
        MP="$(mount_point_for "$SLOT")"
        UNIT="$(unit_for "$SLOT")"
        systemctl reset-failed "${UNIT}.automount" "${UNIT}.mount" 2>/dev/null || true
        systemctl restart "${UNIT}.automount"
        timeout 10 ls "$MP/" >/dev/null 2>&1 || true
        ;;
    unmount)
        # Undo a `mount`: stop the automount, unmount, drop the fstab line and
        # the slot's credentials file. Same safety scoping as everything else
        # here — only ever slots 2-4, so this can never unmount slot 1 (the
        # Pi's own runtime NAS) or anything outside /mnt/nas-slot-N.
        if ! valid_slot "$SLOT"; then echo "bad slot (must be 2, 3, or 4)" >&2; exit 1; fi
        MP="$(mount_point_for "$SLOT")"
        UNIT="$(unit_for "$SLOT")"
        systemctl stop "${UNIT}.automount" 2>/dev/null || true
        systemctl stop "${UNIT}.mount" 2>/dev/null || true
        umount "$MP" 2>/dev/null || true
        grep -vF " ${MP} " /etc/fstab > /etc/fstab.tmp || true
        mv /etc/fstab.tmp /etc/fstab
        systemctl daemon-reload
        systemctl reset-failed "${UNIT}.automount" "${UNIT}.mount" 2>/dev/null || true
        rm -f "${HOME}/.smb-nas-slot${SLOT}"
        # Leave the (now empty) mount point directory in place: it's one of the
        # pre-reserved ones this script owns, and `mount` expects to reuse it.
        if mountpoint -q "$MP"; then echo "still mounted: $MP" >&2; exit 1; fi
        ;;
    *)
        echo "usage: $0 mount <slot 2-4> <host> <share> <guest|credentials>" >&2
        echo "       $0 reconnect <slot 2-4>" >&2
        echo "       $0 unmount <slot 2-4>" >&2
        exit 1
        ;;
esac
