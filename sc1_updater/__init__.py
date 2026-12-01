"""The SC-1's updater: the part of the SC-1 that is installed once and that phone updates never change.

    bluetooth/    the Bluetooth service: powers the radio on, advertises the SC-1, serves the
                  setup and update characteristics the app uses (contract.py)
    onboarding/   first setup over Bluetooth: setup code, Wi-Fi join, the SC-1's own hotspot,
                  per-unit provisioning, the root helper that forgets Wi-Fi on a factory reset
    updater/      receives a signed controller package from the phone and installs it as a
                  release of its own, with rollback (receiver.py, installer.py)

The controller (the code that runs the Tx/Rx boxes) is a separate project, and the only thing
an update installs. Keeping this part out of every update means one bad update can never take
away the way to send the next one. Run as `python -m sc1_updater` (install/sc1-updater.service).
"""
