# SC-1 provisioning (once per unit, before it ships)

The SC-1 image gives every unit the same hotspot: `Authentic-SC1`, with the
same password on every unit. Anyone who knows one unit's password can join every unit's hotspot,
and on a site with no router that hotspot is how phones reach the controller.
Provisioning gives each unit its own values.

| What | Example | Where it goes |
|---|---|---|
| Hotspot name | `Authentic-SC1-2063` | Label. The number matches the unit's Bluetooth name ("Authentic SC-1 2063") |
| Hotspot password | `K7QM-9XTE-4WPA` | Label, as text and as a Wi-Fi QR code |
| Bluetooth setup code | `48291375` | Label. The app asks for it before it sends Wi-Fi details |
| SSH login (optional) | random | Unit register only, never on the label |

## Run it

On the SC-1, from the updater's folder (`/opt/sc1-updater`, put there by `install/install.sh`):

```
cd /opt/sc1-updater && sudo .venv/bin/python -m sc1_updater.onboarding.provision
```

It prints the values, draws the QR code in the terminal (scan it with a phone to
check), saves `~/sc1-<number>-wifi.svg` for the label printer, and prints one
JSON line for the unit register.

- `--show` prints the current values again and changes nothing.
- `--rotate` replaces values a unit already has. The old label stops working.
- `--new-ssh-password` also sets a random password for the admin login.
- Running it again without `--rotate` changes nothing.
- The setup code is written and flushed to disk before the hotspot is touched. If
  that fails, nothing changes; if the code can't be put in place afterwards, the
  hotspot is put back as it was, so a label never describes a unit that doesn't match it.
- The hotspot name uses everything after `SC1-` in the hostname, so `SC1-2063`
  gives `Authentic-SC1-2063` and `SC1-273e385e` gives `Authentic-SC1-273e385e`:
  two units never share a name. Bluetooth's name still uses only trailing digits,
  so for a non-numeric hostname the two differ.

The hotspot restarts under its new name, so phones on it must rejoin.
Bluetooth setup restarts to pick up the code.

## On site

The installer scans the label's QR code with the phone camera. iPhone and Android
both join a standard Wi-Fi QR without the app, so nobody types the password.
The app then finds the SC-1 at `192.168.50.1:8000`.

The hotspot comes back after every power cut (authenticav-hotspot.service, see
`sc1_updater/onboarding/hotspot.py`).

## Writes

NetworkManager rewrites the hotspot profile once, and the code goes to
`/etc/authenticav/setup-code`, readable by root only. Both are human
configuration changes, which Zero-Write-Policy.md allows.

## Still open

- Label layout and printer: for John and Jones to decide.
- The controller API has no login yet. Until it has one, anyone on the hotspot
  can control the site, so keep the password off anything public.
- The base image should ship with the hotspot's autoconnect on (Jones).
