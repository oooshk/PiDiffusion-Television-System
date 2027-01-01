#!/bin/bash
# One-time setup for the "+ Add NAS Server" feature in the web UI. Run this
# ONCE on the Pi over SSH — it needs your sudo password interactively, same
# reason the other system-actions-setup*.sh scripts do: mounting a new share
# means editing /etc/fstab, which the web app has no privilege to do itself.
#
# After this, adding a 2nd/3rd/4th NAS server is done entirely from the web
# UI (Media Sources -> NAS Servers -> "+ Add Server") — no more SSH needed
# for that. Slot 1 (the main one) already works
# and is untouched by this; this unlocks slots 2, 3, and 4 for whatever you
# add next.
#
# What it does:
#   1. Installs /usr/local/bin/tvstation-mount-nas.sh — a generic, validated
#      mount manager scoped to ONLY /mnt/nas-slot-2 / -3 / -4 (never an
#      arbitrary path, regardless of what arguments it's called with).
#   2. Grants `pi` NOPASSWD sudo for exactly that one script (with any
#      arguments — the script itself validates everything before touching
#      fstab/mount, so this can't be used to mount over something sensitive).
#   3. Validates the new sudoers rule with `visudo -c` before trusting it —
#      if that check fails, the new file is removed automatically.
#
# Usage:
#   scp this file (and tvstation-mount-nas.sh) to the Pi, then:
#     chmod +x system-actions-setup-nas-generic.sh && sudo bash system-actions-setup-nas-generic.sh

set -e

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo bash $0" >&2
    exit 1
fi

# Whose station it is: install.sh says, or it is whoever ran this with sudo.
STATION_USER="${STATION_USER:-${SUDO_USER:-pi}}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ ! -f "$SCRIPT_DIR/tvstation-mount-nas.sh" ]; then
    echo "tvstation-mount-nas.sh must be in the same directory as this script." >&2
    exit 1
fi

echo "Installing /usr/local/bin/tvstation-mount-nas.sh ..."
cp "$SCRIPT_DIR/tvstation-mount-nas.sh" /usr/local/bin/tvstation-mount-nas.sh
chmod 755 /usr/local/bin/tvstation-mount-nas.sh

echo "Installing the scoped sudoers rule ..."
SUDOERS_FILE=/etc/sudoers.d/tvstation-nas-generic
cat > "$SUDOERS_FILE" <<SUDOERS
$STATION_USER ALL=(root) NOPASSWD: /usr/local/bin/tvstation-mount-nas.sh *
SUDOERS
chmod 0440 "$SUDOERS_FILE"

echo "Validating sudoers config ..."
# This rule only: a fault in somebody else's file is not a reason to refuse. What the rule
# is for goes too, or install.sh would take it for done.
if ! visudo -cf "$SUDOERS_FILE"; then
    echo "!! sudoers validation FAILED — removing the new rule to be safe." >&2
    rm -f "$SUDOERS_FILE" /usr/local/bin/tvstation-mount-nas.sh
    exit 1
fi
echo "Sudoers OK."

echo
echo "Testing it works without a password (as $STATION_USER) ..."
sudo -u "$STATION_USER" sudo -n /usr/local/bin/tvstation-mount-nas.sh 2>&1 | head -3 || true

echo
echo "Done. The web UI's '+ Add NAS Server' button can now mount slots 2, 3, and 4."
