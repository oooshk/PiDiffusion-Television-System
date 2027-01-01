# 13. Login, storage and maintenance

## Login and security

**Station › Login & security.** Without a password, anyone on your home network can
open the control panel.

### Password

Type a new one twice and press **Turn login on**. The panel then asks for it. These
never need it:

- the box itself, and the television's own remotes
- a phone that has been [paired](11-viewers-remotes.md#a-phone-or-tablet), which can
  only work the television

Changing the password logs every other browser out.

**Forgotten it?** On the Pi, from the station's folder:

```bash
venv/bin/python3 scripts/reset_password.py          # set a new one
venv/bin/python3 scripts/reset_password.py --off    # turn the login off
```

### Authenticator app

Log in with the six figures an app on your phone shows, in place of the password. Any
app that scans a QR code will do, and it needs no internet.

1. Set a password first.
2. Type it under **Authenticator app** and press **Add an app**.
3. Scan the square with the app, or type the key in.
4. Type the six figures it shows, and press **Finish**.

The login page then asks for the code. **Use the password instead** is underneath, so
a lost phone doesn't lock you out: log in with the password and press **Remove the
app**.

- Each code works once. If one is refused, wait for the next.
- The phone and the box must agree on the time to within half a minute.
- After twenty wrong codes in a day, only the password works, until you use it.

> The panel uses plain `http`. Keep it on your home network, or reach it through
> something like Tailscale. Never open it to the internet.

## System

**Station › Maintenance › System.** Tick **Arm** before the first and third.

| Button | What it does |
|---|---|
| **↻ Restart station** | Reloads the software, about twenty seconds. The programme carries on where it should be |
| **🔌 Reconnect NAS drive** | Brings back a network drive that has dropped, and reports on each one |
| **⟲ Reboot device** | Restarts the whole box |
| **🧭 Run setup again** | Brings back the setup wizard, with your answers kept |

Restart during a programme, not a break.

If a drive drops out for a moment, Linux can give up on it for good, even once the
network is back. **Reconnect** clears that. Installing `scripts/install-nas-heal.sh`
makes it happen by itself.

## Settings backup and restore

Your settings aren't part of the software, so updating never touches them. A backup is
for a new installation, another machine, or a failed card.

**💾 Back up settings now** makes one. Download it and keep it somewhere else.
**Include library metadata** adds tags, ratings and watersheds, which are slow to
recreate but much larger. Passwords and keys are left out.

**⤴ Restore uploaded file** replaces your settings. What it replaces is saved first,
so it can be undone. **Restart the station afterwards.** Anything in the file that
isn't a settings file is refused.

The same from a terminal:

```bash
./scripts/settings_backup.sh backup [--with-metadata]
./scripts/settings_backup.sh list
./scripts/settings_backup.sh show <file>
./scripts/settings_backup.sh restore <file>
```

## Storage

The station makes files of its own: downloads waiting to be sorted, cards and
pictures, and clips made ready to play. Each kind can be moved to a network drive to
free space on the box. The page asks before moving anything that is read while on air,
because a network hiccup there can black out the picture.

**Render cache size cap** deletes the oldest prepared clips once they pass a limit.
Nothing is lost: a clip needed again is made again. The Producer's scratch files have
limits of their own.

It is always safe to empty the `cache` folder. The next few junctions will take a
little longer.

## Where things live

`config/system_paths.json` has the paths that differ between machines:

| Setting | What it is |
|---|---|
| `library_nas_mount` | Where your media drive is mounted |
| `storage_nas_mount`, `storage_subdir` | Where the station's own files go if you move them |
| `promote_dest` | Where `scripts/stage_promote.py` files finished downloads |
| `managed_mount_prefix` | Where drives added from the panel are mounted |
| `smb_credentials_prefix` | Where their passwords are kept, readable only by the station |

| Folder | What's in it |
|---|---|
| `config/` | Your settings. Extra channels are under `config/channels/` |
| `metadata/` | What is known about each file |
| `cache/` | Prepared clips; safe to empty |
| `graphics/` | Cards and pictures |
| `logs/` | `tvstation.log` is the full story |
| `backups/` | Settings backups |

## Updating the software

```bash
cd retro-tv-station
git pull --ff-only
venv/bin/pip install -r requirements.txt
```

Then restart the station, during a programme.

## Tools for the terminal

In `scripts/`. These only look, and change nothing:

| Script | What it tells you |
|---|---|
| `audit_schedule.py` | Whether the built week is sound |
| `advert_compliance.py` | Advert minutes against the limits |
| `series_order.py` | How each series runs across the week |
| `tag_report.py` | Tags in use, and near-duplicates |
| `onair_watch.py` | What the player is really showing |
| `capture_remote_keys.py` | What a remote's buttons send |

`rename_source.py` renames a source everywhere its name is kept.

---

Previous: [Watching elsewhere](12-watching-elsewhere.md) ·
Next: [Questions and problems](14-faq.md)
