# Station handbook

![PiDiffusion: Your station. Your schedule.](../../static/branding/pidiffusion.png)

How the station works, what every page and setting does, and what to do when
something goes wrong. New here? The **[quick start](00-quick-start.md)** is one
page and gets a channel on the television.

[![Scenes from the demonstration: idents, news, tuning and the control panel](../../static/help/demo.gif)](../../static/help/demo.mp4)

**[Watch the demonstration](../../static/help/demo.mp4)**: two and a half minutes, with sound.

Every page of the control panel has a **❓ Help** button, which opens this
handbook at the part about that page.

> 🧪 **This is a beta.** It runs a real station every day, but expect rough edges, and keep a
> [backup of your settings](13-maintenance.md#settings-backup-and-restore). How to report a fault
> is in the [README](https://github.com/oooshk/PiDiffusion-Television-System#reporting-a-fault).

## Start here

- **[Quick start](00-quick-start.md)**: from nothing to a channel on the
  television, in seven steps.
- **[1. Getting started](01-getting-started.md)**: what it is, what you need,
  installing it, the setup wizard, and finding your way around.

## Building the channel

Each of these feeds the next.

- **[2. The media library](02-media-library.md)**: adding your content, network
  drives, tags, episode order, and the background jobs that prepare files.
- **[3. Downloads](03-downloads.md)**: the downloader, searching, and a wish
  list for each channel.
- **[4. The schedule](04-schedule.md)**: building a week, shaping the day, eras
  and themes, regular programmes, special days, and the Rundown.

## Making it feel like television

- **[5. Junctions and continuity](05-junctions-continuity.md)**: what plays
  between programmes, the announcer, and the evening's trailers.
- **[6. Adverts and breaks](06-adverts-breaks.md)**: how long, how many, and
  where they fall.
- **[7. Branding and the Producer](07-graphics-branding.md)**: name, logo,
  ready-made brands, the kind of set it is watched on, and designing cards.
- **[8. Teletext](08-teletext.md)**: writing pages, live news and weather, the
  quiz, and the overnight loop.
- **[16. The news channel](16-news-channel.md)**: a channel that gathers, writes and
  reads the news or the sport by itself, and lends it to your other channels.

## Running it

- **[9. Live control](09-live-control.md)**: cutting away from the schedule,
  quick buttons, and the record of what went out.
- **[10. Channels and output](10-channels-output.md)**: adding channels, sharing a
  number, HDMI or composite, sound, and picture settings.
- **[11. For the viewer](11-viewers-remotes.md)**: subtitles, the on-screen
  guide, catch-up, the video recorder, and every kind of remote.
- **[12. Watching elsewhere](12-watching-elsewhere.md)**: the network stream,
  the Remote viewer, and the phone and Fire TV apps.
- **[13. Login, storage and maintenance](13-maintenance.md)**: passwords, the
  authenticator app, backups, storage, restarts and updates.

## Looking something up

- **[14. Questions and problems](14-faq.md)**: what people most often get stuck
  on.
- **[15. Every page and setting](15-menu-map.md)**: the whole control panel, page
  by page.
- **[17. What it can manage](17-what-it-can-manage.md)**: how much a Raspberry Pi can
  do, and what to turn off first.

## How it fits together

```
    Your media folders
            │  scan
            ▼
      The library ─── tags, ratings, break points, subtitles
            │
            ▼
      The schedule ── dayparts, rules, regular programmes, special days
            │
            ▼
    Playout ──────────────▶ HDMI or composite ──▶ television
       │                 └▶ network stream ─────▶ phones, other TVs
       ├── junctions ── idents, cards, trailers, the announcer
       ├── breaks ───── adverts, public information films
       ├── teletext ─── pages, subtitles
       └── live control ◀─ control panel, handset, phone
```

In one line: **your library fills the schedule, the schedule drives playout,
and everything else dresses the joins.**

## Three things worth remembering

1. **The Rundown tells you what will air.** The Schedule is the plan; the Rundown
   adds the junctions and breaks and is the one to trust.
2. **Changing how weeks are built doesn't change weeks already built.** Dayparts,
   rules, regular programmes and the mix apply from the next build.
3. **Editing a channel doesn't put it on the television.** The list at the top
   chooses what you are editing. **📺 Put to air…** is a separate press.
