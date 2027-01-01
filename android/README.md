# Remote — the Android handset

The station's `/remote` page, on the home screen as an app: its own icon, full
screen, no address bar, and the phone's volume rocker wired to the station's
volume.

The Fire Stick app that shows the Slingbox picture is a second app in this
folder: see [firetv/README.md](firetv/README.md).

## Why an app rather than "add to home screen"

`/remote` already ships a web manifest, and in Chrome you can add it to the
home screen and get most of this. Two things stop that being the answer:

- **Edge (and most non-Chrome browsers) will not install it.** A proper install
  needs the page to be a secure origin, and the station answers on plain
  `http://` over the house network. A LAN box has no public name and so no
  certificate anyone trusts — you would need a private CA on every handset.
- **A `.local` name does not resolve on Android.** The Pi publishes it over
  avahi, but Chrome for Android will not resolve `.local` at all, so you are
  back to typing an IP address that DHCP can change underneath you.

The app sidesteps both: cleartext to the LAN is declared in
`network_security_config.xml`, and it can find the station itself.

## What it is not

It is **not** a reimplementation of the handset. It loads `templates/remote.html`
from the station in a WebView. That page already knows which keys this station
has — it hides the tape keys when there is no deck, relabels the digits when
teletext is up, lights Pause when a tape is frozen — all from
`/api/control/mode`. A native copy would be a second thing to update every time
a button changes. As it is, a new button on the page is a new button in the app
with no rebuild.

The only things the app does natively:

| | |
|---|---|
| Address | Stored in prefs; "Find station" sweeps the phone's own /24 for something answering `/api/control/mode`, so a changed DHCP lease is one tap to fix |
| Volume rocker | `volume_up` / `volume_down` via `/api/remote/<action>` — the same actions the on-screen keys and the physical remotes use |
| Error screen | When nothing answers, with a way back to the address setting |

## Getting it

**[Download PiDiffusion-Remote.apk](https://github.com/oooshk/PiDiffusion-Television-System/releases/download/v0.9.0-beta.3/PiDiffusion-Remote.apk)**, from the release page. Then see
[Installing it](#installing-it).

## Building it

The station's Pi is aarch64 and Google ships the Android build tools as x86_64
only, so **it cannot be built on the station**. CI does it:

1. Push, or run **Actions → Remote APK → Run workflow** on GitHub
2. Open the finished run, download the **station-remote-apk** artifact
3. Unzip it and copy `app-debug.apk` to the phone

To build on a desktop with the Android SDK instead:

```
cd android && gradle assembleDebug     # or ./gradlew if you add a wrapper
```

The APK lands in `app/build/outputs/apk/debug/app-debug.apk`.

## Installing it

It is a debug-signed APK from outside the Play Store, so Android will ask once:

1. Open the `.apk` on the phone (Files, or straight from the browser download)
2. Allow **install unknown apps** for whichever app you opened it from
3. Install, then open **Remote**
4. First run asks for the station's address — press **Find station**, or type
   the Pi's IP in by hand

Each GitHub build is signed with a new throwaway key, so to put a later one on, take the
old one off first. It then has to find the station, and be paired, again. One you build
yourself replaces the last in place, as long as the `versionCode` in
`app/build.gradle.kts` has gone up.

## Licences

The app is under this project's [licence](https://github.com/oooshk/PiDiffusion-Television-System/blob/main/LICENSE). It contains the Kotlin standard library,
and the Fire TV app contains AndroidX Media3 and the AndroidX libraries it needs. Those are under
the [Apache License 2.0](https://github.com/oooshk/PiDiffusion-Television-System/blob/main/android/LICENSE-Apache-2.0.txt).
