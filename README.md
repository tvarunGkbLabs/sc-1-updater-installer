# SC-1 updater

The part of the AuthenticAV SC-1 that is installed **once** and that phone updates **never change**. It
turns Bluetooth on, lets the phone set the SC-1 up, and receives the controller (the code that runs the
Tx/Rx boxes) from the phone, installs it, and goes back to the previous version if the new one fails.

```
phone app --Bluetooth--> sc1-updater (this project, /opt/sc1-updater) --> installs --> authenticav-controller
```

It is a separate project from `authenticav-controller` on purpose. If it lived inside the controller, one
bad controller update could break the way to send the next one, and someone would have to visit the site.

## What is here

```
sc1_updater/
  bluetooth/    the Bluetooth service: power.py keeps the radio on, gatt.py serves the setup and
                update characteristics, kernel_adv.py advertises when BlueZ refuses, contract.py is
                what the app builds against (add to it, never rename)
  onboarding/   first setup over Bluetooth: setup code, Wi-Fi join, the SC-1's own hotspot,
                per-unit provisioning, the root helper that forgets Wi-Fi on a factory reset
  updater/      firmware_package.py (the package format and every check), receiver.py (Bluetooth
                side), installer.py (releases, link switch, health check, rollback), update-public.key
  config.py     settings from environment variables; never imports the controller
tools/          make_firmware.py (keys, signed packages), make-bundle.ps1 (what to copy to an SC-1)
install/        install.sh and the systemd units it installs
docs/           SC1-Update.md (how an update works), SC1-Provisioning.md (per-unit label secrets)
tests/          301 tests; run them with pytest
```

## Install on an SC-1

On a PC with internet, in this folder (PowerShell):

```
.\tools\make-bundle.ps1                      # the current commit; makes aav-updater-<commit> on the Desktop
```

Copy it to the SC-1 (asks for the SC-1's login password) and run the script there:

```
scp -r "%USERPROFILE%\Desktop\aav-updater-<commit>" <user>@<SC-1 address>:~/
bash ~/aav-updater-<commit>/install.sh [--hotspot always|fallback|off]
```

Takes about a minute. It checks everything first and stops without changing anything if the unit has no
Bluetooth adapter, if Python cannot make a virtual environment, or if the bundle is incomplete. It never
touches the controller (`.env`, `data/`, `.venv`, code): a new SC-1 has no controller code, and the phone
installs it. The unit must already have the controller's folder with `.venv/` and `data/`, and the
`authenticav-controller` service (docs/SC1-Update.md, "What the unit must have"): the script prints at
its end whether it does, and an update from the phone is refused until it does. Run it again to put a
newer updater on; the previous one is put back if that fails.

`--hotspot off` also brings the unit's own Wi-Fi hotspot down and keeps it down (do not use it over the
hotspot's own Wi-Fi). The mode is kept in `/etc/sc1-updater.env`.

## Send the controller from the phone

1. Make a signed package from a commit of the controller repository (docs/SC1-Update.md).
2. Put it in the app (`assets/updates/sc1-update.zip`, then build the app) or pick it from the phone.
3. App: Utilities, SC-1 software update (also the "Update SC-1 (Bluetooth)" button of the banner that
   shows when the phone is on no SC-1's Wi-Fi: it needs only Bluetooth). Connect to the SC-1, enter its
   setup code if it has one, tap Update.

The app shows "Update successful", "Already up to date" (the SC-1 runs this version) or "Update failed,
previous version restored".

## Development

```
pip install -r requirements-dev.txt
pytest
```

Everything runs on Windows except the real symbolic-link test (skipped there) and the pieces that need
BlueZ, systemd and sudo: those are checked on a unit (docs/SC1-Update.md, "When something is wrong").

## The signing key

The private key signs every package and must never be in git. `make_firmware.py keygen` refuses to write
inside a repository, and `.gitignore` excludes `update-private.key`. Keep it on the build PC and in a
password vault. The public key is `sc1_updater/updater/update-public.key`: every SC-1 trusts only it.
Replacing it means a new updater on every unit.
