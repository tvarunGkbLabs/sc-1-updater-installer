"""Give this SC-1 its own hotspot name, hotspot password and Bluetooth setup code.

Run once per unit, at the factory or before it ships, as root on the SC-1:

    sudo .venv/bin/python -m sc1_updater.onboarding.provision            # first time: new secrets
    sudo .venv/bin/python -m sc1_updater.onboarding.provision --show     # print them again for a label
    sudo .venv/bin/python -m sc1_updater.onboarding.provision --rotate   # replace them; the old label stops working
    sudo .venv/bin/python -m sc1_updater.onboarding.provision --new-ssh-password   # also a new admin login

The SC-1 image ships every unit with the same hotspot, "Authentic-SC1" with one
shared password. Anyone who knows one unit's password can join every
unit's hotspot, and with the controller API still open that means control of
the site. After this the hotspot is named after the unit ("Authentic-SC1-2063",
the same number as its Bluetooth name) and has a random password, and Bluetooth
setup asks for a random code. All three go on the unit's label; the Wi-Fi QR
code on it is the standard one phone cameras join from, so no one types the
password.

Running it again changes nothing unless --rotate is given, so it is safe to run
on a unit that is already done.

Writes: NetworkManager rewrites the hotspot profile, and the setup code goes to
/etc/authenticav/setup-code, readable by root only. Both happen once, by a
person, which Zero-Write-Policy.md allows. Bluetooth setup is restarted to pick
up the code. The QR code is saved as an SVG next to the person's home for
printing.
"""
import argparse
import asyncio
import json
import os
import re
import secrets
import socket
import sys
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from sc1_updater.config import settings
from sc1_updater.onboarding.wifi import Runner, run_command, split_terse

FACTORY_SSID = "Authentic-SC1"
SSID_PREFIX = "Authentic-SC1-"
DEFAULT_CODE_FILE = "/etc/authenticav/setup-code"  # the file sc1_updater/__main__.py reads
# No 0/O, 1/I/L: the password is read off a label by people too.
PSK_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
PSK_GROUPS, PSK_GROUP_LEN = 3, 4  # K7QM-9XTE-4WPA: about 59 bits
CODE_DIGITS = 8  # with 5 tries per 5 minutes, out of reach of guessing
SSH_PASSWORD_LEN = 16
UP_TIMEOUT = 40


@dataclass
class Credentials:
    ssid: str
    psk: str
    setup_code: str | None


def unit_number(hostname: str) -> str:
    """'SC1-2063' -> '2063': the number Bluetooth already shows ('Authentic SC-1 2063').

    Whatever follows 'SC1-' is the number, so 'SC1-273e385e' (Jones's unit) gives
    '273e385e' and 'SC1-a12' differs from 'SC1-b12': two units must never share a
    hotspot name. Any other hostname falls back to its trailing digits.
    """
    suffix = re.sub(r"(?i)^sc1-?", "", hostname)
    if suffix != hostname:
        return re.sub(r"[^A-Za-z0-9-]", "", suffix)[-12:] or "unit"
    match = re.search(r"(\d+)$", hostname)
    return match.group(1) if match else (re.sub(r"[^A-Za-z0-9-]", "", hostname)[-12:] or "unit")


def new_psk(rng=secrets) -> str:
    return "-".join("".join(rng.choice(PSK_ALPHABET) for _ in range(PSK_GROUP_LEN))
                    for _ in range(PSK_GROUPS))


def new_setup_code(rng=secrets) -> str:
    return "".join(rng.choice("0123456789") for _ in range(CODE_DIGITS))


def new_ssh_password(rng=secrets) -> str:
    alphabet = PSK_ALPHABET + PSK_ALPHABET.lower().replace("l", "")
    return "".join(rng.choice(alphabet) for _ in range(SSH_PASSWORD_LEN))


def wifi_qr_text(ssid: str, psk: str) -> str:
    """The Wi-Fi QR payload phone cameras understand (ZXing's WIFI: format)."""
    def escape(value: str) -> str:
        return re.sub(r'([\\;,:"])', r"\\\1", value)
    return f"WIFI:T:WPA;S:{escape(ssid)};P:{escape(psk)};;"


class Provisioner:
    def __init__(self, run: Runner = run_command, code_file: str = DEFAULT_CODE_FILE,
                 profile: str | None = None, hostname: str | None = None, rng=secrets) -> None:
        self._run = run
        self.code_file = Path(code_file)
        self.profile = profile or settings.hotspot_connection
        self.hostname = hostname or socket.gethostname()
        self._rng = rng

    @property
    def wanted_ssid(self) -> str:
        return SSID_PREFIX + unit_number(self.hostname)

    async def current(self) -> Credentials:
        """What the unit has now. Raises when the hotspot profile is missing."""
        code, out, err = await self._run(
            ["nmcli", "-s", "-g", "802-11-wireless.ssid,802-11-wireless-security.psk",
             "connection", "show", self.profile], 10)
        if code != 0:
            raise RuntimeError(f"hotspot profile {self.profile!r} not found: {err.strip()}")
        lines = [split_terse(line)[0] for line in out.splitlines()] + ["", ""]
        return Credentials(ssid=lines[0], psk=lines[1], setup_code=self._read_code())

    def is_provisioned(self, creds: Credentials) -> bool:
        return creds.ssid.startswith(SSID_PREFIX) and bool(creds.setup_code)

    async def provision(self, rotate: bool = False) -> tuple[Credentials, bool]:
        """Returns the unit's credentials and whether they were changed now."""
        creds = await self.current()
        if self.is_provisioned(creds) and not rotate:
            return creds, False
        fresh = Credentials(ssid=self.wanted_ssid, psk=new_psk(self._rng),
                            setup_code=new_setup_code(self._rng))
        # The code goes to disk first, beside its final name, so a full or read-only
        # disk stops us before the hotspot (and every phone on it) has been touched.
        try:
            staged = self._stage_code(fresh.setup_code)
        except OSError as exc:
            raise RuntimeError(f"could not write the setup code, nothing was changed: {exc}") from exc
        try:
            await self._apply_hotspot(fresh)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        try:
            self._commit_code(staged)
        except OSError as exc:
            staged.unlink(missing_ok=True)
            await self._restore_hotspot(creds)
            raise RuntimeError(
                f"could not save the setup code ({exc}); the hotspot was put back as it was") from exc
        # Bluetooth setup reads the code when it starts. Not running is fine.
        await self._run(["systemctl", "try-restart", "sc1-updater"], 30)
        return fresh, True

    async def _restore_hotspot(self, old: Credentials) -> None:
        """Put the hotspot back after a failure, so the label and the unit agree. Best effort."""
        if not old.psk:
            return
        try:
            await self._apply_hotspot(old)
        except (RuntimeError, OSError, asyncio.TimeoutError):
            print(f"WARNING: could not put the hotspot {self.profile!r} back; "
                  "check it with --show before using the unit", file=sys.stderr)

    async def _apply_hotspot(self, creds: Credentials) -> None:
        code, _, err = await self._run(
            ["nmcli", "connection", "modify", self.profile,
             "802-11-wireless.ssid", creds.ssid,
             "802-11-wireless-security.key-mgmt", "wpa-psk",
             # WPA2 with AES only: no WPA1 or TKIP for a password this important.
             "802-11-wireless-security.proto", "rsn",
             "802-11-wireless-security.pairwise", "ccmp",
             "802-11-wireless-security.group", "ccmp",
             "802-11-wireless-security.psk", creds.psk], 15)
        if code != 0:
            raise RuntimeError(f"could not change the hotspot: {err.strip()}")
        code, out, _ = await self._run(["nmcli", "-t", "-f", "NAME", "connection", "show", "--active"], 10)
        active = code == 0 and self.profile in [split_terse(line)[0] for line in out.splitlines()]
        if active:  # the running hotspot keeps its old name until it restarts
            code, _, err = await self._run(["nmcli", "connection", "up", self.profile], UP_TIMEOUT)
            if code != 0:
                raise RuntimeError(f"hotspot changed but did not restart: {err.strip()}")

    def _read_code(self) -> str | None:
        try:
            return self.code_file.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def _stage_code(self, setup_code: str) -> Path:
        """Write the code next to its final file and flush it to disk. Not in place yet."""
        self.code_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.code_file.with_name(self.code_file.name + ".new")
        # Created root-only from the start, so the code is never readable by others.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(setup_code + "\n")
            handle.flush()
            os.fsync(handle.fileno())  # a power cut must not leave an empty file, which reads as "open"
        return tmp

    def _commit_code(self, staged: Path) -> None:
        os.replace(staged, self.code_file)
        try:  # make the rename itself survive a power cut (not possible on Windows)
            dir_fd = os.open(self.code_file.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


async def set_ssh_password(user: str, password: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "chpasswd", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err = await asyncio.wait_for(proc.communicate(f"{user}:{password}\n".encode()), 15)
    if proc.returncode:
        raise RuntimeError(f"chpasswd failed: {err.decode(errors='replace').strip()}")


def label_text(hostname: str, creds: Credentials, ssh: tuple[str, str] | None = None) -> str:
    lines = [
        f"SC-1 {unit_number(hostname)} ({hostname})",
        f"  Wi-Fi name  : {creds.ssid}",
        f"  Password    : {creds.psk}",
        f"  Setup code  : {creds.setup_code or '(none: Bluetooth setup is open)'}",
        f"  Wi-Fi QR    : {wifi_qr_text(creds.ssid, creds.psk)}",
    ]
    if ssh:
        lines.append(f"  SSH login   : {ssh[0]} / {ssh[1]}   (support only, not on the label)")
    return "\n".join(lines)


def save_qr(creds: Credentials, directory: Path, number: str) -> Path | None:
    """The Wi-Fi QR as an SVG for the label printer. None if segno is missing."""
    try:
        import segno
    except ImportError:
        return None
    path = directory / f"sc1-{number}-wifi.svg"
    segno.make(wifi_qr_text(creds.ssid, creds.psk), error="m").save(
        path, kind="svg", scale=8, border=4, title=f"{creds.ssid} Wi-Fi")
    os.chmod(path, 0o600)  # it encodes the Wi-Fi password
    return path


def _label_dir() -> tuple[Path, int | None, int | None]:
    """The home of the person who ran sudo, so they can copy the file off."""
    user = os.environ.get("SUDO_USER")
    if user:
        import pwd
        entry = pwd.getpwnam(user)
        return Path(entry.pw_dir), entry.pw_uid, entry.pw_gid
    return Path.cwd(), None, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sc1_updater.onboarding.provision",
                                     description="Give this SC-1 its own hotspot password and setup code.")
    parser.add_argument("--show", action="store_true", help="print the current values, change nothing")
    parser.add_argument("--rotate", action="store_true", help="replace values the unit already has")
    parser.add_argument("--new-ssh-password", action="store_true",
                        help="also set a new random password for the admin login")
    args = parser.parse_args(argv)
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Run with sudo: it changes the hotspot and writes /etc/authenticav/setup-code.", file=sys.stderr)
        return 2

    provisioner = Provisioner()
    try:
        if args.show:
            creds, changed = asyncio.run(provisioner.current()), False
        else:
            creds, changed = asyncio.run(provisioner.provision(rotate=args.rotate))
    except RuntimeError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1

    ssh = None
    if args.new_ssh_password and not args.show:
        user = os.environ.get("SUDO_USER") or "admin"
        password = new_ssh_password()
        try:
            asyncio.run(set_ssh_password(user, password))
        except (RuntimeError, OSError, asyncio.TimeoutError) as exc:
            print(f"FAILED to set the SSH password (the old one still works): {exc}", file=sys.stderr)
            return 1
        ssh = (user, password)

    number = unit_number(provisioner.hostname)
    if not provisioner.is_provisioned(creds):
        print("NOT PROVISIONED: this unit still has the factory hotspot. Run without --show.")
    elif changed:
        print("PROVISIONED NOW. Phones joined to the old hotspot must join the new one.")
    else:
        print("Already provisioned; nothing changed (use --rotate to replace).")
    print()
    print(label_text(provisioner.hostname, creds, ssh))

    directory, uid, gid = _label_dir()
    try:
        saved = save_qr(creds, directory, number)
        if saved and uid is not None:
            os.chown(saved, uid, gid)
    except OSError as exc:  # the values above are already printed; the file is a convenience
        print(f"  Could not save the QR file in {directory}: {exc}", file=sys.stderr)
        saved = None
    if saved:
        print(f"  QR for the label: {saved}")
        try:
            import segno
            segno.make(wifi_qr_text(creds.ssid, creds.psk), error="m").terminal(compact=True)
        except Exception:  # a terminal that can't draw it is not a failure
            pass
    record = {"unit": provisioner.hostname, **asdict(creds), "provisioned": date.today().isoformat()}
    if ssh:
        record["ssh_user"], record["ssh_password"] = ssh
    print("\nUnit register (keep this record):")
    print(json.dumps(record))
    return 0


if __name__ == "__main__":
    sys.exit(main())
