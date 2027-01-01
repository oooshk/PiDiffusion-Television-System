#!/usr/bin/env bash
# PiDiffusion Television System: one script that installs everything.
#
#   bash install.sh                     everything, after showing you the list
#   bash install.sh --check             say what is here and what is missing; change nothing
#   bash install.sh --yes               without asking
#   bash install.sh --without subtitles,stream
#   bash install.sh --with ai           an AI writer on this machine too: not for a Raspberry Pi 4
#   bash install.sh --port 8080         if something else here has port 80
#   bash install.sh --container --media /where/my/films/are
#                                       in a container (Docker), apart from everything else here
#
# Run it as the user the station is to run as, not with sudo: it asks for your password
# once, for the steps that need it. It can be run again at any time. What is already there
# is left alone, so after a power cut or a failed download it carries on where it stopped.
# It never touches your settings, your schedule or your files.
set -uo pipefail

REPO=https://github.com/oooshk/PiDiffusion-Television-System.git
WHISPER=v1.9.6
HF=https://huggingface.co/rhasspy/piper-voices/resolve/8d2c956a41f53fda9e69322732b123196795ab29/en/en_GB
KOKORO=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
PARTS="voices subtitles stream buttons"          # those that can be left out

ME="$(id -un)"; YES=; CHECK=; WITHOUT=,; PORT=; HOW=; MEDIA=(); VENV=venv; AI=
SELF="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd)"
ARGS=("$@")

say()  { printf '%s\n' "$*"; }
head_() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✔\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
stop() { printf '\n\033[31mStopped:\033[0m %s\n' "$*" >&2; exit 1; }
with() { [[ "$WITHOUT" != *",$1,"* ]]; }
FAILED=()
failed() { warn "$1"; FAILED+=("$1"); }

while [ $# -gt 0 ]; do
    case "$1" in
        --yes|-y) YES=1 ;;
        --check) CHECK=1 ;;
        --without) shift; WITHOUT="$WITHOUT${1:-},"
            for p in ${1//,/ }; do [[ " $PARTS " == *" $p "* ]] || stop "--without takes any of: ${PARTS// /, }"; done ;;
        --container) HOW=container ;;
        --here) HOW=here ;;
        --media) shift; [ -d "${1:-}" ] || stop "there is no folder called ${1:-(nothing given)}"; MEDIA+=("$(cd "$1" && pwd)") ;;
        --port) shift; [[ "${1:-}" =~ ^[0-9]{2,5}$ ]] && [ "$1" -le 65535 ] || stop "--port takes a number, such as 8080"; PORT=$1 ;;
        --image) HOW=image ;;           # only by the Dockerfile: the programs, and nothing of anybody's station
        --fetch) HOW=fetch ;;           # only inside the container: the voices
        --with) shift; [ "${1:-}" = ai ] || stop "--with takes: ai"; AI=1 ;;
        -h|--help) sed -n '2,21s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; exit 0 ;;
        *) stop "I don't know \"$1\". Try: bash install.sh --help" ;;
    esac
    shift
done

# ------------------------------------------------------------ is this the right place?
[ "$(id -u)" -ne 0 ] || [ "$HOW" = image ] || stop "run this as the user the station is to run as, without sudo. It asks for your password when it needs it."
command -v apt-get >/dev/null || stop "this needs Raspberry Pi OS, Debian or Ubuntu. On another Linux, see docs/help/01-getting-started.md for the parts to install by hand."
case "$(dpkg --print-architecture 2>/dev/null)" in
    arm64|amd64) ;;
    *) stop "this needs a 64-bit system. Write the 64-bit Raspberry Pi OS Lite to the card, and try again." ;;
esac

# Fetched by itself: fetch the rest, and carry on from there.
if [ ! -f "$SELF/app.py" ] && [ "$HOW" != image ]; then
    DIR="${STATION_DIR:-$HOME/retro-tv-station}"
    if [ ! -f "$DIR/app.py" ]; then
        [ -z "$CHECK" ] || stop "the station isn't at $DIR yet. Run this without --check to install it."
        [ ! -e "$DIR" ] || [ -z "$(ls -A "$DIR")" ] || stop "$DIR is there already, with something else in it. Move it, or choose another: STATION_DIR=/some/folder bash install.sh"
        head_ "Fetching the station (about 160 MB)"
        command -v git >/dev/null || { sudo apt-get update -q && sudo apt-get install -y -q git; } || stop "git could not be installed."
        git clone --depth 1 "$REPO" "$DIR" || stop "the station could not be fetched. Is the internet working?"
    fi
    exec bash "$DIR/install.sh" ${ARGS[@]+"${ARGS[@]}"}
fi
cd "$SELF" || stop "can't open $SELF"
DIR="$SELF"
[ -w "$DIR" ] || stop "$ME can't write to $DIR. Run this as the user whose folder it is."
case "$DIR" in *[[:space:]\|\&]*) stop "the folder's name has a space or a sign in it ($DIR), which the service can't use. Move it to, say, $HOME/retro-tv-station." ;; esac

# ------------------------------------------------------------ what there is, and what there isn't
# the compiler is for the Python package that reads remotes, which is built here
PACKAGES=(ffmpeg mpv git python3-venv python3-dev build-essential curl alsa-utils v4l-utils cifs-utils nfs-common smbclient bluez rfkill fonts-dejavu-core)
with subtitles && PACKAGES+=(cmake)
if [ "$HOW" = image ]; then
    PACKAGES=(ffmpeg mpv python3-venv python3-dev build-essential curl ca-certificates git alsa-utils v4l-utils fonts-dejavu-core tzdata procps libgomp1); VENV=/opt/venv
    with subtitles && PACKAGES+=(cmake)
    sudo() { env "$@"; }
fi
has_package() { [ "$(dpkg-query -W -f '${db:Status-Status}' "$1" 2>/dev/null)" = installed ]; }
LACKING=()
look_packages() { LACKING=(); for p in "${PACKAGES[@]}"; do has_package "$p" || LACKING+=("$p"); done; [ ${#LACKING[@]} -eq 0 ]; }

has_python() { [ -x $VENV/bin/python ] && $VENV/bin/python -c 'import flask, PIL, yt_dlp, piper, kokoro_onnx, markdown, requests, soundfile, evdev, ffsubsync' 2>/dev/null; }

# Each file: where it goes | its size | its fingerprint | its address
VOICES="tts_models/kokoro-v1.0.int8.onnx|92361271|6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb|$KOKORO/kokoro-v1.0.int8.onnx
tts_models/voices-v1.0.bin|28214398|bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d|$KOKORO/voices-v1.0.bin
tts_models/en_GB-cori-medium.onnx|63221984|2e0a55e140de672aa19b182602b407607bd2e6c35fc6020c0b1516053c02e995|$HF/cori/medium/en_GB-cori-medium.onnx
tts_models/en_GB-cori-medium.onnx.json||7204f5ead17759278419129290e51ebb414f09f7ac6cd0e567532592956bbbac|$HF/cori/medium/en_GB-cori-medium.onnx.json
tts_models/en_GB-northern_english_male-medium.onnx|63221984|41199d55776c142c151e018cf77bea80ca5f01b7b834f81cd781df5b751bf2fb|$HF/northern_english_male/medium/en_GB-northern_english_male-medium.onnx
tts_models/en_GB-northern_english_male-medium.onnx.json||0159d481609238e47e31114496d004b86d7b49d1f95a81adfb6e5ff758d99013|$HF/northern_english_male/medium/en_GB-northern_english_male-medium.onnx.json"
MODEL="models/ggml-base.en.bin|147964211|a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002|https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.en.bin"

# A file somebody has already, of whatever version, is theirs: it is only fetched if it isn't there.
has_files() { local f; while IFS='|' read -r f _; do [ -s "$f" ] || return 1; done <<< "$1"; }

fetch() {       # the lines of a list like those above; what arrives damaged is thrown away
    local f size sum url bad=0
    while IFS='|' read -r f size sum url; do
        [ -s "$f" ] && continue
        mkdir -p "$(dirname "$f")"
        say "  $(basename "$f")${size:+, $((size / 1000000)) MB}"
        # -C -: carries on with one that was cut off
        if curl -fL --retry 3 --connect-timeout 20 -C - --progress-bar -o "$f.part" "$url" </dev/null \
           || { rm -f "$f.part"; curl -fL --retry 3 --connect-timeout 20 --progress-bar -o "$f.part" "$url" </dev/null; }; then
            if [ "$(sha256sum < "$f.part" | cut -d' ' -f1)" = "$sum" ]; then mv "$f.part" "$f"; continue; fi
            warn "$(basename "$f") did not arrive whole"; rm -f "$f.part"
        fi
        bad=1
    done <<< "$1"
    return $bad
}

has_whisper() {
    local d
    command -v whisper-cli >/dev/null && return 0
    for d in "$DIR/tools/whisper.cpp/build/bin" "$HOME/whisper.cpp/build/bin" /usr/local/bin; do
        [ -x "$d/whisper-cli" ] || [ -x "$d/main" ] && return 0
    done
    return 1
}
has_model() { compgen -G "models/ggml-*.bin" >/dev/null || compgen -G "/usr/local/share/whisper/ggml-*.bin" >/dev/null || compgen -G "$HOME/.cache/whisper/ggml-*.bin" >/dev/null; }

GROUPS_=(video render audio input bluetooth gpio)
lacking_groups() { local g; for g in "${GROUPS_[@]}"; do getent group "$g" >/dev/null && ! id -nG "$ME" | tr ' ' '\n' | grep -qx "$g" && printf '%s ' "$g"; done; true; }

# ------------------------------------------------------------ an AI writer, for a machine that can
has_ai() { compgen -G "ai/engine/*/llama-server" >/dev/null && compgen -G "ai/models/*.gguf" >/dev/null; }
MEMORY=$(awk '/^MemTotal/ {print int($2 / 1048576 + 0.5)}' /proc/meminfo 2>/dev/null); MEMORY=${MEMORY:-0}
BOARD="$(cat /proc/device-tree/model 2>/dev/null | tr -d '\0')"
too_small() { case "$BOARD" in *"Raspberry Pi 5"*|*"Raspberry Pi 500"*|*"Module 5"*) ;; *"Raspberry Pi"*) return 0 ;; esac; [ "$MEMORY" -lt 6 ] || [ "$(nproc)" -lt 4 ]; }
ask_ai() {      # a question only where nobody has said, and there isn't one
    [ -z "$AI$YES" ] && ! has_ai || return 0
    say ""
    say "Would you like an AI writer on this machine? It writes fresh announcements, and puts the news"
    say "into its own words. It is a 1.3 GB download, and uses about 3 GB of memory while it writes."
    if too_small; then
        warn "Not advised here (${BOARD:-this machine}, $MEMORY GB). The picture could suffer. A writer on another computer is better."
        printf 'Put one in all the same? [y/N] '; read -r a <&3 || a=n; case "$a" in y|Y|yes|Yes|YES) AI=1 ;; esac
    else
        printf 'Put one in? [Y/n] '; read -r a <&3 || a=n; case "$a" in ''|y|Y|yes|Yes|YES) AI=1 ;; esac
    fi
}
get_ai() {
    [ -n "$AI" ] && ! has_ai || return 0
    head_ "An AI writer on this machine"
    $VENV/bin/python local_writer.py --install && ok "installed" || failed "The AI writer could not be installed. It can be added later under Presentation › Announcer"
}

unit() {
    sed -e "s|^User=.*|User=$ME|" -e "s|/home/pi/retro-tv-station|$DIR|g" "$1.service" |
        if [ "$PORT" = 80 ] || [ "$1" != tvstation ]; then cat; else sed "s|^WorkingDirectory=.*|&\nEnvironment=STATION_PORT=$PORT|"; fi
}
was_port() { sed -n 's/^Environment=STATION_PORT=//p' /etc/systemd/system/tvstation.service 2>/dev/null; }
[ -n "$PORT" ] || PORT="$(was_port)"
ASKED_PORT=$PORT; PORT="${PORT:-80}"
has_service() {
    local f="/etc/systemd/system/$1.service"
    [ -f "$f" ] && grep -q "^WorkingDirectory=$DIR\$" "$f" && { [ "$1" != tvstation ] || [ "$(was_port)" = "${ASKED_PORT#80}" ] || [ "$(was_port)" = "$ASKED_PORT" ]; }
}

is_pi() { grep -qi "raspberry pi" /proc/device-tree/model 2>/dev/null; }
BUTTONS=("tvstation-reboot.sh|docs/system-actions-setup.sh|the Reboot and Reconnect NAS buttons"
         "tvstation-mount-nas.sh|docs/system-actions-setup-nas-generic.sh|adding network drives from the panel")
is_pi && BUTTONS+=("tvstation-video-output|docs/video-output-setup.sh|switching between HDMI and composite")
lacking_buttons() { local b; for b in "${BUTTONS[@]}"; do [ -e "/usr/local/bin/${b%%|*}" ] || say "$b"; done; }

report() {      # one line for each part; the number missing in $MISSING
    MISSING=0
    line() { if [ "$1" = 0 ]; then ok "$2"; else warn "$2: ${3:-not here yet}"; MISSING=$((MISSING + 1)); fi; }
    look_packages;                     line $? "Programs: the player, FFmpeg, drives and remotes" "${LACKING[*]} missing"
    has_python;                        line $? "The Python packages"
    [ -z "$(lacking_groups)" ];        line $? "Permission to use the screen, the sound and remotes" "$ME isn't in: $(lacking_groups)"
    if with voices;    then has_files "$VOICES"; line $? "Voices: Kokoro, and Piper, which is quicker, for the news"; fi
    if with subtitles; then has_whisper && has_model; line $? "Speech recognition, for making subtitles"; fi
    if with buttons;   then [ -z "$(lacking_buttons)" ]; line $? "Buttons that need permission: reboot, network drives"; fi
    if [ -n "$AI" ] || has_ai; then has_ai; line $? "An AI writer on this machine"; fi
    has_service tvstation;             line $? "Starting by itself with the machine"
    if with stream;    then has_service tvstream; line $? "The network stream's service (off until you turn it on)"; fi
    return 0
}

# ------------------------------------------------------------ the parts that take the work
get_programs() {
    look_packages && return 0
    head_ "Programs: ${LACKING[*]}"
    sudo apt-get update -q || warn "the list of programs could not be refreshed"
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${LACKING[@]}"
    look_packages || { case " ${LACKING[*]} " in *" ffmpeg "*|*" mpv "*|*" python3-venv "*|*" curl "*) stop "these could not be installed: ${LACKING[*]}. Nothing works without them. Put that right, and run this again." ;; esac
                       failed "These programs could not be installed: ${LACKING[*]}"; }
}

get_python() {
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || stop "this needs Python 3.9 or newer. Use a newer system."
    has_python && return 0
    head_ "The Python packages"
    [ -x $VENV/bin/python ] && $VENV/bin/python -c '' 2>/dev/null || python3 -m venv --clear $VENV || stop "the folder for them could not be made."
    $VENV/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt
    has_python || stop "the Python packages could not be installed. The reason is above. Run this again once it is put right."
    ok "installed"
}

get_voices() {
    with voices && ! has_files "$VOICES" || return 0
    head_ "Voices"
    fetch "$VOICES" && ok "installed" || failed "Some of the voices could not be fetched"
}

build_whisper() {
    with subtitles && ! has_whisper || return 0
    head_ "Speech recognition, for making subtitles"
    say "  Building it here, which takes a while on a Pi"
    local W=tools/whisper.cpp; mkdir -p tools logs
    { [ -f $W/CMakeLists.txt ] || { rm -rf "$W.part"; git -c advice.detachedHead=false clone -q --depth 1 --branch $WHISPER https://github.com/ggml-org/whisper.cpp "$W.part" && mv "$W.part" "$W"; }; } \
        && cmake -S $W -B $W/build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DWHISPER_BUILD_TESTS=OFF > logs/whisper-build.log 2>&1 \
        && nice cmake --build $W/build --target whisper-cli -j 2 >> logs/whisper-build.log 2>&1 \
        && ok "built" || failed "Speech recognition could not be built. See logs/whisper-build.log"
}

get_model() {
    with subtitles && ! has_model || return 0
    fetch "$MODEL" && ok "its model is here" || failed "The speech recognition model could not be fetched"
}

if [ "$HOW" = image ]; then
    get_programs; get_python; build_whisper
    if [ -x tools/whisper.cpp/build/bin/whisper-cli ]; then
        install -m 755 tools/whisper.cpp/build/bin/whisper-cli /usr/local/bin/ && rm -rf tools
    fi
    apt-get purge -y -q build-essential python3-dev cmake git >/dev/null 2>&1; apt-get autoremove -y -q >/dev/null
    rm -rf /var/lib/apt/lists/* /root/.cache
    exit $(( ${#FAILED[@]} > 0 ))
fi
if [ "$HOW" = fetch ]; then VENV=/opt/venv; get_voices; get_model; get_ai; exit $(( ${#FAILED[@]} > 0 )); fi

# ------------------------------------------------------------ in a container
NAME=pidiffusion
d() { if docker info >/dev/null 2>&1; then docker "$@"; else sudo docker "$@"; fi; }

container() {
    local a extra=() g dev image=pidiffusion-station
    head_ "PiDiffusion Television System, in a container"
    say "The player, FFmpeg, the Python packages and speech recognition go into the container, and"
    say "nothing else on this computer can be changed by them. It sees this folder, where its settings"
    say "are, and the folders of films and programmes you name. Nothing else here."
    say ""
    command -v docker >/dev/null || say "  Docker, which runs containers, isn't here yet: it will be installed."
    [ -z "$CHECK" ] || { d ps -a --filter "name=^$NAME\$" --format '  {{.Names}}: {{.Status}}' ; exit; }
    # What was chosen last time, unless it is said again.
    if [ -f .container ]; then
        [ ${#MEDIA[@]} -gt 0 ] || mapfile -t MEDIA < <(sed -n 's/^media=//p' .container)
        [ -n "$ASKED_PORT" ] || PORT="$(sed -n 's/^port=//p' .container)"; PORT="${PORT:-80}"
    fi
    if [ -z "$YES" ]; then
        [ -r /dev/tty ] && { exec 3</dev/tty; } 2>/dev/null || stop "there is nobody to ask. Add --yes to go ahead."
        while [ ${#MEDIA[@]} -eq 0 ]; do
            printf 'Which folder are your films and programmes in? (Enter for none yet) '; read -r a <&3 || a=
            [ -n "$a" ] || break
            a="${a/#\~/$HOME}"; if [ -d "$a" ]; then MEDIA+=("$(cd "$a" && pwd)"); else warn "There is no folder called $a"; fi
        done
        ask_ai
        printf 'Go ahead? [Y/n] '; read -r a <&3 || a=n
        case "$a" in ''|y|Y|yes|Yes|YES) ;; *) say "Nothing has been changed."; exit 0 ;; esac
    fi
    if ! d ps -a --format '{{.Names}}' 2>/dev/null | grep -qx $NAME && ss -Hltn "sport = :$PORT" 2>/dev/null | grep -q .; then
        stop "something else here is using port $PORT. Choose another: bash install.sh --container --port 8080"
    fi
    if ! command -v docker >/dev/null; then
        head_ "Docker"
        sudo apt-get update -q; sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io || stop "Docker could not be installed."
    fi
    head_ "Building the container"
    d build -t $image --build-arg "WITHOUT=$WITHOUT" . || stop "the container could not be built. The reason is above."
    mkdir -p logs
    for a in ${MEDIA[@]+"${MEDIA[@]}"}; do extra+=(-v "$a:$a"); done
    # The screen, the sound, remotes and the television's own remote, where there are any.
    for dev in /dev/dri /dev/snd /dev/input /dev/cec0 /dev/gpiochip*; do [ -e $dev ] && extra+=(--device $dev); done
    for g in video render audio input gpio; do a="$(getent group $g | cut -d: -f3)"; [ -n "$a" ] && extra+=(--group-add "$a"); done
    [ -f /etc/localtime ] && extra+=(-v /etc/localtime:/etc/localtime:ro)
    head_ "Voices"
    d run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$DIR:/station" $image bash install.sh --fetch --without "${WITHOUT//,,/,}" ${AI:+--with ai} || failed "Some of the voices could not be fetched"
    head_ "Starting it"
    d rm -f $NAME >/dev/null 2>&1
    d run -d --name $NAME --init --restart unless-stopped --shm-size 256m --user "$(id -u):$(id -g)" -e HOME=/tmp \
        -p "$PORT:8080" -v "$DIR:/station" ${extra[@]+"${extra[@]}"} $image >/dev/null || stop "the container would not start. The reason is above."
    { printf 'port=%s\n' "$PORT"; for a in ${MEDIA[@]+"${MEDIA[@]}"}; do printf 'media=%s\n' "$a"; done; } > .container
    answers && ok "the station is running" || failed "The station has not answered yet. See logs/tvstation.log"
    say ""
    for a in ${MEDIA[@]+"${MEDIA[@]}"}; do say "Your files are at $a, in the container too. Add that under Library › Sources."; done
    where_to
    say "To update it, or let it see another folder: bash install.sh --container --media /one --media /another"
    say "To take it away: docker rm -f $NAME && docker rmi $image   Your settings stay in this folder."
    exit $(( ${#FAILED[@]} > 0 ))
}

answers() {
    local u="http://127.0.0.1:$PORT/"
    for _ in $(seq 45); do curl -s -o /dev/null --max-time 2 "$u" && return 0; sleep 2; done
    return 1
}
where_to() {
    local a p=; a="$(hostname -I 2>/dev/null | awk '{print $1}')"; [ "$PORT" = 80 ] || p=":$PORT"
    say "Open http://${a:-this-machine}$p/ on any computer or phone in the house. The wizard there sets up your station."
}

if [ -z "$HOW" ] && [ -f .container ]; then HOW=container; fi
if [ -z "$HOW" ] && [ -z "$YES$CHECK" ] && [ ! -f /etc/systemd/system/tvstation.service ] && { exec 3</dev/tty; } 2>/dev/null; then
    head_ "How would you like it installed?"
    say "  1  Straight onto this computer. Best for a Raspberry Pi that is only the television:"
    say "     everything works, and it has the least to do."
    say "  2  In a container, kept apart from everything else on this computer. Best for a computer"
    say "     that does other things too. Easy to take away again. Reboot, network drives, Bluetooth"
    say "     remotes and the network stream aren't in it."
    printf '1 or 2? [1] '; read -r a <&3 || a=1
    case "$a" in 2) HOW=container ;; ''|1) HOW=here ;; *) stop "that was neither 1 nor 2. Nothing has been changed." ;; esac
fi
[ "$HOW" != container ] || container

head_ "PiDiffusion Television System, in $DIR"
report
if [ -n "$CHECK" ]; then
    [ "$MISSING" -eq 0 ] && say "" && say "Everything is here."
    exit $(( MISSING > 0 ))
fi
if [ "$MISSING" -eq 0 ]; then say ""; say "Everything is here. There is nothing to do."; exit 0; fi
if ss -Hltn "sport = :$PORT" 2>/dev/null | grep -q . && ! systemctl is-active -q tvstation 2>/dev/null; then
    stop "something else here is using port $PORT, where the control panel goes. Choose another: bash install.sh --port 8080"
fi
if [ "$(systemctl get-default 2>/dev/null)" = graphical.target ]; then
    warn "This machine starts a desktop, which keeps the screen to itself. On a Pi, use the Lite system, or turn the desktop off: sudo systemctl set-default multi-user.target"
fi
if [ -z "$YES" ] && { exec 3</dev/tty; } 2>/dev/null; then ask_ai; fi
FREE=$(df -Pm "$DIR" | awk 'NR==2 {print $4}')
NEED=2500; [ -z "$AI" ] || NEED=5000
[ "${FREE:-9999}" -ge "$NEED" ] || stop "there is only ${FREE} MB free here, and it needs about $NEED. Nothing has been changed."

say ""
say "It will install what is marked !${AI:+ and the AI writer}, up to about $([ -n "$AI" ] && echo 3 || echo 1.5) GB in all, and start the station."
say "On a Raspberry Pi that can take half an hour or more. You are asked for your password once."
if [ -z "$YES" ]; then
    [ -r /dev/tty ] && { exec 3</dev/tty; } 2>/dev/null || stop "there is nobody to ask. Add --yes to go ahead."
    printf 'Go ahead? [Y/n] '; read -r a <&3 || a=n
    case "$a" in ''|y|Y|yes|Yes|YES) ;; *) say "Nothing has been changed."; exit 0 ;; esac
fi

# ------------------------------------------------------------ and now all of it
sudo -v || stop "$ME isn't allowed to use sudo on this machine."
( while kill -0 $$ 2>/dev/null; do sudo -n true 2>/dev/null; sleep 50; done ) & KEEP=$!
trap 'kill $KEEP 2>/dev/null' EXIT

get_programs

GR="$(lacking_groups)"
if [ -n "$GR" ]; then
    head_ "Permission to use the screen, the sound and remotes"
    GR="${GR% }"; sudo usermod -aG "${GR// /,}" "$ME" && ok "$ME is now in: $GR" || failed "$ME could not be added to: $GR"
fi

get_python
mkdir -p logs; touch logs/tvstation.log         # made by the service it would be root's, and the station could not write to it
get_voices
build_whisper
get_model
get_ai

if with buttons && [ -n "$(lacking_buttons)" ]; then
    head_ "Buttons that need permission"
    while IFS='|' read -r _ script what; do
        sudo env STATION_USER="$ME" bash "$script" </dev/null >> logs/install.log 2>&1 && ok "$what" || failed "Not set up: $what. See logs/install.log"
    done <<< "$(lacking_buttons)"
fi

head_ "Starting by itself"
RUNNING=; systemctl is-active -q tvstation 2>/dev/null && RUNNING=1
for s in tvstation tvstream; do
    [ $s = tvstation ] || with stream || continue
    has_service $s && continue
    T=/etc/systemd/system/$s.service
    [ ! -f $T ] || sudo cp -n $T "$T.before-install"
    unit $s | sudo tee $T >/dev/null && ok "$s.service" || failed "$s.service could not be written"
done
sudo systemctl daemon-reload
with stream && { sudo systemctl enable --now tvstream >/dev/null 2>&1 || failed "The network stream's service did not start: sudo journalctl -u tvstream"; }
sudo systemctl enable tvstation >/dev/null 2>&1
if [ -n "$RUNNING" ]; then
    warn "The station is on the air, so it has not been restarted. Restart it when it suits: sudo systemctl restart tvstation"
else
    sudo systemctl start tvstation
    answers && ok "the station is running" || failed "The station has not answered yet. See logs/tvstation.log"
fi

# ------------------------------------------------------------ what came of it
head_ "What is here now"
report
say ""
if [ ${#FAILED[@]} -gt 0 ]; then
    say "Not everything worked. Run this again to try only these:"
    for f in "${FAILED[@]}"; do warn "$f"; done
    say ""
fi
where_to
has_ai || say "There is no AI writer here. One on another computer, or on this one if it is up to it, is added under Presentation › Announcer."
exit $(( ${#FAILED[@]} > 0 ))
