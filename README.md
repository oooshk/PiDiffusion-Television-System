<p align="center"><img src="static/branding/pidiffusion-sky.png" alt="PiDiffusion: Your station. Your schedule." width="400"></p>

# PiDiffusion Television System

**Beta** · version 0.9.0-beta.3, January 2027

**Set up your own retro TV station at home.** PiDiffusion turns a Raspberry Pi and your own video
files into working television channels, with a schedule, advert breaks and continuity, like British
TV of the 1980s and 90s.

A television station made from your own films, programmes, adverts and idents. It
builds a week, then plays it out like a 1980s channel, with an announcer, advert
breaks, trailers, a clock, teletext and a closedown, on a television plugged into a
Raspberry Pi.

It runs several channels, each with its own schedule and look, and you change
between them with a remote.

<p align="center"><a href="https://github.com/oooshk/PiDiffusion-Television-System/raw/main/static/help/demo.mp4"><img src="static/help/demo.gif" alt="Scenes from the demonstration: idents, news, tuning between stations, and the control panel" width="480"></a><br>
<b>⬇ <a href="https://github.com/oooshk/PiDiffusion-Television-System/raw/main/static/help/demo.mp4">Download the demonstration</a></b>: two and a half minutes, with sound (15 MB)</p>

Everything in it comes with the software: idents, clock, announcer, adverts, a news bulletin,
teletext and closedown. The scenes were joined together for the video, and its news stories and
programme names are made up.

### Why it was built

Most home TV station software is built around American television: a break every few
minutes, round the clock, with one programme running into the next. British television
wasn't like that. It had continuity announcers, clocks and idents, one or two breaks in a
programme and none at all on some channels, teletext, and a closedown at night. PiDiffusion
was made to get **that** right, so British formats come first. American, Australian and New
Zealand styles are included too, along with film, music, news, sport and children's channels
for anywhere.

**📖 [The handbook](docs/help/index.md)** covers everything, and the
**[quick start](docs/help/00-quick-start.md)** is one page. Both are also inside the
running station, at `/help`.

> 🧪 **This is beta software.** It runs a real station every day, but expect rough
> edges, and keep a backup of your settings. If something goes wrong, see
> **[Reporting a fault](#reporting-a-fault)**.

> ⚠️ **Content is your responsibility.** The station plays media *you* provide. It
> comes with **no** films, programmes or adverts, only seven made-up stations whose
> pictures and music were made for it. Only broadcast material you hold the rights
> to.

---

## What it does

- **Builds the week** from your library: opening hours, films and programmes, series
  in order, regular slots, the watershed, seasons, and special days that come round
  every year.
- **Eras and themes.** Run a channel as a British, American, Australian or New
  Zealand station of the 1930s to the 1990s, or make it about one subject.
- **Proper junctions**: idents, "coming up next", trailers for the evening, a clock,
  and an announcer who knows the time and what's on. No language model or online
  account is needed.
- **An AI writer, if you want one**, for fresher announcements and better words for the
  news. It can be on another computer, or on this one if it is powerful enough, with models
  you download and remove from the settings page. Not advised on a Raspberry Pi 4.
- **Advert breaks** where the programme was made to be broken, within the limits of
  the time.
- **Branding**: seven ready-made stations, or design your own cards, logo and
  sequences.
- **Picture looks**, from Baird's 30 lines through 405-line black and white to a
  1980s colour set.
- **Teletext** of each channel's own: listings, headlines, weather, a quiz, a joke a
  day or pages you write, in eight designs, with subtitles on 888 and an overnight loop.
- **A rolling news channel** that gathers, writes, reads and shows the news by itself, a
  fresh half hour every half hour, with your own stories and special reports. Your other
  channels can carry its news, under names of their own.
- **Buttons of your own.** Building a television? Wire push buttons to the Pi's pins for volume,
  channel and standby, or anything else a remote can do. Nothing else is needed.
- **An on-screen guide**, with catch-up or an old-fashioned video recorder.
- **Remotes**: a phone, the television's own, Bluetooth, USB, infrared, or an Android
  app.
- **HDMI or composite** output, and an optional stream for phones and other
  televisions.
- **Looks after its library**: finds break points, tags, subtitles and thumbnails,
  and takes the clock off the front of old recordings.

## What you need

- A Raspberry Pi 4 or 5, or any Linux computer with HDMI
- Python 3.9 or newer, **FFmpeg** (with `libx264`) and **mpv**
- Your own media, on a disk or a network drive

How much a Pi can manage, and what to do when it has too much:
**[What it can manage](docs/help/17-what-it-can-manage.md)**. A Pi 4 with two news channels is
about its limit.

## Install

On a 64-bit Raspberry Pi OS **Lite**, or another Debian or Ubuntu:

```bash
wget https://raw.githubusercontent.com/oooshk/PiDiffusion-Television-System/main/install.sh
bash install.sh
```

That one script fetches the station and puts in **everything it needs**: the player, FFmpeg, the
Python packages, voices for the announcer and the newsreaders, speech recognition for making
subtitles, and the service that starts it with the machine. It shows you the list first, asks for
your password once, and can be run again at any time to finish or mend an installation.

It also offers a small AI writer that runs on the same machine, and advises against it on a
Raspberry Pi 4 or anything as small.

It asks whether to install **straight onto the computer**, which is best for a Pi that is only the
television, or **in a container**, kept apart from everything else. [Which to
choose](docs/help/01-getting-started.md#straight-on-or-in-a-container).

When it has finished, open the address it gives you. The setup wizard there sets up your station:
choose a ready-made one, or make your own. With no films or programmes to hand, test ones play
until you add some.

### What running it looks like

**The day's schedule**, built for you and yours to change.

<img src="static/help/schedule.jpg" alt="A day's schedule in the control panel" width="640">

**What plays between programmes**: idents, trailers, adverts and the announcer, in the order you choose.

<img src="static/help/junctions.jpg" alt="The steps of a junction: a fade, adverts, what is coming up, the weather and an ident" width="640">

**A news channel** that makes its own programmes, with a desk or without.

<img src="static/help/news-settings.jpg" alt="A news channel's settings, with a news desk or a billboard to choose from" width="640">

**Changing channel**, as it used to be.

<img src="static/help/tuning.jpg" alt="A tuning bar over snow, on its way to another station" width="640">

**Apps**, if you want them: a [remote for Android phones](https://github.com/oooshk/PiDiffusion-Television-System/releases/download/v0.9.0-beta.3/PiDiffusion-Remote.apk), and a
[Fire TV app](https://github.com/oooshk/PiDiffusion-Television-System/releases/download/v0.9.0-beta.3/PiDiffusion-FireTV.apk) for a Slingbox or other feed on the Remote viewer page. [About the apps](docs/help/12-watching-elsewhere.md#the-android-remote)

**Building a television?** Put real buttons on the front of it. [How to wire them](docs/help/11-viewers-remotes.md#push-buttons-wired-to-the-pi)

<img src="static/help/buttons.svg" alt="Five push buttons wired to a Raspberry Pi's pins" width="640">

### What setting up looks like

**1. The script asks how you would like it installed, and shows what it will put in.**

<img src="static/help/install-questions.png" alt="The script's questions: straight on or in a container, and whether to add an AI writer" width="640">

**2. When it has finished, it gives you an address to open.**

<img src="static/help/install-finished.png" alt="A list of everything installed, and the address to open" width="640">

**3. Choose a station**, or make your own.

<img src="static/help/setup-station.jpg" alt="The setup wizard, with seven ready-made stations to choose from" width="640">

**4. Say where your films and programmes are.** Nothing ready? Press **Next**.

<img src="static/help/setup-media.jpg" alt="A folder each for films, programmes, adverts, idents and bumpers" width="640">

<details><summary><b>5. Pick the announcer and the teletext</b>, and it goes on the air (more pictures)</summary>

<img src="static/help/setup-look.jpg" alt="The station's logo, and the announcer's voice" width="640">

<img src="static/help/setup-teletext.jpg" alt="Eight teletext designs" width="640">

<img src="static/help/setup-first-week.jpg" alt="The station is ready, with a list of what is left to do" width="640">

</details>

To install it by hand instead, see [the parts, one by
one](docs/help/01-getting-started.md#by-hand).

> The control panel uses plain `http`. A password and an authenticator app can be
> set, but keep it on your home network. Never open it to the internet.

## Settings and updates

Everything is set in the browser. Your settings are the `config/*.json` files, made
from the `config/*.example.json` templates on first run and kept out of git, so
`git pull` never touches them. **Station › Maintenance** backs them up, and so does
`./scripts/settings_backup.sh backup`.

---

## Reporting a fault

This is a beta, so faults are expected, and reports are welcome. **Where you can,
have an AI assistant find the fault and write the report**: one that can read files
and run commands, such as Claude Code, on a copy of this code and your station's log.
A report with the cause in it gets fixed much sooner than "it stopped working".

1. Ask it something like: *"My station did X at 21:04 when I expected Y. Read
   `logs/tvstation.log` around then and the code, find the cause, and write a fault
   report. Don't change anything."*
2. Have it include what happened and what you expected, the time, how to make it
   happen again, the cause with file and line, the few log lines that show it, your Pi
   model, and the version (`git rev-parse --short HEAD`).
3. **Read it before you send it.** Take out passwords, keys, addresses and file paths
   you would rather keep to yourself: the log can hold all of these. Ask it to say
   which parts it checked and which it is guessing.
4. Open an issue on [this repository's **Issues** page](https://github.com/oooshk/PiDiffusion-Television-System/issues), one fault to each.

No AI to hand? Report it anyway, with as much of step 2 as you can.

---

## Hardware notes

The only expensive work is **video encoding**. This pipeline uses **software**
`libx264` (neither Pi 4 nor Pi 5 has usable hardware H.264 *encode* for it), so:

- **Keep "fast (H.264) only" scheduling on.** H.264 sources are stream-*copied*
  (cheap); non-H.264 (XviD/HEVC/…) need a full software re-encode that is *far*
  below real-time on a Pi and can take hours for a film. Fast-only skips those.
  Alternatively, transcode your non-H.264 files to H.264 once up front.
- **A dedicated 8 GB Pi 4 is enough** for steady-state playout + HDMI output.
  A Pi 5 is ~2× faster (mostly felt in cold-start build times).
- **Put `cache/` on a USB3 SSD**, not an SD card — the segment I/O and TTS
  models want the speed.
- Playing already-cached H.264 content and decoding for HDMI output both use
  hardware decode and are light.

---

## Project layout

```
app.py                 # the web server and its addresses
direct_playout.py      # the playout engine: scheduling loop, mpv, junctions
playout/               # clips, breaks, junctions, cards, idents, test card, guide
schedule_generator.py  # builds a day or a week from the library
media_scanner.py       # finds the library's files
promo_reels.py         # the evening's trailers
channels.py            # more than one channel
station_identity.py    # the channel's name and call sign
continuity_tts.py      # the announcer
teletext*.py, teletext/  # teletext, and its default pages
hdmi_output.py, sound_output.py, video_output.py   # where picture and sound go
auth.py, qr.py         # login, paired phones, authenticator app
branding/              # the ready-made brands
config/*.example.json  # templates for the settings
templates/, static/    # the control panel, remotes and viewer
android/               # the Android remote and the Fire TV viewer
scripts/               # tools for the terminal
docs/                  # the handbook, and technical notes
tests/                 # run with: python -m pytest tests
```

Generated folders (`cache/`, `thumbnails/`, `tts_models/`, `metadata/`, `logs/`,
`graphics/`, `backups/`) and your own `config/*.json` are kept out of git.

---

## License

Source code: **MIT**, see [`LICENSE`](LICENSE). These are not covered by it:

- **The ready-made stations' music** (the `.mp3`, `.m4a` and sound tracks under `branding/`, and in
  `static/help/demo.mp4`) is
  **copyright © 2026-2027 oooshk**. You may use it, copy it and pass it on as part of this
  download. Any other use needs permission.
- **The voices in the demonstration video** are [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M)'s
  *George* and *Emma*.
- **The fonts**, which have the SIL Open Font Licence: see [`fonts/licences`](fonts/licences).
- **News stories and pictures**, which belong to whoever published them. The station fetches them
  for watching at home; don't send a news channel out to other people.
- **The media you broadcast.** Hold your own rights to anything you play.

It isn't connected with, or approved by, any broadcaster. Channel names and styles of the past
are there as history and homage.
