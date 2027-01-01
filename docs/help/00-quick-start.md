# Quick start

From nothing to a channel on the television. Allow about half an hour, most of it
waiting.

**You need:** a Raspberry Pi 4 or 5 (or any Linux computer), a television on its
HDMI socket, and some video files. You can start without the files: a made-up
station comes with the software.

> 🧪 **This is a beta.** It runs a real station every day, but expect rough edges, and keep a
> [backup of your settings](13-maintenance.md#settings-backup-and-restore). How to report a fault
> is in the [README](https://github.com/oooshk/PiDiffusion-Television-System#reporting-a-fault).

## 1. Install it

Start with a 64-bit Raspberry Pi OS **Lite**. On the Pi:

```bash
wget https://raw.githubusercontent.com/oooshk/PiDiffusion-Television-System/main/install.sh
bash install.sh
```

It shows you what it will put in, asks for your password once, and does the rest: the player, the
voices, speech recognition and the service that starts the station with the Pi. On a Pi it can
take half an hour or more. If it is interrupted, run it again and it carries on.

It asks whether you would like it **straight onto this computer** or **in a container**. For a Pi
that is only the television, press Enter for the first. [More about
that](01-getting-started.md#straight-on-or-in-a-container).

## 2. Open the control panel

On any computer or phone in the house, open the address the script gave you:
`http://<the-pi's-address>/`. The setup wizard starts.

## 3. Choose how to begin

- **A ready-made station** comes with its own logo, idents, music, start-up and
  closedown. Coast is chosen for you. Press **Next** on every page to see it working
  first.
- **My own** asks for a name, a style and a logo.

Your folders can wait. Clips that say "Programme" and "Advert" play until you add some.

You can press **Finish later** at any point, and come back to it under
**Station › Maintenance › Run setup again**.

## 4. Add your files

**Library › Sources › + Add Source.** Pick a folder and say what is in it: films,
programmes, adverts, idents or bumpers. One folder per series works best. Then
press **🔄 Scan Media** on the Library page.

Files on a network drive? Add the drive first, under **Network drives (NAS)** on
the same page.

## 5. Build a week

**Programming › Build › 🎬 Generate Weekly Schedule.** Look it over and press
**✓ Accept & Save**. Whatever is on finishes first, and the new week follows.

To make it feel like a particular time, go to **Programming › Format › Station
preset** first and choose an era.

## 6. Switch it on

In the sidebar, turn on **On Air / Off Air**. The channel appears on the
television, already part-way through whatever should be on now.

## 7. Get a remote

On your phone, open `http://<the-pi's-address>/remote`. To use the television's
own remote or a Bluetooth one, see **Station › Remotes**.

## Now make it yours

| To | Go to |
|---|---|
| Give it a name and a logo, or a ready-made brand | Presentation › Branding |
| Choose the announcer | Presentation › Announcer |
| Show a series at the same time every week | Programming › Days |
| Set how many adverts there are | Presentation › Advert breaks |
| Choose what fills a gap between programmes | Presentation › Advert breaks |
| Have the nightly rebuild keep the week fresh | Programming › Build |
| Let the station find break points and tags | Library › Processing |
| Add more channels, ready-made or your own | [Station › Channels](10-channels-output.md#adding-a-channel) |
| Have a news or sports channel that makes itself | [The news channel](16-news-channel.md#starting-one) |
| Set a password | Station › Login & security |
| Save a copy of all your settings | Station › Maintenance |

## If it doesn't work

- **Nothing on the television:** is mpv installed? The sidebar says so if not.
  Then check **Station › Output › HDMI display**.
- **Picture but no sound:** **Station › Output › Sound output**, and choose
  **Automatic**.
- **The week is empty or repeats itself:** the library is small, or the folders
  aren't being seen. **Library › Sources** shows how many files each one has.
- **The picture jumps, or everything is slow:** the machine may have too much to do. See
  [what it can manage](17-what-it-can-manage.md).

More in [Questions and problems](14-faq.md).

---

Next: [Getting started](01-getting-started.md), the same ground with the reasons
