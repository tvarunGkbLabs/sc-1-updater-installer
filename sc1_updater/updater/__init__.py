"""Software update of the SC-1's controller from the phone, over Bluetooth.

    firmware_package.py   the package format and every check on it (signature, hashes, version)
    receiver.py           the Bluetooth side: receives the package in order, hands it over
    installer.py          installs the controller as a release of its own, switches to it,
                          goes back to the previous release if it does not run
    update-public.key     the only key a package may be signed with

A package carries only the controller (app/ and requirements.txt), never this project.
"""
