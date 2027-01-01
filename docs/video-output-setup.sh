#!/bin/bash
# One-time setup for the HDMI / composite switch in Station > Output.
#
# The switch has to edit /boot/firmware/config.txt and the kernel command line,
# which only root can write, and the web app runs as `pi`. So, as with
# system-actions-setup.sh, this installs one root-owned helper and lets `pi`
# run exactly that helper, with exactly its two allowed arguments, without a
# password. Run it ONCE (and again whenever video_output.py's HELPER_VERSION
# goes up: the panel says so when it has):
#
#   cd ~/retro-tv-station && sudo bash docs/video-output-setup.sh
#
# What it does:
#   1. Copies video_output.py to /usr/local/bin/tvstation-video-output, owned by
#      root, so editing the repo can never change what root runs.
#   2. Installs /etc/sudoers.d/tvstation-video-output for that helper's
#      `apply hdmi` and `apply composite` only, checked with visudo -c first.
#   3. Installs /etc/alsa/conf.d/61-tvstream-jack.conf: the network-stream
#      sound tee for the AV jack (used only while booted on composite).
#
# It does NOT switch anything, and does not reboot. Nothing on air changes.
# The reboot button relies on docs/system-actions-setup.sh having been run.

set -e

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo bash $0" >&2
    exit 1
fi

REPO="$(cd "$(dirname "$0")/.." && pwd)"
HELPER=/usr/local/bin/tvstation-video-output
RUN_AS="${STATION_USER:-${SUDO_USER:-pi}}"

echo "Installing $HELPER ..."
tmp="$(mktemp)"
# -I: ignore PYTHON* variables and the user's site-packages; root runs this.
sed '1s|.*|#!/usr/bin/python3 -I|' "$REPO/video_output.py" > "$tmp"
install -o root -g root -m 755 "$tmp" "$HELPER"
rm -f "$tmp"
"$HELPER" --version >/dev/null

echo "Installing the scoped sudoers rule ..."
SUDOERS_FILE=/etc/sudoers.d/tvstation-video-output
cat > "$SUDOERS_FILE" <<RULE
# Station > Output: switch the picture between HDMI and composite (next boot).
$RUN_AS ALL=(root) NOPASSWD: $HELPER apply hdmi, $HELPER apply composite
RULE
chmod 440 "$SUDOERS_FILE"
if ! visudo -cf "$SUDOERS_FILE" >/dev/null; then
    echo "!! sudoers validation FAILED: removing the new rule to be safe." >&2
    rm -f "$SUDOERS_FILE" "$HELPER"
    exit 1
fi

echo "Installing the AV-jack sound tee ..."
install -o root -g root -m 644 "$REPO/docs/stream/61-tvstream-jack.conf" \
    /etc/alsa/conf.d/61-tvstream-jack.conf

echo
echo "Done. Station > Output now offers the HDMI / composite switch."
echo "Nothing has been switched: the Pi is still on $("$HELPER" status | python3 -c 'import sys,json; print(json.load(sys.stdin)["booted"].upper())')."
