# 4. The schedule

What airs and when. Junctions, breaks, the guide and teletext listings all follow
from it. Each channel has its own.

## How a schedule works

![A day's schedule in the control panel](../../static/help/schedule.jpg)

A schedule is seven days, each a list of slots with a start time, a length and what
should fill it.

A slot is a promise about the clock. If a programme is shorter than its slot, the
station fills the gap; if it runs long, the next junction takes it up. That is what
makes it feel like television and not a queue of files.

**Programming › Schedule** is the plan, one tab per day. Press **+ Add Programme**
to add a slot, or a slot to change it.

## The Rundown

**Programming › Rundown** is what will actually go out: every programme, ident, card,
break and trailer, with predicted times. The adverts are chosen as each break
arrives, so their number is an estimate. The rest is exact.

When the Schedule and the Rundown disagree, the Rundown is right. It opens on what is
on now, and follows it.

## Build

**Programming › Build** fills a week from your library.

| Setting | What it does |
|---|---|
| **Content mix** | How much of the time goes to films and how much to programmes |
| **Don't repeat anything shown in the last … days** | Remembers past builds. If nothing would be left, it is ignored for that slot |
| **Films made in or after … wait until 9pm** | Keeps modern films out of the day. 0 turns it off |
| **Leave out what another channel is showing that day** | No clash of films or series between channels |
| **Programme genre mix** and **Film genre mix** | Leans the choice towards some kinds. Leave at 0 to pick freely |
| **Only schedule fast (H.264) content** | Skips films that would need a long conversion. Leave it on, on a Pi |

**🎬 Generate Weekly Schedule** builds a week and shows it to you. Nothing changes
until you press **✓ Accept & Save**.

**Auto — every night** rebuilds the day that has just finished, so that next week
isn't a repeat of this one. It takes a few minutes, from 4am, once the channel has been
closed for an hour. One that was missed waits until nothing is being watched, or for 10pm.

**Regenerate just one day** saves that day straight away and leaves the rest.

## Format

**Programming › Format** is the shape of the channel's day.

### Era presets

**Station preset** runs a channel the way one of a given country and time ran: its
hours, the shape of the day, how much advertising, and the kind of set it was
watched on. They cover Britain from Baird's experiments in 1932 to satellite in the
1990s; America, Australia and New Zealand; and film, music, news, children's and
repeats channels for anywhere.

**Preview** first. It says what will change, and which kinds of programme the preset
expects that you have none of.

1. The picture and the advert limits change straight away. The hours and programmes
   change in days built from then on.
2. Your regular programmes stay, unless you untick that.
3. The nightly rebuild, the start-up and the trailers are left alone.
4. **Undo** puts everything back, one preset at a time.

A channel opens once and closes once a day, so an era with a gap in the afternoon
has it filled. Where a figure is a guess, the preset says so.

### Themes

A theme makes a channel *about* something: the 1980s, pop music, history.

1. Type it and press **Find programmes**. What clearly fits is ticked. What might is
   listed with the reason.
2. Tick and untick, or search for more. "Sci-fi and history" finds anything that is
   either. "Comedy films" finds only what is both.
3. Look at how long the ticked programmes would last before repeating. If that's only
   a few days, use the theme for some hours or days.
4. Press **Use this theme**, then build a week.

Adverts, idents and short fillers still come from the whole library. A channel with
[a folder of its own](03-downloads.md#the-wish-list) can have everything in it on the
theme, now and later.

### Broadcast day

When the channel opens and closes, for each day. 24 is midnight. Also here:

- **Teletext during closedown**: pages in turn with the test card, overnight.
- **Start-up routine**: a caption, then a clock up to the first programme, and how
  long each lasts.

The goodnight is shown once. Come back to a channel that has closed down and you join
it where it has got to, usually teletext.

To design your own start-up or closedown, build a sequence in [Presentation ›
Junctions](05-junctions-continuity.md#sequences).

### Dayparts

Names for parts of the day, such as daytime, peak or late night, for every day or
some. Rules use them.

### Rules

| When | What it can do |
|---|---|
| A **rating** | Only after, or only before, a time. This is the watershed |
| A **daypart** or **day of the week** | Only show programmes with a tag |
| **After a programme** with a tag | Play something next, or put in a bumper or an ident |

**Only at this time** also keeps that kind of programme out of the rest of the day.

If nothing fits a daypart, the station uses general programmes and doesn't leave a
hole.

## Days

**Programming › Days**, for regular programmes and special days, is what gives a week its shape. The builder
works around everything here.

### Recurring programmes

A series, tag or folder pinned to a time on chosen days: regional news at six, the
soap at half past seven. More shows can follow straight after in the same slot.

**Folder** plays everything in one folder, in order, and still works if the folder
is moved. Use **tag** for files with no episode numbers. If you have a news channel,
**News from a news channel** gives this one a news programme: see
[the news on your other channels](16-news-channel.md#the-news-on-your-other-channels).

One timed for when the channel is shut is left out, so check these after changing the
channel's hours. A time after midnight counts as the end of that day's evening.

### Series scheduling

How often each series comes round: one episode a week at a set time, or three a week
wherever they fit. Press **↻ Scan library** first. It also shows missing episode
numbers.

### Seasonal content

Dates when some tags are preferred: Christmas, Easter, summer. **Strength** runs from
a gentle nudge to always. Two ticks make it stricter:

- **Exclusive**: only these during the season.
- **Only air these items during this season**: keeps Christmas adverts out of July.

Seasons can apply to idents, bumpers, adverts, programmes and films.

### Special days

Line-ups that come round every year. Each has a name, a running order and a date: the
same date each year, a day around Easter, or a weekday in a month.

1. Search the library and add programmes in the order they go out.
2. The first needs a time. Give another one a time only if it must start then.
3. Tick **No breaks** for a church service or a royal message.
4. **Preview the day** shows the real times, and says if something runs over.
5. **Put on air** lays it out for its next date.

Tick **Put it on air by itself** to have that done every year, three weeks before.

On its date, a special day stands in for the normal weekday. A green banner on the
Schedule says so, and changes there are for this year only. Rebuilding the week
leaves it alone. **Use the regular … instead** removes it.

## What's covered

**Programming › What's covered** shows what your dayparts, rules and regular slots
find in the library: by time, by rule, or by folder. Look here when a rule seems to
do nothing. You can add a tag to a folder on the spot.

## When something doesn't air

A slot is a request. If nothing matched its tags, rating and watershed, the station
used something else, and the Rundown shows what.

The commonest cause is that **the files couldn't be seen when the week was built**.
If a network drive is down at that moment, its programmes simply aren't there, and
the builder fills the slot with something it can see. If a regular programme has gone
missing:

1. Check the drive: **Station › Maintenance › Reconnect NAS drive**.
2. Scan the library.
3. Build the day or week again. A schedule doesn't repair itself.

---

Previous: [Downloads](03-downloads.md) ·
Next: [Junctions and continuity](05-junctions-continuity.md)
