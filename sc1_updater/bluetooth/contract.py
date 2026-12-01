"""The BLE contract shared with the mobile app. Changing anything here breaks
apps already in the field, so add new characteristics or JSON fields rather
than editing existing ones.

All payloads are UTF-8 JSON.

- Info (read): {"name", "version", "configured", "wifi_ssid", "ip", "code_required"}
- Wi-Fi networks (read): [{"ssid", "signal", "secure"}], strongest first.
  Each read rescans, except while a join is running.
- Wi-Fi credentials (write): {"ssid", "password"}, with password "" for an
  open network. When Info.code_required is true, the setup code must be
  written first from the same phone.
- Status (read, notify): {"state", "ssid", "ip", "error"}
- Setup code (write): {"code"}. Five wrong codes lock setup for 5 minutes.

Write errors come back as BlueZ errors, so the phone sees the write fail:
NotAuthorized (missing or wrong code), NotPermitted (locked out), InProgress
(a join is already running), Failed (malformed JSON or fields).

Software update (added later). The version above stays "1.0" on purpose: an app that
cannot update must keep setting up Wi-Fi on a unit that can. A unit that can update says
so in Info with one more field,
  "update": {"supported": true, "version": "1.0.0" or null, "max_bytes": N}
(absent or supported=false: the unit cannot take an update over Bluetooth).
The setup code gate applies to the two writes.
- Update control (write): {"op": "begin", "size": N, "sha256": hex, "version": "1.1.0"}
  or {"op": "cancel"}. A refusal is not a BlueZ error: it arrives as Update status "failed".
- Update data (write without response): [4 bytes big-endian offset][package bytes from
  that offset]. A frame whose offset is not the next one expected is ignored.
- Update status (read, notify): {"state", "received", "size", "version", "target",
  "error", "detail"}. state: idle | receiving | verifying | installing | restarting | done |
  failed | rolled_back. After "begin", "received" is how much of this very package the
  unit already holds, and the phone continues from there. The unit notifies "received"
  every few KB. When it holds everything it checks, installs and restarts on its own; the
  result is kept across the restart. The phone's side of this is in the app's
  lib/services/sc1_update.dart; the unit's is update_receiver.py and installer.py.
"""

CONTRACT_VERSION = "1.0"

SERVICE_UUID = "4a7f0000-1c2b-4d3e-8f5a-6b7c8d9e0f10"
INFO_UUID = "4a7f0001-1c2b-4d3e-8f5a-6b7c8d9e0f10"
NETWORKS_UUID = "4a7f0002-1c2b-4d3e-8f5a-6b7c8d9e0f10"
CREDENTIALS_UUID = "4a7f0003-1c2b-4d3e-8f5a-6b7c8d9e0f10"
STATUS_UUID = "4a7f0004-1c2b-4d3e-8f5a-6b7c8d9e0f10"
CODE_UUID = "4a7f0005-1c2b-4d3e-8f5a-6b7c8d9e0f10"
UPDATE_CONTROL_UUID = "4a7f0010-1c2b-4d3e-8f5a-6b7c8d9e0f10"
UPDATE_DATA_UUID = "4a7f0011-1c2b-4d3e-8f5a-6b7c8d9e0f10"
UPDATE_STATUS_UUID = "4a7f0012-1c2b-4d3e-8f5a-6b7c8d9e0f10"

NAME_PREFIX = "Authentic SC-1"

# ATT caps an attribute value at 512 bytes, long reads included.
MAX_VALUE_LEN = 512

STATE_IDLE = "idle"
STATE_CONNECTING = "connecting"
STATE_CONNECTED = "connected"
STATE_FAILED = "failed"

ERROR_WRONG_PASSWORD = "wrong_password"
ERROR_NOT_FOUND = "not_found"
ERROR_TIMEOUT = "timeout"
ERROR_UNKNOWN = "unknown"
