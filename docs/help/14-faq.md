# 14. Questions and problems

`logs/tvstation.log` records what the station did and why. **On Air › As-run log** is
the friendlier version.

## The control panel

**Where is it?**
`http://<the-pi's-address>/`, or `http://localhost/` on the box itself.

**I changed something and nothing happened.**
Changes to how weeks are built apply from the next build. See [When changes take
effect](01-getting-started.md#when-changes-take-effect). If you have more than one
channel, check which one the list at the top says you're editing.

**A page I remember has gone.**
See [every page and setting](15-menu-map.md).

**I've forgotten the password, or lost the phone with the app on it.**
Log in with the password if you have it. If not, see [Login and
security](13-maintenance.md#login-and-security).

**When is it safe to restart?**
During a programme. A restart in a break cuts it short.

## The picture

**Nothing on the television.**
Is **On Air** on, in the sidebar? If it says mpv isn't installed, install it. Then
check **Station › Output › HDMI display › Video output port**, and that the station
runs as a service.

**The picture has frozen, or programmes are missing.**
Usually a network drive has dropped. Press **Reconnect NAS drive** under **Station ›
Maintenance**.

**The picture stutters.**
On a Pi, usually a 10-bit file. Turn on [playable
formats](02-media-library.md#playable-formats). A heavy picture look on a large film
can do it too. If it happens with everything, the machine has
[too much to do](17-what-it-can-manage.md#signs-that-it-has-too-much-to-do).

**Films judder when the camera moves.**
On a 50 Hz television, turn on **Run films 4% fast, as
British television did** (Station › Output › HDMI display).

**The top is cut off on a Slingbox.**
**Station › Output › HDMI display › Lower the picture**. 2% is usually enough.

**Part of the picture is zoomed in.**
The station enlarges a small picture that sits inside a border. If it has judged one
wrongly, that programme can be left out of it in `config/picture_box.json`.

**Cards are blank or have no words.**
The fixed-width font, `fonts/Courier-Bold.ttf`, is missing or isn't a font. Delete it and
restart: the station puts a free one there.

## The sound

**None, or from the wrong place.**
**Station › Output › Sound output › Automatic**.

**Out of step with the picture.**
**A/V sync delay**, under Advanced on the HDMI display card.

**The wrong language.**
Set **Audio language** on the same card, or choose the soundtrack in that file's Edit
window.

**The announcer never speaks.**
Is a voice installed? Try **▶ Test** under **Presentation › Announcer**. If that
works, look at **On Air › Voice-over lines › Ready in time?** and turn on **Record the
announcer overnight**.

## The schedule

**A regular programme has stopped appearing.**
Its files probably couldn't be seen when the week was built. Reconnect the drive, scan,
and build again. See [When something doesn't
air](04-schedule.md#when-something-doesnt-air).

**A programme I scheduled didn't air.**
If the file couldn't be used, something else took its place. The Rundown and the as-run
log show what.

**My tag doesn't match anything.**
The station translates tags to a [fixed list](02-media-library.md#tags). **Programming
› What's covered** shows what each rule finds.

**The same things keep coming round.**
The library is small for the hours you broadcast. Raise **Don't repeat anything shown
in the last … days**, shorten the day, or add more.

**A preset changed more than I expected.**
Press **Undo** beside it. Days built since then stay as they are until built again.

**Two channels show the same film.**
Tick **Leave out what another channel is showing that day** on one of them, and build
again.

## Breaks and junctions

**Breaks fall in the middle of scenes.**
Run [enrichment](02-media-library.md#enrichment) to find where the real ones were.

**Adverts stop part-way through a long film.**
The hourly limit has been reached; see [Adverts and
breaks](06-adverts-breaks.md#if-breaks-disappear-late-in-a-long-programme).

**A junction went by with hardly anything in it.**
The pieces weren't ready in time. Longer programmes, fewer tiny slots and recording
the announcer overnight all help.

**Christmas adverts in July.**
Tag them, and add a season with **Only air these items during this
season**.

**Another channel's adverts are in my recordings.**
Turn on the search under **Library › Processing › Adverts and clocks inside
recordings**, then go through what it finds.

## The news channel

More in [If something isn't right](16-news-channel.md#if-something-isnt-right).

**The news repeats itself.**
On the half hour it is meant to: new news comes on the hour. Otherwise there are too few
reports yet, or another news channel is taking its turn in the newsroom.

**My other channel's news programme shows something else.**
The week hasn't been built since you added it, or the news channel has been turned off. Build
the week again.

**Its news is a little late.**
The programme before it ran over. Slots start when the one before has finished.

## Remotes, guide and teletext

**The television's remote does nothing.**
Turn on its HDMI control feature (each maker names it differently), then watch **Last
key seen** on the HDMI-CEC card. Some televisions only pass on a few keys. A Bluetooth
or USB remote always works.

**A button works on the guide but not on live television.**
It has been given an **automatic** row. Give it the main action, such as **Channel
up**.

**Nothing can be played from the guide.**
**Station › Subtitles & guide › Guide & catch-up** may be set to tape mode, or neither.

**888 does nothing.**
Check the subtitles page number under **Presentation › Teletext › Settings**. Blank turns
it off.

**The Text button says NO TEXT.**
This channel's teletext is switched off. **Presentation › Teletext › What's in it** turns
it on.

**Subtitles are out of step.**
**On Air › Live › Auto-sync**. To have it done beforehand, turn on **Auto-sync
programmes before they air**.

**The news carousel says there's no such page.**
Its page must sit outside the range it tours, and you mustn't have written a real page
with that number.

## Other

**Can I watch on another device?**
Yes. See [Watching elsewhere](12-watching-elsewhere.md).

**Does it need the internet?**
No. News, weather, downloads and look-ups use it if it's there.

**Does it need an AI?**
No. One can write the announcer's lines if you have it.
It can be on another computer, or [on this one](05-junctions-continuity.md#ai-on-this-machine)
if it is powerful enough.

**Will updating lose my settings?**
No. They are kept apart from the software.

**I restored a backup and nothing changed.**
Restart the station.

---

Previous: [Login, storage and maintenance](13-maintenance.md) ·
Next: [Every page and setting](15-menu-map.md)
