"""A slow ``ssh -G`` must not take the daemon transport down with it.

On a starved machine (one CPU, Windows) every ``ssh`` start took about 2s.
The settings lookup before opening a terminal runs it three times, passed the
client's 5s default, and the timeout failed the whole transport: the terminal
reported "The daemon transport is closed" and the app reconnected over and
over. These read-only queries now get a longer budget, and a timeout fails
only the request that ran out of time.
"""

from __future__ import annotations

import time

import pytest

from sshpilot.api import DaemonClient
from sshpilot.api import daemon_client as daemon_client_module
from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.core.connection_application_service import ConnectionApplicationService
from sshpilot.daemon import DaemonServer
from sshpilot.daemon.server import CoreServices
from tests.helpers.fake_connection_repository import make_test_connection_service

QUERY_SECONDS = 0.8


@pytest.fixture
def slow_query_daemon(tmp_path, monkeypatch):
    """A real daemon whose OpenSSH syntax check takes QUERY_SECONDS."""

    def slow_syntax_errors(self):
        time.sleep(QUERY_SECONDS)  # sleep: a query slower than the client waits
        return ()

    monkeypatch.setattr(
        ConnectionApplicationService, "list_config_syntax_errors", slow_syntax_errors
    )
    socket_path = tmp_path / "sock" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: CoreServices(
            connections=make_test_connection_service(client_name="sshpilotd")
        ),
        socket_path=socket_path,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=server.socket_path, timeout=60)
    client._timeout = 0.5  # once connected: the handshake has the same limit
    try:
        yield client
    finally:
        client.close()
        server.shutdown()
        server.wait_stopped()


def test_ssh_config_queries_get_a_longer_timeout_than_the_default():
    client = DaemonClient.__new__(DaemonClient)
    client._timeout = daemon_client_module.DEFAULT_REQUEST_TIMEOUT
    for method in daemon_client_module.SSH_CONFIG_QUERY_METHODS:
        assert client._default_timeout_for(method) >= 60.0, method
        assert method in daemon_client_module.ABANDON_ON_TIMEOUT_METHODS, method
    assert client._default_timeout_for("connections.list") == client._timeout


def test_slow_query_answers_within_its_budget(slow_query_daemon, monkeypatch):
    # The client default (0.5s) is shorter than the query; the query budget
    # is not.
    monkeypatch.setattr(daemon_client_module, "SSH_CONFIG_QUERY_REQUEST_TIMEOUT", 5.0)
    assert slow_query_daemon.list_config_syntax_errors() == ()
    assert slow_query_daemon.get_daemon_status() is not None


def test_timed_out_query_fails_alone_and_keeps_the_transport(
    slow_query_daemon, monkeypatch
):
    monkeypatch.setattr(daemon_client_module, "SSH_CONFIG_QUERY_REQUEST_TIMEOUT", 0.3)
    with pytest.raises(SshPilotError) as raised:
        slow_query_daemon.list_config_syntax_errors()
    assert raised.value.code is ErrorCode.TRANSPORT_TIMEOUT

    # Let the late answer arrive: it is dropped, not treated as a protocol
    # violation, and the same client keeps working.
    time.sleep(QUERY_SECONDS)  # sleep: lets the late answer arrive
    assert slow_query_daemon.get_daemon_status() is not None
    monkeypatch.setattr(daemon_client_module, "SSH_CONFIG_QUERY_REQUEST_TIMEOUT", 5.0)
    assert slow_query_daemon.list_config_syntax_errors() == ()


def test_remote_sftp_requests_time_out_alone():
    # ANT-2026-LI4PXOJE: a listing answered after 6s closed the whole daemon
    # transport at the 5s default, failing every pending request for every host.
    client = DaemonClient.__new__(DaemonClient)
    client._timeout = daemon_client_module.DEFAULT_REQUEST_TIMEOUT
    for method in daemon_client_module.SFTP_REMOTE_METHODS:
        assert method in daemon_client_module.ABANDON_ON_TIMEOUT_METHODS, method
        assert client._default_timeout_for(method) > client._timeout, method
    assert "sftp.list" in daemon_client_module.SFTP_REMOTE_METHODS


def test_bulk_changes_get_a_longer_timeout_than_the_default():
    client = DaemonClient.__new__(DaemonClient)
    client._timeout = daemon_client_module.DEFAULT_REQUEST_TIMEOUT
    for method in daemon_client_module.BULK_CHANGE_METHODS:
        assert client._default_timeout_for(method) >= 60.0, method
