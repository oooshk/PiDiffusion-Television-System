# 1. Getting started

In a hurry? Use the [quick start](00-quick-start.md). This chapter covers the same
ground with the reasons.

## What this is

A television station built from your own media library. It isn't a list to choose
from: it is a schedule with a clock, with junctions between programmes, an
announcer, advert breaks, idents, teletext and a closedown. Turn the television on
and the station is already mid-programme, as television used to be.

It can run several channels, and you change between them with a remote.

The picture goes out of the box's own HDMI socket, or composite for an old
television. It can also be [watched on phones and other
televisions](12-watching-elsewhere.md).

> **Content is your responsibility.** The station plays what you point it at. It
> comes with no films, programmes or adverts, only made-up stations whose pictures
> and music were made for it.

## What you need

- A **Raspberry Pi 4 or 5** with 4 GB or more (8 GB is comfortable), or any Linux
  computer with an HDMI output
- **Python 3.9** or newer
- **FFmpeg**, which builds the cards, idents and clips
- **mpv**, the player
- A **fixed-width font**, if you want one of your own. A free one is put at
  `fonts/Courier-Bold.ttf` the first time the station starts; put a Courier there instead for
  more of a typewriter look
- **Your media**, on a disk, a USB drive or a network drive

## Install

```bash
wget https://raw.githubusercontent.com/oooshk/PiDiffusion-Television-System/main/install.sh
bash install.sh
```

| To | Add |
|---|---|
| See what is here and what is missing, and change nothing | `--check` |
| Leave something out | `--without subtitles`, or any of `voices`, `subtitles`, `stream`, `buttons` |
| Have an [AI writer on this machine](05-junctions-continuity.md#ai-on-this-machine) too. Not for a Pi 4 | `--with ai` |
| Use another port, if something else has port 80 | `--port 8080` |
| Go ahead without being asked | `--yes` |

Run it as your own user, not with `sudo`. It leaves your settings, schedule and files alone, so it
is safe to run again: after an update, after a failure, or to add what you left out.

A Pi must be running the **Lite** system. A desktop keeps the screen to itself.

### What is put in

| Part | What it is for |
|---|---|
| **mpv** and **FFmpeg** | Playing everything, and making cards and clips |
| The Python packages | The station itself, the downloader, and the speech programs. They go in a folder of their own, `venv`, and don't mix with the computer's |
| **Voices** | Two voice engines: **Kokoro** for the announcer, with all its voices, and **Piper**, which is quicker, for the news, with Cori and the northern English man. Either can be chosen for anything |
| **whisper.cpp** | Making subtitles by listening. Off until you turn it on |
| Permissions | For the screen, sound and remotes, and for the Reboot and network drive buttons |
| Two services | Starting with the machine, and the network stream, which is off until you turn it on |

One more is offered, and only put in if you say yes: **an AI writer**, for livelier announcements and
better words for the news. It is a 1.3 GB download and wants a machine with power to spare, so on a
Raspberry Pi 4 it is advised against. One on another computer does the same job. Either can be set up
later: see [AI on this machine](05-junctions-continuity.md#ai-on-this-machine).

### Straight on, or in a container

A **container** is a sealed box that holds a program and everything it needs. What is inside can't
change the rest of the computer, and it can be thrown away in one go. **Docker** is the program
that runs them; the script installs it if you choose this.

| | Straight onto the computer | In a container |
|---|---|---|
| Best for | A Raspberry Pi that is only the television | A computer that does other things too |
| Kept apart from the rest | Only its Python packages are | Yes, all of it |
| What it can see | What your user can | Its own folder, and the folders of films you name |
| Television picture and sound | Yes | Yes, if nothing else is using the screen |
| Reboot and network drive buttons, Bluetooth remotes, network stream | Yes | No. Connect drives on the computer itself |
| To take it away | By hand | `docker rm -f pidiffusion` |

> 🧪 The container is **new and not much tried**. If the picture matters most, install straight on.

```bash
bash install.sh --container --media /mnt/films --media /mnt/programmes
```

The folders have the same names inside. To show it another later, run that again with all of them.
Your settings stay in the station's own folder, not in the container.

### By hand

For another kind of Linux, or to see each step:

```bash
sudo apt install ffmpeg mpv git python3-venv python3-dev build-essential
git clone https://github.com/oooshk/PiDiffusion-Television-System.git retro-tv-station
cd retro-tv-station
python3 -m venv venv
venv/bin/pip install -r requirements.txt
mkdir -p logs && touch logs/tvstation.log
```

- **To run by itself**, copy `tvstation.service` to `/etc/systemd/system/`, change the user and
  folders in it to yours, and run `sudo systemctl daemon-reload` and `sudo systemctl enable --now
  tvstation`. It restarts the station if it ever stops, and lets it use port 80 and the screen.
- **To try it without a service**, run `STATION_PORT=8080 venv/bin/python app.py` in the folder.
- **Voices** go in `tts_models`. Their addresses are in `install.sh`.
- **For a control panel without a television**, put `{"mode": "web"}` in
  `config/playout.json` and restart.

### Subtitles by listening

Only for programmes that have no subtitles and none to be found online. It is the heaviest job
there is, so leave it off on a busy Pi. The script puts it in. By hand, from the station's folder:

```bash
sudo apt install build-essential cmake
git clone https://github.com/ggml-org/whisper.cpp tools/whisper.cpp
cmake -S tools/whisper.cpp -B tools/whisper.cpp/build
cmake --build tools/whisper.cpp/build --config Release -j 2
mkdir -p models
sh tools/whisper.cpp/models/download-ggml-model.sh base.en models
```

Then turn it on under **Library › Processing › Subtitles**, which says if anything is missing.

### Optional extras that need setting up once

Some buttons need an administrator's permission that the station doesn't have.
The script sets up the first, second and fourth. Each can also be done by hand, once, on the
Pi, from the station's folder:

| For | Run |
|---|---|
| The Reconnect NAS and Reboot buttons | `sudo bash docs/system-actions-setup.sh` |
| Adding network drives from the panel | `sudo bash docs/system-actions-setup-nas-generic.sh` |
| Network drives that reconnect by themselves | `sudo bash scripts/install-nas-heal.sh` |
| Switching between HDMI and composite | `sudo bash docs/video-output-setup.sh` |
| Watching on phones and other televisions | see [Watching elsewhere](12-watching-elsewhere.md) |

Until then those buttons say they aren't set up.

### How much it can do

A Pi 4 runs several ordinary channels easily, and one news channel comfortably. Two news
channels are about its limit. [What it can manage](17-what-it-can-manage.md) has the figures.

## The setup wizard

The wizard opens on a new installation. Each step can be skipped, and everything in
it can be changed later.

![Choosing a station in the setup wizard](../../static/help/setup-station.jpg)

| Step | What it sets |
|---|---|
| Station | A ready-made station to start from, or your own name; and its hours and adverts |
| Media | Where your films, programmes, adverts, idents and bumpers are. Leave it empty and test programmes and adverts play until you add some |
| Look and sound | A ready-made station brings its own logo for the corner of the picture. With one of your own, add a logo, or leave it empty to show the short name |
| Teletext | Whether the channel has a text service, its design, and what is in it |
| Announcer | Which voice, with a test button |
| Television | Picture size and sound, with a test card and tone |
| Online extras | Optional keys for programme details and subtitles, and your weather town |
| Security | Optional password |
| First week | Puts test programmes on straight away, then builds a week from your library in their place |

It ends with a list of anything still missing. **Station › Maintenance › Run setup
again** brings it back, with your answers kept.

## Finding your way around

The panel has five sections along the top, and each has its own row of pages.

| Section | What it's for |
|---|---|
| 🔴 **On Air** | What is happening now. Always follows the channel on the television. |
| 📅 **Programming** | What airs on a channel, and when. |
| 🎙 **Presentation** | How a channel looks and sounds around its programmes. |
| 📁 **Library** | The files every channel shares, and the jobs that prepare them. |
| ⚙️ **Station** | The box itself: channels, output, remotes, login, upkeep. |

[Every page and setting](15-menu-map.md) lists what is on each one.

**Pages with several parts** have a menu down their left side, or across the top on a
phone. Press one to see it. The page opens where you left it.

**The sidebar** is always there: the On Air switch, the network stream, what is on
now and next, and a remote control.

**The channel list** at the top appears once there is more than one channel. It
chooses which channel you are *editing*, on the Programming and Presentation pages.
It doesn't change the television: for that, press **📺 Put to air…** twice. The
channel marked **● on the TV** is on air. On Library and Station pages the list is
grey, because those belong to every channel.

**A coloured bar** at the top of a page means you are editing a channel that isn't
on air, or one that still shares that setting with the main station.

## How settings are kept

Everything you set lives in `config/*.json`. Those files are kept out of git, which
carries only `config/*.example.json` templates, copied across on first run. So:

- Updating the software never touches your settings.
- Nothing of yours is included if you share your copy of the code.
- Delete a settings file and it comes back from its template at the next start.

Each extra channel has its own folder under `config/channels/`.

Paths that differ between machines are in `config/system_paths.json`; see [Where
things live](13-maintenance.md#where-things-live).

## When changes take effect

| What you changed | When it applies |
|---|---|
| Most settings in the panel | Straight away |
| Anything about how weeks are built | From the next build |
| Advert break rules | From the next programme |
| A file in `static/` | When you reload the browser |
| A `.py` file, or one in `templates/` | After a restart |

**Station › Maintenance › Restart station** restarts the software. It takes about
twenty seconds, and the programme carries on where it should be. Do it during a
programme, not a break: the sidebar shows when the next break is due.

---

Next: [The media library](02-media-library.md)
