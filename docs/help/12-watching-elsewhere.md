# 12. Watching elsewhere

Three separate things:

| | What it's for |
|---|---|
| [Network stream](#the-network-stream) | This station, on phones, computers and other televisions |
| [Remote viewer](#the-remote-viewer) | A live feed from something else, such as a Slingbox, in the browser |
| [Apps](#the-android-remote) | A remote for Android, and a viewer for Fire TV |

## The network stream

Sends what the television is showing to anything on your network. It runs six to ten
seconds behind.

It is a separate service, set up once. The full steps are in
[docs/STREAMING.md](../STREAMING.md). In short:

1. Install `tvstream.service`.
2. Turn on **Network stream** in the sidebar. It starts with a moving test pattern,
   so you can check the players first.
3. Choose how it gets the picture: an **HDMI capture stick** with a splitter, which is
   the most reliable, or **screen capture**, which needs no extra parts.

Then watch at:

| Where | Address |
|---|---|
| Phone or browser | `http://<the-pi's-address>:8060/` |
| VLC | `http://<the-pi's-address>:8060/stream.m3u8` |
| Kodi and IPTV apps | `http://<the-pi's-address>:8060/channel.m3u` |

**Away from home,** use a private network such as Tailscale. Don't open the station
to the internet.

## The Remote viewer

**📺 Remote viewer**, at the top of the panel, plays a live feed beside the station's
remote. It's for seeing what a television in another room is showing, through a
Slingbox, a capture box, a camera or a TV tuner.

Under **⚙ Settings** on that page:

- **Feed address**: starts with `http`, `https`, `rtsp`, `rtmp`, `srt`, `udp` or
  `rtp`.
- **Picture shape**: leave it alone unless the picture looks squashed.
- **Convert the picture**: only for feeds that aren't H.264, and hard work for a Pi.
  The page tells you if yours needs it.
- **Slingbox server address**: adds a tab with the Slingbox's own remote.

Everybody watching shares one connection. In VLC, open
`http://<the-pi's-address>/api/viewer/live.mp4`.

If a Slingbox cuts off the top of the picture, use **Station › Output › HDMI display ›
Lower the picture**.

## The Android remote

The phone remote as an app, with the phone's volume buttons working the station and a
**Find station** button. On the phone, [download the app](https://github.com/oooshk/PiDiffusion-Television-System/releases/download/v0.9.0-beta.1/PiDiffusion-Remote.apk) and open it. Android asks
once whether it may install apps from there. More in
[android/README.md](../../android/README.md).

## The Fire TV viewer

Shows the Remote viewer's picture full screen on a Fire TV device that runs Fire OS.
[Download the app](https://github.com/oooshk/PiDiffusion-Television-System/releases/download/v0.9.0-beta.1/PiDiffusion-FireTV.apk). It is put on from a computer. More in
[android/firetv/README.md](../../android/firetv/README.md).

If the panel has a password, both apps are paired once from **Station › Remotes**.

---

Previous: [For the viewer](11-viewers-remotes.md) ·
Next: [Login, storage and maintenance](13-maintenance.md)
