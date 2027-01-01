#!/bin/bash
# One-time setup for the "Reconnect NAS drive" / "Reboot device" buttons in
# the web UI (sidebar, every tab). Run this ONCE on the Pi over SSH — it needs
# your sudo password interactively, which is exactly why the web app can't do
# it itself. After this, both buttons work without ever prompting for a
# password again.
#
# What it does:
#   1. Installs two small root-owned scripts at fixed paths.
#   2. Grants the `pi` user passwordless sudo for EXACTLY those two scripts —
#      nothing broader. `pi` still has no general sudo access after this.
#   3. Validates the new sudoers rule with `visudo -c` before trusting it —
#      if that check fails, the new file is removed automatically rather than
#      risking a broken sudoers config.
#   4. Runs the NAS reconnect once immediately, to fix the current outage
#      (confirmed live 2026-07-22: a network blip left the NAS automount
#      permanently "failed", even hours after the network came back).
#
# Usage:
#   scp this file to the Pi (or paste its contents), then:
#     chmod +x system-actions-setup.sh && sudo bash system-actions-setup.sh

set -e

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo bash $0" >&2
    exit 1
fi

# Whose station it is: install.sh says, or it is whoever ran this with sudo.
STATION_USER="${STATION_USER:-${SUDO_USER:-pi}}"

# EDIT THIS to the mount point your media library lives on, and keep it in
# step with `library_nas_mount` in config/system_paths.json. The systemd unit
# names are derived from it rather than written out, because the escaping is
# not obvious by hand (/mnt/media-nas becomes mnt-media\x2dnas).
LIBRARY_MOUNT="${LIBRARY_MOUNT:-/mnt/nas}"
AUTOMOUNT_UNIT="$(systemd-escape -p --suffix=automount "$LIBRARY_MOUNT")"
MOUNT_UNIT="$(systemd-escape -p --suffix=mount "$LIBRARY_MOUNT")"

echo "Installing /usr/local/bin/tvstation-reconnect-nas.sh (for $LIBRARY_MOUNT) ..."
cat > /usr/local/bin/tvstation-reconnect-nas.sh <<SCRIPT
#!/bin/bash
# Reset + restart the NAS automount unit for $LIBRARY_MOUNT. A network blip
# can leave systemd's automount permanently "failed"
# (mount-start-limit-hit) even once the NAS is reachable again — it does not
# retry on its own. This clears that state and re-triggers the mount.
set -e
systemctl reset-failed '$AUTOMOUNT_UNIT' '$MOUNT_UNIT' 2>/dev/null || true
systemctl restart '$AUTOMOUNT_UNIT'
# An automount unit only actually mounts on first ACCESS, not merely on
# "restart" — poke the path so it triggers now rather than on the app's next
# incidental access.
timeout 10 ls $LIBRARY_MOUNT/ >/dev/null 2>&1 || true
SCRIPT
chmod 755 /usr/local/bin/tvstation-reconnect-nas.sh

echo "Installing /usr/local/bin/tvstation-reboot.sh ..."
cat > /usr/local/bin/tvstation-reboot.sh <<'SCRIPT'
#!/bin/bash
systemctl reboot
SCRIPT
chmod 755 /usr/local/bin/tvstation-reboot.sh

echo "Installing the scoped sudoers rule ..."
SUDOERS_FILE=/etc/sudoers.d/tvstation-system-actions
cat > "$SUDOERS_FILE" <<SUDOERS
$STATION_USER ALL=(root) NOPASSWD: /usr/local/bin/tvstation-reconnect-nas.sh
$STATION_USER ALL=(root) NOPASSWD: /usr/local/bin/tvstation-reboot.sh
SUDOERS
chmod 0440 "$SUDOERS_FILE"

echo "Validating sudoers config ..."
# This rule only: a fault in somebody else's file is not a reason to refuse. What the rule
# is for goes too, or install.sh would take it for done.
if ! visudo -cf "$SUDOERS_FILE"; then
    echo "!! sudoers validation FAILED — removing the new rule to be safe." >&2
    rm -f "$SUDOERS_FILE" /usr/local/bin/tvstation-reconnect-nas.sh /usr/local/bin/tvstation-reboot.sh
    exit 1
fi
echo "Sudoers OK."

echo
if systemctl cat "$AUTOMOUNT_UNIT" >/dev/null 2>&1; then
    echo "Testing that the drive reconnects without a password (as $STATION_USER) ..."
    sudo -u "$STATION_USER" sudo -n /usr/local/bin/tvstation-reconnect-nas.sh
    ls "$LIBRARY_MOUNT/" | head -5
else
    echo "No network drive at $LIBRARY_MOUNT, so there is nothing to reconnect yet."
fi

echo
echo "Done. The 'Reconnect NAS drive' and 'Reboot device' buttons in the web UI sidebar are now live."
