# Slingbox — the Fire TV app

The station's Remote viewer picture (`/viewer`) full screen on a Fire Stick,
with the Fire remote working the TV box.

It plays `/api/viewer/live.mp4` and not the Slingbox bridge itself: the bridge
garbles the picture when two people watch, and its video has no timestamps.

## Needs

- A Fire TV device that runs **Fire OS** (5 or later). Devices on **Vega OS**
  do not run Android apps at all.
- The station with a feed set on its Remote viewer page.

## Getting it

**[Download PiDiffusion-FireTV.apk](https://github.com/oooshk/PiDiffusion-Television-System/releases/download/v0.9.0-beta.2/PiDiffusion-FireTV.apk)**, from the release page.

## Building

GitHub builds it with the phone app (Actions → Remote APK); the file is in the
**slingbox-firetv-apk** artifact.

## Installing

1. On the Fire Stick: Settings → My Fire TV → About, press the device's name
   seven times, go back, Developer options → **ADB debugging** on.
2. `adb connect <the stick's address>` and accept the question on the TV.
3. `adb install PiDiffusion-FireTV.apk`

Each GitHub build is signed with a new throwaway key, so a later build only goes
on after `adb uninstall org.retrotvstation.viewer`, and is then paired again.

## Using it

The station is found by itself. If it has a password, the app asks once for a
six-digit code: control panel → Station → Remotes → **Pair a remote**.

| Fire remote | TV box |
|---|---|
| Arrows, OK | the same |
| Back | Exit |
| Play/Pause, rewind, fast-forward | the same |
| Hold Back, or Home | leaves the app, and lets the Slingbox go |

Menu ☰ opens the station's own controls, the same as its phone remote. **Slingbox
buttons…** in there opens the TV box's other buttons, named by the station. Back
goes up a level and ☰ closes. While the station's panel is open, play/pause,
rewind and fast-forward go to the station.
