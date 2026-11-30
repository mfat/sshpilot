"""The client half of ``test_stored_secret_autofill``, run in its own process.

Started with a sandboxed environment (private bus, throwaway keyring on
Linux; sandboxed config dirs on Windows), so the daemon's secret store
reaches only what the test set up. Reads one JSON request on stdin:

``{"nickname": ..., "password": ..., "passphrase": ..., "key": ...}``

stores whichever secrets are given through the daemon's own connection
service, runs ``autofill-check`` on the connection through ``SshLauncher``
with nobody answering prompts, deletes the secrets again, and prints one JSON
line: the exit code, the output, and every interaction the broker raised.
"""

from __future__ import annotations

import json
import subprocess
import sys


def _key_accounts(paths):
    """How the secret store names each spelling of the key path."""
    import os

    from sshpilot.secret_storage import (
        key_path_lookup_candidates,
        normalize_key_path_for_storage,
    )

    out = {"home": os.path.expanduser("~"), "HOME": os.environ.get("HOME", "")}
    for path in paths:
        out[path] = {
            "stored_as": normalize_key_path_for_storage(path),
            "looked_up_as": key_path_lookup_candidates(path),
            "realpath": os.path.realpath(os.path.expanduser(path)),
        }
    return out


def main() -> int:
    request = json.loads(sys.stdin.read())
    if sys.platform == "win32":
        # The daemon does this at startup (run.py): Git for Windows' MSYS ssh
        # often comes first on PATH and cannot run a Windows askpass.
        from sshpilot.platform.windows.openssh import prefer_builtin_openssh

        prefer_builtin_openssh()

    from sshpilot.api.events import EventType
    from sshpilot.api.models.common import SessionId
    from sshpilot.daemon import cli
    from sshpilot.daemon.interaction_broker import InteractionBroker
    from sshpilot.daemon.ssh_launch import IO_CAPTURE, RemoteCommandLaunch, SshLauncher
    from sshpilot.secret_storage import get_secret_manager

    services = cli._production_core_services()
    connections = services.connections
    lookups = []

    def recorded(kind, lookup):
        def wrapper(target):
            value = lookup(target)
            lookups.append({"kind": kind, "target": str(target), "found": bool(value)})
            return value

        return wrapper

    broker = InteractionBroker(
        secret_timeout=5,
        password_lookup=recorded("password", connections.lookup_daemon_password),
        password_store=connections.store_daemon_password,
        passphrase_lookup=recorded("passphrase", connections.lookup_daemon_passphrase),
        passphrase_store=connections.store_daemon_passphrase,
    )
    created = []
    broker.subscribe_events(
        lambda event: created.append(event.payload)
        if event.type is EventType.INTERACTION_CREATED
        else None
    )
    # Remote commands compose through the daemon launch provider, as the
    # identity service's launcher does (one provider serves both).
    launcher = SshLauncher(connections._launch_provider, broker)
    ids = {item.nickname: item.id for item in connections.list_connections()}
    connection_id = ids[request["nickname"]]
    stored = {}
    try:
        if request.get("password"):
            stored["password"] = connections.store_daemon_password(
                connection_id, request["password"]
            )
        if request.get("passphrase"):
            stored["passphrase"] = connections.store_daemon_passphrase(
                request["key"], request["passphrase"]
            )
        with launcher.open(
            scope_id=SessionId("autofill-" + request["nickname"]),
            connection_id=connection_id,
        ) as launch:
            prepared = launch.prepare(RemoteCommandLaunch("autofill-check"))
            process = prepared.spawn(IO_CAPTURE)
            try:
                stdout, stderr = process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
            if process.returncode == 0:
                launch.authenticated()
    finally:
        if request.get("password"):
            connections.delete_daemon_password(connection_id)
        if request.get("passphrase"):
            connections.delete_daemon_passphrase(request["key"])
        broker.close()
    print(
        json.dumps(
            {
                "backend": get_secret_manager().active_backend_name,
                "stored": stored,
                "lookups": lookups,
                "key_accounts": _key_accounts(
                    [request["key"]] + [item["target"] for item in lookups]
                ),
                "returncode": process.returncode,
                "stdout": stdout.decode("utf-8", "replace"),
                "stderr": stderr.decode("utf-8", "replace"),
                "created": [
                    {
                        "type": summary.type.value,
                        "text": getattr(summary.prompt, "text", ""),
                    }
                    for summary in created
                ],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
