# Network stream

A live copy of what the television is showing, for other TVs, phones and
browsers, at home or away. It is a **mirror**: the guide, teletext, channel
changes, the DOG and the picture and tape looks all come through because it captures the
finished picture rather than playing the schedule a second time.

It runs as its own service (`tvstream`), separate from the station. It is
niced, pinned to two cores and given a small CPU share, so if the box gets
busy the stream drops frames and the TV doesn't. If the stream crashes, the TV
keeps playing.

On/off is the **Network stream** switch in the web UI sidebar, under On Air /
Off Air. The setting is saved, so it survives restarts.

---

## 1. Getting the files

Everything is in git. On the Pi:

```bash
cd ~/retro-tv-station && git pull --ff-only
```

That brings in the new files (`stream_engine.py`, `stream_control.py`,
`static/stream_panel.js`, `config/stream_config.example.json`,
`scripts/stream_selftest.sh`, `tvstream.service`, `docs/stream/`) and two
small hooks: 9 lines in `app.py` that add the `/api/stream` switch, and one
`<script>` line in `templates/schedule_editor.html`. Both hooks do nothing if
their file is missing, so neither can stop the station starting.

Nothing changes on air until the station restarts (step 3).

## 2. Install the stream service

```bash
sudo cp ~/retro-tv-station/tvstream.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tvstream
journalctl -u tvstream -n 20 --no-pager
```

You should see `Stream engine up (stream is off, capture test)` and
`Serving on port 8060`.

## 3. Restart the station, between breaks

This is needed for `app.py` and the template (Jinja caches templates). Check
that no break is on air first, **as its own step**:

```bash
curl -s localhost/api/next-break; echo
curl -s localhost/api/system-status | python3 -c "import sys,json; print(json.load(sys.stdin).get('current_program',{}).get('type'))"
```

If the second line isn't `break` and the next break is more than a couple of
minutes away:

```bash
sudo systemctl restart tvstation
```

## 4. First test: bars and tone

The stream starts in `test` mode. It shows a moving test pattern and a tone,
and doesn't capture anything from the station. That checks the switch,
encoding, serving and your players before anything else is involved.

1. Turn on **Network stream** in the sidebar. Within a few seconds it should
   read `● Live, test bars · 25/25 fps · 0 watching`.
2. On another device, open VLC → Open Network Stream →
   `http://<pi-address>:8060/stream.m3u8`, or open `http://<pi-address>:8060/`
   in a browser.

## 5. Run the self-test

Run it while the station is playing, so the encode speed is measured under
real load:

```bash
bash ~/retro-tv-station/scripts/stream_selftest.sh
```

It tells you:

- **Whether the hardware encoder works.** The Pi 4 has an H.264 encoder
  chip (`h264_v4l2m2m`), and the stream uses it automatically when it
  answers. It costs the CPU almost nothing. On a Pi 5, or if it refuses, the
  stream falls back to software `libx264`, and the self-test shows what that
  would cost.
- **Whether screen capture works, and what it costs.** For each display
  device it saves a snapshot. With `tvstream` running, look at it on your
  phone at `http://<pi-address>:8060/selftest-card1.png`, or `card0`. If it
  shows the TV picture, option B works. If it's garbled stripes, the display
  buffer is tiled and only option A will work. It then runs the real
  pipeline (grab, scale, encode) for 15 seconds and reports the frame rate
  (wants 25) and how much of a CPU core it took. The station's own mpv
  already uses about 90% of one.
- **What capture sticks and sound devices are plugged in.**

## 6. Choose how to capture

Settings are in `config/stream_config.json`. It's created automatically the
first time either service starts. Edits apply within a second and restart the
encoder if needed. The two exceptions are `port` and `cpu_cores`, which need
`sudo systemctl restart tvstream`.

### Option A: HDMI capture stick (recommended)

Use an HDMI splitter on the Pi's output: one output to the TV, the other to a
cheap USB HDMI capture stick plugged into the Pi's blue USB 3 port. That's
about £20 together. A MacroSilicon **MS2109** stick is the usual choice, and
the splitter should copy the TV's EDID (most have an EDID switch, so set it to
copy).

This is the exact picture **and sound** the TV gets. The station's audio
setup doesn't change at all, which matters because HDMI audio is easily
upset. To undo it, unplug the splitter.

Once it's plugged in, run the self-test again to find the stick's video node
and sound card, then set:

```json
"capture": "hdmi_capture",
"capture_device": "/dev/video0",
"capture_size": "1280x720",
"capture_fps": 30,
"audio_device": "plughw:CARD=MS2109,DEV=0"
```

Use the `/dev/videoN` and card name the self-test printed. The Pi has several
video nodes of its own (the codec and ISP), so the stick is often not `video0`.

### Option B: Screen capture (no hardware)

This reads the finished frame back from the Pi's display. It only works if the
self-test snapshot showed the real picture.

1. In `/etc/systemd/system/tvstream.service`, uncomment
   `AmbientCapabilities=CAP_SYS_ADMIN`, then run
   `sudo systemctl daemon-reload && sudo systemctl restart tvstream`.
2. Set `"capture": "kms"`. Leave `"kms_device"` blank: the stream finds the
   graphics device the television is on each time it starts.

This captures **picture only** (silent) unless you also do B2.

#### B2: Sound for screen capture (advanced, changes the TV's audio route)

This routes the station's sound through an ALSA splitter that feeds the TV and
a loopback the stream records. It is the one step here that touches the TV's
audio path, so do it at a quiet time and use option A instead if the TV's
sound misbehaves afterwards.

```bash
cd ~/retro-tv-station/docs/stream
sudo cp snd-aloop-modprobe.conf /etc/modprobe.d/snd-aloop.conf
sudo cp snd-aloop-load.conf /etc/modules-load.d/snd-aloop.conf
sudo cp 60-tvstream.conf 61-tvstream-jack.conf 62-tvstream-hdmi1.conf /etc/alsa/conf.d/
sudo modprobe snd-aloop
aplay -L | grep -A1 tvstream_tee
```

There is one file for each socket (HDMI 0, the AV jack, HDMI 1). Then:

- In **Station › Output › Sound output**, press the socket you want, or
  **Automatic**. The station uses the splitter for that socket by itself.
- In `config/stream_config.json`, set
  `"audio_device": "plughw:CARD=Loopback,DEV=1"`.

**To undo:** remove the files, then press your choice again in **Sound output**:
`sudo rm /etc/alsa/conf.d/6[012]-tvstream*.conf /etc/modprobe.d/snd-aloop.conf /etc/modules-load.d/snd-aloop.conf`.

## 7. Watching

| Where | How |
|---|---|
| Browser, phone | `http://<pi-address>:8060/` |
| VLC (any device) | Open Network Stream → `http://<pi-address>:8060/stream.m3u8` |
| Firestick | VLC for Fire TV with the URL above, or an IPTV app (TiviMate, etc.) with the playlist URL below |
| Kodi | PVR IPTV Simple Client → M3U playlist URL `http://<pi-address>:8060/channel.m3u` |

Expect the stream to run 6–10 seconds behind the TV. That's normal for HLS.

## 8. Away from home

**Recommended: Tailscale.** Install it on the Pi
(`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`) and
on your phone. Then use the Pi's Tailscale name or `100.x` address with the
same URLs, wherever you are. Nothing is exposed to the internet, and the
stream treats Tailscale like the home network.

**Not recommended: port forwarding.** If you do it anyway:

- Forward **only 8060**. **Never forward port 80**: the control UI has no
  login, and anyone who reached it could run the station.
- Set `"access_key"` to a long random word, for example from
  `openssl rand -hex 12`. Remote viewers use
  `http://<your-ip>:8060/k/<key>/stream.m3u8`. Anyone without the key, or on
  the internet with no key set, is refused.
- It's plain HTTP, so the key can be seen by anyone between you and home.
  Tailscale doesn't have this problem.
- Each remote viewer uses about 1.7 Mbit/s of your upload.

## 9. Settings reference (`config/stream_config.json`)

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | The sidebar switch |
| `capture` | `test` | `test`, `kms` or `hdmi_capture` |
| `kms_device` | `""` | leave blank: the station finds the one the television is on. A number set here is used only while that device has a screen, because the numbers can swap at a reboot |
| `capture_device` | `/dev/video0` | Capture stick video node |
| `capture_size`, `capture_fps`, `capture_format` | `1280x720`, `30`, `mjpeg` | Mode to ask the stick for |
| `audio_device` | `""` | ALSA capture device; blank gives a silent track |
| `audio_offset_ms` | `0` | Lip sync. Positive delays the sound |
| `width`, `height`, `fps` | `1024`, `576`, `25` | PAL-sized 16:9 output |
| `video_bitrate_k`, `audio_bitrate_k` | `1500`, `128` | Stream bitrate |
| `encoder` | `auto` | `auto` uses the Pi 4's hardware encoder if it works, otherwise `libx264`. `hardware` / `software` force one |
| `preset` | `veryfast` | Software encoder only: x264 speed. `superfast` if the Pi struggles |
| `segment_seconds`, `playlist_segments` | `2`, `6` | HLS timing |
| `port` | `8060` | Needs a service restart |
| `access_key` | `""` | Required for viewers outside the home network and Tailscale |
| `cpu_cores` | `[2, 3]` | Cores the encoder may use. Needs a service restart |
| `nice` | `10` | Priority. Higher number = lower priority |
| `out_dir` | `/dev/shm/tvstream` | In RAM, not the SD card |
| `channel_name` | `""` | Name for IPTV apps; blank uses the station name |
| `stall_seconds` | `20` | Restart the encoder if no new segment arrives for this long |

## 10. Troubleshooting

- `journalctl -u tvstream -f` shows every ffmpeg message and restart.
- `python3 stream_engine.py --print-command` prints the exact ffmpeg command
  for the current settings, so you can run it by hand.
- If the sidebar says **service isn't running**:
  `sudo systemctl status tvstream`.
- If it says **retrying** with an error, the message comes from ffmpeg. The
  usual ones are `Permission denied` (option B without the capability, or the
  user not in the `video` group), `No such file` (wrong `capture_device`) and
  `Device or resource busy` (something else has the capture stick open).

## 11. Removing it

Switch it off in the UI, then:

```bash
sudo systemctl disable --now tvstream
sudo rm /etc/systemd/system/tvstream.service
```

The two lines in `app.py` and the template are harmless to leave in. Each one
does nothing if its file is missing.
