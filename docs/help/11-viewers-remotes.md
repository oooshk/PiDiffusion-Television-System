# 11. For the viewer: subtitles, guide and remotes

What somebody on the sofa can do. Most of it is set under **Station › Subtitles &
guide** and **Station › Remotes**, for every channel at once.

## Subtitles

Press **Subs** on a remote, or type 888. **Station › Subtitles & guide › Subtitles**
sets how they look: with a box or an outline, the size, colours, typeface and height.
Changes show at once.

**Auto-sync programmes before they air** checks each subtitle file against the
soundtrack in the days beforehand and re-times it, which cures files made for a
different version. One that was missed is checked when its subtitles are turned on.

Where subtitles come from is under [Library › Processing](02-media-library.md#subtitles).

## The guide

Press **Guide**: a grid of every channel against the clock.

- **Arrows** move around. **Page** and **day** keys go further.
- **OK** on something on now changes to it. On something finished, it plays it, if
  catch-up is on. On something still to come, it sets a **reminder**.
- **Info** shows the details.
- The **magnifying glass** on the phone remote searches every channel.

Under **Station › Subtitles & guide › Guide & catch-up** you can turn it off, choose
its typeface, and say how many days of listings to keep.

## Watching something you missed

Choose one:

### Catch-up

Anything that has finished can be played from the guide, with pause and skip keys.
**Adverts in catch-up** can be none, adverts you can skip, or adverts that must be
watched: skipping past a break plays the break first. A break is only ever shown
once.

### Tape mode

A video recorder. Nothing can be watched later unless you set a timer first.

- On the guide, **Record** (or red) sets a timer.
- **Tapes** shows the shelf. Pick one and press OK.
- Play, pause, rewind and fast-forward work as they did, with the look to match.
- **Recording speed** is SP, LP or EP: better picture, or a longer tape.
- **PLUS+** takes the code shown beside a programme in the guide. The codes are this
  station's own.

Settings make tapes run out (three hours at SP, six at LP, nine at EP) and allow only
one recording at a time. Timers and tapes are listed there too.

### Neither

The remotes only show the keys that go with your choice.

## Remotes

**Station › Remotes.** Use as many as you like.

### A phone or tablet

Open the box's address followed by `/remote`, and add it to the home screen. There is
also an [Android app](12-watching-elsewhere.md#the-android-remote).

If the panel has a password, each phone is **paired** once: press **📱 Pair a remote**
and scan the square with the phone's camera, or type the six figures into the phone.
A paired phone can work the television and nothing else. **Remove** forgets it.

### The television's own remote

**HDMI-CEC** sends its buttons down the cable. Turn it on here and on the television,
where each maker has its own name for it: Anynet+ (Samsung), Bravia Sync (Sony),
SimpLink (LG), VIERA Link (Panasonic), EasyLink (Philips). Some televisions only pass
on a few keys.

### Bluetooth, USB, infrared or a keyboard

**Local remote.**

1. **Bluetooth:** put the handset in pairing mode, then **Scan for devices** and
   **Pair**. **USB or 2.4 GHz:** plug in its receiver, often hidden in the battery
   compartment.
2. Leave **Input device** on Auto, unless two are connected.
3. Press **Learn** beside an action, then the button you want. An action can have
   several buttons, and **×** removes one.
4. **Save**.

A Bluetooth handset that won't appear may be trying to reach an old pairing. Reset it
on the handset itself.

### Push buttons wired to the Pi

For a television you are building: buttons on the set for volume, channel and standby.

![Five buttons, each between a pin of the Pi and a ground](../../static/help/buttons.svg)

Use **push-to-make** buttons, the kind that spring back. Each has two legs: one goes to its
own pin and the other to a **ground**, which they can all share. They need no resistors and
no other parts.

| Button | Pin | GPIO |
|---|---|---|
| Volume up | 29 | 5 |
| Volume down | 31 | 6 |
| Channel up | 33 | 13 |
| Channel down | 35 | 19 |
| Standby | 37 | 26 |
| Ground, for all of them | 39 | |

1. **Turn the Pi off and unplug it**, then wire the buttons. Pins are counted from the
   corner away from the USB sockets: odd ones in the inner row, even ones along the edge.
2. Open **Station › Remotes › Push buttons** and turn on **Buttons on the set itself**.
3. Press each one. **Last pressed** says what it did.

![The push buttons page, with the usual five](../../static/help/buttons-settings.jpg)

You can use other pins, or have more buttons: **+ Add a button** offers everything a remote
can do. If you don't know which pin one is on, press **Find it**, then the button. Pins
marked *in use* belong to something else on the Pi, such as a sound board. Many sound
boards use pin 35, for one.

Volume goes on changing while its button is held. Standby is the station's own: the picture
and sound go off, and the Pi stays on. Don't use a button to cut the Pi's power.

> ⚠️ **Never connect a button to pins 1, 2, 4 or 17.** They carry power, and joining one to
> ground can damage the Pi.

> ⚠️ **Old televisions are dangerous inside, even unplugged.** A picture tube can hold a
> fatal charge for a long time. Have somebody qualified take the tube and its boards out
> before you work in the case, and never join the Pi's pins to the set's own wiring or its
> mains switch.

### One key, several jobs

Keys do what makes sense for the screen, as on a set-top box. **Channel up** moves up
the guide when the guide is open. **OK** plays what is under the cursor. The colour
keys follow teletext links; on the guide in tape mode, red records, green sets the
speed, yellow opens the shelf and blue takes a PLUS+ code.

Rows marked **automatic** are those second jobs. Don't give them a button of their
own: set the main key and they follow.

### Number keys

They need no setting up. They pick a channel, or a page when teletext is showing, or
a PLUS+ code when one is being entered.

---

Previous: [Channels and output](10-channels-output.md) ·
Next: [Watching elsewhere](12-watching-elsewhere.md)
