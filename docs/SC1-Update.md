# Updating an SC-1's controller from the phone (Bluetooth)

A new version of the controller is sent from the phone to the SC-1 over Bluetooth. The SC-1 needs no
internet and no Wi-Fi. It checks the package, installs it as a release of its own, switches to it, and
goes back to the previous release if the new one does not start.

```
phone app  --Bluetooth-->  sc1-updater  --systemd-run-->  installer
 zip in the app            receives it in RAM              verify, new release, switch link,
 or chosen from the phone  (/run/authenticav-update)       restart controller, health check, rollback
```

## Two parts, installed separately

| | The updater (this project) | The controller (`authenticav-controller`) |
|---|---|---|
| What | Bluetooth, setup, receiving and installing packages | Rx/Tx control, discovery, the API |
| Installed | **Once** per unit: `install/install.sh`, or in the SD card image | **From the phone**, every time |
| Changed by an update | **Never** | Always: it is the package |
| Lives in | `/opt/sc1-updater` (root-owned) | `~/authenticav-controller` |

The updater is kept out of every package on purpose. If it were inside, one bad update could break the
way to send the next one, and someone would have to visit the site.

## The controller's folder

```
~/authenticav-controller/
  releases/1.0.0/app/            one folder per version: the controller code
  releases/1.0.0/requirements.txt
  releases/1.1.0/app/
  app -> releases/1.1.0/app      the link the controller runs; switching versions is changing it
  requirements.txt, VERSION      what runs now
  .env  data/  .venv/            the unit's own: never in a release, never touched by an update
```

The previous release stays until the new one has run well for 5 seconds; the last three are kept.

## One time per unit

Put the updater on the unit (README.md, "Install on an SC-1"). A unit with no Bluetooth adapter is
refused: the updater cannot work without one. The controller's **code** is not needed: a new SC-1 has
none, and the first package installs it. A unit deployed before this existed (its `app/` is a plain
folder) keeps that code as the first "legacy" release, so the first update is rolled back to it if it
fails.

### What the unit must have before its first package

A package is only the controller's code. What the code runs on comes with the unit (the SD card image,
or the first deployment of a unit that had a controller before):

| Needed | Why |
|---|---|
| the folder `~/authenticav-controller` | the releases are made inside it |
| `.venv/` there, with the controller's Python packages | the new code is loaded with it before anything changes |
| `data/` there | the controller's service may write only there, and does not start without the folder |
| the systemd service `authenticav-controller` | it is what the update restarts |

The installer checks all four first. A unit that lacks one is told so at once: the update is refused with
`controller_not_prepared` (the app says "not ready to take the software yet"), its `detail` names what is
missing, and nothing is changed. Without this check the update would unpack, switch, fail to restart and
roll back to nothing. `install.sh` prints the same list at its end, so it is known when the updater is put on.

## Make a package (on the PC that holds the signing key)

```
python tools/make_firmware.py keygen --out <folder outside any repo>
python tools/make_firmware.py build  --repo <authenticav-controller clone> --private-key <folder>/update-private.key \
                                     --version 1.1.0 --out sc1-update-1.1.0.zip
python tools/make_firmware.py verify sc1-update-1.1.0.zip --public-key <folder>/update-public.key
```

- `build` takes the controller from a **commit** of the controller repository (`--commit`, default HEAD)
  with `git archive`. A package holds only `app/` and `requirements.txt`, never the updater.
- The version must be newer than what the unit runs (MAJOR.MINOR.PATCH). A unit with no version counts
  as 0.0.0, so the first package can be 1.0.0. `--min-version` makes older units refuse a package that
  needs an earlier update first.
- `--wheels <folder>` adds Python packages (built for the unit, no internet is needed there).
- The public key (one line) is `sc1_updater/updater/update-public.key`. Every SC-1 trusts only it.

## Send it

In the app (admins): Utilities, SC-1 software update. The app opens with no SC-1 on the phone's Wi-Fi
too, and then shows a banner with "Update SC-1 (Bluetooth)": the update needs only Bluetooth, no Wi-Fi
and no internet. Either put the file at `assets/updates/sc1-update.zip` and build the app, or tap
"Choose update file from phone". Connect to the SC-1, enter its setup code if it has one, tap "Update SC-1".
Wi-Fi is only needed for what talks to the boxes (scanning Rx/Tx, switching, status): "Find SC-1" in the
banner looks for the controller on the network.

## What the SC-1 does

1. The updater receives the package in RAM, only in order, and checks its SHA-256.
2. The installer (its own systemd unit, so it survives a restart of the Bluetooth service) checks the
   signature, the version rule and every file's hash.
3. Unpacks the code (plain files only), installs the wheels, and loads the new code with this unit's
   own `.env`. Anything wrong up to here changes nothing.
   A package never carries a `.env`: its secrets stay on the unit. A unit that has none (a new SC-1)
   gets one, made on the unit, with a random `JWT_SECRET` of its own and mode 0600. Every other setting
   has a default in the controller's code. Site settings (the switch's password) are added later on
   the unit: `python -m app.switches.adopt`. An existing `.env` is never touched. If the update is
   refused or rolled back, a `.env` that was just made is removed again.
4. Copies it to `releases/<version>/`. The running release is not touched. Writes the marker
   `/var/lib/authenticav/update-in-progress.json` (which release ran before).
   Everything written so far is flushed to the card (`sync`) before the marker exists, so a power cut
   cannot leave the new code as empty files.
5. Points `app` at the new release (one rename: never half old, half new), writes `VERSION`, restarts
   `authenticav-controller` (given up to 120 s: the unit's service file cuts open requests after 5 s and
   stops after 20 s, but an older service file can take 90 s while a live preview is open).
6. Waits up to 60 s for `/health` to say ok, and ok again 5 s later **from the same process** (`/health`
   says its `pid`): a controller that crashed and was started again by systemd answers ok too, with another
   pid, and does not count as healthy. Healthy: the files are flushed again, the marker goes, the result is
   `done`. Not healthy: `app` points at the previous release again, the controller restarts, the result is
   `rolled_back`. Old releases are pruned by version number, not by file time (a unit with no clock has a
   wrong one), and a release a power cut left half made is deleted.
7. The result stays in `/var/lib/authenticav/update-result.json`, so the phone can read it.

A unit that had no controller before and whose first package fails is left with none, as it was.

If the power is cut during steps 4 to 6, the marker is still there at the next start. The updater then
starts `installer recover` as its own unit (`authenticav-update-recover`): if `app` already points at the
new release and it answers, the update is finished; otherwise `app` goes back to the previous release.

Never touched: `.env`, the settings database, `data/`, `~/sc1-*`, the unit's setup code, the hotspot
profile, and the updater itself.

## When something is wrong

```
journalctl -u sc1-updater -n 80 --no-pager            # receiving, the hand-over, Bluetooth
journalctl -u authenticav-update -n 80 --no-pager     # the installer
journalctl -u authenticav-update-recover -n 80 --no-pager  # a recovery after a power cut
cat /var/lib/authenticav/update-result.json           # how the last update ended
cat ~/authenticav-controller/VERSION                  # what runs now
ls -l ~/authenticav-controller/app ~/authenticav-controller/releases   # where app points
```

To go back to an earlier release by hand (what the installer does itself):

```
sudo systemctl stop authenticav-controller
ln -sfn releases/<version>/app ~/authenticav-controller/app
cp ~/authenticav-controller/releases/<version>/requirements.txt ~/authenticav-controller/
sudo systemctl start authenticav-controller
```

A power cut in the instant between the two renames that move a pre-release `app/` folder into
`releases/legacy-*` leaves `app` missing; the recovery at the next start moves it back like any other
interruption. If it ever does not, put it back by hand from that folder.

A marker that nothing is working on (the installer was killed, a disk write failed at the very end) no
longer leaves the unit answering "busy" for ever: the next time a phone starts an update the updater runs
the same recovery as at its own start, and the phone's second try goes through.

## Not decided yet

Who keeps the production signing key, and whether packages are also offered from the cloud. Until then
the key in `~/.authenticav-signing` on the build PC is a development key.
