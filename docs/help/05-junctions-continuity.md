# 5. Junctions and continuity

The joins between programmes: idents, cards and the announcer. This is most of what
makes it feel like a channel and not a playlist.

## What a junction is

What fills the gap between one programme and the next. A typical one:

> fade → adverts → coming-up card → on tomorrow → clock or ident, with the
> announcer

There are two kinds:

- **Between programmes**: carries the ident and "coming up next".
- **Inside a programme**: an advert break. No ident, because you are coming back to
  the same programme.

Every piece is optional. If one isn't ready in time it is left out, so a busy moment
makes a shorter junction and never a stall. If junctions look sparse, the box is
short of time to prepare: longer programmes and fewer very short slots help.

## Sequences

**Presentation › Junctions** lists what plays between programmes, grouped by when:
the start of the day, between programmes, in the middle of one, at closedown, and when
the channel has nothing to show.
Each item is a *sequence*: a list of steps.

Press **Edit** to change one, **▶ Play** to see it on the television now, or **Copy**
to start a new one from it. **+ New sequence**, or **+ Add one** beside a time of day,
makes another. A window opens with four pages, to take in order or jump between. Save
is on every page once the sequence exists.

![Changing what plays between programmes](../../static/help/junctions.jpg)

**🎬 What plays.** Press **+ Add a step**, choose one and set it up. The arrows move a
step up or down.

| Kind of step | For example |
|---|---|
| Cards | Any card from the Producer, one exact card or a random pick |
| Promos | Now & next, coming up later, on tomorrow |
| Breaks | An advert break, "End of Part 1", "Part 2" |
| Idents and clock | An ident, a promo, the clock |
| Whole pictures | Test card, teletext page, start-up caption, snow or a black screen |
| From the library | A programme, film, advert or bumper |
| Other sequences | A saved sequence as one step of a bigger one |

Each step can have a length, and says what the announcer does: nothing, the station's
own line, or one you write. Tick **Only if there is room** for a step to
leave out when time is short.

**🕘 When it plays.** Tick any of the times of day. One at the **start of the day**
replaces the built-in caption and clock.

You can limit it to certain days, hours, or programmes with a tag or a word in the
title. If two sequences fit, the more exact one wins. With no times ticked it plays
only when you run it.

**🎵 Music.** One track under the whole run, if you like.

**💾 Name and save.** Shows the whole sequence to check before you keep it. Closing the
window without saving asks first.

If you move or delete a file that a step uses, that step produces nothing, so check
your sequences after tidying the library.

### Standby or breakdown

What a channel shows when it has nothing to show: a news channel whose news is not ready,
an [Internet TV](10-channels-output.md) feed that has stopped, a channel with nothing
scheduled, or a wait between programmes of more than ten seconds.

**⏳ Make me a standby to start from**, on the Junctions page, makes a card with the
channel's logo and a countdown, and the sequence that shows it. Change either as you like,
or make your own: a sequence with **Standby or breakdown** ticked under *When it plays*, or
only a card in the Producer with that purpose ticked.

- It goes round until there is something to show.
- **The announcer says, now and then** takes up to six lines, said in turn, with the
  minutes between them.
- **+ Countdown** in the Producer counts to when the channel will be back. It says
  something else, *SHORTLY* unless you change it, when nobody can know: when a feed has
  stopped, for instance. A clock on the card shows the right time.
- It can have cards, idents, a test card and short films in it. It can't have an advert
  break, teletext or the station clock, because it is made ahead as one film.

The station makes it in the background, a few minutes after you save it, and again
whenever you change it. Until then, and on a channel with none, the plain card is shown,
or a news channel's own. **▶ Play** puts it on the television now.

## The announcer

**Presentation › Announcer.**

### Voice

![Choosing the announcer's voice](../../static/help/announcer.jpg)

| Setting | What it does |
|---|---|
| **Provider** | Kokoro sounds most natural, Piper is faster, both on this box. Google and Azure need accounts |
| **Voice** and **Speaking rate** | Who, and how fast. **▶ Test** plays it to you, not on air. During a big film it asks first, as making speech can make the picture jump |
| **Play voice-overs over the ident** | On: over the pictures. Off: on a card of their own |
| **Background ducking** | How far the music drops while someone is speaking |
| **Drop a late announcer line** | Better a silent ident than one looping while the line is made |

Two more under **Advanced** say how long a junction may wait for a line, and how far
the last ident may overrun so the announcer can finish.

### How each announcer sounds

Every announcer on the channel, the main one and those in the rota, keeps their own.
Pick a **Manner** to start from (Chirpy, Silly, Squeaky, Gentle giant, Big hall) or move
the bars:

| Bar | What it does |
|---|---|
| **Pitch** | Higher or lower, at the same pace |
| **Jumpiness** | How far the voice leaps up and down from word to word |
| **Echo** | From a small room to a big hall |

**▶ Test** beside each one plays them in the page, saved or not. It needs no television.
Lines already made in the old manner are made again as they are needed. Only the voices
made on this box, Kokoro and Piper, can be changed. The ready-made station Whizzbang
comes with a silly one.

### Presenter shift rota

Different voices at different times: a breakfast presenter, then daytime, then
evening. Outside every shift the main voice is used.

### Prepared in advance

A line can take most of a minute to make on a Raspberry Pi.

- **Record the announcer overnight** makes all of tomorrow's lines during closedown.
- **Build the forecast from recordings** records the weather words once, then
  assembles each forecast from them.

How often lines were ready is under [On Air › Voice-over
lines](09-live-control.md#voice-over-lines).

### AI-written scripts

Normally lines come from a large set of written phrasings. You can have a language
model on your own network write fresh ones, using Ollama or anything that speaks the
OpenAI style. Each channel can have its own writer, with instructions about tone, and
a second one is shared by all as a stand-in.

Lines are checked before use: one that names another channel or wanders off is thrown
away. If the server is slow or off, the written phrasings are used. Nothing depends
on it.

**Ask first** chooses which writer a channel tries before the others.

**Same for every station**, at the top, gives all your channels one set of these settings,
new channels included. It starts with those of the channel you are on, or of one that uses
AI if that one doesn't. Anything you save there then counts everywhere. Turn it off and each
channel goes back to the settings it had.

### AI on this machine

**Presentation › Announcer › AI on this machine** runs a small model on the same computer
as the station, so you don't need another. The page says whether yours is up to it:

| Machine | Advice |
|---|---|
| Raspberry Pi 4 or earlier, or less than 6 GB of memory | **Not advised.** It has all it can do with the picture, the voices and the news. Put the writer on another computer |
| Raspberry Pi 5 with 8 GB, or a small PC | Fine for announcements. News stories will be slow |
| A PC with 12 GB or more and six cores | Yes |

You can go ahead on a small machine, but you are asked first.

1. Press **Download** beside a model. The recommended one is 1.3 GB. It can be stopped, and
   carries on from there.
2. Turn on **Write on this machine**. Channels with no writer use it from then on. Those
   that have one keep it, and turn to this one only if theirs can't help.
3. Press **Try it** to hear what it would write.

**Use this one** changes to another model and **Remove** deletes it. Turning it off leaves
the models there, using nothing. For a model that isn't listed, open **Another model, from
Hugging Face** and paste the address of a single `.gguf` file; its name and size are shown
before anything is fetched.

It works at the lowest priority, answers this machine only, and gives its memory back after
a quarter of an hour with nothing to do. If it stops by itself, the reason is in
`logs/local_writer.log`: most often the model is too big.

## Trailers

**Presentation › Trailers** makes the evening's own trailers: "Later on this evening,
at nine o'clock…" over clips from the programmes, ending on the line-up.

| Setting | What it does |
|---|---|
| **Look** | Plain cards, an animated look, one you designed, or a mixture |
| **Voice** | For trailers only. Otherwise whoever is on the rota |
| **How many each evening**, and **programmes in each** | Trailers are at least an hour apart, so a quiet evening may have fewer |
| **Longest length** and **shown between** | How long, and which hours |

They are made overnight, ten to twenty minutes each. One that no longer matches the
schedule is never shown, and clips keep to the watershed for the time the trailer
airs. Under **Today and tomorrow** you can watch each finished one, or press **Make
the missing ones now**.

Saving also changes the days already built. Having fewer always works at once; a
break with no room for a new one keeps its adverts until that day is built again.

### Designing an animated one

**Presentation › Producer › Animated trailers** makes a look of your own: the opening with
your logo, the change from one programme to the next, the captions and the line-up.

1. Press **+ New animated trailer** and pick one of the six to start from.
2. Choose how the picture changes, how the logo arrives, the background, the four colours,
   the lettering and the headline word. The background can be a picture of your own.
3. The four pictures at the top follow what you choose. **Watch it move** makes a short
   film of it, without sound: a few seconds on a PC, up to a minute or two on a Raspberry Pi.
4. **Save**, then press **Use it**.

It uses the channel's logo unless you send another. Each channel keeps its own, up to 20.
Change one and the trailers made with it are made again overnight. One in use can't be
deleted until the trailers have another look. They are also offered for **Mix them up**.

---

Previous: [The schedule](04-schedule.md) ·
Next: [Adverts and breaks](06-adverts-breaks.md)
