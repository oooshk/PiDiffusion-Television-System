# 10. Channels and output

## Channels

**Station › Channels.** Each channel has its own schedule, branding, junctions,
breaks, announcer and teletext. The library, output and remotes are shared.

### Adding a channel

**+ Add a channel** opens a short version of the setup wizard. First decide what kind it is:

| Start from | What you get | What it needs from you |
|---|---|---|
| **Coast, Matinee, Whizzbang, Limelight** or **Nightwave** | A finished station: name, logo, idents, music, hours, adverts and the kinds of programme that suit it | Films or programmes. Until there are some it shows test ones |
| **PDNN** or **PDSN** | A [news or sports channel](16-news-channel.md) that makes its own programmes | The internet, a voice, and a quarter of an hour. No programmes |
| **Internet TV** | A live channel from an address on the internet or your own network. See [below](#internet-tv) | The address of the feed |
| **My own** | An empty station in a style you choose | A name, a logo if you have one, and programmes |
| **My own**, with **Copy settings from** | Another channel's setup to change | Whatever you want different |

What each ready-made station looks like, its hours and its adverts are in
[Ready-made branding](07-graphics-branding.md#ready-made-branding).

Then, step by step:

1. **Your channel.** Press a station, or **My own**, and check the name, the short name and the
   number. **Numbers** go from 1 to 99 and need not run on: 1, 2, 3, 7 and 9 is five channels.
   With both a 1 and a 12, pressing 1 on the remote waits a moment to see whether a 2 follows.
   The channel is made when you press **Next**. If you then change your mind, remove it
   [as below](#each-channels-buttons).
2. **Your media.** Tick the parts of the library it may use. **Choose folders** narrows one down
   to some of its folders, such as Childrens, and **Find a folder** searches all of them by name.
   For a ready-made station the folders that suit it are offered first, with one button to use
   only those. Its idents and break bumpers are made for you. A news channel needs only adverts.
3. **Look and sound.** A ready-made station's designs are made while you carry on. Choose the
   announcer, and how they sound.
4. **Teletext.** Whether it has a text service, its design and what is in it.
5. **First week.** Nothing to press. The channel shows a test **Programme** and test **Adverts**
   from the moment it is added. Then a week is built from the folders you chose and takes their
   place, which can take a few minutes and carries on if you finish early. If nothing was chosen,
   or there was nothing to fill a gap, the test programmes stay there. **📺 Put it on the TV now**
   changes the television to it.

After that the channel is set up like any other. A new week is built under **Programming ›
Build**, and waits for you to look it over. To keep it fresh without you, turn on the nightly
rebuild on the same page: **it is set for each channel**, and a new channel starts with it off.

If you give a ready-made station a name of your own, its films are drawn again with that name,
which can take an hour or more on a Pi. It can be watched meanwhile.

How many channels a Pi can run is in [What it can
manage](17-what-it-can-manage.md#how-many-channels).

### Each channel's buttons

| Button | What it does |
|---|---|
| **Edit its settings** | Points the Programming and Presentation pages at it |
| **✎ Name & number…** | Its name, the number you press on the remote, and which settings it shares with the main station |
| **📁 What it shows…** | Which folders it may use |
| **🕘 Share a number…** | Gives it another channel's number for part of the week. See [below](#two-stations-on-one-number) |
| **📺 Put to air…** | Puts it on the television. Press twice |

**Remove** is under **✎ Name & number…**. The channel's schedule and settings are kept.
Add one with the same name later and set-up offers to bring the old one back as it was.
Leave that unticked and the new one starts from nothing.

Only the channel being watched is played. The others keep to their clock, so changing
to one joins it part-way through, as it would have been. A news channel nobody is watching makes
its news less often, unless you ask it to [keep on](16-news-channel.md#when-nobody-is-watching-it).

### Internet TV

A channel can show a **live feed** instead of programmes of its own: an official stream from the
internet, or something on your own network. The station's own player shows it on the television,
and it is changed to like any other channel.

1. **Station › Channels › + Add a channel**, and choose **Internet TV**.
2. Give it a name, a number and the **address of the feed**. That starts with `http`, `https`,
   `rtsp`, `rtmp`, `srt`, `udp` or `rtp`, and often ends in `.m3u8`. The address of a web page
   with a player on it will not do, nor a list of channels, nor a service that only works in
   its own app.
3. Press **Test this address**. It says what the feed sends and shows a picture from it, and
   warns you if it is likely to be too much for a Pi 4.
4. Press **Add it**.

What is different about it:

- The guide has one entry for it, **Internet TV** or whatever you type under **What the guide says**.
- It has no schedule, adverts, trailers, announcer or teletext, can't be recorded, and can't
  share a number. The pages for those are put away while you are editing it.
- **It takes longer to come up**, often several seconds, because the feed has to be fetched first.
- If the feed stops, a **Service interrupted** card is shown and the channel comes back by itself
  once the feed answers.
- It uses the internet all the time it is on: a gigabyte or more an hour for high definition.

To change any of it, choose the channel at the top of the page: its settings are on a tab with its
name on it, under **Programming**. Its corner logo is off until you turn it on there.

Feeds come and go, and change address without notice. Only use ones you are allowed to. In the
UK, watching live television needs a TV Licence, over the internet too.

### Two stations on one number

Two or more stations can share a channel number and take turns, as a children's
channel and an evening one did on early satellite, Thames and London Weekend did on ITV,
and TV-am did every morning. Press **🕘 Share a number…** on the station that is to be
the guest, choose whose number it shares, and say when it is on:

- **Same time on chosen days**: every day from 18:00 to 02:00, say.
- **From one day to another**: from Friday 17:15 to Monday 06:00.
  This is how to have a weekend station and a weekday one: the weekday station is the one
  whose number it is, and the weekend one is the guest.

The other station has the rest of the week. Several guests can share one number, as long
as no two are on at once. Each station keeps its own look, programmes, adverts, announcer
and teletext, and is still set up separately. The guest's own number is out of use until
you press **Stop sharing**.

At the changeover the first station finishes its programme and has its closedown,
without the teletext or test card. Then its announcer hands over by name, over its own
ident: "Goodbye from Whizzbang. Coming up next, Limelight." The next one opens with its
ident and its first programme. Untick **Say goodbye** to go straight to that. If the number has closed down for the night, the next station
does its full start-up in the morning.

**Build a new week for both stations after sharing.** The builder leaves the other
station's times free and finishes in time for the changeover. A week made before has
programmes at times when the station is no longer on; the page says **needs a new week**
until it has been done. In the meantime a programme with up to a quarter of an hour left
is allowed to finish, and a longer one is cut.

The programme guide shows one row for the number, with both stations' programmes in it.

### Sharing settings with the main station

A channel can follow the main station's settings, file by file: **Use the main
station's** shares one, and **Make its own** takes a copy.

### Copying settings

**⇄ Copy settings…** copies chosen dayparts, rules, seasons, sequences, cards and more
from one channel to another. It shows what would be new or changed, and can be undone.
The same button is on the pages those settings live on.

### Changing channel

What the television shows for the two to five seconds a change takes:

- **Snow**, straight away.
- **Keep playing**: the old channel carries on until the new one is ready.
- **Tuning bar**: a needle moves along a scale, through snow, to the next channel.
  Choose what it shows as it goes: **channel numbers** counting from the old channel to
  the new, or the channel and frequency on a **VHF**, **UHF** or **cable** set. Your
  channels are spread along the band; the numbers on the remote stay the same.

![The tuning bar, on its way to another channel](../../static/help/tuning.jpg)

## Output

**Station › Output.**

### HDMI or composite

A Pi 4 can send its picture as composite video, for an old television, through the
3.5 mm socket. You need a **4-pole plug to three phono plugs** cable: yellow, red and
white. Some are wired differently. If yellow gives no picture, try red.

It's one or the other: composite turns every HDMI socket off, and the Pi decides when
it starts.

1. Choose **Composite**, or **HDMI** to go back, and tick **Arm**.
2. Press **Switch and restart the Pi now**, or **Switch at the next restart**.
3. It comes back in a minute or two. The page reconnects by itself.

The picture is UK PAL, 576 lines, with sound from the same socket. The television's
own remote can't work over composite; other remotes can. You can always switch back
from a phone or computer.

It needs a [one-time setup](01-getting-started.md#optional-extras-that-need-setting-up-once).
If the panel can't be reached at all, put the card or drive in another computer and
copy the newest `config.txt.bak-video-…` over `config.txt`.

### Sound output

| Choice | Where the sound goes |
|---|---|
| **Automatic** | Wherever the picture goes |
| **HDMI 0** | The HDMI socket next to the power socket |
| **HDMI 1** | The other HDMI socket |
| **Headphone / AV socket** | The round 3.5 mm socket |

It moves in a second or two, and the programme carries on. If in doubt choose
**Automatic**.

### HDMI display

| Setting | What it does |
|---|---|
| **Video output** and **Video decode** | Leave these alone without a reason |
| **Video output port** | Pick the one marked "connected" |
| **Audio language** | Which soundtrack to take when a film has several |
| **Lower the picture** | For a Slingbox, which cuts off the top edge. 2% is usually enough |
| **A/V sync delay** | If sound and picture are out of step (under Advanced) |
| **Extra mpv flags** | For the player, with common ones explained (under Advanced) |
| **Evens out volume across clips** | So a loud advert startles nobody |
| **Run films 4% fast, as British television did** | Off: films play at their own speed. On: smoother on a 50 Hz television, but faster and a little higher in pitch. Build the week again after changing it, as films take a different time |

**Apply display settings** restarts the player: about two seconds.

### Playout safety

- **Recover from audio trouble** takes a programme off if the box clearly can't play
  it.
- **Show the console when Off Air** hands the screen back to the Pi, and does not hold
  on black.

---

Previous: [Live control](09-live-control.md) ·
Next: [For the viewer](11-viewers-remotes.md)
