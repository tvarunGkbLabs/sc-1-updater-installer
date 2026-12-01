"""Settings of the SC-1's updater and Bluetooth service, from environment variables.

systemd hands them over with EnvironmentFile= (see install/*.service): first the
controller's .env, where units deployed before this project keep their hotspot settings,
then /etc/sc1-updater.env, which wins. This package never imports the controller's code,
so a controller update can never break it.

    CONTROLLER_DIR      the controller's code folder, the one an update installs into
                        (default /home/pi/authenticav-controller; install.sh writes the real one)
    HOTSPOT_MODE        always | fallback | off: when the SC-1's own Wi-Fi hotspot runs
    HOTSPOT_CONNECTION  the NetworkManager profile of that hotspot (sc1-wifi-ap)
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

HOTSPOT_MODES = ("always", "fallback", "off")


@dataclass(frozen=True)
class Settings:
    controller_dir: Path = Path("/home/pi/authenticav-controller")
    hotspot_mode: str = "always"
    hotspot_connection: str = "sc1-wifi-ap"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        def value(key: str, default: str) -> str:
            return (env.get(key) or default).strip().strip("'\"")

        mode = value("HOTSPOT_MODE", cls.hotspot_mode).lower()
        if mode not in HOTSPOT_MODES:
            raise ValueError(f"HOTSPOT_MODE must be one of {', '.join(HOTSPOT_MODES)}, not {mode!r}")
        return cls(
            controller_dir=Path(value("CONTROLLER_DIR", str(cls.controller_dir))),
            hotspot_mode=mode,
            hotspot_connection=value("HOTSPOT_CONNECTION", cls.hotspot_connection),
        )


settings = Settings.from_env()
