#!/usr/bin/env python3
"""Reset the control panel's login from the Pi itself.

    venv/bin/python3 scripts/reset_password.py          # set a new password
    venv/bin/python3 scripts/reset_password.py --off    # turn the login off

Run from the station's folder. Paired remotes are kept either way. Every
browser that was logged in has to log in again.
"""

import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import auth  # noqa: E402


def main() -> int:
    if "--off" in sys.argv[1:]:
        auth.disable()
        print("Login turned off. The control panel is open on the home network again.")
        return 0
    pw = getpass.getpass("New password: ")
    if getpass.getpass("Again: ") != pw:
        print("They don't match — nothing changed.")
        return 1
    err = auth.set_password(pw)
    if err:
        print(err + " — nothing changed.")
        return 1
    print("Password set. The control panel now asks for it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
