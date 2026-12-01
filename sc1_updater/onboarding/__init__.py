"""Zero-config SC-1 setup over Bluetooth LE.

A customer plugs the SC-1 and the Tx/Rx boxes into one switch and opens the app. The app finds
the SC-1 over Bluetooth, reads the Wi-Fi networks it can see, and sends the facility's Wi-Fi name
and password. The SC-1 joins that Wi-Fi so the phone can reach the controller (port 8000) over
it, while the SC-1 keeps talking to the boxes over its Ethernet cable.

Also here: the hotspot keeper (hotspot.py), per-unit secrets (provision.py) and the root helper
that forgets the Wi-Fi networks on a factory reset (reset_wifi.py).
"""
