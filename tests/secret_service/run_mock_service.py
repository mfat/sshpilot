"""Serve libsecret's mock Secret Service on the current session bus.

Started by :func:`secret_service.start_mock_secret_service`, never by D-Bus
activation. It claims ``org.freedesktop.secrets`` without queueing, so it
refuses to run on a bus that already has a keyring, and prints its unique bus
name once it is ready.

States:

``normal``  an empty, unlocked ``default`` collection (a fresh desktop keyring).
``locked``  the ``default`` collection starts locked; an unlock goes through a
            prompt object, which the mock completes at once.

``--seed`` takes a JSON list of ``{"label", "attributes", "secret"}`` items to
put in the default collection before it locks.
"""

import argparse
import json
import os
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", choices=("normal", "locked"), default="normal")
    parser.add_argument("--seed", default="[]")
    args = parser.parse_args()

    # mock/service.py parses sys.argv when imported and asserts on any option.
    sys.argv = sys.argv[:1]
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import dbus
    import dbus.service
    import mock

    service = mock.SecretService()
    locked = args.state == "locked"
    login = mock.SecretCollection(service, "login", label="Login")
    for entry in json.loads(args.seed):
        mock.SecretItem(
            login,
            None,
            label=entry.get("label", "Item"),
            attributes=dict(entry["attributes"]),
            secret=entry["secret"],
        )
    login.locked = locked
    login.confirm = locked  # unlocking needs a prompt, as with a real keyring
    service.set_alias("default", login)
    session = mock.SecretCollection(service, "session", label="Session")
    service.set_alias("session", session)

    try:
        name = dbus.service.BusName(
            "org.freedesktop.secrets", service.bus, do_not_queue=True
        )
    except dbus.exceptions.NameExistsException:
        print("org.freedesktop.secrets is already owned on this bus", file=sys.stderr)
        return 3
    service.listen()  # prints the unique name, then serves until killed
    del name
    return 0


if __name__ == "__main__":
    sys.exit(main())
