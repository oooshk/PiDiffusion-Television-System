#!/usr/bin/env bash
# Network stream self-test: what this Pi can capture and how fast it encodes.
#
# Run it on the station box, ideally WHILE the station is playing (so the
# encode figure is measured against a real load):
#     bash scripts/stream_selftest.sh
#
# It changes nothing. The screen-capture test needs sudo (reading the display
# needs CAP_SYS_ADMIN) and only READS the screen; the TV is not disturbed.
# Snapshots go into the stream's folder, so with tvstream running you can look
# at them from your phone: http://<this-box>:8060/selftest-card1.png

set -u
cd "$(dirname "$0")/.." || exit 1

OUT=$(python3 - <<'EOF'
import json
try:
    print(json.load(open("config/stream_config.json")).get("out_dir") or "/dev/shm/tvstream")
except Exception:
    print("/dev/shm/tvstream")
EOF
)
CORES=$(python3 - <<'EOF'
import json, os
try:
    c = json.load(open("config/stream_config.json")).get("cpu_cores") or [2, 3]
except Exception:
    c = [2, 3]
n = os.cpu_count() or 1
c = [x for x in c if isinstance(x, int) and 0 <= x < n] or list(range(n))
print(",".join(str(x) for x in c))
EOF
)
mkdir -p "$OUT"
HOST=$(hostname -I 2>/dev/null | awk '{print $1}')

hr() { printf '\n== %s ==\n' "$1"; }

hr "ffmpeg"
if ! command -v ffmpeg >/dev/null; then
    echo "ffmpeg NOT installed: sudo apt install ffmpeg"; exit 1
fi
ffmpeg -hide_banner -version | head -1
for enc in libx264 aac; do
    if ffmpeg -hide_banner -encoders 2>/dev/null | grep -q " $enc "; then echo "encoder $enc: yes"
    else echo "encoder $enc: MISSING"; fi
done
for dev in kmsgrab v4l2 alsa; do
    if ffmpeg -hide_banner -devices 2>/dev/null | grep -q -E "[ ,]$dev "; then echo "input $dev: yes"
    else echo "input $dev: not built in"; fi
done

# Runs an ffmpeg command (which must include -progress pipe:1) and prints
# "<speed or fps line> | CPU <n>% of one core".
# CPU is user+sys over wall time, children included (so it works through sudo).
measure() {
    local key=$1; shift
    local tf res
    tf=$(mktemp)
    TIMEFORMAT='%U %S %R'
    { time "$@" 2>/dev/null | grep "^$key=" | tail -1 > "$tf.out" ; } 2> "$tf"
    res=$(cat "$tf.out")
    read -r u s r < <(tail -1 "$tf")
    echo "${res:-no figure} | CPU $(awk -v u="$u" -v s="$s" -v r="$r" 'BEGIN{ if (r>0) printf "%d", 100*(u+s)/r; else print "?" }')% of one core"
    rm -f "$tf" "$tf.out"
}

hr "Load right now"
uptime

hr "Hardware H.264 encoder (h264_v4l2m2m)"
HW=no
if ffmpeg -hide_banner -encoders 2>/dev/null | grep -q " h264_v4l2m2m "; then
    if ffmpeg -hide_banner -nostdin -loglevel error -f lavfi -i testsrc2=size=1024x576:rate=25 \
            -frames:v 50 -pix_fmt yuv420p -c:v h264_v4l2m2m -b:v 1500k -f null - 2>/tmp/hwenc.err; then
        HW=yes
        echo "works (this is what the stream will use; it costs the CPU almost nothing)"
        echo "10s at 1024x576: $(measure speed ffmpeg -hide_banner -nostdin -loglevel error -progress pipe:1 \
            -f lavfi -i testsrc2=size=1024x576:rate=25 -t 10 -pix_fmt yuv420p \
            -c:v h264_v4l2m2m -b:v 1500k -g 50 -bf 0 -f null -)"
        echo "(that CPU figure is mostly drawing the test pattern, not encoding)"
    else
        echo "present in ffmpeg but would not encode:"; tail -2 /tmp/hwenc.err | sed 's/^/  /'
    fi
else
    echo "not in this ffmpeg build"
fi
ls /dev/video1[0-9] 2>/dev/null | tr '\n' ' '; echo

# Only when there is no hardware encoder: ten seconds of flat-out libx264 on a
# box that is playing TV is not a test worth running for nothing.
if [ "$HW" != yes ]; then
    hr "Software encoder (libx264), 10s"
    echo "$(measure speed taskset -c "$CORES" nice -n 10 ffmpeg -hide_banner -nostdin -loglevel error -progress pipe:1 \
        -f lavfi -i testsrc2=size=1024x576:rate=25 -t 10 -pix_fmt yuv420p \
        -c:v libx264 -preset veryfast -b:v 1500k -g 50 -f null -)"
    echo "(needs to be well over 1.0x)"
fi

if [ "$HW" = yes ]; then
    VENC="-c:v h264_v4l2m2m -b:v 1500k -g 50 -bf 0"
else
    VENC="-c:v libx264 -preset veryfast -b:v 1500k -g 50"
fi

hr "Screen capture (kms) — needs sudo"
if ls /dev/dri/card* >/dev/null 2>&1; then
    for card in /dev/dri/card*; do
        name=$(basename "$card")
        echo "-- $card"
        FMT=$(sudo ffmpeg -hide_banner -nostdin -loglevel debug -f kmsgrab -device "$card" -i - \
                -frames:v 0 -f null - 2>&1 | sed -n 's/.*Format is \([a-z0-9_]*\), from DRM format.*/\1/p' | head -1)
        echo "   screen format: ${FMT:-unknown}"
        if sudo ffmpeg -hide_banner -nostdin -loglevel warning -f kmsgrab -device "$card" -i - \
                -frames:v 1 -update 1 -vf "hwdownload,format=${FMT:-bgr0}" -y "$OUT/selftest-$name.png" 2>"$OUT/selftest-$name.err"; then
            echo "   grabbed a frame: $OUT/selftest-$name.png"
            echo "   look at it: http://$HOST:8060/selftest-$name.png"
            echo "   (the TV's picture = this works; garbled stripes = the display buffer is tiled, use hdmi_capture)"
            # The whole real pipeline: grab, scale to 576p, encode. 15 seconds.
            echo "   full pipeline, 15s: $(measure fps sudo nice -n 10 ffmpeg -hide_banner -nostdin -loglevel error -progress pipe:1 \
                -f kmsgrab -device "$card" -framerate 25 -i - -t 15 \
                -vf "hwdownload,format=${FMT:-bgr0},fps=25,scale=1024:576:flags=bilinear,format=yuv420p" \
                $VENC -f null -)"
            echo "   (wants fps=25 and as little CPU as possible; the station's own mpv uses ~90%)"
        else
            echo "   no picture from this one:"
            sed 's/^/     /' "$OUT/selftest-$name.err" | tail -3
        fi
        sudo chown "$(id -u):$(id -g)" "$OUT/selftest-$name".* 2>/dev/null
        rm -f "$OUT/selftest-$name.err"
    done
else
    echo "no /dev/dri/card* devices"
fi

hr "Capture sticks (hdmi_capture)"
if command -v v4l2-ctl >/dev/null; then
    v4l2-ctl --list-devices 2>/dev/null | grep -v -E '^\s*$' | sed 's/^/  /'
    echo "A USB stick shows up with a USB name (e.g. 'USB Video' / 'MS2109'). For its modes:"
    echo "  v4l2-ctl -d /dev/videoN --list-formats-ext"
else
    ls /dev/video* 2>/dev/null | sed 's/^/  /'
    echo "  (sudo apt install v4l-utils for names and modes)"
fi

hr "Sound capture devices (audio_device)"
CARDS=$(arecord -l 2>/dev/null | grep '^card')
if [ -n "$CARDS" ]; then echo "$CARDS" | sed 's/^/  /'; else echo "  none found"; fi
echo "Use as plughw:CARD=<name>,DEV=<n>  e.g. plughw:CARD=MS2109,DEV=0"
if lsmod 2>/dev/null | grep -q '^snd_aloop'; then
    echo "ALSA loopback: loaded (screen-capture sound would be plughw:CARD=Loopback,DEV=1)"
else
    echo "ALSA loopback: not loaded (only needed for screen-capture sound)"
fi
if aplay -L 2>/dev/null | grep -q '^tvstream_tee'; then
    echo "tvstream_tee ALSA device: present"
fi

hr "The station's own audio device (config/hdmi_config.json)"
python3 - <<'EOF'
import json
try:
    c = json.load(open("config/hdmi_config.json"))
    print("  audio_device:", c.get("audio_device") or "(mpv default)")
except Exception as e:
    print("  could not read:", e)
EOF

echo
echo "Done. Nothing was changed."
