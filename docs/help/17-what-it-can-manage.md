# 17. What it can manage

How much work the station is for the machine it runs on, what has to take turns, and
what to do if it has too much. The figures are from a **Raspberry Pi 4 with 4 GB**
running eight channels, two of them news channels. Yours will differ.

> A Pi 4 with two news channels, subtitles being made and a film playing is **close to as
> much as it can do**. It runs like that all day, but little is left over. Treat that as
> the most to ask of one, and not as a starting point.

## What is easy and what is hard

| Job | On a Pi 4 |
|---|---|
| Playing a programme in H.264, standard definition | Easy |
| Playing a 1080p film | Hard. Other work waits, or stops until the picture is steady |
| More ordinary channels | Almost nothing each. Only the one being watched is played |
| Building a week | A few minutes on a quiet machine. On a busy one, five or six minutes for each day of it |
| An announcer's line | Most of a minute in Kokoro, a few seconds in Piper |
| An AI writer on the same machine | Too much. Use [one on another computer](05-junctions-continuity.md#ai-on-this-machine) |
| A news report | About three minutes each, to write, record and draw |
| A news programme on an ordinary channel | Seconds: it is put together from reports already made |
| Drawing a ready-made station with a name of your own | An hour or more, once |
| Converting a film that isn't H.264 | Many hours, once |
| Finding break points, subtitles and adverts in a big library | Days, a little at a time |

Jobs in the last five rows are done in the background, and **the picture comes first**:
they wait while something is hard to play, and overnight is when most of them get done.
So a busy evening slows the background work down, not the television.

## How many channels

**Ordinary channels** cost very little. Each is a schedule, a look and some settings; it
isn't playing when nobody is watching it. Five or six run easily. What grows with each is the
nightly rebuild, which does them one after another, and the space for their cards and idents.

**News channels** are different, because they make their own programmes:

- One is comfortable on a Pi 4.
- Two share one newsroom, which makes one thing at a time. Both work, but each has new reports
  about half as often.
- Three or more has not been tried, and is not advised on a Pi.

If the Pi is mostly for news, use quick (Piper) voices, have new news **on the hour**, and leave
**Keep making the news** off on the one you watch less. All three are under
[the news channel](16-news-channel.md#what-it-can-and-cant-do).

**One television.** One machine plays one channel at a time, to one screen. The
[network stream](12-watching-elsewhere.md) shows that same picture elsewhere. Two televisions
on two channels means two machines.

## Memory and space

| | |
|---|---|
| Memory | 4 GB is enough; 8 GB is comfortable. Two news channels with subtitles being made used about 2.7 GB |
| The software | About 160 MB, and another 350 MB for the Python packages it needs |
| Voices | About 60 MB for each Piper voice, 120 MB for all of Kokoro's |
| An AI writer on this machine | 1.3 GB for the usual model, and about 3 GB of memory while it writes |
| A news channel | 2 to 3 GB of reports and pictures, kept for a few days and then cleared |
| Prepared clips | As much as you allow under **Station › Maintenance › Storage** |

Put the `cache` folder on a USB 3 drive if you can. A memory card is slow, and wears out.

## Signs that it has too much to do

- The picture jumps, or the sound breaks up, when nothing is wrong with the file.
- The announcer is often missing: see **On Air › Voice-over lines › Ready in time?**
- A news channel repeats its last half hour, or shows *News on its way*.
- The control panel is slow to answer.

Try these, the most useful first:

1. Turn on **Record the announcer overnight** (**Presentation › Announcer**).
2. Use Piper voices, for the announcer and the news.
3. Turn off **Keep making the news**, or remove the second news channel.
4. Turn off making subtitles and converting files, or do them while the station is closed:
   **Library › Processing**.
5. Turn off a heavy **Picture look** (**Presentation › Branding**) for films.
6. Keep the files in H.264, at 720p or less. On a television of that age you won't see the
   difference.
7. Use a Raspberry Pi 5, which is about twice as fast, or a small PC.

---

Previous: [The news channel](16-news-channel.md) ·
[Back to the contents](index.md)
