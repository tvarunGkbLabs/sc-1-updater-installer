#!/usr/bin/env bash
# Install (or upgrade) the updater on this SC-1: the part that receives the controller from the phone.
#
# Run it once per unit, by hand or from the SD card image. After that the controller is installed and
# updated from the phone over Bluetooth, and this script is not needed again (it is only for changes to
# the updater itself).
#
# What it does, in order, and where it stops without having changed anything:
#   0  checks: systemd, sudo, a Bluetooth adapter, the bundle, Python with venv, the controller's folder
#   1  unpacks the updater into a staging folder
#   2  builds a throwaway Python environment from the wheels in the bundle (no internet needed)
#   3  checks that the updater loads with it
#   4  puts the updater in /opt/sc1-updater (root-owned: it runs as root), with its own Python
#      environment built in place; the previous updater is kept until step 8
#   5  writes /etc/sc1-updater.env (once, never overwritten) and the systemd units
#   6  stops the old Bluetooth service of units set up before this project (authenticav-setup)
#   7  starts the updater, the hotspot keeper (per HOTSPOT_MODE) and the Wi-Fi reset helper
#   8  checks: the services run, Bluetooth is on and the unit advertises
#
# It never touches the controller: not its code, nor .env, data/ or .venv. A unit without controller
# code is fine, that is the state a new SC-1 is in: the phone installs it.
#
# Run on the SC-1:   bash ~/aav-updater-<commit>/install.sh [--controller-dir DIR] [--hotspot always|fallback|off]
# sudo asks for this SC-1's login password. Build the bundle with tools/make-bundle.ps1.
set -euo pipefail

BUNDLE_DIR="${BUNDLE_DIR:-$(cd "$(dirname "$0")" && pwd)}"
WHEELS="$BUNDLE_DIR/wheels"
STAGE="$BUNDLE_DIR/stage"
CONTROLLER_DIR="${CONTROLLER_DIR:-$HOME/authenticav-controller}"
UPDATER_DIR="${UPDATER_DIR:-/opt/sc1-updater}"
STATE_DIR="${STATE_DIR:-/var/lib/authenticav}"
ENV_FILE_ETC="${ENV_FILE_ETC:-/etc/sc1-updater.env}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
ADAPTER="${BLE_SETUP_ADAPTER:-hci0}"
SYSFS_BLUETOOTH="${SYSFS_BLUETOOTH:-/sys/class/bluetooth}"  # tests point it elsewhere
PYTHON="${PYTHON:-python3}"
HOTSPOT_WAIT_SECONDS="${HOTSPOT_WAIT_SECONDS:-60}"
UPDATER_WAIT_SECONDS="${UPDATER_WAIT_SECONDS:-45}"
HOTSPOT_ARG=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --controller-dir) CONTROLLER_DIR="${2:?--controller-dir needs a folder}"; shift 2 ;;
    --hotspot)        HOTSPOT_ARG="${2:?--hotspot needs always, fallback or off}"; shift 2 ;;
    -h|--help)        sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)"; exit 2 ;;
  esac
done
case "$HOTSPOT_ARG" in ""|always|fallback|off) ;; *) echo "--hotspot is always, fallback or off"; exit 2 ;; esac

step() { printf '\n== %s\n' "$*"; }
fail() { echo "STOP: $*"; echo "Nothing about this unit was changed."; exit 1; }

PREVIOUS_KEPT=no
undo() {
  # From step 4 on, a failure puts the previous updater back, if there was one.
  trap - ERR
  if [ "$PREVIOUS_KEPT" = yes ]; then
    echo "Putting the previous updater back."
    sudo rm -rf "$UPDATER_DIR" && sudo mv "$UPDATER_DIR.previous" "$UPDATER_DIR" \
      && sudo systemctl restart sc1-updater || true
  fi
}

# One value from a settings file, without quotes: value_of FILE KEY default
value_of() {
  local line
  line=$(grep -E "^$2=" "$1" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "'\"\r " || true)
  printf '%s' "${line:-$3}"
}
# The pipes below never feed `grep -q`: it stops at the first match, the writer gets SIGPIPE, and
# with pipefail that turns a match into a failure. Capture first, then look.
connection_listed() {  # connection_listed NAME [--active]
  local names; names="$(nmcli -t -f NAME connection show ${2:-} 2>/dev/null || true)"
  grep -qx "$1" <<<"$names"
}
advertising() {
  local log; log="$(journalctl -u sc1-updater --since "-120 sec" -o cat --no-pager 2>/dev/null || true)"
  [[ "$log" == *ble_advertising* ]]
}

step "0/8 Checks (nothing is changed yet)"
command -v systemctl >/dev/null || fail "this is not a systemd machine"
command -v "$PYTHON" >/dev/null || fail "no $PYTHON on this unit"
"$PYTHON" -c 'import venv, ensurepip' 2>/dev/null \
  || fail "Python here cannot make a virtual environment (package python3-venv). Install it, or use a unit image that has it."
tarballs=("$BUNDLE_DIR"/sc1-updater-*.tar.gz)
[ "${#tarballs[@]}" -eq 1 ] && [ -f "${tarballs[0]}" ] || fail "expected exactly one sc1-updater-<commit>.tar.gz in $BUNDLE_DIR"
TARBALL="${tarballs[0]}"
COMMIT="$(basename "$TARBALL" .tar.gz)"; COMMIT="${COMMIT#sc1-updater-}"
compgen -G "$WHEELS/*.whl" > /dev/null || fail "no wheels/ in the bundle: the updater needs its Python packages"
if [ ! -e "$SYSFS_BLUETOOTH/$ADAPTER" ]; then
  fail "this unit has no Bluetooth adapter ($ADAPTER). The updater receives software over Bluetooth; without a chip it cannot work. (A Compute Module without the wireless part has none.)"
fi
[ -d "$CONTROLLER_DIR" ] || fail "no controller folder at $CONTROLLER_DIR (use --controller-dir)"
# The updater is moved aside in step 4: not while it is installing a controller (or after a power cut
# left an update half done, which it finishes or undoes when it starts).
[ ! -e "$STATE_DIR/update-in-progress.json" ] \
  || fail "a controller update is running or was interrupted ($STATE_DIR/update-in-progress.json). Let it finish, or restart the updater (sudo systemctl restart sc1-updater) so it recovers, then run this again."
SETTINGS="$CONTROLLER_DIR/.env"
echo "bundle $COMMIT, Bluetooth adapter $ADAPTER, controller folder $CONTROLLER_DIR: ok"
echo "Asking for the sudo password now, so a wrong one stops us before any change."
sudo -v || fail "sudo did not accept the password"

HOTSPOT_MODE="${HOTSPOT_ARG:-$(value_of "$ENV_FILE_ETC" HOTSPOT_MODE "$(value_of "$SETTINGS" HOTSPOT_MODE always)")}"
HOTSPOT_PROFILE="$(value_of "$ENV_FILE_ETC" HOTSPOT_CONNECTION "$(value_of "$SETTINGS" HOTSPOT_CONNECTION sc1-wifi-ap)")"
case "$HOTSPOT_MODE" in always|fallback|off) ;; *) fail "HOTSPOT_MODE is '$HOTSPOT_MODE': it must be always, fallback or off" ;; esac

step "1/8 Unpack the updater into a staging folder"
rm -rf "$STAGE"
mkdir -p "$STAGE"
# -m: files get this SC-1's own time (its clock may be wrong).
tar -xzmf "$TARBALL" -C "$STAGE"
find "$STAGE" -type f \( -name '*.py' -o -name '*.txt' -o -name '*.service' -o -name '*.path' -o -name '*.md' -o -name '*.sh' -o -name '*.key' \) \
  -exec sed -i 's/\r$//' {} +
[ -f "$STAGE/sc1_updater/__main__.py" ] && [ -f "$STAGE/sc1_updater/updater/update-public.key" ] \
  && [ -d "$STAGE/install" ] || fail "the bundle does not hold the updater"

pins=()
for wheel in "$WHEELS"/*.whl; do
  base="$(basename "$wheel")"; name="${base%%-*}"; rest="${base#*-}"; pins+=("$name==${rest%%-*}")
done
install_packages() {  # install_packages VENV_PYTHON: the bundle's wheels, no internet
  "$1" -m pip install --quiet --disable-pip-version-check --no-index --no-compile --find-links "$WHEELS" "${pins[@]}"
}
IMPORTS="import sc1_updater.__main__, sc1_updater.updater.installer, sc1_updater.onboarding.hotspot, sc1_updater.onboarding.provision"
# Versions come from the installed metadata: not every package has a __version__ (dbus_fast has none).
package_check="import importlib.metadata as m, cryptography, dbus_fast, segno, structlog; print(' | '.join(n + ' ' + m.version(n) for n in ('cryptography', 'dbus-fast', 'segno', 'structlog')), ': ok')"

step "2/8 Build a throwaway Python environment (no internet needed)"
"$PYTHON" -m venv "$STAGE/.venv"
install_packages "$STAGE/.venv/bin/python" || fail "the packages in wheels/ did not install"
"$STAGE/.venv/bin/python" -c "$package_check" || fail "a Python package is missing; the bundle's wheels/ must hold it"

step "3/8 Check that the updater loads (nothing is installed yet)"
if ! (cd "$STAGE" && PYTHONDONTWRITEBYTECODE=1 HOTSPOT_MODE="$HOTSPOT_MODE" CONTROLLER_DIR="$CONTROLLER_DIR" \
      .venv/bin/python -c "$IMPORTS; print('the updater loads: ok')"); then
  fail "the updater does not start (see above)"
fi
rm -rf "$STAGE/.venv"

step "4/8 Put it in $UPDATER_DIR (owned by root: it runs as root)"
# A ".previous" left by an earlier run is the last updater that was seen working, if that run's new
# updater never advertised (exit 3): keep it as ".older" until this run has proved itself in step 8.
if [ -d "$UPDATER_DIR.previous" ]; then
  sudo rm -rf "$UPDATER_DIR.older"
  sudo mv "$UPDATER_DIR.previous" "$UPDATER_DIR.older"
fi
if [ -d "$UPDATER_DIR" ]; then
  sudo mv "$UPDATER_DIR" "$UPDATER_DIR.previous"
  PREVIOUS_KEPT=yes
fi
trap undo ERR
sudo mkdir -p "$UPDATER_DIR"
sudo cp -a "$STAGE/sc1_updater" "$STAGE/requirements.txt" "$UPDATER_DIR/"
# The environment is built where it will live: a virtual environment cannot be moved afterwards.
sudo "$PYTHON" -m venv "$UPDATER_DIR/.venv"
sudo env PYTHONDONTWRITEBYTECODE=1 "$UPDATER_DIR/.venv/bin/python" -m pip install --quiet --disable-pip-version-check \
  --no-index --no-compile --find-links "$WHEELS" "${pins[@]}"
sudo "$UPDATER_DIR/.venv/bin/python" -c "$package_check"
sudo chown -R root:root "$UPDATER_DIR"
sudo chmod -R go-w "$UPDATER_DIR"
(cd "$UPDATER_DIR" && sudo env PYTHONDONTWRITEBYTECODE=1 HOTSPOT_MODE="$HOTSPOT_MODE" CONTROLLER_DIR="$CONTROLLER_DIR" \
  .venv/bin/python -c "$IMPORTS; print('the installed updater loads: ok')")

step "5/8 Settings and systemd units"
sudo install -d -m 755 "$STATE_DIR"
if [ ! -f "$ENV_FILE_ETC" ]; then
  printf '# Settings of the SC-1 updater. Written once by install.sh; edit by hand, it is never overwritten.\nCONTROLLER_DIR=%s\n' \
    "$CONTROLLER_DIR" | sudo tee "$ENV_FILE_ETC" > /dev/null
  echo "wrote $ENV_FILE_ETC"
else
  echo "$ENV_FILE_ETC exists: left as it is"
fi
if [ -n "$HOTSPOT_ARG" ]; then
  sudo sed -i '/^HOTSPOT_MODE=/d' "$ENV_FILE_ETC"
  printf 'HOTSPOT_MODE=%s\n' "$HOTSPOT_ARG" | sudo tee -a "$ENV_FILE_ETC" > /dev/null
  echo "HOTSPOT_MODE=$HOTSPOT_ARG saved in $ENV_FILE_ETC"
fi
# In a sed replacement, \ & and the delimiter # are special: a folder name may hold them.
sed_safe() { printf '%s' "$1" | sed -e 's/[\\&#]/\\&/g'; }
for unit in sc1-updater.service authenticav-hotspot.service authenticav-wifi-reset.service authenticav-wifi-reset.path; do
  sed -e "s#@UPDATER_DIR@#$(sed_safe "$UPDATER_DIR")#g" -e "s#@CONTROLLER_DIR@#$(sed_safe "$CONTROLLER_DIR")#g" \
    "$STAGE/install/$unit" | sudo tee "$UNIT_DIR/$unit" > /dev/null
done
sudo systemctl daemon-reload

step "6/8 Retire the old Bluetooth service (units set up before this project)"
if systemctl cat authenticav-setup >/dev/null 2>&1; then
  sudo systemctl disable --now authenticav-setup || true
  sudo rm -f "$UNIT_DIR/authenticav-setup.service"
  sudo systemctl daemon-reload
  echo "authenticav-setup stopped and removed: sc1-updater replaces it"
else
  echo "no old Bluetooth service on this unit"
fi

step "7/8 Start it"
sudo systemctl enable sc1-updater >/dev/null 2>&1
sudo systemctl restart sc1-updater
sudo systemctl enable --now authenticav-wifi-reset.path >/dev/null 2>&1
KEEPER=no
default_dev="$(ip -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }}' || true)"
if [ "$HOTSPOT_MODE" = "off" ]; then
  # Off means off: no keeper, and the hotspot itself is brought down and kept from starting at power-on.
  sudo systemctl disable --now authenticav-hotspot >/dev/null 2>&1 || true
  if connection_listed "$HOTSPOT_PROFILE"; then
    sudo nmcli connection down "$HOTSPOT_PROFILE" >/dev/null 2>&1 || true
    sudo nmcli connection modify "$HOTSPOT_PROFILE" connection.autoconnect no >/dev/null 2>&1 || true
  fi
  echo "HOTSPOT_MODE=off: the hotspot is off and stays off (change it in $ENV_FILE_ETC)"
elif [ "$HOTSPOT_MODE" = "always" ] && [[ "${default_dev:-}" == wl* ]]; then
  # In "always" the hotspot outranks a saved Wi-Fi at power-on: a unit that reaches its network over
  # Wi-Fi would lose it after the next restart.
  echo "ATTENTION: this unit reaches its network over Wi-Fi ($default_dev) and the hotspot mode is 'always'."
  echo "The hotspot keeper was NOT started. Use --hotspot fallback or --hotspot off, or accept the change with:"
  echo "  sudo systemctl enable --now authenticav-hotspot"
else
  sudo systemctl enable --now authenticav-hotspot >/dev/null 2>&1
  KEEPER=yes
  echo "authenticav-hotspot: enabled (mode $HOTSPOT_MODE, profile $HOTSPOT_PROFILE)"
fi

step "8/8 What happened"
waited=0
while [ "$waited" -lt "$UPDATER_WAIT_SECONDS" ]; do
  if systemctl is-active --quiet sc1-updater && advertising; then break; fi
  sleep 3; waited=$((waited + 3))
done
UPDATER_OK=no
if advertising; then UPDATER_OK=yes; fi
for unit in sc1-updater authenticav-wifi-reset.path authenticav-hotspot; do
  printf '%-30s %s\n' "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
done
echo "-- Bluetooth:"
timeout 5 bluetoothctl show 2>/dev/null | grep -E 'Controller|Powered|Alias' || echo "(bluetoothctl did not answer)"
echo "-- the updater's log:"
journalctl -u sc1-updater --since "-120 sec" -o cat --no-pager 2>/dev/null | grep -E "ble_advertising|bluetooth_|no_bluetooth|error" | tail -8 || true
echo "-- the controller on this unit:"
if [ -e "$CONTROLLER_DIR/app" ]; then
  echo "has code: $(cat "$CONTROLLER_DIR/VERSION" 2>/dev/null || echo 'version unknown')"
else
  echo "no controller code yet (a new SC-1): send it from the phone"
fi
# A package is only the controller's code. What it runs on comes with the unit, and without it the
# phone's update is refused (controller_not_prepared) before anything is changed.
lacking=""
[ -x "$CONTROLLER_DIR/.venv/bin/python" ] || lacking="$lacking .venv"
[ -d "$CONTROLLER_DIR/data" ] || lacking="$lacking data/"
systemctl cat authenticav-controller >/dev/null 2>&1 || lacking="$lacking authenticav-controller.service"
if [ -n "$lacking" ]; then
  echo "ATTENTION: a controller update from the phone will be refused until this unit has:$lacking"
else
  echo "the controller's Python, data/ and service are there: ready for an update from the phone"
fi

if [ "$KEEPER" = yes ]; then
  waited=0
  while [ "$waited" -lt "$HOTSPOT_WAIT_SECONDS" ]; do
    if connection_listed "$HOTSPOT_PROFILE" --active; then
      echo "-- hotspot $HOTSPOT_PROFILE is UP: $(nmcli -g 802-11-wireless.ssid connection show "$HOTSPOT_PROFILE" 2>/dev/null || true)"
      break
    fi
    sleep 5; waited=$((waited + 5))
  done
fi

trap - ERR
if [ "$UPDATER_OK" != yes ]; then
  echo
  echo "ATTENTION: the updater is installed but does not advertise yet. Its log:  journalctl -u sc1-updater -n 40 --no-pager"
  [ "$PREVIOUS_KEPT" = yes ] && echo "The previous updater is kept at $UPDATER_DIR.previous"
  [ -d "$UPDATER_DIR.older" ] && echo "An older one that worked is kept at $UPDATER_DIR.older"
  exit 3
fi
sudo rm -rf "$UPDATER_DIR.previous" "$UPDATER_DIR.older" "$STAGE"
echo
echo "DONE. Updater $COMMIT is installed at $UPDATER_DIR and advertises over Bluetooth."
echo "Undo:  sudo systemctl disable --now sc1-updater authenticav-hotspot authenticav-wifi-reset.path && sudo rm -rf $UPDATER_DIR"
echo
echo "NOT done on purpose: a hotspot name, password and setup code of this unit's own (it changes what phones join):"
echo "  cd $UPDATER_DIR && sudo .venv/bin/python -m sc1_updater.onboarding.provision"
