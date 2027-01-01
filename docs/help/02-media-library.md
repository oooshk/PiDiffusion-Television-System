# 2. The media library

Everything the station plays comes from here, along with everything it knows about
what it plays. The library is shared by every channel.

## Sources

A source is a folder, plus what is in it. Add them with **Library › Sources › + Add
Source**.

| Type | Holds | Used for |
|---|---|---|
| Film | Feature films | Schedule slots |
| Programme | Anything episodic | Schedule slots |
| Advert | Commercials, public information films | Breaks |
| Ident | Station idents | Junctions |
| Bumper | Into and out of a break | Breaks |

The type matters: it decides what the scheduler uses the files for. A folder of
idents marked as programmes will turn up in the wrong place.

A source can also have:

- **Tags**, given to every file in it.
- **Folder tags**, given to some folders inside it, such as `quiz` for a folder of
  game shows. Tags on nested folders add up, and new files get them too.
- **Days, dates or hours** outside which it isn't used.

**Scan subdirectories** is normally on. Turn **Enabled** off to rest a source
without losing its settings.

### What each channel draws from

With more than one channel, this table on the Sources page says what each may show:
one tick per channel, for each source or folder. A source ticked with nothing
ticked under it is used whole. Tick one of its folders and the channel is narrowed
to just the folders you pick.

### Network drives (NAS)

Also on the Sources page. **+ Add Server** connects a drive by its address and share
name, as a guest or with a user name and password. Up to three can be added this
way. Then add folders from it as sources: the drive is offered in the folder picker.

It needs a [one-time setup](01-getting-started.md#optional-extras-that-need-setting-up-once).
Passwords are kept in a file only the station can read.

## Scanning

**🔄 Scan Media** on the Library page looks through every enabled source and
remembers what it finds. Scan after adding or moving files yourself. Anything the
Downloader puts in a library folder is found without it.

It is worth scanning after adding short clips such as idents and bumpers, because
some preparation follows from it: a clip with no sound track, for example, has a
silent one added, so the television doesn't lose the start of what comes next.

## The library page

Choose a source to see its folders and files. Then you can:

- **Browse by tag** across every source.
- **Bulk-tag a whole series** in one go.
- **Select several files** to switch off, switch on, move or delete.
- **Put folders in this channel's line-up**, one click each.
- Press **Edit** on a file for everything about it.

### Editing a file

| Part | What's there |
|---|---|
| **Overview** | Title, type, series and episode, synopsis, rating, watershed, tags, and a look-up online |
| **Picture & sound** | Thumbnail, which soundtrack to play, and leader detection |
| **Breaks & timing** | Where adverts go, several episodes in one file, and Split / Trim |
| **Subtitles** | Find, remove, or line them up with the sound; always on, for foreign-language films |
| **On air** | What should come before or after it, whether it may fill gaps, and how the announcer goes over it |
| **History** | When it aired and when it's next |
| **File** | Where it is, move, switch off, delete |

**Announcer over this ident**, on the On air part, is for idents with music worth
hearing. The announcer can wait until the music ends, or come in for its last
second.

### Splitting and trimming

**✂ Split / Trim** cuts the ends off a recording, or cuts a reel of adverts into
separate files. Click the strip to move, drag a marker to fine-tune, and press
**Suggest cut points** to have them found.

Trimming normally replaces the original, so anything scheduled under its name keeps
working. The work is done in the background, one file at a time, and you can close
the page. The original goes only once the new file is made and is the right length.
A restart stops the job and leaves the original alone.

## Tags

Tags are how the schedule finds what it wants. When a daypart asks for children's
programmes at four, tags are what it matches.

The station keeps to a fixed list and translates what you type, so "sitcom" becomes
`comedy` and "movie" becomes `film`:

```
film · kids · cartoon · news · local_news · national_news · sport
documentary · music · variety · quiz · chat-show · soap · series
comedy · drama · sci-fi · fantasy · horror · thriller
```

Other tags, such as `christmas`, work too, for [seasons](04-schedule.md#seasonal-content)
and rules of your own.

## Series and episode order

Series and episode numbers come from file names such as `S02E05`. The station
remembers which episode it last showed, so a series goes out **in order**, week to
week.

For files named some other way, open one and fill in Series, Season and Episode, or
use **Detect series for files missing it**.

A file holding several episodes can be marked as **multi-episode**. The station
finds the joins and waits for you to accept them, and each episode can then be
scheduled by itself. The file isn't cut.

## Needs attention

The top of the Library page lists what is waiting for you to decide. It only
appears when there is something.

**🎞 Multi-episode files**: check where each episode starts, and accept.

**🕐 Leaders**: old recordings often start with a clock, colour bars or a line-up
card that was never meant to go out. Each is shown with the picture that would be
cut and the first that would air. Nudge the cut if it's wrong, then **✓ Trim it** or
**✗ Not a leader**. Sort by title to deal with a whole series at once.

**✂ Adverts and clocks inside recordings**: another channel's break, or the clock
between the parts of a master tape. Press **Leave out** and it is never played; one
of your station's own breaks goes where it was. Check these one at a time: a dark,
still end card can look like a clock.

**⏳ Held for conversion**: files waiting to be made [playable](#playable-formats).

Nothing is trimmed or left out until you say so, and the files themselves aren't
changed.

## Processing

**Library › Processing** has the background jobs. They work a little at a time, and
hold back while something demanding is on.

### Enrichment

Fills in what a scan can't: thumbnails, tags, ratings, subtitles beside the file,
and **ad-break points**. Break points are the ones worth waiting for. The station
looks for the fade to black and dip in sound that a real commercial break left
behind, so your breaks land where the programme was made to be broken.

Finding them reads the whole file. Under **Advanced: pacing** you can set how long
to wait between files.

**Still missing** shows how much is left. **Classify library now** tags everything
from folder and file names alone, in one go.

### Subtitles

Looked for in this order:

1. A `.srt` file beside the programme.
2. **OpenSubtitles**, with a free key from your account there.
3. **Generated here**, by listening. This is slow (hours for a film on a Pi), so it
   works through what is scheduled in the next few days, soonest first. **Adverts
   and public information films** can be done on their own. It needs a program that isn't
   included: [how to add it](01-getting-started.md#subtitles-by-listening).

How they look on screen is under [Station › Subtitles &
guide](11-viewers-remotes.md#subtitles).

### Playable formats

A Raspberry Pi can't play some modern files smoothly, usually those marked "10bit"
or "HDR". With this on, they are kept off the schedule and converted once, in the
background. The original is kept unless you say otherwise. A film can take many
hours, spread over several nights. Leave it off on a fast computer.

### Leader trimming, and adverts and clocks inside recordings

The switches for the two searches described [above](#needs-attention). Clocks inside
recordings are looked for only after closedown, so a big library takes several
nights.

### Online lookups

Programme details from TVmaze (no key needed) and film details from OMDb (a free
key). Only the title is sent.

## Switched off

**Library › Switched off** lists everything that is never picked for air: when it
was switched off, and how. Nothing there is deleted. Open one to check it, or switch
it back on.

A file can be switched off here, in its Edit window, from the as-run log, or from
the handset while it's on.

---

Previous: [Getting started](01-getting-started.md) ·
Next: [Downloads](03-downloads.md)
