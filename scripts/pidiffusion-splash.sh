#!/bin/bash
# The Pidiffusion caption — what the screen shows when the transmitter is off.
#
# Styled after Rediffusion's own on-screen identity rather than a modern splash:
# a restrained wordmark, wide letter-spacing, a rule beneath it, and nothing
# else competing for attention. Rediffusion's captions were typographic, not
# pictorial, which is exactly what a terminal is good at.
#
# ALWAYS clears the screen first. The console this lands on is full of boot
# chatter and systemd lines, and a caption printed underneath that reads as a
# crash rather than a station signing off.
#
#   pidiffusion-splash.sh [message]
#
# Default message is "TRANSMITTER OFF"; pass one for other states
# ("STANDBY", "SERVICE SUSPENDED", …).

MSG="${1:-TRANSMITTER OFF}"

# Terminal size, with sane fallbacks when there is no tty (piped, or run from a
# service) so this can be captured and previewed as well as displayed.
COLS=$(tput cols 2>/dev/null || echo 80)
ROWS=$(tput lines 2>/dev/null || echo 24)

ESC=$'\033'
RESET="${ESC}[0m"
BOLD="${ESC}[1m"
DIM="${ESC}[2m"
# Rediffusion's captions were cool and pale — white and a steady blue on black,
# never saturated primaries.
WHITE="${ESC}[97m"
BLUE="${ESC}[38;5;39m"
STEEL="${ESC}[38;5;67m"

# Clear, home the cursor, and hide it: a blinking block under a station caption
# gives the game away immediately.
printf '%s[2J%s[H%s[?25l' "$ESC" "$ESC" "$ESC"

# Centre a line of visible width $2, ignoring escape codes (which take no
# columns on screen but plenty in the string).
centre() {
    local text="$1" width="$2"
    local pad=$(( (COLS - width) / 2 ))
    (( pad < 0 )) && pad=0
    printf '%*s%s\n' "$pad" '' "$text"
}

RULE_W=45
WORD="P I D I F F U S I O N"
rule="$(printf '─%.0s' $(seq 1 $RULE_W))"

# The emblem: Rediffusion's starburst — a solid core with spikes of alternating
# length radiating out of it. Built by mirroring a half-row rather than drawn by
# hand or traced from trigonometry: both were tried and both came out lopsided,
# because at this resolution a rounding error of one cell is plainly visible.
# Mirroring makes symmetry structural rather than something to get right.
#
# Drawn as one BLOCK and padded by its widest line, never line-by-line:
# centring each row on its own width would pull the spikes off the core and the
# whole thing falls apart. The row count is odd, so the star's centre column
# lands on a cell rather than between two — which is why RULE_W is odd as well,
# otherwise the rules sit one column off the star.
EMBLEM=(
    '                █                '
    '                █                '
    '    █           █           █    '
    '      █         █         █      '
    '        ██      █      ██        '
    '██        ██   ███   ██        ██'
    '    ██      ██ ███ ██      ██    '
    '        ██   ███████   ██        '
    '█████████████████████████████████'
    '        ██   ███████   ██        '
    '    ██      ██ ███ ██      ██    '
    '██        ██   ███   ██        ██'
    '        ██      █      ██        '
    '      █         █         █      '
    '    █           █           █    '
    '                █                '
    '                █                '
)
# Visible width of the widest row. Measured in CHARACTERS, not bytes: these are
# multi-byte boxes and arrows, and ${#x} on a UTF-8 locale counts characters,
# which is what the terminal actually spends.
emblem_w=0
for line in "${EMBLEM[@]}"; do
    (( ${#line} > emblem_w )) && emblem_w=${#line}
done
emblem_pad=$(( (COLS - emblem_w) / 2 ))
(( emblem_pad < 0 )) && emblem_pad=0

# Vertical centring, leaving the block slightly above the middle — the way a
# caption card sits high rather than dead centre.
BLOCK=$(( ${#EMBLEM[@]} + 8 ))
top=$(( (ROWS - BLOCK) / 2 - 1 ))
(( top < 0 )) && top=0
for ((i = 0; i < top; i++)); do echo; done

for line in "${EMBLEM[@]}"; do
    printf '%*s%s%s%s\n' "$emblem_pad" '' "$BLUE" "$line" "$RESET"
done
echo
centre "${BLUE}${DIM}${rule}${RESET}" "$RULE_W"
echo
centre "${WHITE}${BOLD}${WORD}${RESET}" "${#WORD}"
echo
centre "${STEEL}${MSG}${RESET}" "${#MSG}"
echo
centre "${BLUE}${DIM}${rule}${RESET}" "$RULE_W"

# Leave the cursor parked out of the way, still hidden. Anything that wants the
# console back (a login, a restart) turns it on again itself; `reset` or
# `tput cnorm` restores it by hand.
printf '%s[%d;1H' "$ESC" "$ROWS"
