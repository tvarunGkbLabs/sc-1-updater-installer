"""Forget the Wi-Fi networks setup saved. The root half of a factory reset.

The controller runs without root, so NetworkManager refuses its request to
delete a saved Wi-Fi profile. Instead of loosening that, the controller drops an
empty request file in `data/`, and systemd's path unit
(authenticav-wifi-reset.path) starts authenticav-wifi-reset.service, which runs
this module as root. The request file carries no data and nothing is read from
it, so the controller can't steer what gets deleted: only profiles that setup
itself saved ("AuthenticAV ...") are removed, exactly as at the next Wi-Fi join.

    python -m sc1_updater.onboarding.reset_wifi <request file>

The file is removed when the job ends, whether or not the delete worked.
Otherwise the path unit would start the job again straight away.
"""
import asyncio
import sys
from pathlib import Path

from sc1_updater.onboarding.wifi import Wifi


async def run(request: Path, wifi: Wifi | None = None) -> int:
    try:
        removed = await (wifi or Wifi()).forget_all_setups()
        print(f"factory_reset_wifi_forgotten count={removed}", flush=True)  # a count, never a name
        return 0
    finally:
        request.unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m sc1_updater.onboarding.reset_wifi <request file>", file=sys.stderr)
        return 2
    return asyncio.run(run(Path(argv[1])))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
