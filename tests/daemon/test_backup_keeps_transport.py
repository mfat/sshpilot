"""A long backup must not take the daemon transport down with it (#1494).

The app asks for the state of the secret storage whenever it opens a
connection. During a backup that request waited for the secret service, in the
same queue as ``daemon.get_operation_mode``, which then ran into its 5s limit;
that closed the transport and every terminal with it.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from sshpilot.api import DaemonClient
from sshpilot.api import daemon_client as daemon_client_module
from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.daemon import OperationMode, OperationModeResult
from sshpilot.daemon import DaemonServer
from sshpilot.daemon.server import CoreServices
from tests.helpers.fake_connection_repository import make_test_connection_service


MODE_RESULT = OperationModeResult(
    accepted=True, active_mode=OperationMode.DEFAULT, generation=1,
    target_description="default",
)


class _BusySecrets:
    """A secret service that is busy with a backup until ``finish`` is set."""

    def __init__(self):
        self.exporting = threading.Event()
        self.state_asked = threading.Event()
        self.finish = threading.Event()

    def export_backup(self, **_kwargs):
        self.exporting.set()
        assert self.finish.wait(60)
        raise SshPilotError(ErrorCode.INTERNAL_ERROR, "late answer")

    def get_state(self):
        self.state_asked.set()
        assert self.finish.wait(60)
        raise SshPilotError(ErrorCode.INTERNAL_ERROR, "late answer")

    def shutdown(self):
        self.finish.set()


@pytest.fixture
def busy_daemon(tmp_path):
    secrets = _BusySecrets()
    mode = SimpleNamespace(
        status=lambda: MODE_RESULT, set_runtime_hooks=lambda **_kwargs: None
    )
    socket_path = tmp_path / "sock" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: CoreServices(
            connections=make_test_connection_service(client_name="sshpilotd"),
            secrets=secrets,
            operation_mode=mode,
        ),
        socket_path=socket_path,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=server.socket_path, timeout=60)
    try:
        yield client, secrets
    finally:
        secrets.finish.set()
        client.close()
        server.shutdown()
        server.wait_stopped()


def test_other_requests_are_answered_during_a_backup(busy_daemon):
    client, secrets = busy_daemon

    def _quietly(call):
        def run():
            with pytest.raises(SshPilotError):
                call()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    threads = [_quietly(lambda: client.export_secret_backup(destination="bitwarden"))]
    assert secrets.exporting.wait(60)
    threads.append(_quietly(client.get_secret_state))
    assert secrets.state_asked.wait(60)

    # Both still pending, and this does not queue behind them.
    assert client.get_operation_mode() == MODE_RESULT
    assert not secrets.finish.is_set()
    secrets.finish.set()
    for thread in threads:
        thread.join(60)


def test_backup_that_runs_out_of_time_fails_alone(busy_daemon, monkeypatch):
    client, secrets = busy_daemon
    monkeypatch.setattr(daemon_client_module, "SECRET_TRANSFER_REQUEST_TIMEOUT", 0.2)
    with pytest.raises(SshPilotError) as raised:
        client.export_secret_backup(destination="bitwarden")
    assert raised.value.code is ErrorCode.TRANSPORT_TIMEOUT
    assert client.get_operation_mode() == MODE_RESULT
    # The late answer is dropped, and the client keeps working.
    secrets.finish.set()
    assert client.get_operation_mode() == MODE_RESULT
